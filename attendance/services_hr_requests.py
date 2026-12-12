"""HR change requests: the screens' way into the approval engine.

bhoopal's decision (12 Dec 2026), from the HRMS workflow diagram: salary and
job changes made on the employee profile by anyone who is not a super admin are
*submitted*, not saved. They wait for the approval chain (HR, then Director)
and take effect only when the last approver says yes. A super admin's own edit
applies at once, the same rule as hand marks and bank counts.

The engine itself (services_approvals, services_transactions) is unchanged in
shape; this module adds who-may-decide, the inbox, and the profile hook.

Who may decide a step: a user whose Business Role matches the step's role, or a
super admin (who may stand in for any step). Nobody decides a request they
submitted.
"""
import datetime
import logging

from django.core.exceptions import ValidationError

from attendance import services_approvals as AP
from attendance import services_transactions as TX

logger = logging.getLogger('attendance')

HR_REQUEST_TYPES = (AP.REQUEST_ASSIGNMENT_CHANGE, TX.REQUEST_SALARY_REVISION,
                    TX.REQUEST_STATUS_CHANGE, TX.REQUEST_BANK_DETAILS)

TYPE_LABELS = {
    AP.REQUEST_ASSIGNMENT_CHANGE: 'Job change',
    TX.REQUEST_SALARY_REVISION: 'Salary change',
    TX.REQUEST_STATUS_CHANGE: 'Status change',
    TX.REQUEST_BANK_DETAILS: 'Bank details change',
}

# The chain bhoopal chose (12 Dec 2026). Installed the first time a profile
# change is sent if no chain exists for that type; a chain someone has set up
# or edited (Django admin, seed_approval_chains) is never touched.
DEFAULT_STEPS = [(1, 'hr_admin', 'HR'), (2, 'exec_director', 'Director')]


def ensure_default_chains():
    """Create the HR -> Director chain for any HR type that has none.

    Not a bypass of the engine's no-chain refusal: the chain created is the
    one the owner decided on, and it still needs two people to approve.
    """
    from attendance.models import ApprovalChain, ApprovalChainStep
    made = []
    for rtype in HR_REQUEST_TYPES:
        if ApprovalChain.objects.filter(request_type=rtype).exists():
            continue
        chain = ApprovalChain.objects.create(
            request_type=rtype, company=None, is_active=True,
            description='%s (HR, then Director)' % TYPE_LABELS[rtype])
        for seq, role, label in DEFAULT_STEPS:
            ApprovalChainStep.objects.create(chain=chain, sequence=seq,
                                             role_required=role, label=label)
        made.append(rtype)
    if made:
        logger.info('installed default HR approval chains: %s', ', '.join(made))
    return made


def _is_super_admin(user):
    from attendance.views.utils import is_super_admin
    return is_super_admin(user)


def user_role(user):
    profile = getattr(user, 'profile', None)
    return (getattr(profile, 'role', '') or '') if profile is not None else ''


def hr_requests():
    from attendance.models import ApprovalRequest
    return (ApprovalRequest.objects.filter(request_type__in=HR_REQUEST_TYPES)
            .select_related('employee', 'remote_employee')
            .prefetch_related('steps'))


def can_decide(user, req):
    """May this user decide the step the request is waiting on?"""
    from attendance.models import ApprovalRequest
    if req.status != ApprovalRequest.STATUS_PENDING:
        return False
    step = req.pending_step
    if step is None or not getattr(user, 'is_authenticated', False):
        return False
    if req.submitted_by and req.submitted_by == user.username:
        return False
    return _is_super_admin(user) or (bool(step.role_required)
                                     and user_role(user) == step.role_required)


def can_cancel(user, req):
    from attendance.models import ApprovalRequest
    return (req.status == ApprovalRequest.STATUS_PENDING
            and (req.submitted_by == user.username or _is_super_admin(user)))


def waiting_for(user):
    """Pending HR requests this user may decide now, oldest first."""
    from attendance.models import ApprovalRequest
    if not getattr(user, 'is_authenticated', False):
        return []
    qs = hr_requests().filter(status=ApprovalRequest.STATUS_PENDING).order_by('submitted_at')
    return [r for r in qs if can_decide(user, r)]


def decide(user, req, approved, comments=''):
    """Record this user's decision on the waiting step."""
    if not can_decide(user, req):
        raise ValidationError('You cannot decide this request.')
    comments = (comments or '').strip()
    if not approved and not comments:
        raise ValidationError('A rejection needs a reason.')
    req = AP.decide(req, user.username, approved, comments=comments)
    _audit(user.username, 'hr_request.%s' % ('approve' if approved else 'reject'), req, comments)
    return req


def cancel(user, req, reason=''):
    if not can_cancel(user, req):
        raise ValidationError('Only the person who sent it, or a super admin, can withdraw it.')
    req = AP.cancel(req, actor=user.username, reason=reason)
    _audit(user.username, 'hr_request.cancel', req, reason)
    return req


def pending_for_person(person):
    from attendance.models import ApprovalRequest, Employee
    key = 'employee' if isinstance(person, Employee) else 'remote_employee'
    return list(hr_requests().filter(status=ApprovalRequest.STATUS_PENDING, **{key: person})
                .order_by('submitted_at'))


def _audit(actor, action, req, note=''):
    try:
        from attendance.audit import log_audit
        log_audit(actor=actor, action=action, instance=req, note=note or '')
    except Exception:                                           # noqa: BLE001
        logger.exception('HR request audit failed for %s', req.pk)


def _effective(raw):
    if not raw:
        return datetime.date.today()
    try:
        return datetime.date.fromisoformat(str(raw))
    except ValueError:
        raise ValidationError('Effective date must look like 2026-12-31.')


# ------------------------------------------------------------- profile hooks

def submit_salary(person, values, actor):
    """The profile Salary card, for someone who is not a super admin.

    `values`: basic, housing, transport, phone, other_allowance (Decimals),
    currency, offer_letter_salary / contract_salary (None = not recorded),
    effective_from, reason.
    """
    ensure_default_chains()
    req = TX.revise_salary(
        person, _effective(values.get('effective_from')),
        {f: values.get(f) or 0 for f in TX.SALARY_COMPONENTS},
        reason=values.get('reason') or '', actor=actor,
        currency=values.get('currency') or None,
        offer_letter_salary=values.get('offer_letter_salary'),
        contract_salary=values.get('contract_salary'))
    _audit(actor, 'hr_request.submit', req, req.summary)
    return [req]


def submit_employment(person, proposed, actor, effective_from=None, reason=''):
    """The profile Employment card's held fields, for a non-super-admin.

    `proposed` holds the form's values for designation, department, team,
    location, reporting_manager (an Employee or None) and employment_status.
    Only fields that differ from today's become part of a request. Returns the
    requests opened (none when nothing held changed).
    """
    from attendance.models import EmployeeAssignment

    eff = _effective(effective_from)
    opened = []
    ensure_default_chains()

    changes = {}
    for field in ('designation', 'department', 'team', 'location'):
        if field in proposed and (proposed[field] or None) != (getattr(person, field) or None):
            changes[field] = proposed[field] or None
    if 'reporting_manager' in proposed:
        new_mgr = proposed['reporting_manager']
        if (new_mgr.pk if new_mgr else None) != person.reporting_manager_id:
            changes['reporting_manager'] = new_mgr.pk if new_mgr else None

    if changes:
        if set(changes) == {'reporting_manager'}:
            change_type = EmployeeAssignment.CHANGE_MANAGER
        elif 'designation' in changes:
            change_type = EmployeeAssignment.CHANGE_PROMOTION
        else:
            change_type = EmployeeAssignment.CHANGE_TRANSFER
        bits = []
        for field, value in changes.items():
            if field == 'reporting_manager':
                value = getattr(proposed['reporting_manager'], 'name', None) or 'nobody'
            bits.append('%s → %s' % (field.replace('_', ' ').capitalize(), value or '—'))
        payload = dict(changes, change_type=change_type)
        opened.append(AP.submit(AP.REQUEST_ASSIGNMENT_CHANGE, person, payload,
                                actor=actor, summary='; '.join(bits)[:300],
                                effective_date=eff, reason=reason or ''))

    new_status = proposed.get('employment_status')
    if new_status and new_status != (person.employment_status or ''):
        opened.append(TX.change_status(person, eff, new_status, reason=reason, actor=actor))

    for req in opened:
        _audit(actor, 'hr_request.submit', req, req.summary)
    return opened


def submit_bank(person, proposed, actor, reason=''):
    """The profile Bank card's account fields, for a non-super-admin."""
    ensure_default_chains()
    req = TX.change_bank_details(person, proposed, reason=reason, actor=actor)
    _audit(actor, 'hr_request.submit', req, req.summary)
    return req
