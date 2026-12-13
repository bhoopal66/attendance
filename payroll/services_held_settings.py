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
