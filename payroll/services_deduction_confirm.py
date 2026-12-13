"""Phase 6 (bhoopal, 12 Dec 2026): every addition, advance, deduction and
waiver typed in by hand is entered by Accounts and counts only after HR checks
and confirms it. No amount threshold. The person who entered it can't confirm
it (a super admin stands in for either role, but never signs both)."""
from django.db import transaction
from django.utils import timezone

from attendance.audit import log_audit
from attendance.models import AuditLog

from . import services_run_workflow as wf


def entry_refusal(user):
    if not wf.has_role(user, wf.ROLE_ACCOUNTS):
        return ('Additions, advances and deductions are entered by Accounts. Ask %s.'
                % wf._who(wf.ROLE_ACCOUNTS))
    return None


def confirm_refusal(user, maker, obj=None):
    if not wf.has_role(user, wf.ROLE_HR):
        return 'Checking and confirming is HR\'s step. Ask %s.' % wf._who(wf.ROLE_HR)
    if maker and maker == user.username:
        return 'You entered this, so someone else must confirm it.'
    if obj is not None and wf.own_record(user, employee_id=getattr(obj, 'employee_id', None),
                                         remote_employee_id=getattr(obj, 'remote_employee_id', None)):
        return wf.OWN_RECORD_MSG
    return None


def _late(user, year, month, what):
    """After the 7th-of-month cutoff only an admin or super admin may
    confirm a change to that payroll month (bhoopal, 13 Dec 2026)."""
    from . import services_pay_terms
    return services_pay_terms.cutoff_refusal(user, year, month, what)


def _fk(entry):
    return ({'employee_id': entry.employee_id} if entry.employee_id
            else {'remote_employee_id': entry.remote_employee_id})


def _describe(entry):
    person = entry.employee or entry.remote_employee
    return (f'{entry.get_category_display()} {entry.total_amount} {entry.currency} for '
            f'{person.name if person else "?"} from {entry.start_month:02d}/{entry.start_year}'
            + (f' over {entry.split_months} months' if entry.split_months > 1 else ''))


@transaction.atomic
def confirm(entry, user):
    from .models import DeductionEntry
    refused = confirm_refusal(user, entry.created_by, entry)
    if refused:
        return refused
    if entry.status != DeductionEntry.STATUS_PENDING:
        return 'This entry is not waiting for a check.'
    late = _late(user, entry.start_year, entry.start_month, 'This entry')
    if late:
        return late
    closed = wf.closed_month_for(_fk(entry), wf.months_of(entry.start_year, entry.start_month,
                                                          entry.split_months))
    if closed:
        return wf.closed_month_message(closed, 'This entry')
    entry.status = DeductionEntry.STATUS_CONFIRMED
    entry.confirmed_by, entry.confirmed_at = user.username, timezone.now()
    entry.save(update_fields=['status', 'confirmed_by', 'confirmed_at'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, entry,
              changes={'status': ['pending', 'confirmed']},
              note=f'Checked and confirmed by HR: {_describe(entry)}'[:255])
    return None


@transaction.atomic
def reject(entry, user, reason):
    from .models import DeductionEntry
    refused = confirm_refusal(user, entry.created_by, entry)
    if refused:
        return refused
    if entry.status != DeductionEntry.STATUS_PENDING:
        return 'This entry is not waiting for a check.'
    if not (reason or '').strip():
        return 'Give a reason for rejecting it.'
    entry.status = DeductionEntry.STATUS_REJECTED
    entry.confirmed_by, entry.confirmed_at = user.username, timezone.now()
    entry.rejected_reason = reason.strip()[:255]
    entry.save(update_fields=['status', 'confirmed_by', 'confirmed_at', 'rejected_reason'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, entry,
              changes={'status': ['pending', 'rejected']},
              note=f'Rejected by HR ({entry.rejected_reason}): {_describe(entry)}'[:255])
    return None


# ── waivers of a carried balance ──────────────────────────────────────────

def waiver_pending(co):
    return bool(co.waiver_requested_by) and not co.is_skipped


@transaction.atomic
def request_waiver(co, user, reason):
    co.waiver_requested_by = user.username
    co.waiver_requested_at = timezone.now()
    co.waiver_request_reason = (reason or '').strip()[:255]
    co.save(update_fields=['waiver_requested_by', 'waiver_requested_at', 'waiver_request_reason'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, co,
              changes={'waiver_requested': [False, True]},
              note=f'Waiver of carried balance requested (awaiting HR): {co.waiver_request_reason}'[:255])


@transaction.atomic
def confirm_waiver(co, user):
    refused = confirm_refusal(user, co.waiver_requested_by, co)
    if refused:
        return refused
    late = _late(user, co.to_year, co.to_month, 'This waiver')
    if late:
        return late
    co.is_skipped = True
    co.skipped_at = timezone.now()
    co.skipped_by = user.username
    co.skip_reason = (f'{co.waiver_request_reason} (asked by {co.waiver_requested_by})')[:255]
    co.save(update_fields=['is_skipped', 'skipped_at', 'skipped_by', 'skip_reason'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, co,
              changes={'is_skipped': [False, True]},
              note=f'Carried balance waived after HR check: {co.skip_reason}'[:255])
    return None


@transaction.atomic
def clear_waiver_request(co, user, why):
    who = co.waiver_requested_by
    co.waiver_requested_by, co.waiver_requested_at, co.waiver_request_reason = '', None, ''
    co.save(update_fields=['waiver_requested_by', 'waiver_requested_at', 'waiver_request_reason'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, co,
              changes={'waiver_requested': [True, False]},
              note=f'Waiver request by {who} {why}'[:255])


# --- Loan instalment waivers (bhoopal, 13 Dec 2026): two steps -------------

def _inst_months(inst):
    return [(inst.year, inst.month)]


def _loan_fk(loan):
    return ({'employee_id': loan.employee_id} if loan.employee_id
            else {'remote_employee_id': loan.remote_employee_id})


def installment_waiver_pending(inst):
    from .models import LoanInstallment
    return bool(inst.waiver_requested_by) and inst.status in (
        LoanInstallment.STATUS_SCHEDULED, LoanInstallment.STATUS_POSTED)


@transaction.atomic
def request_installment_waiver(inst, user, reason):
    """Step 1: Accounts asks for an instalment to be forgiven. Nothing changes
    in pay until HR confirms it."""
    from .models import LoanInstallment
    refused = entry_refusal(user)
    if refused:
        return refused.replace('Additions, advances and deductions are entered',
                               'A waiver is asked for')
    reason = (reason or '').strip()
    if not reason:
        return 'Give a reason for waiving this instalment.'
    if inst.loan.status != 'active':
        return 'Only an instalment of an active loan can be waived.'
    if inst.status not in (LoanInstallment.STATUS_SCHEDULED, LoanInstallment.STATUS_POSTED) \
            or inst.amount_recovered:
        return 'That instalment has already been recovered, waived or skipped.'
    if installment_waiver_pending(inst):
        return 'A waiver of this instalment is already waiting for HR.'
    closed = wf.closed_month_for(_loan_fk(inst.loan), _inst_months(inst))
    if closed:
        return wf.closed_month_message(closed, 'This instalment')
    inst.waiver_requested_by = user.username
    inst.waiver_requested_at = timezone.now()
    inst.waiver_request_reason = reason[:255]
    inst.save(update_fields=['waiver_requested_by', 'waiver_requested_at',
                             'waiver_request_reason', 'updated_at'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, inst.loan,
              changes={'waiver_requested': [None, inst.sequence]},
              note=f'Waiver of instalment {inst.sequence} ({inst.month:02d}/{inst.year}, '
                   f'{inst.due_amount}) requested, awaiting HR: {reason}'[:255])
    return None


@transaction.atomic
def confirm_installment_waiver(inst, user):
    """Step 2: HR confirms; only now is the instalment forgiven."""
    from . import services_loans
    if not installment_waiver_pending(inst):
        return 'That waiver request is no longer waiting.'
    refused = confirm_refusal(user, inst.waiver_requested_by, inst.loan)
    if refused:
        return refused
    late = _late(user, inst.year, inst.month, 'This waiver')
    if late:
        return late
    closed = wf.closed_month_for(_loan_fk(inst.loan), _inst_months(inst))
    if closed:
        return wf.closed_month_message(closed, 'This instalment')
    try:
        services_loans.waive_installment(
            inst.loan, inst, actor=user.username,
            reason=f'{inst.waiver_request_reason} (asked by {inst.waiver_requested_by}, '
                   f'confirmed by {user.username})')
    except ValueError as exc:
        return str(exc)
    return None


@transaction.atomic
def reject_installment_waiver(inst, user, reason):
    if not installment_waiver_pending(inst):
        return 'That waiver request is no longer waiting.'
    refused = confirm_refusal(user, inst.waiver_requested_by, inst.loan)
    if refused:
        return refused
    if not (reason or '').strip():
        return 'Give a reason for rejecting it.'
    who = inst.waiver_requested_by
    inst.waiver_requested_by, inst.waiver_requested_at, inst.waiver_request_reason = '', None, ''
    inst.save(update_fields=['waiver_requested_by', 'waiver_requested_at',
                             'waiver_request_reason', 'updated_at'])
    log_audit(user.username, AuditLog.ACTION_UPDATE, inst.loan,
              changes={'waiver_requested': [inst.sequence, None]},
              note=f'Waiver of instalment {inst.sequence} asked by {who} rejected: '
                   f'{reason.strip()}'[:255])
    return None
