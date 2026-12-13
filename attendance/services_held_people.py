"""Deactivate / Reactivate wait for a second person (bhoopal's standing rule, 13 Dec 2026).

The Employees board asks; an approver who did not ask approves on Held
changes; the applier makes the change and writes the same audit entry as
before ("Deactivated: <reason>[ - note]" / "Reactivated"), which the people
report reads, with the approver as the actor and the asker under `asked_by` in the changes.
"""
import datetime

from django.core.exceptions import ValidationError

from .audit import log_audit
from .models import AuditLog
from .services_held_changes import register, request

KIND_EMPLOYEE_STATUS = 'employee_status'


def _target(employee_type, emp):
    return f'{employee_type}:{emp.pk} status'


def hold_deactivate(emp, employee_type, last_day, reason, note, actor):
    from .views.employee_management import DEACTIVATE_REASONS
    return request(
        KIND_EMPLOYEE_STATUS, _target(employee_type, emp),
        {'action': 'deactivate', 'type': employee_type, 'id': emp.pk,
         'last_working_day': last_day.isoformat(), 'reason': reason, 'note': note},
        actor, f'Deactivate {emp.name}: last working day {last_day:%d %b %Y}, {DEACTIVATE_REASONS[reason]}'
               + (f' ({note})' if note else ''),
        previous={'is_active': emp.is_active, 'leaving_date': str(emp.leaving_date) if emp.leaving_date else None},
        reason=note)


def hold_reactivate(emp, employee_type, actor):
    return request(
        KIND_EMPLOYEE_STATUS, _target(employee_type, emp),
        {'action': 'reactivate', 'type': employee_type, 'id': emp.pk}, actor,
        f'Reactivate {emp.name}',
        previous={'is_active': emp.is_active, 'leaving_date': str(emp.leaving_date) if emp.leaving_date else None})


@register(KIND_EMPLOYEE_STATUS, 'Deactivate / reactivate')
def apply_employee_status(change, actor):
    from .views.employee_management import DEACTIVATE_REASONS, _get_employee_by_type
    p = change.payload
    emp = _get_employee_by_type(p['id'], p['type'])
    if emp is None:
        raise ValidationError('Employee not found.')
    before = {'is_active': emp.is_active, 'leaving_date': emp.leaving_date,
              'employment_status': emp.employment_status}
    if p['action'] == 'deactivate':
        if not emp.is_active:
            raise ValidationError(f'{emp.name} is already inactive.')
        emp.is_active = False
        emp.leaving_date = datetime.date.fromisoformat(p['last_working_day'])
        emp.employment_status = 'relieved'
        note = f'Deactivated: {DEACTIVATE_REASONS[p["reason"]]}' + (f' - {p["note"]}' if p.get('note') else '')
    else:
        if emp.is_active:
            raise ValidationError(f'{emp.name} is already active.')
        emp.is_active = True
        emp.leaving_date = None
        emp.employment_status = 'active'
        note = 'Reactivated'
    emp.save(update_fields=['is_active', 'leaving_date', 'employment_status'])
    log_audit(
        actor, AuditLog.ACTION_TRANSITION, emp,
        changes={**{k: [str(v) if v is not None else None, str(getattr(emp, k))] for k, v in before.items()},
                 'asked_by': [None, change.requested_by]},
        note=note,   # kept exactly as before: the people report reads "Deactivated: <reason>"
    )


# ── Profile Employment card: dates and visa provider ──

KIND_PROFILE_FIELDS = 'profile_fields'
_LABELS = {'joining_date': 'joining date', 'notice_date': 'notice date',
           'relieving_date': 'relieving date', 'visa_provider': 'visa provider'}


def hold_profile_fields(emp, kind, changes, actor, reason=''):
    words = '; '.join(f'{_LABELS[f]} {getattr(emp, f) or "—"} → {v or "—"}' for f, v in changes.items())
    return request(
        KIND_PROFILE_FIELDS, f'{kind}:{emp.pk} profile',
        {'type': kind, 'id': emp.pk, 'changes': changes}, actor, f'{emp.name}: {words}',
        previous={f: (str(getattr(emp, f)) if getattr(emp, f) else None) for f in changes},
        reason=reason)


@register(KIND_PROFILE_FIELDS, 'Profile dates and visa provider')
def apply_profile_fields(change, actor):
    from .models import EmploymentHistory, Employee, RemoteEmployee
    p = change.payload
    model = Employee if p['type'] == 'inhouse' else RemoteEmployee
    emp = model.objects.filter(pk=p['id']).first()
    if emp is None:
        raise ValidationError('Employee not found.')
    before = {}
    for f, v in p['changes'].items():
        if f not in _LABELS:
            continue
        before[f] = getattr(emp, f)
        if f == 'visa_provider':
            if v not in (None, 'Jumbo', 'OnTime', 'Taamul'):
                raise ValidationError('Unknown visa provider.')
            setattr(emp, f, v)
        else:
            setattr(emp, f, datetime.date.fromisoformat(v) if v else None)
    if emp.joining_date and emp.relieving_date and emp.relieving_date < emp.joining_date:
        raise ValidationError('The relieving date is before the joining date.')
    emp.save(update_fields=list(before))
    scope = {'employee': emp} if p['type'] == 'inhouse' else {'remote_employee': emp}
    if 'visa_provider' in before and before['visa_provider'] != emp.visa_provider:
        EmploymentHistory.objects.create(
            **scope, change_type='visa_provider', effective_date=datetime.date.today(),
            previous_value=before['visa_provider'], new_value=emp.visa_provider,
            reason=change.reason, changed_by=change.requested_by)
    log_audit(actor, AuditLog.ACTION_UPDATE, emp,
              changes={f: [str(v) if v else None, str(getattr(emp, f)) if getattr(emp, f) else None]
                       for f, v in before.items()},
              note=f'Profile dates / visa provider changed (asked by {change.requested_by}, '
                   f'held change #{change.pk})')


# ── Annual leave: delete (adding goes through AnnualLeaveRequest) ──

KIND_ANNUAL_LEAVE_DELETE = 'annual_leave_delete'


def hold_annual_leave_delete(al, actor, reason=''):
    return request(
        KIND_ANNUAL_LEAVE_DELETE, f'annual leave {al.pk}', {'leave_id': al.pk}, actor,
        f'Delete annual leave of {al.get_employee_name()}, {al.start_date:%d %b %Y} to {al.end_date:%d %b %Y}',
        previous={'start_date': str(al.start_date), 'end_date': str(al.end_date),
                  'is_paid': al.is_paid, 'salary_percentage': str(al.salary_percentage)},
        reason=reason)


@register(KIND_ANNUAL_LEAVE_DELETE, 'Annual leave delete')
def apply_annual_leave_delete(change, actor):
    from .models import AnnualLeave
    al = AnnualLeave.objects.filter(pk=change.payload['leave_id']).first()
    if al is None:
        raise ValidationError('This annual leave no longer exists.')
    log_audit(actor, AuditLog.ACTION_DELETE, al, changes={'deleted': [change.previous, None]},
              note=f'Annual leave deleted (asked by {change.requested_by}, held change #{change.pk})')
    al.delete()
