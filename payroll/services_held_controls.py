"""Payroll set-up inputs that wait for a second person (bhoopal's standing
rule, 13 Dec 2026): deduction types, deduction limits, paid holidays.

Deduction types and limits keep their page logic: the page's request is run
once inside a transaction that is always rolled back, so the asker sees the
same refusals as before, then the request body is held. When a second person
approves, the same logic runs for real with the approver as the user, which
writes the change and its audit entry; Held changes keeps who asked.
"""
import json

from django.core.exceptions import ValidationError
from django.db import transaction

from attendance.services_held_changes import HELD_MESSAGE, register, request as hold

KIND_DEDUCTION_TYPE = 'deduction_type'
KIND_DEDUCTION_RULE = 'deduction_rule'
KIND_PAID_HOLIDAY = 'paid_holiday'


class _Replay:
    """Just enough of a request for the page logic to run again on approval."""
    method = 'POST'

    def __init__(self, body, user):
        self.body = body.encode() if isinstance(body, str) else body
        self.user = user
        self.POST, self.GET, self.META = {}, {}, {}


class _DryRun(Exception):
    pass


def _body(resp):
    try:
        return json.loads(resp.content or b'{}')
    except ValueError:
        return {}


def _logic():
    from . import views_deduction_types as t, views_rules as r
    return {
        ('type', 'save'): t._deduction_type_save, ('type', 'toggle'): t._deduction_type_toggle,
        ('type', 'delete'): t._deduction_type_delete,
        ('rule', 'save'): r._rule_save, ('rule', 'toggle'): r._rule_toggle,
        ('rule', 'delete'): r._rule_delete,
    }


def _describe(what, action, data):
    from .models import DeductionRule, DeductionType
    model = DeductionType if what == 'type' else DeductionRule
    noun = 'deduction type' if what == 'type' else 'deduction limit'
    obj = model.objects.filter(pk=data.get('id')).first() if data.get('id') else None
    name = (obj.name if obj else '') or data.get('name') or data.get('code') or '?'
    if action == 'save':
        verb = 'Change' if obj else 'Add'
    elif action == 'toggle':
        verb = 'Deactivate' if obj and obj.is_active else 'Activate'
    else:
        verb = 'Delete'
    target = f'{what}:{obj.pk if obj else "new:" + str(data.get("code") or name)}'
    return f'{verb} {noun} "{name}"', target


def hold_page_change(what, action, request):
    """Dry-run the page logic; on success hold the request for a second person."""
    from django.http import JsonResponse
    fn = _logic()[(what, action)]
    out = {}
    try:
        with transaction.atomic():
            out['resp'] = fn(request)
            raise _DryRun
    except _DryRun:
        pass
    from .models import invalidate_deduction_type_cache
    invalidate_deduction_type_cache()   # the dry run may have cached rolled-back rows
    resp = out['resp']
    if resp.status_code != 200 or not _body(resp).get('success'):
        return resp
    raw = request.body.decode() if isinstance(request.body, bytes) else request.body
    try:
        data = json.loads(raw or '{}')
    except ValueError:
        data = {}
    summary, target = _describe(what, action, data)
    change = hold(KIND_DEDUCTION_TYPE if what == 'type' else KIND_DEDUCTION_RULE, target,
                  {'what': what, 'action': action, 'body': raw}, request.user, summary)
    return JsonResponse({'success': True, 'held': True, 'held_id': change.pk,
                         'message': HELD_MESSAGE})


def _apply_page_change(change, actor):
    from django.contrib.auth.models import User
    user = User.objects.filter(username=actor).first()
    p = change.payload
    resp = _logic()[(p['what'], p['action'])](_Replay(p['body'], user))
    body = _body(resp)
    if resp.status_code != 200 or not body.get('success'):
        raise ValidationError(body.get('error') or 'The change no longer applies.')


register(KIND_DEDUCTION_TYPE, 'Deduction type')(_apply_page_change)
register(KIND_DEDUCTION_RULE, 'Deduction limit')(_apply_page_change)


# ── Paid holidays: one person declares, another confirms ─────────────────────

def hold_paid_holiday(year, month, dates, note, actor):
    from . import services_paid_holidays as svc
    svc.confirm_refusal(year, month, dates)
    shown = ', '.join(str(d) for d in dates) or 'no dates'
    return hold(KIND_PAID_HOLIDAY, f'paid_holiday:{year}-{month:02d}',
                {'action': 'confirm', 'year': year, 'month': month, 'dates': list(dates), 'note': note},
                actor, f'Paid holidays {month:02d}/{year}: {shown}'[:300], reason=note)


def hold_paid_holiday_withdraw(decl, reason, actor):
    return hold(KIND_PAID_HOLIDAY, f'paid_holiday:{decl.year}-{decl.month:02d}',
                {'action': 'withdraw', 'id': decl.pk, 'reason': reason}, actor,
                f'Withdraw paid holidays {decl.month:02d}/{decl.year}', reason=reason)


@register(KIND_PAID_HOLIDAY, 'Paid holidays')
def apply_paid_holiday(change, actor):
    from . import services_paid_holidays as svc
    from .models import PaidHolidayDeclaration
    p = change.payload
    try:
        if p['action'] == 'confirm':
            svc.confirm(p['year'], p['month'], p['dates'], actor=actor, note=p.get('note', ''),
                        declared_by=change.requested_by)
        else:
            decl = PaidHolidayDeclaration.objects.filter(pk=p['id']).first()
            if decl is None or decl.status != PaidHolidayDeclaration.STATUS_CONFIRMED:
                raise ValueError('This declaration is no longer confirmed.')
            svc.withdraw(decl, actor=actor, reason=f'{p["reason"]} (asked by {change.requested_by})')
    except ValueError as exc:
        raise ValidationError(str(exc))
