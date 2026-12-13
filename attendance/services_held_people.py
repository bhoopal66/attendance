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
