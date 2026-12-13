"""MOHRE salary floor for UAE employees (bhoopal, 13 Dec 2026).

A UAE employee is paid at least the salary registered with MOHRE, whatever
the month's calculation says (variable pay below it, or deductions taking the
month below it). The difference between what was paid and what was earned is
money paid ahead: it is carried to the next month as a `DeductionCarryover`
(kind `mohre_floor`) and taken off that month's pay, but never below the
floor again, so whatever can't be recovered carries on until it is. A leaver
with a balance left keeps the open carryover, which the final settlement
recovers (services_eos_adapters.carryover_incoming).

Worked example (pinned by payroll/tests_mohre_floor.py): MOHRE salary 4,000.
Month 1 earned 2,500: paid 4,000, carried 1,500. Month 2 earned 5,000: less
1,500 = 3,500, paid 4,000, carried 500. Month 3 earned 6,000: less 500, paid
5,500.

The floor comes from the approved Pay terms in force for the month (region
UAE, `mohre_salary` set, AED). It is prorated by the days of the pay period
the person was employed, so a joiner or leaver is not paid a whole month's
floor for part of one, and someone outside their employment dates (a leaver
still on the roster only for a carried balance) has no floor at all.
"""
import datetime
from decimal import Decimal


def mohre_floor(person, year, month, period=None):
    """The minimum to pay this person for payroll month (year, month), or
    None when no floor applies."""
    from .services_pay_terms import current_terms
    from .models import PayTerms
    terms = current_terms(person, year, month)
    if not terms or terms.region != PayTerms.REGION_UAE or not terms.mohre_salary:
        return None
    if (person.currency or 'AED') != 'AED':
        return None
    floor = float(terms.mohre_salary)
    if period is None:
        from attendance.services_salary_cycle import get_employee_pay_period
        period = get_employee_pay_period(person, year, month)
    p_start, p_end = period[0], period[1]
    days = (p_end - p_start).days + 1
    start = max(p_start, person.joining_date or p_start)
    end = min(p_end, person.leaving_date or p_end)
    if end < start:
        return None
    worked = (end - start).days + 1
    if worked < days:
        floor = floor * worked / days
    return round(floor, 2)


def settle(person, year, month, final_salary, period=None):
    """Apply the floors to a computed final salary.

    Returns (final_salary, carried, kind): the figure to pay, the amount to
    carry to the next month, and the carryover kind ('' when nothing carries).
    """
    from .models import DeductionCarryover as DC
    floor = mohre_floor(person, year, month, period)
    if floor is not None and final_salary < floor:
        return floor, round(floor - final_salary, 2), DC.KIND_MOHRE_FLOOR
    if final_salary < 0:
        return 0.0, round(-final_salary, 2), DC.KIND_NEGATIVE
    return final_salary, 0.0, ''


def _next(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def book(person, is_inhouse, year, month, carried, kind):
    """Record (or clear) the carryover out of (year, month)."""
    from .models import DeductionCarryover
    fk = {'employee': person} if is_inhouse else {'remote_employee': person}
    if carried <= 0:
        DeductionCarryover.objects.filter(from_year=year, from_month=month, **fk).delete()
        return None
    to_year, to_month = _next(year, month)
    other = {'remote_employee': None} if is_inhouse else {'employee': None}
    co, _ = DeductionCarryover.objects.update_or_create(
        from_year=year, from_month=month, **fk,
        defaults={'overflow_amount': Decimal(str(carried)), 'to_year': to_year,
                  'to_month': to_month, 'currency': person.currency, 'kind': kind, **other},
    )
    return co
