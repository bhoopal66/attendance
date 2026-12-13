"""Payroll settings that wait for a second person (bhoopal's standing rule, 13 Dec 2026).

Each section registers an applier with attendance.services_held_changes; the
view only asks (`request`), and the setting changes when an approver who did
not ask approves it on the Held changes page.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError

from attendance.audit import log_audit
from attendance.services_held_changes import register

KIND_EXCHANGE_RATE = 'exchange_rate'


def exchange_rate_target(currency, year, month):
    return f'{currency} {int(year)}-{int(month):02d}'


@register(KIND_EXCHANGE_RATE, 'Exchange rate')
def apply_exchange_rate(change, actor):
    from payroll.models import ExchangeRate
    from payroll.services_contests import month_closed
    p = change.payload
    currency, year, month = p['currency'], int(p['year']), int(p['month'])
    rate = Decimal(str(p['rate']))
    prev = ExchangeRate.objects.filter(currency=currency, year=year, month=month).first()
    if prev is not None and prev.rate != rate and month_closed(year, month):
        raise ValidationError('This month is approved or frozen, so its exchange rate can no longer change.')
    obj, created = ExchangeRate.objects.update_or_create(
        currency=currency, year=year, month=month, defaults={'rate': rate})
    log_audit(actor, 'create' if created else 'update', obj,
              changes={'rate': [str(prev.rate) if prev else None, str(rate)]},
              note=f'Exchange rate {currency} {month:02d}/{year} (asked by {change.requested_by}, '
                   f'held change #{change.pk})')


# ── Pay cycle group and company defaults (Pay Cycle page) ──

KIND_GROUP_CYCLE = 'group_cycle'
KIND_DEFAULT_CYCLE = 'default_cycle'


def _note(payload, change):
    suffix = f' (asked by {change.requested_by})'
    return (payload.get('note') or '')[:255 - len(suffix)] + suffix


def _cycle_words(day):
    return 'full month (1st)' if int(day) == 1 else f'{int(day)}th of the month'


def hold_group_cycle(group_key, day, effective_date, actor, note=''):
    from attendance import services_held_changes as held
    from attendance.models import SalaryCycleGroupDefault
    from attendance.services_salary_cycle import _validate_cycle_day, _validate_date
    groups = dict(SalaryCycleGroupDefault.GROUP_CHOICES)
    if group_key not in groups:
        raise ValidationError('Unknown payroll group: %s' % group_key)
    day, eff = _validate_cycle_day(day), _validate_date(effective_date)
    return held.request(
        KIND_GROUP_CYCLE, f'{group_key} {eff.isoformat()}',
        {'action': 'set', 'group': group_key, 'day': day, 'effective_date': eff.isoformat(), 'note': note or ''},
        actor, f'{groups[group_key]}: pay cycle from {eff:%d %b %Y} = {_cycle_words(day)}', reason=note or '')


def hold_group_cycle_delete(group_key, entry_id, actor):
    from attendance import services_held_changes as held
    from attendance.models import SalaryCycleGroupDefault
    from attendance.services_salary_cycle import group_cycle_timeline
    timeline = group_cycle_timeline(group_key)
    if not timeline or timeline[0].pk != int(entry_id):
        raise ValidationError('Only the most recent entry can be removed — correct an older '
                              'entry by adding a new one instead of rewriting history.')
    row = timeline[0]
    label = dict(SalaryCycleGroupDefault.GROUP_CHOICES).get(group_key, group_key)
    return held.request(
        KIND_GROUP_CYCLE, f'{group_key} remove {row.pk}',
        {'action': 'delete', 'group': group_key, 'entry_id': row.pk}, actor,
        f'{label}: remove the entry from {row.effective_date:%d %b %Y} ({_cycle_words(row.cycle_start_day)})',
        previous={'day': row.cycle_start_day, 'effective_date': row.effective_date.isoformat()})


@register(KIND_GROUP_CYCLE, 'Pay cycle, group default')
def apply_group_cycle(change, actor):
    from attendance.services_salary_cycle import delete_latest_group_default, set_group_cycle
    p = change.payload
    if p['action'] == 'delete':
        delete_latest_group_default(p['group'], p['entry_id'], actor=actor)
    else:
        set_group_cycle(p['group'], p['day'], p['effective_date'], actor=actor,
                        note=_note(p, change))


def hold_default_cycle(day, effective_date, actor, note=''):
    from attendance import services_held_changes as held
    from attendance.services_salary_cycle import _validate_cycle_day, _validate_date
    day, eff = _validate_cycle_day(day), _validate_date(effective_date)
    return held.request(
        KIND_DEFAULT_CYCLE, f'company {eff.isoformat()}',
        {'action': 'set', 'day': day, 'effective_date': eff.isoformat(), 'note': note or ''},
        actor, f'Company default: pay cycle from {eff:%d %b %Y} = {_cycle_words(day)}', reason=note or '')


def hold_default_cycle_delete(default_id, actor):
    from attendance import services_held_changes as held
    from attendance.services_salary_cycle import default_cycle_timeline
    timeline = default_cycle_timeline()
    if not timeline or timeline[0].pk != int(default_id):
        raise ValidationError('Only the most recent entry can be removed — correct an older '
                              'entry by adding a new one instead of rewriting history.')
    row = timeline[0]
    return held.request(
        KIND_DEFAULT_CYCLE, f'company remove {row.pk}',
        {'action': 'delete', 'entry_id': row.pk}, actor,
        f'Company default: remove the entry from {row.effective_date:%d %b %Y} ({_cycle_words(row.cycle_start_day)})',
        previous={'day': row.cycle_start_day, 'effective_date': row.effective_date.isoformat()})


@register(KIND_DEFAULT_CYCLE, 'Pay cycle, company default')
def apply_default_cycle(change, actor):
    from attendance.services_salary_cycle import delete_latest_default, set_default_cycle
    p = change.payload
    if p['action'] == 'delete':
        delete_latest_default(p['entry_id'], actor=actor)
    else:
        set_default_cycle(p['day'], p['effective_date'], actor=actor,
                          note=_note(p, change))


# ── Team Performance report targets (staff with no target plan) ──

KIND_REPORT_TARGET = 'report_target'


def hold_report_target(kind, person, year, month, target_accounts, previous, actor):
    from attendance import services_held_changes as held
    return held.request(
        KIND_REPORT_TARGET, f'{kind}:{person.pk} {int(year)}-{int(month):02d}',
        {'kind': kind, 'person_id': person.pk, 'year': int(year), 'month': int(month),
         'target_accounts': int(target_accounts)},
        actor, f'{person.name}: report target for {int(month):02d}/{year} = {target_accounts} accounts'
               + (f' (was {previous})' if previous is not None else ''),
        previous={'target_accounts': previous} if previous is not None else {})


@register(KIND_REPORT_TARGET, 'Team Performance target')
def apply_report_target(change, actor):
    from attendance.models import Employee, RemoteEmployee
    from payroll.models import EmployeeTarget
    from payroll.services_performance import plan_target
    p = change.payload
    model = Employee if p['kind'] == 'inhouse' else RemoteEmployee
    person = model.objects.get(pk=p['person_id'])
    if p['kind'] == 'remote' and plan_target(person, p['year'], p['month']) is not None:
        raise ValidationError("This person's target now comes from the Target plan.")
    fk = {'employee': person} if p['kind'] == 'inhouse' else {'remote_employee': person}
    prev = EmployeeTarget.objects.filter(year=p['year'], month=p['month'], **fk).first()
    target, created = EmployeeTarget.objects.update_or_create(
        year=p['year'], month=p['month'], **fk,
        defaults={'target_accounts': p['target_accounts'], 'updated_by': actor})
    if created:
        target.created_by = change.requested_by
        target.save(update_fields=['created_by'])
    log_audit(actor, 'create' if created else 'update', target,
              changes={'target_accounts': [prev.target_accounts if prev else None, p['target_accounts']]},
              note=f'Team Performance target {p["month"]:02d}/{p["year"]} (asked by {change.requested_by}, '
                   f'held change #{change.pk})')


# ── Banks: name, active/inactive, new bank ──

KIND_BANK = 'bank'


def hold_bank_change(bank, changes, actor):
    from attendance import services_held_changes as held
    from payroll.models import Bank
    if 'name' in changes and Bank.objects.filter(name__iexact=changes['name']).exclude(pk=bank.pk).exists():
        raise ValidationError('Another bank with this name already exists')
    words = []
    if 'name' in changes:
        words.append(f'rename to {changes["name"]}')
    if 'is_active' in changes:
        words.append('activate' if changes['is_active'] else 'deactivate')
    return held.request(
        KIND_BANK, f'bank {bank.pk}', {'action': 'update', 'bank_id': bank.pk, 'changes': changes},
        actor, f'{bank.name}: ' + ', '.join(words),
        previous={'name': bank.name, 'is_active': bank.is_active})


def hold_new_bank(name, actor):
    from attendance import services_held_changes as held
    return held.request(KIND_BANK, f'new bank {name.lower()}', {'action': 'create', 'name': name},
                        actor, f'Add bank {name}')


@register(KIND_BANK, 'Bank')
def apply_bank(change, actor):
    from attendance.audit import audit_fields_changed
    from payroll.models import Bank
    p = change.payload
    if p['action'] == 'create':
        if Bank.objects.filter(name__iexact=p['name']).exists():
            raise ValidationError(f'A bank called {p["name"]} already exists.')
        bank = Bank.objects.create(name=p['name'], per_account_charge=Decimal('0'))
        log_audit(actor, 'create', bank,
                  note=f'Bank added on Business Rules: {p["name"]} (asked by {change.requested_by})'[:255])
        return
    bank = Bank.objects.get(pk=p['bank_id'])
    changes = p['changes']
    if 'name' in changes and Bank.objects.filter(name__iexact=changes['name']).exclude(pk=bank.pk).exists():
        raise ValidationError('Another bank with this name already exists')
    before = {'name': bank.name, 'is_active': bank.is_active}
    for f, v in changes.items():
        if f in ('name', 'is_active'):
            setattr(bank, f, v)
    bank.save()
    audit_fields_changed(actor, bank, before, f'Bank edited (asked by {change.requested_by})')
