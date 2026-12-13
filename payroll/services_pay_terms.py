"""Pay terms on the profile, the monthly change check and the 7th-of-month
cutoff (bhoopal, 13 Dec 2026).

* Every person has pay terms: UAE or outside the UAE, fixed or variable
  salary, and for UAE staff working remotely 50% of the regular salary or an
  agreed amount (`PayTerms`). A change is a new effective-dated row.
* A change by anyone who can't approve waits for an admin with the Approvals
  section or a super admin, never the person who asked or the employee it is
  about. Approving writes the monthly salary to the profile salary (audited,
  with a salary-history row for in-house staff), so payroll pays it.
* Before the month's payroll run goes to HR, Accounts confirms the month's
  pay-term changes (`PayTermsReview`) and the list is emailed to
  PAYROLL_CHANGES_EMAIL_TO.
* Payroll for a month is finished by Accounts and HR by the 7th of the next
  month (PAYROLL_CUTOFF_DAY). After that, changes to that month need an
  admin or super admin.
"""
import datetime
import re
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from attendance.audit import log_audit
from attendance.models import AuditLog

from . import services_run_workflow as wf


# --- cutoff ------------------------------------------------------------------

def cutoff_day():
    return int(getattr(settings, 'PAYROLL_CUTOFF_DAY', 7) or 7)


def cutoff_date(year, month):
    """The last day Accounts and HR may change payroll month (year, month):
    the PAYROLL_CUTOFF_DAY of the following month."""
    y, m = (year + 1, 1) if month == 12 else (year, month + 1)
    return datetime.date(y, m, cutoff_day())


def past_cutoff(year, month, today=None):
    today = today or timezone.localdate()
    return today > cutoff_date(year, month)


def cutoff_refusal(user, year, month, what='This change'):
    """A message when `user` may no longer change payroll month (year, month)
    on their own: the cutoff has passed and they can't approve."""
    from attendance.views.utils import can_approve
    if past_cutoff(year, month) and not can_approve(user):
        return (f'{what} is for {month:02d}/{year}, and that payroll closed for changes on '
                f'{cutoff_date(year, month):%d %b %Y}. After the cutoff only an admin with the '
                f'Approvals section or a super admin can make or approve it.')
    return None


# --- pay terms -----------------------------------------------------------------

def _scope(person):
    from attendance.models import Employee
    return ({'employee': person} if isinstance(person, Employee) else {'remote_employee': person})


def _is_inhouse(person):
    from attendance.models import Employee
    return isinstance(person, Employee)


def current_terms(person, year=None, month=None):
    """The approved terms in force for (year, month), default today."""
    from .models import PayTerms
    today = timezone.localdate()
    idx = (year or today.year) * 12 + (month or today.month) - 1
    rows = PayTerms.objects.filter(status=PayTerms.STATUS_APPROVED, **_scope(person))
    best = None
    for r in rows:
        if r.effective_index <= idx and (best is None or (r.effective_index, r.decided_at or r.requested_at)
                                         > (best.effective_index, best.decided_at or best.requested_at)):
            best = r
    return best


def pending_terms(person):
    from .models import PayTerms
    return PayTerms.objects.filter(status=PayTerms.STATUS_PENDING, **_scope(person)).first()


def suggested_region(person):
    j = getattr(person, 'labour_jurisdiction', '') or ''
    if j in ('mohre', 'uae_own_visa'):
        return 'uae'
    if j == 'offshore':
        return 'outside_uae'
    return 'uae' if _is_inhouse(person) else 'outside_uae'


def _bool(v, default):
    if v is None or v == '':
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ('1', 'true', 'yes', 'on')


_NO_COMMISSION_DESIGNATIONS = re.compile(r'coordinator|analyst', re.I)


def default_commission_eligible(person):
    """Who earns commission on a sale when no pay terms say otherwise
    (bhoopal, 13 Dec 2026): everyone except the sales operations team's
    coordinators and analysts, until they are switched on."""
    return not _NO_COMMISSION_DESIGNATIONS.search(person.designation or '')


def commission_share(person, year, month):
    """Fraction of the normal sales commission this person is paid on their
    sales in this payroll month: from the pay terms in force (switch, start
    and stop month, percentage), else 1 or 0 by the default."""
    terms = current_terms(person, year, month)
    if terms is not None:
        return terms.commission_share(year, month)
    return 1.0 if default_commission_eligible(person) else 0.0


def contract_basic(person, on_date):
    """Basic salary as per the employment contract on `on_date`, the figure
    gratuity and leave encashment are worked out on. Set on the Pay terms
    card only (bhoopal, 13 Dec 2026). Until someone's pay terms carry it, the
    figure recorded on their profile salary revision before then still
    counts. None = not recorded, which keeps a settlement unevaluated."""
    from .models import PayTerms
    idx = on_date.year * 12 + on_date.month - 1
    best = None
    for r in PayTerms.objects.filter(status=PayTerms.STATUS_APPROVED, contract_basic__isnull=False,
                                     **_scope(person)):
        if r.effective_index <= idx and (best is None or (r.effective_index, r.decided_at or r.requested_at)
                                         > (best.effective_index, best.decided_at or best.requested_at)):
            best = r
    if best is not None:
        return best.contract_basic
    try:
        from .services import get_effective_salary_structure
        s = get_effective_salary_structure(person, on_date)
    except Exception:
        return None
    v = getattr(s, 'contract_salary', None) if s is not None else None
    return Decimal(v) if v is not None else None


def commission_basis(person, year, month):
    """'approved' or 'funded': which date this person's cases count on in
    this payroll month, from the pay terms in force. '' = approval (the
    Pay terms card is the only place this is set, 13 Dec 2026)."""
    terms = current_terms(person, year, month)
    return terms.commission_basis if terms is not None else ''


def commission_eligible(person, year, month):
    """Whether this person is paid any commission in this payroll month."""
    return commission_share(person, year, month) > 0


def _month_field(v, field):
    """'YYYY-MM' (or blank) -> (year, month) or (None, None)."""
    v = (str(v or '')).strip()
    if not v:
        return None, None
    try:
        y, m = (int(x) for x in v.split('-')[:2])
        datetime.date(y, m, 1)
    except (TypeError, ValueError):
        raise ValueError(f'{field} must be a month like 2027-03.')
    return y, m


def _dec(v, field):
    if v in (None, ''):
        return None
    try:
        d = Decimal(str(v).replace(',', '').strip())
    except InvalidOperation:
        raise ValueError(f'{field} must be a number.')
    if d < 0:
        raise ValueError(f'{field} cannot be negative.')
    return d.quantize(Decimal('0.01'))


@transaction.atomic
def request_change(person, data, user):
    """Record new pay terms. Returns (terms, applied). An approver's own
    change applies at once; anyone else's waits."""
    from django.core.exceptions import ValidationError
    from attendance.views.utils import can_approve
    from .models import PayTerms
    reason = (data.get('reason') or '').strip()
    if not reason:
        raise ValueError('Give a reason for the change.')
    try:
        year, month = int(data.get('effective_year')), int(data.get('effective_month'))
    except (TypeError, ValueError):
        raise ValueError('Choose the payroll month the change starts in.')
    today = timezone.localdate()
    if year * 12 + month - 1 > today.year * 12 + today.month:   # at most next month
        raise ValueError('A change can start this month or next month at the latest.')
    fk = {('employee_id' if _is_inhouse(person) else 'remote_employee_id'): person.pk}
    closed = wf.closed_month_for(fk, [(year, month)])
    if closed:
        raise ValueError(wf.closed_month_message(closed, 'This change'))
    refused = cutoff_refusal(user, year, month, 'This change')
    if refused:
        raise ValueError(refused)
    regular = _dec(data.get('regular_salary'), 'Regular salary')
    if regular is None:
        raise ValueError('Give the regular salary.')
    terms = PayTerms(
        effective_year=year, effective_month=month,
        region=data.get('region') or '', pay_type=data.get('pay_type') or '',
        work_mode=data.get('work_mode') or PayTerms.MODE_OFFICE,
        remote_rule=data.get('remote_rule') or '',
        regular_salary=regular, agreed_amount=_dec(data.get('agreed_amount'), 'Agreed amount'),
        commission_eligible=_bool(data.get('commission_eligible'), default_commission_eligible(person)),
        mohre_salary=_dec(data.get('mohre_salary'), 'MOHRE salary'),
        contract_basic=_dec(data.get('contract_basic'), 'Contract basic salary'),
        commission_percent=_dec(data.get('commission_percent'), 'Commission percentage') or Decimal('100'),
        commission_basis=(data.get('commission_basis') or '').strip(),
        currency=(data.get('currency') or person.currency or 'AED').strip().upper(),
        payroll_type=(data.get('payroll_type') or person.payroll_type or 'attendance').strip(),
        reason=reason[:255],
        requested_by=user.username, **_scope(person))
    if terms.currency not in ('AED', 'INR', 'NPR'):
        raise ValueError('Choose AED, INR or NPR as the currency.')
    if terms.payroll_type not in dict(PayTerms.PAYROLL_TYPE_CHOICES):
        raise ValueError('Choose attendance based or performance based.')
    if terms.region not in dict(PayTerms.REGION_CHOICES) or terms.pay_type not in dict(PayTerms.PAY_CHOICES):
        raise ValueError('Choose UAE or outside UAE, and fixed or variable salary.')
    if not terms.uae_remote:
        terms.remote_rule, terms.agreed_amount = '', None
    if terms.region != PayTerms.REGION_UAE:
        terms.mohre_salary = terms.contract_basic = None
    terms.commission_from_year, terms.commission_from_month = _month_field(
        data.get('commission_from'), 'Commission start month')
    terms.commission_until_year, terms.commission_until_month = _month_field(
        data.get('commission_until'), 'Commission last month')
    if terms.commission_percent > 200:
        raise ValueError('Commission percentage can be at most 200.')
    first, last = terms.commission_window()
    if last is not None and last < first:
        raise ValueError('The last commission month is before the first.')
    try:
        terms.full_clean()
    except ValidationError as exc:
        raise ValueError('; '.join(m for ms in exc.message_dict.values() for m in ms))
    PayTerms.objects.filter(status=PayTerms.STATUS_PENDING, **_scope(person)).update(
        status=PayTerms.STATUS_SUPERSEDED, decided_by=user.username, decided_at=timezone.now(),
        decision_reason='Replaced by a newer request')
    terms.save()
    log_audit(user.username, AuditLog.ACTION_CREATE, terms,
              changes={'pay_terms': [_describe(current_terms(person, year, month)), terms.summary()]},
              note=f'Pay terms change from {month:02d}/{year} for {person.name}: {reason}'[:255])
    own = wf.own_record(user, person)
    if can_approve(user) and not own:
        _apply(terms, user.username, note='Changed directly by an approver')
        return terms, True
    return terms, False


def _describe(t):
    return t.summary() if t else 'none recorded'


def approval_refusal(user, terms):
    from attendance.views.utils import can_approve
    if not can_approve(user):
        return 'Pay terms are approved by an admin with the Approvals section or a super admin.'
    if terms.requested_by == user.username:
        return 'You asked for this change, so someone else must approve it.'
    if wf.own_record(user, terms.person):
        return wf.OWN_RECORD_MSG
    return None


def _apply(terms, actor, note):
    from .models import PayTerms
    person = terms.person
    fk = {('employee_id' if terms.employee_id else 'remote_employee_id'): person.pk}
    closed = wf.closed_month_for(fk, [(terms.effective_year, terms.effective_month)])
    if closed:
        raise ValueError(wf.closed_month_message(closed, 'This change'))
    before = person.salary
    terms.status = PayTerms.STATUS_APPROVED
    terms.decided_by, terms.decided_at = actor, timezone.now()
    terms.decision_reason = terms.decision_reason or note
    terms.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_reason'])
    new_salary = terms.monthly_salary
    if before is None or Decimal(str(before)) != new_salary:
        person.salary = new_salary
        person.save(update_fields=['salary'])
        if terms.employee_id:
            from attendance.services_salary_structure import sync_salary_from_field_edit
            sync_salary_from_field_edit(
                person, actor, reason=f'Pay terms: {terms.summary()}'[:255],
                effective_from=datetime.date(terms.effective_year, terms.effective_month, 1))
    sync_pay_cycle(terms, person, actor)
    fixed_change = sync_salary_kind(terms, person)
    fixed_change.update(sync_currency_and_type(terms, person))
    log_audit(actor, AuditLog.ACTION_UPDATE, person,
              changes={'salary': [str(before) if before is not None else None, str(new_salary)],
                       'pay_terms': [None, terms.summary()], **fixed_change},
              note=(f'Pay terms approved from {terms.effective_month:02d}/{terms.effective_year} '
                    f'(asked by {terms.requested_by}): {terms.summary()}')[:255])


def _is_sales(person):
    """Sales staff are the ones whose payroll section the fixed/variable
    choice decides: in-house department Sales, remote anyone not in Admin
    (services_payroll_engine.classify_employee_section)."""
    if _is_inhouse(person):
        return person.department == 'Sales'
    return person.department != 'Admin'


def sync_salary_kind(terms, person):
    """Fixed or variable salary drives pay (bhoopal, 13 Dec 2026):

      Fixed: the monthly salary, minus deductions and penalties, plus
        incentives and arrears.
      Variable: a small fixed package plus commission, commission only (no
        salary), or a small salary as for interns.

    That is the payroll's existing `is_fixed_salary` flag for Sales staff:
    on, they are in Sales Fixed (attendance-based salary, commission not
    paid); off, Sales Performance (salary, if any, scaled by attendance, plus
    commission). Admin staff are always paid as fixed salary, so for them the
    choice is recorded only. Returns the audit change, or {}."""
    if not _is_sales(person):
        return {}
    want = terms.pay_type == terms.PAY_FIXED
    if bool(person.is_fixed_salary) == want:
        return {}
    before = bool(person.is_fixed_salary)
    person.is_fixed_salary = want
    person.save(update_fields=['is_fixed_salary'])
    return {'is_fixed_salary': [before, want]}


def sync_currency_and_type(terms, person):
    """Currency and attendance/performance payroll type are set on the Pay
    terms card only (bhoopal, 13 Dec 2026); approving the terms writes them
    to the profile. A blank payroll_type (rows saved before the field) leaves
    the person's setting alone. Returns the audit change, or {}."""
    changes, fields = {}, []
    if terms.currency and terms.currency != (person.currency or 'AED'):
        changes['currency'] = [person.currency, terms.currency]
        person.currency = terms.currency
        fields.append('currency')
    if terms.payroll_type and terms.payroll_type != (person.payroll_type or 'attendance'):
        changes['payroll_type'] = [person.payroll_type, terms.payroll_type]
        person.payroll_type = terms.payroll_type
        fields.append('payroll_type')
    if fields:
        person.save(update_fields=fields)
    if 'currency' in changes:
        # Outstanding deductions are stored as bare numbers in the person's
        # currency, so convert them as every other currency change does.
        from .services import convert_employee_deduction_currency
        convert_employee_deduction_currency('inhouse' if terms.employee_id else 'remote',
                                            person.pk, *changes['currency'])
    return changes


CYCLE_FOR_REGION = {'uae': 21, 'outside_uae': 1}


def sync_pay_cycle(terms, person, actor):
    """Pay terms decide the pay cycle (bhoopal, 12 Dec 2026): UAE staff are
    paid 21st to 20th, staff outside the UAE 1st to the last day. When the
    approved terms need a different day than what resolves for their first
    month, write a dated override that starts the day after the previous
    month's period ends, so no day is paid twice or skipped. Returns the new
    SalaryCycleHistory row or None."""
    from attendance.services_salary_cycle import (get_employee_pay_period,
                                                  resolve_cycle_start_day,
                                                  set_employee_cycle_override)
    want = CYCLE_FOR_REGION.get(terms.region)
    y, m = terms.effective_year, terms.effective_month
    if want is None or resolve_cycle_start_day(person, y, m) == want:
        return None
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    _s, prev_end, _d, _h = get_employee_pay_period(person, py, pm)
    return set_employee_cycle_override(
        person, want, prev_end + datetime.timedelta(days=1), actor=actor,
        note=f'Set by pay terms ({terms.get_region_display()}) from {m:02d}/{y}',
        allow_noop_skip=False)


@transaction.atomic
def approve(terms, user):
    from .models import PayTerms
    terms = PayTerms.objects.select_for_update().get(pk=terms.pk)
    if terms.status != PayTerms.STATUS_PENDING:
        return 'This change is no longer waiting.'
    refused = approval_refusal(user, terms)
    if refused:
        return refused
    try:
        _apply(terms, user.username, note='Approved')
    except ValueError as exc:
        return str(exc)
    return None


@transaction.atomic
def reject(terms, user, reason):
    from .models import PayTerms
    if terms.status != PayTerms.STATUS_PENDING:
        return 'This change is no longer waiting.'
    refused = approval_refusal(user, terms)
    if refused:
        return refused
    if not (reason or '').strip():
        return 'Give a reason for rejecting it.'
    terms.status = PayTerms.STATUS_REJECTED
    terms.decided_by, terms.decided_at = user.username, timezone.now()
    terms.decision_reason = reason.strip()[:255]
    terms.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_reason'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, terms,
              changes={'status': ['pending', 'rejected']},
              note=f'Pay terms change for {terms.person.name} rejected: {terms.decision_reason}'[:255])
    return None


# --- monthly check -------------------------------------------------------------

def changes_for_month(year, month):
    """Every pay-term row starting in (year, month), approved or waiting."""
    from .models import PayTerms
    return list(PayTerms.objects.filter(effective_year=year, effective_month=month)
                .exclude(status=PayTerms.STATUS_SUPERSEDED)
                .select_related('employee', 'remote_employee').order_by('requested_at'))


def missing_terms(year, month):
    """People on the month's roster with no approved pay terms."""
    from attendance.models import Employee, RemoteEmployee
    from .models import PayTerms
    from .services import employed_in_month
    have_e = set(PayTerms.objects.filter(status='approved', employee__isnull=False)
                 .values_list('employee_id', flat=True))
    have_r = set(PayTerms.objects.filter(status='approved', remote_employee__isnull=False)
                 .values_list('remote_employee_id', flat=True))
    out = [e for e in employed_in_month(Employee.objects.all(), year, month) if e.pk not in have_e]
    out += [e for e in employed_in_month(RemoteEmployee.objects.all(), year, month) if e.pk not in have_r]
    return out


def recipients():
    raw = getattr(settings, 'PAYROLL_CHANGES_EMAIL_TO', '') or ''
    return [a.strip() for a in raw.replace(';', ',').split(',') if a.strip()]


def _change_line(t):
    return {'person': t.person.name if t.person else '?', 'terms': t.summary(),
            'status': t.get_status_display(), 'reason': t.reason, 'asked_by': t.requested_by,
            'decided_by': t.decided_by}


def email_body(year, month, review, rows):
    import calendar
    lines = [f'Pay-term changes for {calendar.month_name[month]} {year} payroll',
             f'Confirmed by {review.confirmed_by} on {timezone.localtime(review.confirmed_at):%d %b %Y %H:%M}.',
             f'Changes close on {cutoff_date(year, month):%d %b %Y}; after that only an admin or '
             'super admin can approve a change.', '']
    if not rows:
        lines.append('No pay-term changes this month.')
    for r in rows:
        lines.append(f"- {r['person']}: {r['terms']} ({r['status']}). Reason: {r['reason']}. "
                     f"Asked by {r['asked_by']}" + (f", decided by {r['decided_by']}" if r['decided_by'] else ''))
    if review.note:
        lines += ['', 'Note: ' + review.note]
    return '\n'.join(lines)


@transaction.atomic
def confirm_review(year, month, user, note=''):
    """Accounts confirms the month's pay-term changes; the list is emailed."""
    from .models import PayTermsReview
    if not wf.has_role(user, wf.ROLE_ACCOUNTS):
        raise ValueError('The monthly pay-terms check is done by Accounts. Ask %s.' % wf._who(wf.ROLE_ACCOUNTS))
    if PayTermsReview.objects.filter(year=year, month=month).exists():
        raise ValueError('This month has already been checked.')
    refused = cutoff_refusal(user, year, month, 'The monthly check')
    if refused:
        raise ValueError(refused)
    pending = [t for t in changes_for_month(year, month) if t.status == 'pending']
    if pending:
        raise ValueError('Some changes for this month still wait for approval: '
                         + ', '.join(t.person.name for t in pending) + '. Decide them first.')
    rows = [_change_line(t) for t in changes_for_month(year, month)]
    review = PayTermsReview.objects.create(
        year=year, month=month, confirmed_by=user.username, no_changes=not rows,
        note=(note or '').strip(), changes=rows)
    send_review_email(review)
    log_audit(user.username, AuditLog.ACTION_CREATE, review,
              changes={'pay_term_changes': [None, len(rows)]},
              note=(f'Pay terms checked for {month:02d}/{year}: {len(rows)} change(s); '
                    f'{review.email_status}')[:255])
    return review


def send_review_email(review):
    from django.core.mail import send_mail
    import calendar
    to = recipients()
    if not to:
        review.email_status = 'Not emailed: PAYROLL_CHANGES_EMAIL_TO is not set on the server.'
    elif not getattr(settings, 'EMAIL_HOST', ''):
        review.email_status = 'Not emailed: the server has no mail settings (EMAIL_HOST).'
    else:
        try:
            send_mail(f'Payroll pay-term changes: {calendar.month_name[review.month]} {review.year}',
                      email_body(review.year, review.month, review, review.changes),
                      getattr(settings, 'DEFAULT_FROM_EMAIL', None), to, fail_silently=False)
            review.email_status = f'Emailed to {", ".join(to)}'
            review.emailed_to = ', '.join(to)[:500]
        except Exception as exc:  # noqa: BLE001 - the check stands; the failure is shown
            review.email_status = f'Email failed: {exc}'[:255]
    review.save(update_fields=['email_status', 'emailed_to'])
    return review
