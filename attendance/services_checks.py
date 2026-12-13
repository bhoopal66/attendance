"""Checking agents (bhoopal, 13 Dec 2026).

"Agents should verify each and every change, and if there is an error or a
discrepancy, inform the person who checked or who performed the task."

Each agent below re-checks one kind of change against the facts it depends
on and yields a Finding when they disagree. `run()` stores findings
(`CheckFinding`, one row per problem, found again by its key), tells the
right person once (Inbox, and email when mail is set up), and closes a
finding by itself when the next run no longer finds it.

Who is told:
* the entry itself is wrong (a duplicate, a punch-out before the punch-in,
  approvals above submissions): the person who made it;
* something was approved or confirmed that doesn't hold (a sealed salary
  that no longer matches, a profile salary that differs from the approved
  pay terms, a payment confirmed by its own recorder): the person who
  approved or confirmed it.
When that person isn't known, the other one is told; with neither, the
finding is for super admins.

Agents only report. None of them changes a figure.

Runs: right after the changes that fire signals (`attendance.signals_checks`,
cheap agents, that person's month only), every night with
`python manage.py run_checks`, and from the Checks page.
"""
import datetime
import logging
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger('attendance')

TOL = Decimal('0.01')
SYSTEM_USERS = {'', 'system', 'checker'}

CHECK_LABELS = {
    'figures': 'Payroll figures',
    'entries': 'Hand entries',
    'attendance': 'Attendance',
    'bank_counts': 'Bank counts',
    'pay_terms': 'Pay terms',
    'payments': 'Payments',
}


@dataclass
class Finding:
    key: str
    check: str
    summary: str
    person: object = None
    is_inhouse: bool = True
    year: int = None
    month: int = None
    maker: str = ''
    checker: str = ''
    tell: str = 'maker'
    severity: str = 'error'
    link: str = ''


def _user(name):
    return '' if (name or '') in SYSTEM_USERS else name


def recent_months(today=None, count=3):
    today = today or timezone.localdate()
    y, m = today.year, today.month
    out = []
    for _ in range(count):
        out.append((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def _month_range(y, m):
    import calendar
    return datetime.date(y, m, 1), datetime.date(y, m, calendar.monthrange(y, m)[1])


def _who(person):
    return getattr(person, 'name', str(person))


# ── agents ──────────────────────────────────────────────────────────────────

def check_figures(months, person=None):
    """A sealed (approved) month whose salary no longer recalculates to what
    was approved: tell whoever approved it."""
    from payroll.models import PayrollRun
    from payroll.services_run_workflow import compute_seal
    from attendance.models import Employee, RemoteEmployee
    for y, m in months:
        run = PayrollRun.objects.filter(year=y, month=m, sealed_at__isnull=False).first()
        if not run or not run.sealed_figures:
            continue
        figures, _failed = compute_seal(y, m)
        for key, approved in run.sealed_figures.items():
            if key not in figures:
                continue
            now = Decimal(str(figures[key]))
            if abs(now - Decimal(str(approved))) <= TOL:
                continue
            kind, pk = key.split(':')
            model = Employee if kind == 'inhouse' else RemoteEmployee
            p = model.objects.filter(pk=pk).first()
            if p is None or (person is not None and p != person):
                continue
            yield Finding(
                key=f'figures:{y}-{m:02d}:{key}', check='figures', person=p,
                is_inhouse=kind == 'inhouse', year=y, month=m,
                maker=_user(run.prepared_by), checker=_user(run.approved_by), tell='checker',
                summary=(f'{_who(p)}: {m:02d}/{y} was approved at {Decimal(str(approved)):,.2f} '
                         f'but now calculates to {now:,.2f}. Something changed after approval.'),
                link=f'/payroll/run/{y}/{m}/')


def check_entries(months, person=None):
    """Hand entries: the same entry twice, or one monthly instalment bigger
    than the person's whole salary."""
    from payroll.models import DeductionEntry
    for y, m in months:
        qs = (DeductionEntry.all_objects.filter(start_year=y, start_month=m)
              .exclude(status=DeductionEntry.STATUS_REJECTED)
              .select_related('employee', 'remote_employee').order_by('id'))
        if person is not None:
            qs = qs.filter(**({'employee': person} if _inhouse(person) else {'remote_employee': person}))
        groups = defaultdict(list)
        for e in qs:
            if e.note and e.note.startswith('[') and ':' in e.note[:20]:
                continue            # written by the app (carry, correction, contest)
            groups[(e.employee_id, e.remote_employee_id, e.category, e.total_amount,
                    e.split_months)].append(e)
            p = e.employee or e.remote_employee
            salary = Decimal(str(getattr(p, 'salary', None) or 0))
            if (e.entry_type == 'deduction' and salary > 0
                    and Decimal(e.amount_in(y, m)) > salary):
                yield Finding(
                    key=f'entries:big:{e.pk}', check='entries', person=p,
                    is_inhouse=bool(e.employee_id), year=y, month=m, severity='warning',
                    maker=_user(e.created_by), checker=_user(e.confirmed_by), tell='maker',
                    summary=(f'{_who(p)}: a {e.get_category_display().lower()} of '
                             f'{e.amount_in(y, m):,.2f} in {m:02d}/{y} is more than the whole '
                             f'salary ({salary:,.2f}). Check the amount or split it.'),
                    link='/payroll/deductions/awaiting/')
        for (_e, _r, _c, amount, _s), rows in groups.items():
            if len(rows) < 2:
                continue
            last = rows[-1]
            p = last.employee or last.remote_employee
            confirmed = last.status == DeductionEntry.STATUS_CONFIRMED and last.confirmed_by
            yield Finding(
                key='entries:dup:' + '-'.join(str(r.pk) for r in rows), check='entries',
                person=p, is_inhouse=bool(last.employee_id), year=y, month=m,
                maker=_user(last.created_by), checker=_user(last.confirmed_by),
                tell='checker' if confirmed else 'maker',
                summary=(f'{_who(p)}: {len(rows)} identical {last.get_category_display().lower()} '
                         f'entries of {amount:,.2f} from {m:02d}/{y}. Is one a duplicate?'),
                link='/payroll/deductions/awaiting/')


def check_attendance(months, person=None):
    """Typed punch times that end before they start, and a calendar Paid
    Leave mark on a day that is also annual or approved portal leave."""
    from attendance.models import (AnnualLeave, AttendanceMarkRequest, AttendanceRecord,
                                   LeaveRequest)
    for y, m in months:
        start, end = _month_range(y, m)
        recs = AttendanceRecord.objects.filter(date__gte=start, date__lte=end).select_related('employee')
        if person is not None:
            if not _inhouse(person):
                continue
            recs = recs.filter(employee=person)
        for rec in recs.filter(first_in__isnull=False, last_out__isnull=False):
            if rec.last_out >= rec.first_in:
                continue
            req = (AttendanceMarkRequest.objects.filter(employee=rec.employee, date=rec.date,
                                                       status='approved', punch_change=True)
                   .order_by('-decided_at').first())
            yield Finding(
                key=f'attendance:punch:{rec.pk}', check='attendance', person=rec.employee,
                year=y, month=m,
                maker=_user(req.requested_by) if req else '',
                checker=_user(req.decided_by) if req else '', tell='checker' if req else 'maker',
                summary=(f'{_who(rec.employee)}: on {rec.date:%d %b %Y} the punch-out '
                         f'{rec.last_out:%H:%M} is before the punch-in {rec.first_in:%H:%M}.'),
                link=f'/report/?month={m}&year={y}')
        for rec in recs.filter(is_paid_leave=True):
            other = (AnnualLeave.objects.filter(employee=rec.employee, start_date__lte=rec.date,
                                                end_date__gte=rec.date).exists()
                     or LeaveRequest.objects.filter(employee=rec.employee, status='approved',
                                                    start_date__lte=rec.date,
                                                    end_date__gte=rec.date).exists())
            if not other:
                continue
            req = (AttendanceMarkRequest.objects.filter(employee=rec.employee, date=rec.date,
                                                       status='approved',
                                                       requested_mark='paid_leave')
                   .order_by('-decided_at').first())
            yield Finding(
                key=f'attendance:leave2:{rec.pk}', check='attendance', person=rec.employee,
                year=y, month=m,
                maker=_user(req.requested_by) if req else '',
                checker=_user(req.decided_by) if req else '', tell='checker',
                summary=(f'{_who(rec.employee)}: {rec.date:%d %b %Y} is a calendar Paid Leave '
                         f'day and also annual or portal leave, so it may be counted twice.'),
                link=f'/report/?month={m}&year={y}')


def check_bank_counts(months, person=None):
    """More approvals than submissions at one bank in one month."""
    from payroll.models import BankSubmission, BankSubmissionChangeRequest
    for y, m in months:
        qs = BankSubmission.objects.filter(year=y, month=m).select_related(
            'employee', 'remote_employee', 'bank')
        if person is not None:
            qs = qs.filter(**({'employee': person} if _inhouse(person) else {'remote_employee': person}))
        for b in qs:
            if (b.approved_count or 0) <= (b.submission_count or 0):
                continue
            p = b.employee or b.remote_employee
            req = (BankSubmissionChangeRequest.objects.filter(
                bank=b.bank, year=y, month=m, status='approved',
                **({'employee': b.employee} if b.employee_id else {'remote_employee': b.remote_employee}))
                .order_by('-decided_at').first())
            yield Finding(
                key=f'bank_counts:{b.pk}', check='bank_counts', person=p,
                is_inhouse=bool(b.employee_id), year=y, month=m,
                maker=_user(req.requested_by) if req else '',
                checker=_user(req.decided_by) if req else '',
                tell='checker' if req else 'maker',
                summary=(f'{_who(p)}: {b.bank.name} {m:02d}/{y} has {b.approved_count} approvals '
                         f'but only {b.submission_count} submissions.'),
                link='/payroll/')


def check_pay_terms(months, person=None):
    """The profile salary must be what the approved pay terms say, and the
    pay cycle must match the region (UAE 21st, outside UAE 1st)."""
    from attendance.services_salary_cycle import resolve_cycle_start_day
    from payroll.models import PayTerms
    from payroll.services_pay_terms import CYCLE_FOR_REGION, current_terms
    y, m = max(months)
    qs = PayTerms.objects.filter(status=PayTerms.STATUS_APPROVED).select_related(
        'employee', 'remote_employee')
    seen = set()
    for t in qs.order_by('-effective_year', '-effective_month', '-id'):
        p = t.employee or t.remote_employee
        if p is None or (person is not None and p != person):
            continue
        ident = ('i' if t.employee_id else 'r', p.pk)
        if ident in seen:
            continue
        seen.add(ident)
        cur = current_terms(p, y, m)
        if cur is None:
            continue
        salary = Decimal(str(p.salary)) if p.salary is not None else None
        if salary is None or abs(salary - cur.monthly_salary) > TOL:
            yield Finding(
                key=f'pay_terms:salary:{ident[0]}{p.pk}', check='pay_terms', person=p,
                is_inhouse=bool(t.employee_id),
                maker=_user(cur.requested_by), checker=_user(cur.decided_by), tell='checker',
                summary=(f'{_who(p)}: the profile salary is {salary if salary is not None else "blank"} '
                         f'but the approved pay terms say {cur.monthly_salary:,.2f}.'),
                link='/payroll/pay-terms/')
        want = CYCLE_FOR_REGION.get(cur.region)
        if want and resolve_cycle_start_day(p, y, m) != want:
            yield Finding(
                key=f'pay_terms:cycle:{ident[0]}{p.pk}', check='pay_terms', person=p,
                is_inhouse=bool(t.employee_id), severity='warning',
                maker=_user(cur.requested_by), checker=_user(cur.decided_by), tell='checker',
                summary=(f'{_who(p)}: pay terms say {cur.get_region_display()}, which is paid from '
                         f'day {want}, but the pay cycle for {m:02d}/{y} starts on day '
                         f'{resolve_cycle_start_day(p, y, m)}.'),
                link='/payroll/pay-cycle/')


PAYMENT_FLAGS_SKIPPED = ('Awaiting HR confirmation',)
# A stable code per kind of flag: the flag text can carry amounts.
PAYMENT_FLAG_CODES = (('No bank', 'noref'), ('Paid more', 'overpaid'), ('Not in', 'notsealed'),
                      ('Salary', 'differs'), ('HR query', 'query'), ('Recorded and', 'sameuser'))


def _flag_code(flag):
    return next((c for prefix, c in PAYMENT_FLAG_CODES if flag.startswith(prefix)), 'other')


def check_payments(months, person=None):
    """Everything the Payment check page flags, sent to the person who can
    fix it: the recorder, or HR when HR confirmed something that doesn't hold."""
    from payroll.services_payment_recon import month_payments
    for y, m in months:
        for row in month_payments(y, m)['rows']:
            rec, p = row['rec'], row['person']
            if p is None or (person is not None and p != person):
                continue
            for flag in row['flags']:
                if flag in PAYMENT_FLAGS_SKIPPED:
                    continue
                same_user = flag.startswith('Recorded and confirmed')
                confirmed = bool(rec.confirmed_by)
                yield Finding(
                    key=f'payments:{rec.pk}:{_flag_code(flag)}',
                    check='payments', person=p, is_inhouse=bool(rec.employee_id), year=y, month=m,
                    maker=_user(rec.paid_by), checker=_user(rec.confirmed_by),
                    tell='checker' if (same_user or confirmed) else 'maker',
                    summary=f'{_who(p)}: {m:02d}/{y} payment: {flag}.',
                    link=f'/payroll/payments/{y}/{m}/')


AGENTS = {
    'figures': check_figures,
    'entries': check_entries,
    'attendance': check_attendance,
    'bank_counts': check_bank_counts,
    'pay_terms': check_pay_terms,
    'payments': check_payments,
}
# Cheap enough to run right after a single change. `figures` recalculates
# the whole month's payroll, so it runs nightly and from the Checks page.
ON_CHANGE = ('entries', 'attendance', 'bank_counts', 'pay_terms', 'payments')


def _inhouse(person):
    from attendance.models import Employee
    return isinstance(person, Employee)


# ── running and telling ──────────────────────────────────────────────────────

def _target(f):
    first, second = (f.checker, f.maker) if f.tell == 'checker' else (f.maker, f.checker)
    return first or second or ''


def run(checks=None, months=None, person=None):
    """Run agents and store what they find. Returns {'new': n, 'open': n,
    'closed': n, 'failed': [check codes]}."""
    from attendance.models import CheckFinding
    checks = list(checks or AGENTS)
    months = sorted(set(months or recent_months()))
    stats = {'new': 0, 'open': 0, 'closed': 0, 'failed': []}
    for code in checks:
        try:
            with transaction.atomic():
                found = {f.key: f for f in AGENTS[code](months, person=person)}
                stats['new'] += _store(found.values(), stats)
                stats['closed'] += _close_gone(code, months, person, found)
        except Exception:                                          # noqa: BLE001
            logger.exception('checking agent %s failed', code)
            stats['failed'].append(code)
    stats['open'] = CheckFinding.objects.filter(status=CheckFinding.STATUS_OPEN).count()
    return stats


def _store(findings, stats):
    from attendance.models import CheckFinding
    new = 0
    for f in findings:
        row = CheckFinding.objects.filter(key=f.key).first()
        values = dict(
            check_code=f.check, severity=f.severity, summary=f.summary[:300],
            year=f.year, month=f.month, maker=f.maker, checker=f.checker, tell=f.tell,
            notify_user=_target(f), link=f.link,
            employee=f.person if (f.person is not None and f.is_inhouse) else None,
            remote_employee=f.person if (f.person is not None and not f.is_inhouse) else None)
        if row is None:
            row = CheckFinding.objects.create(key=f.key, **values)
            new += 1
            transaction.on_commit(lambda pk=row.pk: notify(pk))
        elif row.status == CheckFinding.STATUS_DISMISSED:
            continue
        else:
            reopened = row.status != CheckFinding.STATUS_OPEN
            for k, v in values.items():
                setattr(row, k, v)
            row.status = CheckFinding.STATUS_OPEN
            row.closed_at, row.closed_by = None, ''
            row.save()
            if reopened:
                new += 1
                transaction.on_commit(lambda pk=row.pk: notify(pk))
    return new


def _close_gone(code, months, person, found):
    from django.db.models import Q
    from attendance.models import CheckFinding
    qs = CheckFinding.objects.filter(check_code=code, status=CheckFinding.STATUS_OPEN)
    in_scope = Q(year__isnull=True)
    for y, m in months:
        in_scope |= Q(year=y, month=m)
    qs = qs.filter(in_scope)
    if person is not None:
        qs = qs.filter(**({'employee': person} if _inhouse(person) else {'remote_employee': person}))
    gone = qs.exclude(key__in=list(found))
    return gone.update(status=CheckFinding.STATUS_RESOLVED, closed_at=timezone.now(),
                       closed_by='checker')


def notify(pk):
    """Email the person a new finding is for, when mail is set up. The
    Inbox lists it either way."""
    from django.contrib.auth.models import User
    from django.core.mail import send_mail
    from attendance.models import CheckFinding
    f = CheckFinding.objects.filter(pk=pk, status=CheckFinding.STATUS_OPEN).first()
    if f is None or not getattr(settings, 'EMAIL_HOST', '') or not f.notify_user:
        return False
    u = User.objects.filter(username=f.notify_user).first()
    if u is None or not u.email:
        return False
    role = 'made' if f.tell == 'maker' else 'checked or approved'
    try:
        send_mail(
            f'[Taamul People] Please check: {f.get_check_display_name()}',
            f'A checking agent found a problem with something you {role}:\n\n{f.summary}\n\n'
            f'Open: {f.link or "/checks/"}\nAll findings: /checks/\n',
            getattr(settings, 'DEFAULT_FROM_EMAIL', None), [u.email], fail_silently=False)
    except Exception:                                              # noqa: BLE001
        logger.exception('could not email finding %s to %s', pk, f.notify_user)
        return False
    CheckFinding.objects.filter(pk=pk).update(emailed_at=timezone.now())
    return True


def dismiss(finding, user, reason):
    from attendance.audit import log_audit
    from attendance.models import AuditLog, CheckFinding
    from attendance.views.utils import is_super_admin
    reason = (reason or '').strip()
    if not is_super_admin(user):
        raise PermissionError('Only a super admin can dismiss a finding.')
    if not reason:
        raise ValueError('Give a reason for dismissing.')
    finding.status = CheckFinding.STATUS_DISMISSED
    finding.closed_at, finding.closed_by = timezone.now(), user.username
    finding.dismiss_reason = reason[:255]
    finding.save(update_fields=['status', 'closed_at', 'closed_by', 'dismiss_reason'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, finding,
              changes={'status': ['open', 'dismissed']}, note=f'Finding dismissed: {reason}'[:255])


def visible_to(user):
    """Open findings this user should see: their own, plus, for a super
    admin, every finding."""
    from attendance.models import CheckFinding
    from attendance.views.utils import is_super_admin
    qs = CheckFinding.objects.filter(status=CheckFinding.STATUS_OPEN).select_related(
        'employee', 'remote_employee')
    if is_super_admin(user):
        return qs
    return qs.filter(notify_user=user.username)


def run_after_change(person, year, month):
    """Signal hook: re-check one person's month once the change is saved."""
    if not getattr(settings, 'CHECKS_ON_CHANGE', True) or person is None:
        return
    transaction.on_commit(lambda: run(ON_CHANGE, [(year, month)], person=person))
