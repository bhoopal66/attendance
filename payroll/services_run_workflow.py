"""Who may move a payroll month on, and who may record and confirm payments.

bhoopal's workflow (12 Dec 2026):

1. Accounts prepares the month and submits it for HR check.
2. HR checks it (a check, not an approval) and confirms it to management.
3. Management (a super admin) approves it for payment.
4. Accounts pays and records each payment (blue on the dashboard).
5. HR matches each payment to the bank statement and confirms it (green),
   or queries it (red). The month closes as paid once every payment is
   confirmed.

Nobody signs two of steps 1 to 3 for the same month, super admins included,
and the person who recorded a payment cannot confirm it.
"""
from attendance.views.utils import is_super_admin

ROLE_ACCOUNTS = 'accounts'
ROLE_HR = 'hr_admin'

ROLE_LABELS = {ROLE_ACCOUNTS: 'Accounts', ROLE_HR: 'HR Admin'}


def user_role(user):
    profile = getattr(user, 'profile', None)
    return (getattr(profile, 'role', '') or '') if profile else ''


def has_role(user, role):
    """The business role, or a super admin standing in for it."""
    return is_super_admin(user) or user_role(user) == role


def own_record(user, person=None, *, employee_id=None, remote_employee_id=None):
    """True when this login is linked to the employee (phase 7): nobody
    approves, confirms or pays their own pay items."""
    profile = getattr(user, 'profile', None) if user is not None else None
    if profile is None:
        return False
    if person is not None:
        from attendance.models import Employee
        if isinstance(person, Employee):
            employee_id = person.pk
        else:
            remote_employee_id = person.pk
    return bool((employee_id and profile.employee_id == employee_id) or
                (remote_employee_id and profile.remote_employee_id == remote_employee_id))


OWN_RECORD_MSG = 'This is your own pay item, so someone else must do this step.'


def _who(role):
    return 'a user with the %s role, or a super admin' % ROLE_LABELS[role]


def _signers(run):
    return {
        'prepared it': run.prepared_by,
        'checked it': run.checked_by,
        'approved it': run.approved_by,
    }


def _signed_already(user, run, steps):
    for label in steps:
        name = _signers(run)[label]
        if name and name == user.username:
            return label
    return None


def unconfirmed_payments(year, month):
    from payroll.models import PaidSalaryRecord
    return PaidSalaryRecord.objects.filter(year=year, month=month, confirmed_at__isnull=True)


def advance_refusal(user, run, override_reason='', blockers=None):
    """Why this user may not move the run one stage on now, or None if they may.

    Returns a dict: {'error': str, 'forbidden': bool?, 'needs_override': bool?}.
    `blockers` is a callable returning the exception centre's blockers, so
    it is only computed for the approval step.
    """
    from payroll.models import PayrollRun

    nxt = run.next_status
    if nxt is None:
        return {'error': 'This payroll month is already posted.'}

    if nxt == PayrollRun.STATUS_REVIEW:
        if not has_role(user, ROLE_ACCOUNTS):
            return {'forbidden': True, 'error': (
                'Preparing the payroll is Accounts\' step. Ask %s.' % _who(ROLE_ACCOUNTS))}
        # bhoopal, 13 Dec 2026: pay terms are checked every month first.
        from payroll.models import PayTermsReview
        if not PayTermsReview.objects.filter(year=run.year, month=run.month).exists():
            return {'error': (
                'Check this month\'s pay terms first (Payroll > Pay terms): confirm whether '
                'anyone moved between the UAE and outside, fixed and variable salary, or '
                'office and remote work.')}
        return None

    if nxt == PayrollRun.STATUS_CHECKED:
        if not has_role(user, ROLE_HR):
            return {'forbidden': True, 'error': (
                'Checking the payroll is HR\'s step. Ask %s.' % _who(ROLE_HR))}
        done = _signed_already(user, run, ['prepared it'])
        if done:
            return {'forbidden': True, 'error': (
                'You %s, so someone else must check it.' % done)}
        return None

    if nxt == PayrollRun.STATUS_APPROVED:
        if not is_super_admin(user):
            return {'forbidden': True, 'error': (
                'Approving the payroll for payment is Management\'s step: a super admin.')}
        done = _signed_already(user, run, ['prepared it', 'checked it'])
        if done:
            return {'forbidden': True, 'error': (
                'You %s, so another super admin must approve it.' % done)}
        found = (blockers() if blockers else []) or []
        if not found:
            return None
        names = ', '.join(b.get('check', '') for b in found)
        if not override_reason:
            return {'needs_override': True, 'error': (
                'The exception centre still has blockers: %s. Clear them, or give a '
                'reason to approve anyway.' % names)}
        from attendance.audit import log_audit
        log_audit(actor=user.username, action='payroll_run.approve_over_blockers',
                  instance=run, note=('Blockers: %s. Reason: %s' % (names, override_reason))[:255])
        return None

    if nxt == PayrollRun.STATUS_PAID:
        if not has_role(user, ROLE_HR):
            return {'forbidden': True, 'error': (
                'Closing the month as paid follows HR\'s payment check. Ask %s.' % _who(ROLE_HR))}
        open_count = unconfirmed_payments(run.year, run.month).count()
        if open_count:
            return {'error': (
                '%d payment(s) for this month are not yet confirmed by HR. Confirm or '
                'settle them on the payroll dashboard first.' % open_count)}
        from payroll.models import PaidSalaryRecord
        if not PaidSalaryRecord.objects.filter(year=run.year, month=run.month).exists():
            return {'error': 'No payments are recorded for this month yet.'}
        return None

    if nxt == PayrollRun.STATUS_POSTED:
        if not has_role(user, ROLE_ACCOUNTS):
            return {'forbidden': True, 'error': (
                'Posting to finance is Accounts\' step. Ask %s.' % _who(ROLE_ACCOUNTS))}
        return None

    return None


def send_back_refusal(user, run):
    from payroll.models import PayrollRun
    if run.status == PayrollRun.STATUS_REVIEW:
        if not has_role(user, ROLE_HR):
            return 'Only HR (or a super admin) can send back a month awaiting HR check.'
        return None
    if run.status == PayrollRun.STATUS_CHECKED:
        if not is_super_admin(user):
            return 'Only a super admin can send back a month awaiting approval.'
        return None
    return 'Only a month awaiting HR check or approval can be sent back.'


# ── Payments ─────────────────────────────────────────────────────────────────

def payment_refusal(user, year, month):
    """Why this user may not record or change a payment for the month now."""
    from payroll.models import PayrollRun
    if not has_role(user, ROLE_ACCOUNTS):
        return 'Recording payments is Accounts\' step. Ask %s.' % _who(ROLE_ACCOUNTS)
    run = PayrollRun.objects.filter(year=year, month=month).first()
    if run is None or run.status not in (PayrollRun.STATUS_APPROVED, PayrollRun.STATUS_LOCKED):
        label = run.get_status_display() if run else 'Draft'
        return ('The %02d/%d payroll is "%s". Payments can be recorded only once it is '
                'checked by HR and approved for payment.' % (month, year, label))
    return None


def confirm_refusal(user, rec):
    """Why this user may not confirm or query this payment."""
    if not has_role(user, ROLE_HR):
        return 'Confirming payments is HR\'s step. Ask %s.' % _who(ROLE_HR)
    if rec.paid_by and rec.paid_by == user.username:
        return 'You recorded this payment, so someone else must confirm it.'
    if own_record(user, employee_id=rec.employee_id, remote_employee_id=rec.remote_employee_id):
        return OWN_RECORD_MSG
    return None


# ── Phase 2: seal the month at approval (bhoopal, 12 Dec 2026) ─────────────

def compute_seal(year, month):
    """Every person on the month's roster with the final salary Mark as Paid
    would record now: {'inhouse:<id>': amount}. Writes nothing. Anyone whose
    calculation fails is left out and named in the second value, so paying
    them later is refused until the month is reopened."""
    from attendance.models import Employee, RemoteEmployee
    from payroll.services import employed_in_month
    from payroll.views import _paid_salary_engine
    emp_list = ([{'type': 'inhouse', 'id': e.id}
                 for e in employed_in_month(Employee.objects.all(), year, month)]
                + [{'type': 'remote', 'id': e.id}
                   for e in employed_in_month(RemoteEmployee.objects.all(), year, month)])
    res = _paid_salary_engine('system', year, month, emp_list, seal_only=True)
    return res['figures'], res['skipped']


def store_seal(run, figures, actor, failures=()):
    from django.utils import timezone
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    run.sealed_figures = {k: round(float(v), 2) for k, v in figures.items()}
    run.sealed_at = timezone.now()
    run.sealed_by = actor
    run.save(update_fields=['sealed_figures', 'sealed_at', 'sealed_by'])
    total = round(sum(run.sealed_figures.values()), 2)
    note = f'Figures sealed at approval: {len(figures)} people, total {total:,.2f}'
    if failures:
        note += f'; {len(failures)} could not be calculated'
    log_audit(actor, AuditLog.ACTION_TRANSITION, run,
              changes={'sealed_people': [None, len(figures)], 'sealed_total': [None, total]},
              note=note[:255])


def clear_seal(run):
    run.sealed_figures = {}
    run.sealed_at = None
    run.sealed_by = ''


def months_of(start_year, start_month, split_months):
    idx = int(start_year) * 12 + int(start_month) - 1
    return [((i) // 12, (i) % 12 + 1) for i in range(idx, idx + max(1, int(split_months or 1)))]


def closed_month_for(fk_kwargs, months):
    """The first (year, month) in `months` that is approved, frozen or paid
    for this person, or None. Money in such a month is already signed off."""
    from payroll.models import PaidSalaryRecord
    from payroll.services_contests import month_closed
    for y, m in months:
        if month_closed(y, m) or PaidSalaryRecord.objects.filter(year=y, month=m, **fk_kwargs).exists():
            return (y, m)
    return None


def closed_month_message(ym, what='This entry'):
    import calendar
    y, m = ym
    return (f'{what} touches {calendar.month_name[m]} {y}, which is already approved, '
            'frozen or paid. Put it in an open month, or reopen that month first.')
