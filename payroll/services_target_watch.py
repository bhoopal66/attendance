"""Target watch (bhoopal, 13 Dec 2026).

A target-based salesperson who misses the monthly target is paid by
attendance (services_target_ramp / payroll). On top of that:

    3 missed months in a row  -> a WARNING in the 4th month
    a 4th miss in a row       -> a TERMINATION REVIEW in the 5th month

One met month resets the count.

Variable pay (bhoopal, 13 Dec 2026, cards): from the 5th month (4 misses in
a row) the person is paid on a VARIABLE basis: no salary and no attendance
pay, only VARIABLE_RATE_INR per approved case (NPR staff: the same value in
NPR at the month's exchange rates). Meeting the target in the warning month
cancels the switch; meeting it in a variable month puts them back on salary
the next month (the run of misses is broken). A month with no target (before the target
rule applies, AED staff, or before joining) also ends the run. The app only
flags; HR issues the warning and decides any termination.

Read only: nothing is stored, every figure is worked out from the bank
counts the same way payroll does (services_target_ramp.result_for).
"""
from . import services_target_ramp as ramp

from decimal import Decimal

WARN_AFTER = 3          # misses in a row before the warning month
TERMINATE_AFTER = 4     # misses in a row before the termination-review month
VARIABLE_AFTER = 4      # misses in a row before pay switches to variable
VARIABLE_RATE_INR = Decimal('3000')
LOOKBACK = 12

STATUS_WARNING = 'warning'
STATUS_TERMINATION = 'termination'
STATUS_LABELS = {
    STATUS_WARNING: 'Warning due',
    STATUS_TERMINATION: 'Termination review',
    '': 'Watch',
}


def _prev(y, m):
    return (y - 1, 12) if m == 1 else (y, m - 1)


def month_outcome(employee, year, month):
    """True met, False missed, None no target for that month."""
    if (getattr(employee, 'currency', 'AED') or 'AED') == 'AED':
        return None
    if not ramp.applies(year, month):
        return None
    res = ramp.result_for(employee, year, month)
    if res.service_month == 0:
        return None
    return bool(res.achieved)


def standing(employee, year, month):
    """{'misses': n in a row before (year, month), 'status', 'label', 'months'}"""
    misses = 0
    months = []
    y, m = _prev(year, month)
    for _ in range(LOOKBACK):
        if month_outcome(employee, y, m) is not False:
            break
        misses += 1
        months.append((y, m))
        y, m = _prev(y, m)
    if misses >= TERMINATE_AFTER:
        status = STATUS_TERMINATION
    elif misses >= WARN_AFTER:
        status = STATUS_WARNING
    else:
        status = ''
    if misses >= VARIABLE_AFTER:
        label = 'Variable pay + termination review'
    else:
        label = STATUS_LABELS[status]
    return {'misses': misses, 'status': status, 'label': label, 'variable': misses >= VARIABLE_AFTER,
            'months': list(reversed(months))}


def target_staff():
    """Remote salaried foreign-currency sales staff: the people with a target."""
    from attendance.models import RemoteEmployee
    return (RemoteEmployee.objects.filter(is_active=True, salary__gt=0)
            .exclude(currency='AED').exclude(department='Admin').order_by('name'))


def watch_list(year, month):
    """Everyone with at least one missed month in a row before (year, month),
    flagged people first."""
    rows = []
    for emp in target_staff():
        st = standing(emp, year, month)
        if st['misses']:
            rows.append(dict(st, employee=emp))
    rows.sort(key=lambda r: (-r['misses'], r['employee'].name))
    return rows


def on_variable(employee, year, month):
    """True when (year, month) is paid on the variable basis."""
    return standing(employee, year, month)['misses'] >= VARIABLE_AFTER


def _set_variable_rate(currency):
    """The variable rate set on Business Rules > Sales targets, or None."""
    from .models import CommissionTierSettings
    row = CommissionTierSettings.objects.filter(currency=currency).first()
    return row.variable_rate if row is not None else None


def variable_rate(currency, year, month):
    """Per-case amount in the person's currency, or None when it can't be
    worked out (a non-INR currency with no exchange rate for the month).
    Set per currency on Business Rules > Sales targets (13 Dec 2026); blank =
    INR 3,000, and for NPR the INR rate converted at the month's rates."""
    from .models import ExchangeRate
    if not currency or currency == 'AED':
        return None
    own = _set_variable_rate(currency)
    if own is not None:
        return own
    inr = _set_variable_rate('INR') or VARIABLE_RATE_INR
    if currency == 'INR':
        return inr
    rates = dict(ExchangeRate.objects.filter(currency__in=('INR', currency), year=year, month=month)
                 .values_list('currency', 'rate'))
    if not rates.get('INR') or not rates.get(currency):
        return None
    # 1 AED = r units, so X INR = X / r_INR AED = that x r_cur.
    return (inr * Decimal(str(rates[currency])) / Decimal(str(rates['INR']))).quantize(Decimal('0.01'))
