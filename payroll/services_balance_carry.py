"""Carry a part-paid month's balance into the next month's pay (bhoopal, 12 Dec 2026).

When a month is marked paid for less than its final salary, what is still
owed is added to the person's next open payroll month as a "Previous Month
Balance" addition (DeductionEntry category ``last_month_balance``), and the
source PaidSalaryRecord records it in ``balance_carried`` / ``carried_to`` so
its own ``balance_due`` drops to 0. The money is then owed in one place only.

It is always money owed TO the employee, an addition, never an advance (the
WPS rule in CLAUDE.md). A month never marked paid is not carried: it is still
waiting to be paid on its own. A leaver with no open month keeps the balance
on the source month for the final settlement.
"""
import calendar
import logging
from decimal import Decimal

from django.db import transaction

from .models import DeductionEntry, PaidSalaryRecord
from .services_contests import month_closed, next_payroll_month

logger = logging.getLogger('payroll')

CATEGORY = 'last_month_balance'


class CarryLocked(Exception):
    """The month the balance was carried to is already paid or closed."""


def tag(year, month):
    return f'[os-carry:{year}-{month:02d}]'


def _fk(rec):
    return ({'employee_id': rec.employee_id} if rec.employee_id
            else {'remote_employee_id': rec.remote_employee_id})


def _person(rec):
    return rec.employee if rec.employee_id else rec.remote_employee


def carry_entry(rec):
    return DeductionEntry.objects.filter(
        category=CATEGORY, note__startswith=tag(rec.year, rec.month), **_fk(rec)).first()


def entry_locked(entry):
    """True once the month an entry lands in is paid for that person, frozen or approved."""
    fk = ({'employee_id': entry.employee_id} if entry.employee_id
          else {'remote_employee_id': entry.remote_employee_id})
    return (month_closed(entry.start_year, entry.start_month)
            or PaidSalaryRecord.objects.filter(
                year=entry.start_year, month=entry.start_month, **fk).exists())


def blocker(rec):
    """Why this record's payment can't change now, or '' if it can."""
    if rec is None:
        return ''
    entry = carry_entry(rec)
    if entry and entry_locked(entry):
        label = f'{calendar.month_abbr[entry.start_month]} {entry.start_year}'
        return (f'its balance of {entry.total_amount} was moved to {label}, '
                f'which is already paid or closed')
    return ''


@transaction.atomic
def sync(rec, actor='system'):
    """Make the carried balance match what this record still owes.

    Creates, updates or removes the Previous Month Balance entry. Raises
    CarryLocked if the entry would change but its month is already paid or
    closed. Returns the entry, or None.
    """
    owed = rec.final_salary - rec.effective_amount_paid
    entry = carry_entry(rec)
    if entry and entry.total_amount == owed and owed > 0:
        return entry
    if entry and entry_locked(entry):
        raise CarryLocked(blocker(rec))

    if owed <= 0:
        if entry:
            entry.delete()
        _set(rec, Decimal('0.00'), '')
        return None

    person = _person(rec)
    if entry is None:
        from attendance.services_salary_cycle import get_employee_pay_period
        _s, src_end, _d, _h = get_employee_pay_period(person, rec.year, rec.month)
        try:
            y, m = next_payroll_month(person, bool(rec.employee_id), src_end)
        except ValueError:
            # Left with no open month after this one: stays on this month
            # for the final settlement.
            _set(rec, Decimal('0.00'), '')
            return None
        entry = DeductionEntry(category=CATEGORY, currency=rec.currency, split_months=1,
                               start_year=y, start_month=m, **_fk(rec))
    entry.total_amount = owed
    entry.note = (f'{tag(rec.year, rec.month)} Balance from '
                  f'{calendar.month_abbr[rec.month]} {rec.year} salary, added automatically '
                  f'({actor})')
    entry.save()
    _set(rec, owed, f'{entry.start_year}-{entry.start_month:02d}')
    logger.info('Carried %s %s balance %s to %s', rec.year, rec.month, owed, rec.carried_to)
    return entry


@transaction.atomic
def undo(rec):
    """Remove the carried entry before the source record is deleted."""
    entry = carry_entry(rec)
    if entry is None:
        return
    if entry_locked(entry):
        raise CarryLocked(blocker(rec))
    entry.delete()


def _set(rec, amount, to):
    if rec.balance_carried != amount or rec.carried_to != to:
        rec.balance_carried = amount
        rec.carried_to = to
        rec.save(update_fields=['balance_carried', 'carried_to'])
