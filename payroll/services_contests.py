"""Contests, awards and extra incentives for a date range (bhoopal, 6 Dec 2026).

A contest has a name and a from/to date. HR enters an award per employee.
Posting writes each award as an ordinary 'other_addition' DeductionEntry in
the employee's next payroll: the first payroll month whose pay period ends
after the contest's end date and which is not already paid or frozen. The
award then shows on the dashboard, payslip and Deductions ledger like any
other addition.
"""
import logging

from django.db import transaction
from django.utils import timezone

from attendance.audit import log_audit
from attendance.models import AuditLog

from .models import (Contest, ContestAward, DeductionEntry, FrozenPayrollMonth,
                     PaidSalaryRecord, PayrollRun)

logger = logging.getLogger('payroll')

CATEGORY = 'other_addition'


def _next(y, m):
    return (y + 1, 1) if m == 12 else (y, m + 1)


CLOSED_RUN_STATUSES = (PayrollRun.STATUS_APPROVED, PayrollRun.STATUS_LOCKED,
                       PayrollRun.STATUS_PAID, PayrollRun.STATUS_POSTED)


def month_closed(year, month):
    """True once a month's figures are signed off: frozen, or its payroll
    run approved or later. Adding money to such a month would change
    figures someone already approved."""
    return (FrozenPayrollMonth.objects.filter(year=year, month=month).exists()
            or PayrollRun.objects.filter(year=year, month=month,
                                         status__in=CLOSED_RUN_STATUSES).exists())


def next_payroll_month(person, is_inhouse, after_date):
    """First payroll (year, month) for this person whose period ends after
    `after_date` and that is neither paid for them, frozen, nor approved."""
    from attendance.services_salary_cycle import get_employee_pay_period

    fk = {'employee': person} if is_inhouse else {'remote_employee': person}
    y, m = after_date.year, after_date.month
    for _ in range(36):
        start, end, _d, _h = get_employee_pay_period(person, y, m)
        leaving = getattr(person, 'leaving_date', None)
        if leaving and leaving < start:
            raise ValueError(
                f'{person.name} left on {leaving:%d %b %Y} and has no open payroll month '
                'after the contest. Pay this award through the final settlement.')
        if end > after_date and not (
                PaidSalaryRecord.objects.filter(year=y, month=m, **fk).exists()
                or month_closed(y, m)):
            return y, m
        y, m = _next(y, m)
    raise ValueError('No open payroll month found in the next 3 years')


@transaction.atomic
def post_to_payroll(contest, actor):
    """Post every unposted award. Returns the number of entries created."""
    contest = Contest.objects.select_for_update().get(pk=contest.pk)
    created = 0
    for award in contest.awards.select_related('employee', 'remote_employee'):
        if award.deduction_entry_id:
            continue
        person = award.person
        is_inhouse = award.employee_id is not None
        y, m = next_payroll_month(person, is_inhouse, contest.end_date)
        fk = {'employee': person} if is_inhouse else {'remote_employee': person}
        note = (f'{contest.get_kind_display()}: {contest.name} '
                f'({contest.start_date:%d %b %Y} to {contest.end_date:%d %b %Y})'
                + (f'. {award.reason}' if award.reason else ''))
        entry = DeductionEntry.objects.create(
            category=CATEGORY, total_amount=award.amount, currency=award.currency,
            split_months=1, start_year=y, start_month=m, note=note[:500], **fk)
        award.deduction_entry = entry
        award.payroll_year, award.payroll_month = y, m
        award.save(update_fields=['deduction_entry', 'payroll_year', 'payroll_month'])
        log_audit(actor, AuditLog.ACTION_CREATE, entry,
                  note=f'Contest award posted: {contest.name} -> {m:02d}/{y}'[:255])
        created += 1
    contest.status = Contest.STATUS_POSTED
    contest.posted_by = actor
    contest.posted_at = timezone.now()
    from .services_commission import stamp
    stamp(contest, 'Posted to payroll', actor, f'{created} award(s) under Additions')
    contest.save(update_fields=['status', 'posted_by', 'posted_at', 'history'])
    logger.info('Contest %s posted by %s: %s award(s)', contest.pk, actor, created)
    return created


def add_award(contest, person, is_inhouse, amount, reason=''):
    award = ContestAward(
        contest=contest, amount=amount, reason=reason,
        currency=getattr(person, 'currency', None) or 'AED',
        **({'employee': person} if is_inhouse else {'remote_employee': person}))
    award.full_clean(exclude=['deduction_entry'])
    award.save()
    return award
