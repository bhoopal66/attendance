"""More inputs that wait for a second person (bhoopal's standing rule, 13 Dec 2026):
special shift periods and employer cost. (User access grants stay direct
for now, audited, until bhoopal decides: one super admin could be locked out.)

Each page asks through attendance.services_held_changes; an approver who did
not ask approves on Held changes, and the applier below writes the change and
an audit entry naming the approver as actor and the asker under `asked_by`.
"""
from django.core.exceptions import ValidationError

from .audit import log_audit
from .models import AuditLog
from .services_held_changes import register, request

KIND_SHIFT_PERIOD = 'special_shift_period'
KIND_EMPLOYER_COST = 'employer_cost'


# ── Special shift periods (Ramadan hours, remote call thresholds) ─────────────

def hold_shift_period(action, data, actor, period=None):
    """action: add / update / delete. `data` is the page's JSON, re-checked here
    and again when applied."""
    from .views.shift_management import _build_period_from_data, _serialize_period
    if action in ('add', 'update'):
        trial = _build_period_from_data(data)
        trial.full_clean()
    name = (period.name if action == 'delete' else (data.get('name') or '').strip())
    words = {'add': 'Add', 'update': 'Change', 'delete': 'Delete'}[action]
    summary = f'{words} special shift period "{name}"'
    if action != 'delete':
        summary += f' ({data.get("start_date")} to {data.get("end_date")})'
    target = f'shift_period:{period.pk}' if period else f'shift_period:new:{name}'
    return request(KIND_SHIFT_PERIOD, target,
                   {'action': action, 'id': period.pk if period else None, 'data': data or {}},
                   actor, summary,
                   previous=_serialize_period(period) if period else {})


@register(KIND_SHIFT_PERIOD, 'Special shift period')
def apply_shift_period(change, actor):
    from .models import SpecialShiftPeriod
    from .views.shift_management import _apply_data_to_period, _serialize_period
    p = change.payload
    if p['action'] == 'add':
        period = SpecialShiftPeriod()
        before = None
    else:
        period = SpecialShiftPeriod.objects.filter(pk=p['id']).first()
        if period is None:
            raise ValidationError('This special shift period no longer exists.')
        before = _serialize_period(period)
    if p['action'] == 'delete':
        log_audit(actor, AuditLog.ACTION_DELETE, period,
                  changes={'period': [before, None], 'asked_by': [None, change.requested_by]},
                  note=f'Special shift period deleted: {period.name}')
        period.delete()
        return
    try:
        _apply_data_to_period(period, p['data'])
        period.full_clean()
    except (ValueError, KeyError) as exc:
        raise ValidationError(str(exc))
    period.save()
    log_audit(actor, AuditLog.ACTION_CREATE if before is None else AuditLog.ACTION_UPDATE, period,
              changes={'period': [before, _serialize_period(period)],
                       'asked_by': [None, change.requested_by]},
              note=f'Special shift period {"added" if before is None else "changed"}: {period.name}')


# ── Employer cost (profile Cost card) ─────────────────────────────────────────

def hold_employer_cost(person, kind, fields, actor, summary):
    return request(KIND_EMPLOYER_COST, f'{kind}:{person.pk} employer cost',
                   {'kind': kind, 'id': person.pk, 'fields': fields}, actor, summary)


@register(KIND_EMPLOYER_COST, 'Employer cost')
def apply_employer_cost(change, actor):
    from .views.employee_profile import _write_employer_cost
    _write_employer_cost(change, actor)
