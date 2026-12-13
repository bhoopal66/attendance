"""One inbox for every check by a second person (bhoopal, 13 Dec 2026).

The 17 kinds of check each keep their own page, rules and audit: this module
only *lists* what is waiting for the signed-in user, grouped by kind, with a
link to the page where it is decided. Deciding stays on that page, so no
approval rule is duplicated here and none can drift.

`groups_for(user)` returns only the groups this user may act on, each as
{'key', 'title', 'who', 'url', 'count', 'rows'}; rows are at most ROW_LIMIT
{'person', 'what', 'when'} dicts, oldest first. `count_for(user)` is the total.
"""
import logging

from django.urls import reverse

logger = logging.getLogger('attendance')

ROW_LIMIT = 8


def _name(obj):
    for attr in ('person', 'employee', 'remote_employee'):
        p = getattr(obj, attr, None)
        if p is not None and getattr(p, 'name', None):
            return p.name
    loan = getattr(obj, 'loan', None)
    if loan is not None:
        return _name(loan)
    return ''


def _group(key, title, who, url, items, describe, when):
    items = list(items)
    if not items:
        return None
    return {
        'key': key, 'title': title, 'who': who, 'url': url, 'count': len(items),
        'rows': [{'person': _name(o), 'what': describe(o), 'when': when(o)}
                 for o in items[:ROW_LIMIT]],
    }


def _safe(builder, user):
    """One broken kind must never hide the others."""
    try:
        return builder(user)
    except Exception:                                           # noqa: BLE001
        logger.exception('inbox: %s failed', builder.__name__)
        return None


# ── kinds an approver (super admin, or admin with the Approvals section) decides ──

def _marks(user):
    from .models import AttendanceMarkRequest as M
    from .views.utils import can_approve
    if not can_approve(user):
        return None
    qs = (M.objects.filter(status=M.STATUS_PENDING).exclude(requested_by=user.username)
          .select_related('employee', 'remote_employee').order_by('requested_at'))
    return _group('marks', 'Attendance marks and typed changes', 'Approver',
                  reverse('mark_approvals'), qs,
                  lambda r: '%s · %s' % (r.date.strftime('%d %b %Y'),
                                         'typed punch times' if r.punch_change else
                                         'typed call figures' if r.figures_change else
                                         r.get_requested_mark_display()),
                  lambda r: r.requested_at)


def _record_changes(user):
    from .models import RecordChangeRequest as R
    from .views.utils import can_approve
    if not can_approve(user):
        return None
    qs = (R.objects.filter(status=R.STATUS_PENDING).exclude(requested_by=user.username)
          .order_by('requested_at'))
    return _group('record_changes', 'Employee record merges and links', 'Approver',
                  reverse('record_requests'), qs, lambda r: r.summary, lambda r: r.requested_at)


def _annual_leave(user):
    from .models import AnnualLeaveRequest as A
    from .views.utils import can_approve
    if not can_approve(user):
        return None
    qs = (A.objects.filter(status=A.STATUS_PENDING).exclude(requested_by=user.username)
          .select_related('employee', 'remote_employee').order_by('requested_at'))
    return _group('annual_leave', 'Annual leave', 'Approver', reverse('mark_approvals'), qs,
                  lambda r: '%s to %s' % (r.start_date.strftime('%d %b'),
                                          r.end_date.strftime('%d %b %Y')),
                  lambda r: r.requested_at)


def _bank_counts(user):
    from payroll.models import BankSubmissionChangeRequest as B
    from .views.utils import can_approve
    if not can_approve(user):
        return None
    qs = (B.objects.filter(status='pending').exclude(requested_by=user.username)
          .select_related('employee', 'remote_employee', 'bank').order_by('requested_at'))
    return _group('bank_counts', 'Bank counts', 'Approver', reverse('mark_approvals'), qs,
                  lambda r: '%s %02d/%s' % (r.bank.name, r.month, r.year),
                  lambda r: r.requested_at)


def _pay_terms(user):
    from payroll.models import PayTerms as P
    from .views.utils import can_approve
    if not can_approve(user):
        return None
    qs = (P.objects.filter(status=P.STATUS_PENDING).exclude(requested_by=user.username)
          .select_related('employee', 'remote_employee').order_by('requested_at'))
    return _group('pay_terms', 'Pay terms', 'Approver', reverse('pay_terms'), qs,
                  lambda t: t.summary(), lambda t: t.requested_at)


# ── kinds the portal sends: leave and on-duty requests ──

def _leave_requests(user):
    from .models import LeaveRequest as L
    from .views.utils import has_section_access
    if not has_section_access(user, 'leave_requests'):
        return None
    qs = (L.objects.filter(status='pending').select_related('employee', 'remote_employee')
          .order_by('created_at'))
    return _group('leave_requests', 'Leave requests', 'Leave Requests section',
                  reverse('leave_management'), qs,
                  lambda r: '%s · %s to %s' % (r.get_leave_type_display(),
                                               r.start_date.strftime('%d %b'),
                                               r.end_date.strftime('%d %b %Y')),
                  lambda r: r.created_at)


def _on_duty(user):
    from .models import EarlyLeaveRequest as E
    from .views.utils import has_section_access
    if not has_section_access(user, 'on_duty_requests'):
        return None
    qs = (E.objects.filter(status='pending').select_related('employee', 'remote_employee')
          .order_by('created_at'))
    return _group('on_duty', 'On-duty requests', 'On-duty Requests section',
                  reverse('on_duty_requests'), qs,
                  lambda r: r.request_date.strftime('%d %b %Y'), lambda r: r.created_at)


# ── chains: HR changes, bank details, settlements ──

def _hr_changes(user):
    from . import services_hr_requests as hr
    from .views.hr_requests import may_open
    if not may_open(user):
        return None
    reqs = hr.waiting_for(user)
    return _group('hr_changes', 'Salary, job and bank-detail changes', 'HR Admin, then Director',
                  reverse('hr_requests'), reqs,
                  lambda r: hr.TYPE_LABELS.get(r.request_type, r.request_type), lambda r: r.submitted_at)


def _settlements(user):
    from .models import ApprovalRequest as AR
    from payroll import services_settlement_approval as sa
    from payroll.models_eos import FinalSettlement
    reqs = []
    for r in (AR.objects.filter(request_type=sa.REQUEST_TYPE, status=AR.STATUS_PENDING)
              .prefetch_related('steps').order_by('submitted_at')):
        if r.submitted_by != user.username and sa.can_decide_step(user, r.pending_step):
            reqs.append(r)
    if not reqs:
        return None
    url = reverse('settlement_register')
    if len(reqs) == 1:
        sid = (reqs[0].payload or {}).get('settlement_id')
        if sid and FinalSettlement.objects.filter(pk=sid).exists():
            url = reverse('settlement_detail', args=[sid])
    return _group('settlements', 'Final settlements', 'HR check, then super admin', url, reqs,
                  lambda r: r.pending_step.label if r.pending_step else '',
                  lambda r: r.submitted_at)


# ── payroll month: HR's checks and the super admin's approval ──

def _hand_entries(user):
    from payroll import services_run_workflow as wf
    from payroll.models import DeductionEntry, DeductionCarryover, LoanInstallment
    if not wf.has_role(user, wf.ROLE_HR):
        return None
    entries = list(DeductionEntry.all_objects.filter(status='pending')
                   .exclude(created_by=user.username)
                   .select_related('employee', 'remote_employee').order_by('pk'))
    waivers = list(DeductionCarryover.objects.filter(is_skipped=False)
                   .exclude(waiver_requested_by='').exclude(waiver_requested_by=user.username)
                   .select_related('employee', 'remote_employee'))
    inst = list(LoanInstallment.objects.exclude(waiver_requested_by='')
                .exclude(waiver_requested_by=user.username)
                .filter(status__in=['scheduled', 'posted'])
                .select_related('loan', 'loan__employee', 'loan__remote_employee'))
    items = entries + waivers + inst

    def describe(o):
        if isinstance(o, DeductionEntry):
            return '%s %s' % (o.get_category_display() if hasattr(o, 'get_category_display')
                              else o.category, o.total_amount)
        if isinstance(o, DeductionCarryover):
            return 'Waive carried balance %s' % o.overflow_amount
        return 'Waive loan instalment %02d/%s' % (o.month, o.year)

    return _group('hand_entries', 'Deductions, additions and waivers', 'HR Admin',
                  reverse('deductions_awaiting'), items, describe, lambda o: None)


def _loans(user):
    from payroll import services_run_workflow as wf
    from payroll.models import Loan
    if not wf.has_role(user, wf.ROLE_HR):
        return None
    qs = (Loan.objects.filter(status=Loan.STATUS_DRAFT).exclude(created_by=user.username)
          .select_related('employee', 'remote_employee').order_by('pk'))
    return _group('loans', 'Loans to activate', 'HR Admin', reverse('loans'), qs,
                  lambda l: '%s %s' % (l.get_purpose_display(), l.principal),
                  lambda l: getattr(l, 'created_at', None))


def _payments(user):
    from payroll import services_run_workflow as wf
    from payroll.models import PaidSalaryRecord
    if not wf.has_role(user, wf.ROLE_HR):
        return None
    qs = list(PaidSalaryRecord.objects.filter(confirmed_at__isnull=True, query_reason='')
              .select_related('employee', 'remote_employee').order_by('year', 'month', 'pk'))
    if not qs:
        return None
    y, m = qs[0].year, qs[0].month
    return _group('payments', 'Payments to confirm', 'HR Admin',
                  reverse('payment_check', args=[y, m]), qs,
                  lambda r: '%02d/%s · %s' % (r.month, r.year, r.effective_amount_paid),
                  lambda r: getattr(r, 'paid_at', None))


def _runs(user):
    from payroll import services_run_workflow as wf
    from payroll.models import PayrollRun
    from .views.utils import is_super_admin
    want = []
    if wf.has_role(user, wf.ROLE_HR):
        want.append(PayrollRun.STATUS_REVIEW)
    if is_super_admin(user):
        want.append(PayrollRun.STATUS_CHECKED)
    if not want:
        return None
    runs = list(PayrollRun.objects.filter(status__in=want).order_by('year', 'month'))
    if not runs:
        return None
    first = runs[0]
    return _group('runs', 'Payroll months to sign', 'HR check, then super admin',
                  reverse('payroll_run_detail', args=[first.year, first.month]), runs,
                  lambda r: '%02d/%s · %s' % (r.month, r.year, r.get_status_display()),
                  lambda r: None)


def _findings(user):
    """What the checking agents found in something this user made or checked."""
    from .services_checks import visible_to
    qs = visible_to(user).order_by('first_seen_at')
    return _group('findings', 'Problems the checking agents found', 'You made or checked it',
                  reverse('check_findings'), qs,
                  lambda f: f.summary, lambda f: f.first_seen_at)


def _held_changes(user):
    from .models import HeldChange as H
    from .services_held_changes import LABELS
    from .views.utils import can_approve
    if not can_approve(user):
        return None
    qs = H.objects.filter(status=H.STATUS_PENDING).exclude(requested_by=user.username).order_by('requested_at')
    return _group('held_changes', 'Settings changes', 'Approver',
                  reverse('held_changes'), qs,
                  lambda c: f"{LABELS.get(c.kind, c.kind)}: {c.summary}", lambda c: c.requested_at)


KINDS = [_findings, _held_changes, _runs, _marks, _record_changes, _annual_leave, _bank_counts, _pay_terms, _hr_changes, _settlements,
         _hand_entries, _loans, _payments, _leave_requests, _on_duty]


def groups_for(user):
    if not getattr(user, 'is_authenticated', False):
        return []
    return [g for g in (_safe(k, user) for k in KINDS) if g]


def count_for(user):
    return sum(g['count'] for g in groups_for(user))
