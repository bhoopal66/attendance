"""
Payroll calculation views.
"""

import io
import json
import datetime
import calendar
import logging
from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.http import JsonResponse, HttpResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.contrib.auth.decorators import login_required, user_passes_test

from attendance.models import (
    Employee, RemoteEmployee, Holiday,
    LeaveRequest, MonthlySummary, RemoteMonthlySummary, AnnualLeave,
    AttendanceRecord, RemoteCallRecord, MANUAL_HALF_DAY_Q,
)
from collections import defaultdict as _defaultdict
from attendance.views.utils import (
    MONTH_CHOICES, MONTH_NAMES, YEAR_RANGE,
    get_selected_month_year, section_required,
    get_active_special_periods_for_month, get_remote_thresholds_from_period,
    get_bridge_sunday_days,
    SALES_PERFORMANCE_V2_START, compute_sales_performance_v2_days,
)
from . import services_mohre_floor as _mohre_floor
from .models import PayrollAdjustment, Bank, BankSubmission, DeductionEntry, DeductionCarryover, GeneratedDocument, ExchangeRate, FrozenPayrollMonth, PaidSalaryRecord, CommissionTierSettings, DEDUCTION_CATEGORY_CHOICES, PAYMENT_METHOD_CHOICES, OTHER_DEDUCTION_CATEGORIES, PayrollNote, LoanInstallment
# Phase 2 — Deduction Master. These read the configurable DeductionType
# table and fall back to the two constants above when it is empty, so an
# unmigrated database behaves exactly as it did before.
from .models import (
    DeductionType,
    addition_column_codes,
    deduction_column_codes,
    deduction_type_groups,
    deduction_type_meta,
    other_rollup_codes,
    valid_deduction_codes,
)
# Phase 4 — deduction limits. Imported lazily inside the function that uses it
# would be cheaper, but this module is already imported at startup and the
# rules service imports nothing from here, so there is no cycle.
from .services_deduction_rules import check_proposed as check_proposed_deduction
from .services import get_effective_salary_structure
from .services import convert_employee_deduction_currency
from .services import employed_in_month, leavers_with_open_carryover
from . import services_target_ramp

FOREIGN_CURRENCIES = ('INR', 'NPR')  # non-AED currencies with dashboard-level differentiation

logger = logging.getLogger('payroll')


# The payroll categories, slug first. The slug is what `category_slug` produces
# ("Sales Perf: In-House" -> lowercased, ": " and " " both to "-") and what the
# colour swatches, the row stripes, the summary table's category filter and the
# filtered report all key off — one list so they cannot list different sets.
CATEGORY_LEGEND_ITEMS = [
    ('admin-in-house', 'Admin: In-House'),
    ('admin-remote', 'Admin: Remote'),
    ('sales-fixed-in-house', 'Sales Fixed: In-House'),
    ('sales-fixed-remote', 'Sales Fixed: Remote'),
    ('sales-perf-remote', 'Sales Perf: Remote'),
    ('sales-perf-in-house', 'Sales Perf: In-House'),
]


# ============================================
# Payroll Calculation Helpers
# ============================================

def _count_holidays(year, month, days_in_month):
    """Return total non-working days (Sundays + custom holidays) for a month.
    Uses a set to avoid double-counting Sundays that are also custom holidays.
    """
    non_working = set(
        day for day in range(1, days_in_month + 1)
        if datetime.date(year, month, day).weekday() == 6
    )
    for holiday in Holiday.objects.filter(date__year=year, date__month=month):
        non_working.add(holiday.date.day)
    return len(non_working)


def _count_holidays_in_period(period_start, period_end):
    """Return total non-working days (Sundays + custom holidays) in a date range."""
    non_working = set()
    curr = period_start
    while curr <= period_end:
        if curr.weekday() == 6:
            non_working.add(curr)
        curr += datetime.timedelta(days=1)
    for holiday in Holiday.objects.filter(date__gte=period_start, date__lte=period_end):
        non_working.add(holiday.date)
    return len(non_working)


def _get_employee_pay_period(cycle_start_day, selected_year, selected_month):
    """Return (period_start, period_end, days_in_period, total_holidays) for a given pay cycle."""
    if cycle_start_day == 1:
        period_start = datetime.date(selected_year, selected_month, 1)
        last_day = calendar.monthrange(selected_year, selected_month)[1]
        period_end = datetime.date(selected_year, selected_month, last_day)
    else:
        prev_year = selected_year - 1 if selected_month == 1 else selected_year
        prev_month = 12 if selected_month == 1 else selected_month - 1
        prev_month_last = calendar.monthrange(prev_year, prev_month)[1]
        start_day = min(cycle_start_day, prev_month_last)
        period_start = datetime.date(prev_year, prev_month, start_day)
        period_end = datetime.date(selected_year, selected_month, cycle_start_day - 1)
    days_in_period = (period_end - period_start).days + 1
    total_holidays = _count_holidays_in_period(period_start, period_end)
    return period_start, period_end, days_in_period, total_holidays


def _leave_days_in_month(leave, month_start, month_end):
    """Return the effective paid leave days that fall within the given month.
    Pro-rates approved_days based on how much of the leave span falls in the month.
    """
    effective = leave.get_effective_days()
    if not effective:
        return 0
    # If entirely within the month, no pro-rating needed
    if leave.start_date >= month_start and leave.end_date <= month_end:
        return effective
    # Clip to month boundaries and pro-rate
    overlap_start = max(leave.start_date, month_start)
    overlap_end = min(leave.end_date, month_end)
    full_span = (leave.end_date - leave.start_date).days + 1
    overlap_span = (overlap_end - overlap_start).days + 1
    return round(effective * overlap_span / full_span)


def _annual_leave_day_counts(al, month_start, month_end, holiday_dates=None,
                             excluded_dates=None):
    """Return (working_days, non_working_days) for the annual leave overlap with the month.

    working_days — Mon–Sat, non-holiday days in the overlap.
    non_working_days — Sundays and custom holidays in the overlap.

    excluded_dates — days outside the employment window (see not_employed_dates).
    A leave span is routinely recorded running past someone's last day, and
    those days are already charged in full, calendar day by calendar day, as
    pro_rata_deduction. Counting them here as well billed the same day twice:
    a leaver whose annual leave ran a month past their exit was charged the
    Sundays of a month in which they were no longer employed, turning an
    otherwise exactly-zero month negative and stamping a carryover that then
    compounded into the following month.

    Sundays/holidays inside an AnnualLeave span must never be folded into
    working_days: doing so lets them get compensated at salary_pct% as if
    they were an ordinary leave day, and annual_leave_extra_deduction (which
    is supposed to charge (100 − salary_pct)% for them) silently comes out
    to 0. Splitting the same way here as the cross-month path does keeps a
    Sunday inside annual leave from ever reading as a paid "working" day,
    regardless of the employee's pay cycle.
    """
    overlap_start = max(al.start_date, month_start)
    overlap_end = min(al.end_date, month_end)
    if overlap_end < overlap_start:
        return 0, 0

    if holiday_dates is None:
        holiday_dates = set(Holiday.objects.filter(
            date__gte=overlap_start, date__lte=overlap_end
        ).values_list('date', flat=True))

    working_days = non_working_days = 0
    d = overlap_start
    while d <= overlap_end:
        if excluded_dates and d in excluded_dates:
            d += datetime.timedelta(days=1)
            continue
        if d.weekday() == 6 or d in holiday_dates:
            non_working_days += 1
        else:
            working_days += 1
        d += datetime.timedelta(days=1)
    return working_days, non_working_days


def _sales_annual_leave_compensation(emp, emp_type, year, month, month_start, month_end,
                                     daily_rate, excluded_dates=None):
    """Annual leave compensation/charge-back for sales fixed-salary / attendance-based employees.

    Returns (compensation, leave_working_days, extra_deduction).

    The sales absent_days calculation uses total_working_days (excluding Sundays/holidays),
    so compensation must also count only working days within each leave period.

    Sundays/custom holidays INSIDE the leave span are never touched by
    total_working_days (which already excludes them) or by working_days above
    — so unlike the in-house calculation, nothing here charged them at all.
    An employee on unpaid or partially-paid leave still got those days paid in
    full for free. extra_deduction charges the missing (100 - salary_pct)% for
    each such day, mirroring _get_inhouse_payroll_row's annual_leave_extra_deduction.

    excluded_dates — days outside the employment window, skipped for the same
    reason as in _annual_leave_day_counts: they are already charged in full
    elsewhere (pro_rata_deduction, or the whole-month absence rule), so
    counting them here bills the same day twice.
    """
    holiday_dates = set(
        Holiday.objects.filter(
            date__year=year, date__month=month
        ).values_list('date', flat=True)
    )
    if emp_type == 'inhouse':
        al_qs = AnnualLeave.objects.filter(
            employee=emp, start_date__lte=month_end, end_date__gte=month_start
        )
    else:
        al_qs = AnnualLeave.objects.filter(
            remote_employee=emp, start_date__lte=month_end, end_date__gte=month_start
        )

    compensation = 0.0
    extra_deduction = 0.0
    leave_working_days = 0
    for al in al_qs:
        overlap_start = max(al.start_date, month_start)
        overlap_end = min(al.end_date, month_end)
        curr = overlap_start
        working_days = 0
        non_working_days = 0
        while curr <= overlap_end:
            if excluded_dates and curr in excluded_dates:
                curr += datetime.timedelta(days=1)
                continue
            if curr.weekday() != 6 and curr not in holiday_dates:
                working_days += 1
            else:
                non_working_days += 1
            curr += datetime.timedelta(days=1)
        leave_working_days += working_days
        salary_pct = float(al.salary_percentage) if al.is_paid else 0.0
        compensation += daily_rate * working_days * salary_pct / 100.0
        extra_deduction += daily_rate * non_working_days * (100.0 - salary_pct) / 100.0

    return round(compensation, 2), leave_working_days, round(extra_deduction, 2)


# Legacy fallback if a foreign currency has no CommissionTierSettings row yet.
DEFAULT_TIER_THRESHOLD = 4
DEFAULT_TIER_OVERFLOW_RATE = Decimal('3000')


def _get_tier_settings(currency):
    """Return (threshold, overflow_rate) for a foreign currency's tiered commission.
    Falls back to the legacy hardcoded INR default if nothing is configured yet."""
    setting = CommissionTierSettings.objects.filter(currency=currency).first()
    if setting:
        return setting.threshold, setting.overflow_rate
    return DEFAULT_TIER_THRESHOLD, DEFAULT_TIER_OVERFLOW_RATE


def _calc_tiered_commission(pairs, threshold, overflow_rate):
    """Tiered commission for a foreign currency (INR, NPR, ...).

    pairs: list of (count, bank_rate) in processing order (alphabetical by bank).
    - Accounts 1-threshold: bank's per-account charge in that currency.
    - Each account beyond threshold: overflow_rate flat.

    Returns (total_commission_float, per_pair_commission_list).
    """
    total = Decimal('0')
    used = 0
    per_pair = []
    for count, rate in pairs:
        rate = Decimal(str(rate))
        if used >= threshold:
            commission = count * overflow_rate
        elif used + count <= threshold:
            commission = count * rate
            used += count
        else:
            within = threshold - used
            overflow = count - within
            commission = within * rate + overflow * overflow_rate
            used = threshold
        per_pair.append(float(commission))
        total += commission
    return float(total), per_pair


def _get_commission(year, month, employee=None, remote_employee=None, currency='AED'):
    """Calculate total commission from bank submissions for the period.
    Foreign-currency employees (INR, NPR, ...) use tiered pricing per CommissionTierSettings:
    first `threshold` accounts at the bank's rate for that currency, then a flat overflow rate."""
    if employee:
        submissions = list(BankSubmission.objects.filter(
            employee=employee, year=year, month=month
        ).select_related('bank').order_by('bank__name'))
    else:
        submissions = list(BankSubmission.objects.filter(
            remote_employee=remote_employee, year=year, month=month
        ).select_related('bank').order_by('bank__name'))

    if currency != 'AED':
        threshold, overflow_rate = _get_tier_settings(currency)
        pairs = [(s.submission_count, s.bank.charge_for_currency(currency)) for s in submissions]
        total, _ = _calc_tiered_commission(pairs, threshold, overflow_rate)
        return total

    return float(sum(
        s.submission_count * s.bank.per_account_charge
        for s in submissions
    ))


def approved_leave_dates(emp, emp_type, start, end, holiday_dates=None):
    """Dates in [start, end] covered by an APPROVED leave request.

    ONE DEFINITION, TWO CALLERS. Until now only `_get_inhouse_payroll_row`
    consulted LeaveRequest, so an approved sick leave was paid for an Admin
    employee and deducted from a Sales employee — the same approval, two
    different outcomes depending on which section the person sat in. Both
    paths now call this.

    Sundays and public holidays are left out because they are already
    non-working: counting them would credit a day nobody was going to lose.

    Remote employees are included. `LeaveRequest` used to be a FK to
    `Employee` alone, so a remote employee could not hold an approved leave
    request at all and this returned an empty set for them; the model now
    carries a `remote_employee` FK and both kinds are read here, so the same
    approval means the same thing whichever table the person sits in.
    """
    if holiday_dates is None:
        holiday_dates = set(Holiday.objects.filter(
            date__gte=start, date__lte=end).values_list('date', flat=True))
    person_filter = ({'employee': emp} if emp_type == 'inhouse'
                     else {'remote_employee': emp})
    out = set()
    # Full-day leave only — a half-day leave does not excuse the day; see
    # `half_day_leave_dates`.
    for lr in LeaveRequest.objects.filter(
        status='approved', is_half_day=False,
        start_date__lte=end, end_date__gte=start,
        **person_filter,
    ):
        day, last = max(lr.start_date, start), min(lr.end_date, end)
        while day <= last:
            if day.weekday() != 6 and day not in holiday_dates:
                out.add(day)
            day += datetime.timedelta(days=1)
    return out


def half_day_leave_dates(emp, emp_type, start, end, holiday_dates=None):
    """Working dates in [start, end] covered by an APPROVED half-day leave.

    The leave pays for half the day; the other half must be worked. Each pay
    path credits 0.5 of a day for every such date that was not already
    credited as a FULL day by attendance — so worked half + leave half = one
    full day, and no attendance at all costs half a day instead of a whole
    one. Never more than one day of credit for one date.
    """
    if holiday_dates is None:
        holiday_dates = set(Holiday.objects.filter(
            date__gte=start, date__lte=end).values_list('date', flat=True))
    person_filter = ({'employee': emp} if emp_type == 'inhouse'
                     else {'remote_employee': emp})
    return {
        d for d in LeaveRequest.objects.filter(
            status='approved', is_half_day=True,
            start_date__gte=start, start_date__lte=end,
            **person_filter,
        ).values_list('start_date', flat=True)
        if d.weekday() != 6 and d not in holiday_dates
    }


def employment_window(emp, start, end):
    """The part of [start, end] this person was actually employed for.

    Returns (effective_start, effective_end), or None if they were not employed
    at any point in the period.

    `joining_date` missing means they cannot be placed in time at all. This
    returns the whole period in that case, because refusing to pay someone
    because a date field is blank is worse than paying them, but the caller
    reports it so the blank gets filled in rather than quietly assumed.
    """
    joining = getattr(emp, 'joining_date', None)
    leaving = getattr(emp, 'leaving_date', None)
    if joining is None:
        return start, end
    eff_start = max(start, joining)
    eff_end = min(end, leaving) if leaving else end
    if eff_start > eff_end:
        return None
    return eff_start, eff_end


def not_employed_dates(emp, start, end):
    """Every calendar day in the period BEFORE joining or AFTER leaving.

    Calendar days, not working days — and that distinction is the whole point.

    A day before someone joined is not an absence. Until now it was counted as
    one: a person who started on the 31st was marked absent for the ten days of
    the period that preceded their own first day, which inflated their absence
    record and made the deduction look like a punishment.

    It is also not a paid day. Salary is paid for the period and reduced by what
    is not worked, so the ONLY way a mid-period joiner ends up with the right
    money is for these days to be taken off. Charging every calendar day in the
    stretch — Sundays and public holidays included — is what makes that exactly
    pro-rata. The old behaviour charged only the working days, which quietly
    paid a new starter for the Sundays before they were hired.

    So: not absent, not paid, and named as its own thing.
    """
    window = employment_window(emp, start, end)
    out = set()
    day = start
    if window is None:
        while day <= end:
            out.add(day)
            day += datetime.timedelta(days=1)
        return out
    eff_start, eff_end = window
    while day <= end:
        if day < eff_start or day > eff_end:
            out.add(day)
        day += datetime.timedelta(days=1)
    return out


def marked_paid_leave_dates(emp, emp_type, start, end, holiday_dates=None):
    """Dates in [start, end] an admin marked PAID LEAVE on the attendance calendar.

    THE THIRD MECHANISM. A day can be excused three different ways and they are
    not interchangeable:

        AttendanceRecord.is_paid_leave   admin ticks the day blue on the calendar
        LeaveRequest status='approved'   the employee applied and it was granted
        AnnualLeave span at X%           assigned leave, paid at a percentage

    All three already reach the right NET figure. This function exists because
    only the last two were ever REPORTED. The attendance calendar would say
    "Paid Leave 1" while the payroll table said "—" in every leave column, which
    reads as the day having been thrown away. It was not: the absence deduction
    was simply never raised for it.

    Days that also carry a punch or a work-from-home flag are left out — those
    were counted as present, and counting them again here would show a day of
    leave next to a day of attendance for the same date. Sundays and public
    holidays are left out for the same reason as in `approved_leave_dates`: they
    were never going to be lost.

    FOR DISPLAY ONLY. Nothing downstream may add this to pay. The employee has
    already been paid for these days by not being docked for them; paying again
    is paying twice.
    """
    if emp_type != 'inhouse':
        return set()
    if holiday_dates is None:
        holiday_dates = set(Holiday.objects.filter(
            date__gte=start, date__lte=end).values_list('date', flat=True))
    rows = AttendanceRecord.objects.filter(
        employee=emp, date__gte=start, date__lte=end, is_paid_leave=True,
    ).values_list('date', 'first_in', 'is_work_from_home')
    return {
        d for d, first_in, wfh in rows
        if not first_in and not wfh
        and d.weekday() != 6 and d not in holiday_dates
    }


def _get_inhouse_payroll_row(emp, year, month, month_start, month_end, total_holidays, days_in_period=None):
    """Build a payroll data row for one in-house employee."""
    _cross_month = (month_start.month != month_end.month or month_start.year != month_end.year)
    _holiday_dates = set()

    if _cross_month and days_in_period is not None:
        # Cross-month period (e.g. 21st–20th): MonthlySummary is calendar-month only,
        # so compute attendance directly from AttendanceRecord.
        _holiday_dates = set(Holiday.objects.filter(
            date__gte=month_start, date__lte=month_end
        ).values_list('date', flat=True))
        # Same helper the sales path now uses, so the two cannot drift.
        _approved_leave_dates = approved_leave_dates(
            emp, 'inhouse', month_start, month_end, _holiday_dates)
        _half_leave_dates = half_day_leave_dates(
            emp, 'inhouse', month_start, month_end, _holiday_dates)
        _recs = {r.date: r for r in AttendanceRecord.objects.filter(
            employee=emp, date__gte=month_start, date__lte=month_end
        )}
        full_days = half_days = late_days = absent_days = 0
        from attendance.services_summary import DayScorer
        _scorer = DayScorer(emp, month_start, month_end)
        _unemployed = not_employed_dates(emp, month_start, month_end)
        _c = month_start
        while _c <= month_end:
            if _c in _unemployed:
                # Outside their employment. Not absent — they did not fail to
                # come in, they had not been hired yet (or had already left).
                _c += datetime.timedelta(days=1)
                continue
            if _c.weekday() == 6 or _c in _holiday_dates:
                _c += datetime.timedelta(days=1)
                continue
            _r = _recs.get(_c)
            if _c in _half_leave_dates and _c not in _approved_leave_dates:
                # Approved half-day leave: any attendance makes it a full day;
                # none makes it a half day rather than an absence. Same rule
                # as services_summary.compute and the calendar. A day an admin
                # also ticked Paid Leave is excused in full, as the calendar
                # shows it.
                if _r and (_r.first_in or _r.is_work_from_home
                           or _r.is_manual_half_day or _r.is_paid_leave):
                    full_days += 1
                else:
                    half_days += 1
            elif (_r and _c not in _approved_leave_dates
                  and _scorer.score(_r)[0] is not None):
                # Punched day: scored by the SAME rule as the calendar and the
                # 1st-of-month cycle (services_summary.DayScorer): hand-marked
                # half first, WFH, fixed salary, a punch-in with no punch-out
                # is not attendance, after 12:00 (not Saturday) is a half day,
                # late after the shift start beyond 3 ten-minute graces.
                # bhoopal, 12 Dec 2026: one set of rules for both cycles.
                _kind, _late, _manual = _scorer.last
                if _kind == 'half':
                    half_days += 1
                else:
                    full_days += 1
                if _late:
                    late_days += 1
            elif _r and _r.is_paid_leave:
                pass  # admin-marked paid leave — not deducted
            elif _c not in _approved_leave_dates:
                absent_days += 1
            _c += datetime.timedelta(days=1)
        # Sundays/holidays inside AnnualLeave spans are handled exclusively by
        # annual_leave_extra_deduction below (charges (100 − salary_pct)% per day).
        # They are intentionally NOT added to absent_days here to avoid double-counting.
        effective_work_days = full_days + half_days * 0.5
        days_in_month = days_in_period
    else:
        # Calendar-month period. These figures used to be read from the stored
        # MonthlySummary row — a cache that nothing invalidated, so leave
        # assigned (or a holiday declared, or punches uploaded) after the month
        # was last summarised silently left payroll paying the pre-change
        # numbers. Compute them live from the same shared calculator that
        # writes that cache instead: identical arithmetic, but it cannot be
        # stale, and an employee-month that was never summarised at all is now
        # counted rather than silently treated as a full month worked.
        from attendance.services_summary import compute as _compute_summary
        summary = _compute_summary(emp, year, month)
        # Fixed salary: punch-in alone = present, no late/half-day penalty —
        # same rule the live report and the cross-month branch above apply.
        if emp.is_fixed_salary:
            # ...except a half day someone marked by hand, which is an
            # instruction rather than an inference from punch times and so
            # survives the exemption (same precedence as the cross-month
            # branch above and the calendar report).
            half_days = summary.get('manual_half_days', 0) or 0
            full_days = summary['working_days'] - half_days
        else:
            half_days = summary['half_days'] or 0
            full_days = summary['working_days'] - half_days
        effective_work_days = full_days + (half_days * 0.5)
        absent_days = summary['leave_days'] or 0
        late_days = 0 if emp.is_fixed_salary else (summary['late_days'] or 0)
        days_in_month = calendar.monthrange(year, month)[1]

    # Annual leave spans overlapping this month, fetched once and reused below
    # both to strip Sundays/holidays back out of absent_days (calendar-month
    # path only — the cross-month loop above already skips them) and to
    # compute the compensation/extra-deduction split further down.
    annual_leaves = AnnualLeave.objects.filter(
        employee=emp,
        start_date__lte=month_end,
        end_date__gte=month_start,
    )
    # Days outside the employment window are charged once, as pro_rata_deduction.
    # Annual leave overlapping them must not charge them a second time.
    _al_excluded = not_employed_dates(emp, month_start, month_end)
    if not _cross_month:
        # MonthlySummary.leave_days (recalculate_summaries.py) already folds
        # Sundays/custom holidays inside an AnnualLeave span into absent_days,
        # deducting a full daily_rate for them. annual_leave_extra_deduction
        # below separately charges only (100 - salary_pct)% for those same
        # days. Left alone, that's a double deduction on top of the shortfall
        # — strip them back out here so each such day is deducted exactly
        # once, matching how the cross-month branch never counts them as
        # absent in the first place.
        _holiday_dates = set(Holiday.objects.filter(
            date__gte=month_start, date__lte=month_end
        ).values_list('date', flat=True))
        _al_non_working_total = 0
        for _al in annual_leaves:
            # Deliberately NOT filtered by _al_excluded. This strip exists to
            # keep a Sunday inside an annual-leave span out of absent_days so
            # it is charged exactly once — by the charge-back when the day is
            # inside employment, by pro_rata_deduction when it is outside.
            # Filtering here would leave the out-of-employment Sundays sitting
            # in absent_days and simply relocate the double charge.
            _, _al_nw = _annual_leave_day_counts(
                _al, month_start, month_end, _holiday_dates)
            _al_non_working_total += _al_nw
        absent_days = max(0, absent_days - _al_non_working_total)

        # recalculate_summaries.py builds leave_days from raw AttendanceRecord
        # rows with no idea of joining_date/leaving_date — a working day
        # before someone joined or after they left has no record (or a blank
        # one) and reads exactly like an ordinary absence, so it lands in
        # leave_days too. pro_rata_deduction below charges daily_rate for
        # EVERY calendar day outside the employment window separately — left
        # unstripped, the same not-employed working days get charged twice
        # (once as "absent", once as "not employed"), which is how a
        # mid-month leaver can come out with a negative net_payroll. The
        # cross-month branch above never has this problem because its loop
        # skips `_unemployed` dates before they can be counted as absent.
        _unemployed_for_strip = not_employed_dates(emp, month_start, month_end)
        _unemployed_working_total = sum(
            1 for d in _unemployed_for_strip
            if d.weekday() != 6 and d not in _holiday_dates
        )
        absent_days = max(0, absent_days - _unemployed_working_total)

        # A day an admin marked PAID LEAVE on the calendar is excused, not an
        # absence. services_summary.compute() (shared with the attendance
        # reports) only knows LeaveRequest approvals, so it counts such a day
        # in leave_days and this branch used to charge it. The cross-month
        # branch above and every sales path never did. The dashboard papered
        # over the gap by adding the day back on top of net_payroll, which
        # Mark as Paid and Freeze never did, so the dashboard showed more than
        # was paid - and on the cross-month path, where nothing had been
        # charged, it added the day a second time. Strip it here instead, so
        # net_payroll is the same figure on every path and nothing downstream
        # adds anything back. Days compute() already excused are left alone:
        # an approved full-day leave (paid_leave_count) and an approved half
        # day (counted as worked when the day is marked).
        _marked_absent = (
            marked_paid_leave_dates(emp, 'inhouse', month_start, month_end, _holiday_dates)
            - approved_leave_dates(emp, 'inhouse', month_start, month_end, _holiday_dates)
            - half_day_leave_dates(emp, 'inhouse', month_start, month_end, _holiday_dates)
            - _unemployed_for_strip
        )
        absent_days = max(0, absent_days - len(_marked_absent))

    salary = float(emp.salary) if emp.salary else 0.0

    # Phase 5 fix: use the employee's real approved SalaryStructure breakdown
    # (Basic/Housing/Transport/Phone/Other) instead of a synthetic percentage
    # split of the flat gross salary. Employee.salary stays the source of
    # truth for the net-pay math below (it's kept in sync with the structure's
    # gross by the Salary tab save handler) — only this display breakdown
    # changes source.
    _salary_structure = get_effective_salary_structure(emp, month_end)
    has_salary_structure = _salary_structure is not None
    _components_estimated = bool(
        _salary_structure is not None and _salary_structure.components_estimated)
    if _salary_structure:
        basic_salary = float(_salary_structure.basic)
        housing_allowance = float(_salary_structure.housing)
        transport_allowance = float(_salary_structure.transport)
        # Phone is no longer a salary component (Phase E9 — the business does
        # not provide a phone allowance). The column is gone from every
        # breakdown, but any amount still sitting in the field is folded into
        # Other rather than dropped: silently discarding it would make the
        # components stop summing to the gross salary. The model field is
        # deliberately left in place so nothing is destroyed and the component
        # can be reinstated if that ever changes.
        phone_allowance = 0.0
        other_allowance_amt = float(_salary_structure.other_allowance) + float(_salary_structure.phone)
    else:
        # No approved SalaryStructure on file for this employee — flag it
        # (surfaces on the dashboard row and the exception centre) rather
        # than silently guessing a split.
        basic_salary = 0.0
        housing_allowance = 0.0
        transport_allowance = 0.0
        phone_allowance = 0.0
        other_allowance_amt = 0.0

    approved_leaves = LeaveRequest.objects.filter(
        employee=emp,
        status='approved',
        start_date__lte=month_end,
        end_date__gte=month_start,
    )
    paid_leave_days = sum(_leave_days_in_month(leave, month_start, month_end) for leave in approved_leaves)

    # `_holiday_dates` is populated only on the cross-month branch; passing an
    # empty set would silently let a public holiday be counted as a leave day,
    # so hand over None and let the helper look them up.
    marked_paid_leave_days = float(len(marked_paid_leave_dates(
        emp, 'inhouse', month_start, month_end,
        _holiday_dates if _holiday_dates else None)))

    daily_rate = salary / days_in_month if salary > 0 else 0.0
    # Every 3 late days = 1 half-day deduction
    late_half_days = late_days // 3

    # Sandwich-rule unpaid Sundays: a Sunday between an approved-leave Sat
    # and an approved-leave Mon is treated as unpaid leave (one daily_rate off).
    bridge_sunday_count = len(get_bridge_sunday_days(emp, month_start, month_end))

    # Performance-based payroll: no late/leave deductions.
    # FLAGGED, not silent. Their salary is deliberately independent of
    # attendance, but a full salary sitting next to 4 absent days reads like an
    # attendance figure unless the row says otherwise. `attendance_exempt`
    # is what lets the screen say "not attendance-scaled" instead of leaving
    # the reader to assume the deduction was simply zero.
    # Days outside the employment window, charged as pro-rata rather than as
    # absence. Every calendar day, so the arithmetic reduces to
    # salary x employed days / period days. Applied even to performance-paid
    # staff: their pay is independent of ATTENDANCE, not of whether they were
    # employed. Paying a performance salary for a fortnight before someone was
    # hired is not an exemption, it is a mistake.
    not_employed_days = float(len(not_employed_dates(emp, month_start, month_end)))
    pro_rata_deduction = round(daily_rate * not_employed_days, 2)
    missing_joining_date = getattr(emp, 'joining_date', None) is None

    attendance_exempt = False
    if getattr(emp, 'payroll_type', 'attendance') == 'performance':
        attendance_exempt = True
        total_deduction_days = 0
        deduction = 0.0
    else:
        # Deduct absent days, half-day shortfalls, late penalties, and bridge Sundays
        total_deduction_days = (
            absent_days + (half_days * 0.5) + (late_half_days * 0.5) + bridge_sunday_count
        )
        deduction = daily_rate * total_deduction_days
    deduction += pro_rata_deduction
    base_payroll = salary - deduction

    adjustments = PayrollAdjustment.objects.filter(employee=emp, year=year, month=month)
    incentives = float(
        adjustments.filter(adjustment_type='incentive').aggregate(total=Sum('amount'))['total'] or 0
    )
    reductions = float(
        adjustments.filter(adjustment_type='reduction').aggregate(total=Sum('amount'))['total'] or 0
    )
    commission = _get_commission(year, month, employee=emp, currency=emp.currency)
    # From Dec 2026, commission on sales is paid only to someone eligible on
    # their pay terms (bhoopal, 13 Dec 2026); earlier months keep paying it.
    if fixed_salary_commission_applies(year, month):
        commission = round(commission * _commission_share(emp, year, month), 2)
    # An approved commission statement (Business Rules) replaces the
    # count-based figure; it already carries the pay-terms share.
    _engine = _engine_commission(emp, 'inhouse', year, month)
    if _engine is not None:
        commission = _engine

    # Annual leave adjustment:
    # - Paid leave at X%: compensate X% of daily_rate × working_leave_days
    #   (offsets the absent-day deduction already applied via base_payroll)
    # - Unpaid leave: no compensation for working days (deduction stands),
    #   but also deduct Sundays + holidays within the leave period because
    #   those days are normally paid — on unpaid leave they should not be.
    annual_leave_compensation = 0.0
    annual_leave_extra_deduction = 0.0
    annual_leave_days = 0
    for al in annual_leaves:
        if _cross_month:
            # Cross-month path: MonthlySummary is not used, so manually count
            # working vs non-working days within the leave overlap.
            # _holiday_dates is already populated from the attendance loop above.
            al_overlap_start = max(al.start_date, month_start)
            al_overlap_end = min(al.end_date, month_end)
            al_working = 0
            al_non_working = 0
            if al_overlap_end >= al_overlap_start:
                _d = al_overlap_start
                while _d <= al_overlap_end:
                    if _d in _al_excluded:
                        _d += datetime.timedelta(days=1)
                        continue
                    if _d.weekday() == 6 or _d in _holiday_dates:
                        al_non_working += 1
                    else:
                        al_working += 1
                    _d += datetime.timedelta(days=1)
            working_days, non_working_days = al_working, al_non_working
        else:
            working_days, non_working_days = _annual_leave_day_counts(
                al, month_start, month_end, _holiday_dates, _al_excluded)
        annual_leave_days += working_days
        salary_pct = float(al.salary_percentage) if al.is_paid else 0.0
        # Working days: compensate salary_pct% of daily rate (offsets absent-day deduction)
        annual_leave_compensation += daily_rate * working_days * salary_pct / 100.0
        # Non-working days (Sundays/holidays): normally paid at 100%, during leave
        # only paid at salary_pct% — deduct the remaining (100 - salary_pct)%
        annual_leave_extra_deduction += daily_rate * non_working_days * (100.0 - salary_pct) / 100.0

    net_payroll = base_payroll + annual_leave_compensation - annual_leave_extra_deduction + incentives + commission - reductions

    return {
        'employee': emp,
        'employee_type': 'inhouse',
        'currency': emp.currency,
        'salary': salary,
        'basic_salary': basic_salary,
        'housing_allowance': housing_allowance,
        'transport_allowance': transport_allowance,
        'phone_allowance': phone_allowance,
        'other_allowance_amt': other_allowance_amt,
        'has_salary_structure': has_salary_structure,
        # True when the structure exists but books the whole gross as basic
        # because no breakdown was captured — see SalaryStructure.known_basic.
        # `is_estimated` carries the same fact under the name the section
        # tables already render a badge from; these rows never pass through
        # _attach_gross_breakdown, so setting it only there would flag the
        # row everywhere except the tables people actually read.
        'components_estimated': _components_estimated,
        'is_estimated': _components_estimated,
        'estimated_reason': UNSPLIT_BASIC_NOTE if _components_estimated else '',
        'full_days': full_days,
        'half_days': half_days,
        'effective_work_days': round(effective_work_days, 1),
        'absent_days': absent_days,
        'late_days': late_days,
        'late_half_days': late_half_days,
        'paid_leave_days': paid_leave_days,
        'marked_paid_leave_days': marked_paid_leave_days,
        'not_employed_days': not_employed_days,
        'pro_rata_deduction': pro_rata_deduction,
        'missing_joining_date': missing_joining_date,
        'bridge_sunday_count': bridge_sunday_count,
        'annual_leave_days': annual_leave_days,
        'annual_leave_compensation': round(annual_leave_compensation, 2),
        'annual_leave_extra_deduction': round(annual_leave_extra_deduction, 2),
        'attendance_exempt': attendance_exempt,
        'attendance_exempt_reason': ('performance-based payroll — salary is not '
                                     'scaled by attendance' if attendance_exempt else ''),
        'total_deduction_days': round(total_deduction_days, 1),
        'daily_rate': round(daily_rate, 2),
        'deduction': round(deduction, 2),
        'base_payroll': round(base_payroll, 2),
        'incentives': round(incentives, 2),
        'reductions': round(reductions, 2),
        'commission': round(commission, 2),
        'net_payroll': round(net_payroll, 2),
    }


#: Why a displayed component split is not itemized fact. Two different
#: reasons, one badge ("estimated"), and the text travels on the row so the
#: six template sites that render the badge do not each carry their own copy
#: of an explanation that can drift from the code that earned it.
UNSPLIT_BASIC_NOTE = (
    'The whole gross is shown as Basic because no component breakdown was ever '
    'entered for this employee (the salary was set from the Employee Management '
    "grid). Enter the real split on the profile's Salary card."
)
REMOTE_SPLIT_NOTE = (
    'Remote employees have no formal salary structure on file \u2014 this is an '
    'estimated 40% Basic / 60% Other split, not itemized payroll data.'
)


def _attach_gross_breakdown(row, period_end):
    """Populate Basic/Housing/Transport/Phone/Other on a payroll row dict
    (Phase E5). In-house employees use their real approved SalaryStructure —
    the same source the individual Payslip page already draws from. Remote
    employees have no SalaryStructure model at all, so fall back to the same
    40/60 Basic/Other estimate already used for remote payslips elsewhere,
    and only when the row actually has a salary figure to split — flagged
    is_estimated so the template can mark it clearly as not itemized.
    Rows with neither (no approved in-house structure, or no salary concept
    at all — e.g. pure-commission Sales Performance rows) get
    has_salary_structure=False so the template shows a dash instead of a
    fabricated number.
    """
    emp = row.get('employee')
    salary = row.get('salary')
    if row.get('employee_type') == 'inhouse' and emp is not None:
        structure = get_effective_salary_structure(emp, period_end)
        if structure:
            row['basic_salary'] = float(structure.basic)
            row['housing_allowance'] = float(structure.housing)
            row['transport_allowance'] = float(structure.transport)
            # Phase E9 — phone folded into Other; see _get_inhouse_payroll_row.
            row['phone_allowance'] = 0.0
            row['other_allowance_amt'] = float(structure.other_allowance) + float(structure.phone)
            row['has_salary_structure'] = True
            # A structure whose components were never itemized (the whole gross
            # booked as basic by a grid salary edit) is displayed as it stands —
            # the figures do sum to the gross actually paid — but it is not
            # presented as itemized fact. Same badge the remote 40/60 estimate
            # uses, because it is the same claim: this split is not on file.
            row['is_estimated'] = bool(structure.components_estimated)
            row['estimated_reason'] = (
                UNSPLIT_BASIC_NOTE if structure.components_estimated else '')
        else:
            row['basic_salary'] = 0.0
            row['housing_allowance'] = 0.0
            row['transport_allowance'] = 0.0
            row['phone_allowance'] = 0.0
            row['other_allowance_amt'] = 0.0
            row['has_salary_structure'] = False
            row['is_estimated'] = False
            row['estimated_reason'] = ''
        return
    if salary:
        row['basic_salary'] = round(salary * 0.40, 2)
        row['housing_allowance'] = 0.0
        row['transport_allowance'] = 0.0
        row['phone_allowance'] = 0.0
        row['other_allowance_amt'] = round(salary * 0.60, 2)
        row['has_salary_structure'] = True
        row['is_estimated'] = True
        row['estimated_reason'] = REMOTE_SPLIT_NOTE
    else:
        row['basic_salary'] = 0.0
        row['housing_allowance'] = 0.0
        row['transport_allowance'] = 0.0
        row['phone_allowance'] = 0.0
        row['other_allowance_amt'] = 0.0
        row['has_salary_structure'] = False
        row['is_estimated'] = False
        row['estimated_reason'] = ''


# First payroll month in which a fixed-salary Sales person is paid commission
# on their sales on top of the salary (bhoopal, 13 Dec 2026).
FIXED_SALARY_COMMISSION_FROM = (2026, 12)


def fixed_salary_commission_applies(year, month):
    return (year, month) >= FIXED_SALARY_COMMISSION_FROM


def _engine_commission(emp, emp_type, year, month):
    """The commission on this person's approved statement (commission engine,
    Business Rules page), or None when there is none: then the count-based
    calculation stands. The statement already applies the pay-terms share
    and the target rule, so callers use it as the amount paid."""
    from .services_commission import approved_commission
    if emp_type == 'inhouse':
        return approved_commission(year, month, employee=emp)
    return approved_commission(year, month, remote_employee=emp)


def _commission_share(emp, year, month):
    """Share of the normal commission this person is paid this month, from
    their pay terms (switch, start/stop month, percentage)."""
    from .services_pay_terms import commission_share
    return commission_share(emp, year, month)


def _get_sales_payroll_row(emp, year, month, emp_type, banks, days_in_month=None, total_holidays=0, period_start=None, period_end=None):
    """Build a payroll data row for a sales employee (commission-only, no attendance deductions).
    Fixed salary employees get attendance-based salary instead of commission."""
    if emp_type == 'inhouse':
        submissions_qs = BankSubmission.objects.filter(employee=emp, year=year, month=month)
        adjustments = PayrollAdjustment.objects.filter(employee=emp, year=year, month=month)
    else:
        submissions_qs = BankSubmission.objects.filter(remote_employee=emp, year=year, month=month)
        adjustments = PayrollAdjustment.objects.filter(remote_employee=emp, year=year, month=month)

    emp_currency = emp.currency if hasattr(emp, 'currency') else 'AED'
    bank_counts = {s.bank_id: s.submission_count for s in submissions_qs}
    bank_counts_list = [bank_counts.get(b.id, 0) for b in banks]

    if emp_currency != 'AED':
        threshold, overflow_rate = _get_tier_settings(emp_currency)
        pairs = [(bank_counts.get(b.id, 0), b.charge_for_currency(emp_currency)) for b in banks]
        commission, _ = _calc_tiered_commission(pairs, threshold, overflow_rate)
    else:
        commission = sum(
            bank_counts.get(b.id, 0) * float(b.per_account_charge)
            for b in banks
        )
    _engine = _engine_commission(emp, emp_type, year, month)

    incentives = float(
        adjustments.filter(adjustment_type='incentive').aggregate(total=Sum('amount'))['total'] or 0
    )
    reductions = float(
        adjustments.filter(adjustment_type='reduction').aggregate(total=Sum('amount'))['total'] or 0
    )

    # display_type is based on location field (same logic as the Salary Setup page)
    if emp_type == 'inhouse':
        display_type = 'inhouse'
    else:
        display_type = 'inhouse' if (emp.location and emp.location.lower() == 'inhouse') else 'remote'

    # Fixed salary: attendance-based salary, bank counts kept for record only.
    # Present days are computed on-the-fly from raw records (a single punch / call
    # on a workday counts as Present) so the calculation reflects the *current*
    # fixed-salary rule even if stored summaries / attendance_status fields are
    # stale from before the toggle was flipped.
    if emp.is_fixed_salary:
        if days_in_month is None:
            days_in_month = calendar.monthrange(year, month)[1]
        salary = float(emp.salary) if emp.salary else 0.0
        daily_rate = salary / days_in_month if salary > 0 else 0.0
        total_working_days = days_in_month - total_holidays

        _ms = period_start or datetime.date(year, month, 1)
        _me = period_end or datetime.date(year, month, days_in_month)
        _approved_leave = approved_leave_dates(emp, emp_type, _ms, _me)
        if emp_type == 'inhouse':
            # Dates, not a count: the approved-leave subtraction below has to
            # know WHICH days were already credited, or a day that is both
            # punched and inside an approved leave span gets paid twice.
            _present_dates = set(AttendanceRecord.objects.filter(
                employee=emp, date__gte=_ms, date__lte=_me,
            ).filter(
                Q(first_in__isnull=False) | Q(is_work_from_home=True) | Q(is_paid_leave=True)
            ).values_list('date', flat=True))
            # A day marked by hand as a half day is credited as half. The
            # fixed-salary rule below ("any punch is a full day") is an
            # inference from the punch record; this is someone overriding it,
            # and left alone the marking would have paid the day in full.
            # Unioned in first so a marked day with no punch at all still
            # counts as half present rather than a full absence.
            _half_dates = set(AttendanceRecord.objects.filter(
                employee=emp, date__gte=_ms, date__lte=_me,
            ).filter(MANUAL_HALF_DAY_Q).values_list('date', flat=True))
            _present_dates |= _half_dates
            present_days = len(_present_dates) - (0.5 * len(_half_dates) if _half_dates else 0)
        else:
            # Dates for the same reason as the in-house branch above: a day
            # with call activity that also sits inside an approved leave span
            # must be credited once, not once as present and again as leave.
            call_records = RemoteCallRecord.objects.from_joining().filter(
                employee=emp, date__gte=_ms, date__lte=_me,
            ).only('date', 'answered_calls', 'total_talk_duration', 'manual_status')
            # Same rule as the in-house hand-marked half day above: the
            # fixed-salary "any connected call is a full day" is an inference,
            # and HR's mark overrides it. A marked absence is already out via
            # counts_as_worked. Approved leave outranks a half mark, which can
            # predate the approval: such a day is paid as leave below.
            _marked_half = {
                r.date for r in call_records
                if r.manual_status == RemoteCallRecord.MANUAL_HALF_DAY
            }
            _half_dates = _marked_half - _approved_leave
            _present_dates = {
                r.date for r in call_records if r.counts_as_worked
            } - (_marked_half & _approved_leave)
            present_days = len(_present_dates) - (0.5 * len(_half_dates) if _half_dates else 0)
        bridge_sunday_count = len(get_bridge_sunday_days(emp, _ms, _me))

        # An APPROVED leave request must land exactly where an admin-marked
        # paid-leave day lands: not deducted. `present_days` above already
        # honours the is_paid_leave flag, but nothing here consulted
        # LeaveRequest, so the very same approval was honoured for an
        # attendance-paid employee (see _get_inhouse_payroll_row) and charged
        # as an absence for a fixed-salary one. Same approval, two answers,
        # decided by a checkbox on the employee record.
        #
        # `approved_leave_dates` already drops Sundays and public holidays —
        # they are non-working and were never going to be lost. Subtracting
        # `_present_dates` drops days that were ALSO punched, so no day is
        # credited twice.
        paid_leave_days_honoured = float(len(_approved_leave - _present_dates))
        # Half-day leave: half a day of credit for each such date not already
        # a FULL present day (a hand-marked half day is only half present).
        _full_present = _present_dates - _half_dates
        paid_leave_days_honoured += 0.5 * len(
            half_day_leave_dates(emp, emp_type, _ms, _me)
            - _full_present - _approved_leave)
        # Calendar-marked paid leave is ALREADY inside `_present_dates` on this
        # path — the present_days query counts is_paid_leave as present. So it is
        # reported, never subtracted again.
        marked_paid_leave_days = float(len(
            marked_paid_leave_dates(emp, emp_type, _ms, _me)))

        # Same rule as the in-house path: days outside the employment window are
        # neither present nor absent. They come off `total_working_days` so they
        # cannot fall into the absence figure, and are charged separately as
        # pro-rata over every calendar day.
        _unemployed = not_employed_dates(emp, _ms, _me)
        _unemployed_workdays = len({
            d for d in _unemployed
            if d.weekday() != 6 and d not in set(Holiday.objects.filter(
                date__gte=_ms, date__lte=_me).values_list('date', flat=True))
        })
        not_employed_days = float(len(_unemployed))
        pro_rata_deduction = round(daily_rate * not_employed_days, 2)
        missing_joining_date = getattr(emp, 'joining_date', None) is None

        absent_days = max(
            0, total_working_days - _unemployed_workdays - present_days
            - paid_leave_days_honoured
        ) + bridge_sunday_count
        deduction = daily_rate * absent_days + pro_rata_deduction
        base_salary = round(salary - deduction, 2)
        al_compensation, al_days, al_extra_deduction = _sales_annual_leave_compensation(
            emp, emp_type, year, month, _ms, _me, daily_rate, _unemployed
        )
        # A fixed-salary person who makes a sale earns that month's commission
        # on top, worked out the same way as for salespeople (bhoopal, 13 Dec
        # 2026), from FIXED_SALARY_COMMISSION_FROM. Before that the counts
        # were kept for record only, and months already paid keep that.
        # Only for someone eligible on their pay terms: sales operations
        # coordinators and analysts are not, until switched on.
        commission_paid = (round(commission * _commission_share(emp, year, month), 2)
                           if fixed_salary_commission_applies(year, month) else 0.0)
        if _engine is not None:
            commission_paid = _engine
        net_payroll = round(base_salary + al_compensation - al_extra_deduction + incentives
                            + commission_paid - reductions, 2)

        return {
            'employee': emp,
            'employee_type': emp_type,
            'display_type': display_type,
            'currency': emp.currency,
            'is_fixed_salary': True,
            'fixed_commission_paid': commission_paid > 0,
            # What was actually added to pay (after the pay-terms percentage).
            'fixed_commission_amount': commission_paid,
            'commission_earned': round(commission, 2),
            'salary': round(salary, 2),
            'daily_rate': round(daily_rate, 2),
            'absent_days': absent_days,
            # Reported so the Paid Leave column can show it. This is money that
            # was NEVER DEDUCTED, not money added on top — see the comment on
            # _paid_leave_value in the dashboard view. Reporting 0 here is what
            # made the column look like paid leave was being ignored even in
            # the paths that honoured it.
            'paid_leave_days': paid_leave_days_honoured,
            'marked_paid_leave_days': marked_paid_leave_days,
            'not_employed_days': not_employed_days,
            'pro_rata_deduction': pro_rata_deduction,
            'missing_joining_date': missing_joining_date,
            'total_working_days': total_working_days,
            'present_days': present_days,
            'bridge_sunday_count': bridge_sunday_count,
            'deduction': round(deduction, 2),
            'annual_leave_compensation': al_compensation,
            'annual_leave_extra_deduction': al_extra_deduction,
            'annual_leave_days': al_days,
            'base_salary': base_salary,
            'bank_counts_list': bank_counts_list,
            # From Dec 2026 this is paid (in net_payroll); before, it was the
            # record-only figure the column always showed.
            'commission': round(commission, 2),
            'incentives': round(incentives, 2),
            'reductions': round(reductions, 2),
            'net_payroll': net_payroll,
        }

    # Attendance-based: salary scales with actual attendance, plus any commission.
    # In-house: any punch-in counts as present (half-day detection lives in the
    # report layer). Remote: present/half/absent are computed on-the-fly from
    # raw talk-time, mirroring the calendar view logic: special period thresholds
    # are applied per-day when an active SpecialShiftPeriod covers that date,
    # otherwise the defaults (weekday 45/90, friday 30/60, saturday 21/45) are
    # used. The stored RemoteCallRecord.attendance_status is NOT consulted because
    # it can be stale: if the employee was ever toggled to is_fixed_salary, every
    # record was saved with status 'present'/'absent' only (no 'half_day'), and
    # toggling back doesn't re-trigger save(). Computing inline is also independent
    # of the is_fixed_salary flag, which is the right behavior for an
    # attendance-based payroll. A 'half_day' counts as 0.5 of a worked day.
    # Sundays + custom holidays are excluded from both the count and the
    # working-day denominator.
    if getattr(emp, 'payroll_type', 'attendance') == 'attendance' and emp.salary:
        if emp_type == 'remote' and (year, month) >= SALES_PERFORMANCE_V2_START:
            _ms = period_start or datetime.date(year, month, 1)
            _me = period_end or datetime.date(year, month, calendar.monthrange(year, month)[1])
            _days = days_in_month if days_in_month is not None else (_me - _ms).days + 1
            v2 = _get_sales_performance_test_row(emp, _ms, _me, _days, total_holidays, year=year, month=month)
            base_salary = v2['net_payroll_test']
            deduction = round(v2['salary'] - base_salary, 2)
            # Commission is earned only on accounts achieved ABOVE the target,
            # and only once the target is met — the first `threshold` accounts
            # are what buys the full salary under the target override, so
            # paying the tiered rate on them too would pay for them twice.
            # `commission` therefore carries the amount actually paid, and the
            # full tiered figure is kept separately as `commission_earned` for
            # display, so the dashboard, payslip and paid snapshot cannot
            # disagree about what the employee received.
            commission_paid = v2['overflow_commission']
            if _engine is not None:
                commission_paid = _engine
            net_payroll = round(base_salary + commission_paid + incentives - reductions, 2)
            return {
                'employee': emp,
                'employee_type': emp_type,
                'display_type': display_type,
                'currency': emp.currency,
                'is_fixed_salary': False,
                'is_attendance_based': True,
                'payroll_method': 'v2',
                'salary': v2['salary'],
                'daily_rate': v2['daily_rate'],
                'present_days': v2['full_days'],
                'half_days': v2['half_days'],
                'proportional_days': v2['proportional_days'],
                'non_working_days': v2['non_working_days'],
                'new_joiner_days': v2['new_joiner_days'],
                'grace_denials': v2['grace_denials'],
                'target_achieved': v2['target_achieved'],
                'total_submissions': v2['total_submissions'],
                'overflow_accounts': v2['overflow_accounts'],
                'target_detail': v2.get('target_detail'),
                'variable_basis': v2.get('variable_basis'),
                'absent_days': v2['leave_days'],
                'deduction': deduction,
                'annual_leave_compensation': 0.0,
                'annual_leave_days': 0,
                'base_salary': base_salary,
                'bank_counts_list': bank_counts_list,
                'commission': round(commission_paid, 2),
                'commission_earned': round(commission, 2),
                'incentives': round(incentives, 2),
                'reductions': round(reductions, 2),
                'net_payroll': net_payroll,
            }
        if days_in_month is None:
            days_in_month = calendar.monthrange(year, month)[1]
        salary = float(emp.salary)
        daily_rate = salary / days_in_month if salary > 0 else 0.0
        total_working_days = days_in_month - total_holidays

        _ms = period_start or datetime.date(year, month, 1)
        _me = period_end or datetime.date(year, month, days_in_month)
        bridge_sunday_count = len(get_bridge_sunday_days(emp, _ms, _me))
        _approved_leave = approved_leave_dates(emp, emp_type, _ms, _me)
        if emp_type == 'inhouse':
            _recs = AttendanceRecord.objects.filter(
                employee=emp, date__gte=_ms, date__lte=_me,
            )
            # Hand-marked half days are counted as half below via
            # effective_present, and are kept out of present_days so the same
            # day is not also credited in full for having a punch on it.
            _half_dates = set(_recs.filter(MANUAL_HALF_DAY_Q)
                              .values_list('date', flat=True))
            _present_dates = set(_recs.filter(
                Q(first_in__isnull=False) | Q(is_work_from_home=True)
            ).exclude(MANUAL_HALF_DAY_Q).values_list('date', flat=True))
            half_days = len(_half_dates)
            present_days = len(_present_dates)
            _credited_dates = _present_dates | _half_dates
            _full_dates = _present_dates
        else:
            holiday_dates = set(
                Holiday.objects.filter(
                    date__gte=_ms, date__lte=_me
                ).values_list('date', flat=True)
            )
            call_records = RemoteCallRecord.objects.from_joining().filter(
                employee=emp, date__gte=_ms, date__lte=_me,
            ).only('date', 'total_talk_duration', 'manual_status')
            special_periods = get_active_special_periods_for_month(_ms, _me)
            present_days = 0
            half_days = 0
            _credited_dates = set()
            _full_dates = set()
            for r in call_records:
                wd = r.date.weekday()
                if wd == 6 or r.date in holiday_dates:
                    continue
                # A day HR marked by hand is not scored from talk time at all.
                # Approved leave outranks a half mark, which can predate the
                # approval: such a day is paid as leave below.
                if r.manual_status:
                    if r.date not in _approved_leave:
                        if r.manual_status == RemoteCallRecord.MANUAL_PRESENT:
                            present_days += 1
                            _credited_dates.add(r.date)
                            _full_dates.add(r.date)
                        elif r.manual_status == RemoteCallRecord.MANUAL_HALF_DAY:
                            half_days += 1
                            _credited_dates.add(r.date)
                    continue
                if not r.total_talk_duration:
                    continue
                minutes = r.total_talk_duration.total_seconds() / 60
                # Apply special period thresholds when one covers this day,
                # falling back to defaults — mirrors the calendar view logic.
                active_period = next(
                    (p for p in special_periods if p.start_date <= r.date <= p.end_date),
                    None,
                ) if special_periods else None
                period_thresholds = get_remote_thresholds_from_period(active_period) if active_period else None
                t = period_thresholds or {}
                if wd == 5:
                    half_min, present_min = t.get('saturday', RemoteCallRecord.DEFAULT_THRESHOLDS['saturday'])
                elif wd == 4:
                    half_min, present_min = t.get('friday', RemoteCallRecord.DEFAULT_THRESHOLDS['friday'])
                else:
                    half_min, present_min = t.get('weekday', RemoteCallRecord.DEFAULT_THRESHOLDS['weekday'])
                if minutes >= present_min:
                    present_days += 1
                    _credited_dates.add(r.date)
                    _full_dates.add(r.date)
                elif minutes >= half_min:
                    half_days += 1
                    _credited_dates.add(r.date)

        al_compensation, al_days, al_extra_deduction = _sales_annual_leave_compensation(
            emp, emp_type, year, month, _ms, _me, daily_rate,
            not_employed_dates(emp, _ms, _me)
        )
        # APPROVED LEAVE IS PAID LEAVE HERE TOO.
        # This branch used to derive absence purely from attendance, so an
        # approved sick or casual leave counted as a day absent and was
        # deducted — while the same approval on an Admin employee was paid in
        # full. Same approval, two answers, decided by which section the
        # person happened to sit in.
        #
        # Subtracting the days already credited by attendance is the same rule
        # the fixed-salary branch applies: a day that was both worked and
        # inside an approved leave span is one day, and crediting it twice
        # would cancel an unrelated absence somewhere else in the month.
        paid_leave_days_honoured = float(len(_approved_leave - _credited_dates))
        # Half-day leave: half a day of credit for each such date that was not
        # already a FULL day — tops a worked half up to a full day, and leaves
        # an unworked one at half.
        _half_leave = half_day_leave_dates(emp, emp_type, _ms, _me)
        paid_leave_days_honoured += 0.5 * len(_half_leave - _full_dates - _approved_leave)
        # Deliberately NOT added to _approved_leave: half a day of leave in a
        # month with no attendance at all must not unlock the whole month's
        # Sundays and holidays (the guard below).
        effective_present = present_days + (half_days * 0.5)
        if effective_present == 0 and al_compensation == 0 and not _approved_leave:
            # No attendance, no paid leave of any kind: deduct the entire
            # calendar month (Sundays and holidays included) so net salary is
            # zero rather than paying the non-working-day portion of the rate.
            absent_days = float(days_in_month)
        else:
            absent_days = max(
                0,
                total_working_days - effective_present - paid_leave_days_honoured
            ) + bridge_sunday_count
        deduction = daily_rate * absent_days
        base_salary = round(salary - deduction, 2)
        net_payroll = round(base_salary + al_compensation - al_extra_deduction + incentives - reductions, 2)

        return {
            'employee': emp,
            'employee_type': emp_type,
            'display_type': display_type,
            'currency': emp.currency,
            'is_fixed_salary': False,
            'is_attendance_based': True,
            'salary': round(salary, 2),
            'daily_rate': round(daily_rate, 2),
            'present_days': present_days,
            'half_days': half_days,
            'absent_days': round(absent_days, 1),
            'paid_leave_days': paid_leave_days_honoured,
            'deduction': round(deduction, 2),
            'annual_leave_compensation': al_compensation,
            'annual_leave_extra_deduction': al_extra_deduction,
            'annual_leave_days': al_days,
            'base_salary': base_salary,
            'bank_counts_list': bank_counts_list,
            # Salaried sales employees earn commission only on accounts above
            # target. This path has no target model at all — it is the
            # pre-July-2026 remote calculation and the AED in-house one — so
            # nothing can be above it. net_payroll here never included
            # commission and still doesn't; reporting 0 rather than the
            # notional tiered figure is what stops the payslip listing
            # commission as earnings and then cancelling it inside
            # `total_deductions = total_earnings - net_salary`.
            'commission': 0.0,
            'commission_earned': round(commission, 2),
            'incentives': round(incentives, 2),
            'reductions': round(reductions, 2),
            'net_payroll': net_payroll,
        }

    if _engine is not None:
        commission = _engine
    net_payroll = commission + incentives - reductions
    return {
        'employee': emp,
        'employee_type': emp_type,
        'display_type': display_type,
        'is_fixed_salary': False,
        'currency': emp.currency,
        'bank_counts_list': bank_counts_list,
        # No salary, so there is no target override buying the first accounts:
        # the whole tiered figure is earned and paid.
        'commission': round(commission, 2),
        'commission_earned': round(commission, 2),
        'incentives': round(incentives, 2),
        'reductions': round(reductions, 2),
        'net_payroll': round(net_payroll, 2),
    }


def _get_sales_performance_test_row(emp, period_start, period_end, days_in_period, total_holidays, year=None, month=None):
    """EXPERIMENTAL — "Method 2" daily pay for remote Sales:Performance employees.
    Not used anywhere outside the payroll dashboard's 'Sales: Performance Test' section.

    Implements a per-day regime + grace-day gate model:

      DAILY_WAGE = ROUND(salary / days_in_period)   # days_in_period = total
                   calendar days in the pay period (Sundays/holidays included)
      HALF_DAY_PAY = ROUND(DAILY_WAGE / 2)

    Regime routing (Step 0 of the spec):
      - Friday/Saturday -> FRIDAY_SATURDAY regime (always, overrides everything else)
      - Monday-Thursday, the day falls within a rolling 30-day window starting
        on the employee's `joining_date` (day 0 through day 29 inclusive) ->
        NEW_JOINER_MONTH_1 regime. A calendar-month window would shortchange
        someone who joins near month-end (e.g. the 29th) to just a couple of
        lenient days.
      - Monday-Thursday otherwise -> STANDARD regime
    Sundays and custom holidays are outside all regimes and paid at the full
    daily wage, same as the live payroll sections, so the two figures stay
    comparable — except when the day falls inside an AnnualLeave span, in
    which case it's paid at the leave's own salary_percentage instead (0%
    for unpaid leave), matching the in-house annual_leave_extra_deduction
    behavior.

    FRIDAY_SATURDAY regime — binary, no half/proportional zone:
      <30 min talktime  -> absent (0 pay)
      >=30 min talktime -> full day (100% of daily wage)

    NEW_JOINER_MONTH_1 regime (Mon-Thu only, no grace band):
      <45 min           -> absent (0 pay)
      45-59 min (incl.)  -> half day (50% of daily wage)
      >=60 min           -> full day (100% of daily wage)

    STANDARD regime (Mon-Thu, Month 2+):
      <45 min             -> absent (0 pay)
      45-54 min (incl.)   -> half day (50% of daily wage)
      55-89 min (incl.)   -> grace-band: subject to the three gates below
      >=90 min             -> full day (100% of daily wage)

    Grace-band (55-89 min) gates, checked in order — any failure downgrades
    the day to a half day instead of prorata pay, and does not consume a
    grace slot:
      1. Monthly cap: employee has already used 7 grace days in this
         calendar month
      2. Weekly cap: employee has already used 2 grace days in this
         Mon-Sun work-week
      3. Consecutive cap: the employee's last 2 STANDARD-regime workdays
         were both grace/prorata days
    If all three gates pass: PRORATA pay = ROUND((minutes/90) * daily_wage),
    and the monthly/weekly/consecutive counters all increment. The
    consecutive-day counter resets to 0 on any STANDARD full/half/absent day,
    and is left untouched by Friday/Saturday and NEW_JOINER_MONTH_1 days.

    DATA LIMITATION: the source spec expects per-call records (call_id,
    called_number, duration_seconds, is_internal, crm_disposition_entered)
    to derive a filtered "TVM" (total valid minutes) before classification —
    excluding short calls, internal calls, calls beyond 1 re-dial per number,
    and calls missing CRM disposition. This system only stores daily
    aggregates (`RemoteCallRecord.total_talk_duration`), not individual call
    legs, so that filtering step cannot be reproduced here: TVM is taken
    directly from the stored total talk duration, same as it was in the
    original Method 2. Likewise, there is no stored per-day incentive field,
    so the spec's incentive step is not modeled (always 0).

    TARGET OVERRIDE (foreign-currency employees only): if the employee's total
    BankSubmission count across all banks for `year`/`month` reaches their
    currency's CommissionTierSettings threshold (4 by default),
    they've hit the account target and are paid full salary for the period
    regardless of attendance — the day-by-day breakdown is still computed and
    returned for informational purposes, but net_payroll_test is overridden
    to the full salary amount.
    """
    STANDARD_FULL_DAY_THRESHOLD = 90

    salary = float(emp.salary) if emp.salary else 0.0
    # Kept at full decimal precision (not rounded to a whole rupee) so a day's
    # pay never drifts from salary / days_in_period — rounding only happens
    # once, on the final total below.
    daily_wage = (salary / days_in_period) if (salary > 0 and days_in_period) else 0
    half_day_pay = daily_wage / 2

    holiday_dates = set(
        Holiday.objects.filter(date__gte=period_start, date__lte=period_end)
        .values_list('date', flat=True)
    )
    # Day classification (regime + full/half/proportional/leave) lives in
    # attendance.views.utils.compute_sales_performance_v2_days, shared with
    # the calendar/report/portal views so pay and displayed attendance status
    # never drift apart.
    result = compute_sales_performance_v2_days(emp, period_start, period_end, holiday_dates)

    # Sundays/holidays are only paid for days the employee was actually
    # employed — otherwise they weren't on payroll yet (or any more) and the
    # day shouldn't be compensated, mirroring how weekdays outside the
    # employment window already fall through to unpaid 'leave'.
    #
    # This guarded on joining_date alone until a leaver was paid for the
    # Sunday and the public holiday that fell after her last day: a weekday
    # after leaving has no call record and scores 'leave' (0 pay) on its own,
    # so the asymmetry was invisible on every day except a non-working one.
    # employment_window() is the same helper the fixed-salary path uses, and
    # keeps the "blank joining_date pays the whole period" rule identical.
    _employed = employment_window(emp, period_start, period_end)

    total_pay = 0.0
    for day, info in result['days'].items():
        regime = info['regime']
        classification = info['classification']
        tvm = info['tvm']
        if regime == 'paid_leave':
            # Approved leave: paid in full, the same as on every other path —
            # but only for days the employee was actually on payroll, matching
            # the non-working-day guard below.
            if _employed and _employed[0] <= day <= _employed[1]:
                total_pay += daily_wage
        elif regime == 'non_working':
            if _employed and _employed[0] <= day <= _employed[1]:
                al_pct = info.get('annual_leave_salary_pct')
                if al_pct is not None:
                    # Sunday/holiday inside an AnnualLeave span: follow the
                    # leave's own pay rate instead of the normal full wage —
                    # otherwise an unpaid leave still pays its Sundays in full.
                    total_pay += daily_wage * al_pct / 100.0
                else:
                    total_pay += daily_wage
        elif regime == 'friday_saturday':
            # 'half' only arises here from HR's hand mark — the regime itself
            # is all-or-nothing.
            if classification == 'full':
                total_pay += daily_wage
            elif classification == 'half':
                total_pay += half_day_pay
        elif regime == 'half_leave' and not (
                _employed and _employed[0] <= day <= _employed[1]):
            # A half-day leave outside the employment window pays nothing,
            # same guard as the paid_leave branch above.
            pass
        elif regime in ('new_joiner', 'half_leave'):
            # half_leave: an approved half-day leave — 'full' when the other
            # half was worked, 'half' (the leave's half) when it was not.
            if classification == 'full':
                total_pay += daily_wage
            elif classification == 'half':
                total_pay += half_day_pay
        else:  # standard
            if classification == 'full':
                total_pay += daily_wage
            elif classification == 'proportional':
                total_pay += (tvm / STANDARD_FULL_DAY_THRESHOLD) * daily_wage
            elif classification == 'half':
                total_pay += half_day_pay

    # Target override: foreign-currency employees (INR, NPR, ...) who hit their
    # currency's account target for the month get full salary regardless of attendance.
    #
    # The target itself buys the full salary, so the first `threshold` accounts
    # earn no commission on top — their value is already the salary the employee
    # keeps despite attendance. Commission is earned only on what is achieved
    # ABOVE the target, at the flat overflow rate, and only once the target is
    # met at all. `overflow_commission` is what the payroll row adds to net pay;
    # it is NOT folded into net_payroll_test, which stays the pure Method 2
    # attendance figure the caller subtracts from salary to derive a deduction.
    target_achieved = False
    total_submissions = 0
    overflow_accounts = 0
    overflow_commission = 0.0
    target_detail = None
    if (emp.currency != 'AED' and year is not None and month is not None
            and services_target_ramp.applies(year, month)):
        # New-joiner target rule (bhoopal, 6 Dec 2026): the target depends on
        # month of service and counts bank APPROVALS. See
        # services_target_ramp.py for the rule itself.
        _threshold, _overflow_rate = _get_tier_settings(emp.currency)
        _plan = services_target_ramp.plan_for(year, month)
        if _plan.extra_account_rate is not None:
            _overflow_rate = _plan.extra_account_rate
        _res = services_target_ramp.result_for(emp, year, month, _plan)
        # 4 missed months in a row (bhoopal, 13 Dec 2026): no salary, no
        # attendance pay, a flat rate per approved case. services_target_watch.
        from . import services_target_watch as _watch
        if _res.service_month != 0 and _watch.on_variable(emp, year, month):
            _rate = _watch.variable_rate(emp.currency, year, month)
            variable_basis = {
                'cases': _res.approvals,
                'rate': float(_rate) if _rate is not None else None,
                'note': ('4 missed months in a row: variable pay, %s %s per approved case'
                         % (emp.currency, '{:,.2f}'.format(_rate)) if _rate is not None else
                         '4 missed months in a row: variable pay, but no exchange rate to '
                         'convert INR 3,000 into %s for this month' % emp.currency),
            }
            target_detail = _res.as_dict()
            target_detail['variable_basis'] = variable_basis
            total_submissions = _res.submissions
            total_pay = 0.0
            overflow_accounts = _res.approvals
            overflow_commission = float(_res.approvals * _rate) if _rate is not None else 0.0
            _res = None
        if _res is not None:
            target_detail = _res.as_dict()
            total_submissions = _res.submissions
            if _res.achieved:
                target_achieved = True
                total_pay = salary
                overflow_accounts = _res.extra_accounts
                overflow_commission = float(overflow_accounts * _overflow_rate)
    elif emp.currency != 'AED' and year is not None and month is not None:
        threshold, _overflow_rate = _get_tier_settings(emp.currency)
        total_submissions = BankSubmission.objects.filter(
            remote_employee=emp, year=year, month=month,
        ).aggregate(total=Sum('submission_count'))['total'] or 0
        if total_submissions >= threshold:
            target_achieved = True
            total_pay = salary
            overflow_accounts = total_submissions - threshold
            overflow_commission = float(overflow_accounts * _overflow_rate)

    return {
        'employee': emp,
        'employee_type': 'remote',
        'currency': emp.currency,
        'salary': round(salary, 2),
        'daily_rate': round(daily_wage, 2),
        'leave_days': result['leave_days'],
        'paid_leave_days': result['paid_leave_days'],
        'half_days': result['half_days'],
        'proportional_days': result['proportional_days'],
        'full_days': result['full_days'],
        'non_working_days': result['non_working_days'],
        'new_joiner_days': result['new_joiner_days'],
        'grace_denials': result['grace_denials'],
        'target_achieved': target_achieved,
        'total_submissions': total_submissions,
        'overflow_accounts': overflow_accounts,
        'overflow_commission': round(overflow_commission, 2),
        'target_detail': target_detail,
        'variable_basis': (target_detail or {}).get('variable_basis'),
        'net_payroll_test': round(total_pay, 2),
    }


def _build_deduction_recovery_map():
    """Per-employee open-carryover-chain map, used to decide whether a past
    DeductionEntry has actually been recovered or is still tangled up in an
    unresolved carryover chain.

    A month M going into carryover means that month's payroll came out
    negative. That debt is proven "resolved" once month M+1 has actually
    been marked paid *and* did not itself spawn a new carryover row (if it
    had gone negative too, a "from M+1" row would exist). So for each
    employee we look at their most recent carryover month, and check whether
    the following month has been marked paid — if so, the debt was cleanly
    absorbed there (it can't be in the open set, since we already took the
    max). If that following month hasn't been processed yet, the balance is
    still open and pending.

    Returns {(emp_type, emp_id): (is_open, chain_start_idx)} — chain_start_idx
    is the earliest month (as year*12+(month-1)) in the unbroken run of
    negative months ending at the open balance, only meaningful when is_open.
    """
    from_idxs_by_emp = _defaultdict(set)
    for co in DeductionCarryover.objects.filter(is_skipped=False):
        key = ('inhouse', co.employee_id) if co.employee_id else ('remote', co.remote_employee_id)
        from_idxs_by_emp[key].add(co.from_year * 12 + (co.from_month - 1))

    paid_idx_by_emp = _defaultdict(set)
    for pr in PaidSalaryRecord.objects.all():
        key = ('inhouse', pr.employee_id) if pr.employee_id else ('remote', pr.remote_employee_id)
        paid_idx_by_emp[key].add(pr.year * 12 + (pr.month - 1))

    recovery_map = {}
    for key, idx_set in from_idxs_by_emp.items():
        max_from = max(idx_set)
        next_idx = max_from + 1
        if next_idx in paid_idx_by_emp.get(key, set()):
            recovery_map[key] = (False, None)
            continue
        chain_start = max_from
        while (chain_start - 1) in idx_set:
            chain_start -= 1
        recovery_map[key] = (True, chain_start)
    return recovery_map


def _entry_is_recovered(entry_end_idx, key, recovery_map, today_idx):
    """True if a DeductionEntry (identified by its last installment month
    index and (emp_type, emp_id) key) has been fully recovered."""
    if entry_end_idx >= today_idx:
        return False
    is_open, chain_start = recovery_map.get(key, (False, None))
    if is_open and entry_end_idx >= chain_start:
        return False
    return True


def _build_section_totals(rows):
    """Sum net, incentives, reductions, commission across a list of payroll rows."""
    return (
        round(sum(r['net_payroll'] for r in rows), 2),
        round(sum(r['incentives'] for r in rows), 2),
        round(sum(r['reductions'] for r in rows), 2),
        round(sum(r.get('commission', 0) for r in rows), 2),
    )


# ============================================
# Freeze / Snapshot Helpers
# ============================================

def _serialize_payroll_context(ctx):
    """Convert a computed payroll context dict into a JSON-serialisable snapshot.
    Replaces Employee/RemoteEmployee model objects with flat primitive fields so
    the snapshot can be stored in FrozenPayrollMonth.snapshot (JSONField).
    """
    def _emp_fields(emp):
        return {
            'employee_id': emp.id,
            'employee_name': emp.name,
            'employee_designation': getattr(emp, 'designation', None),
            'employee_location': getattr(emp, 'location', '') or '',
            'employee_department': getattr(emp, 'department', '') or '',
            'employee_currency': getattr(emp, 'currency', 'AED'),
            'employee_is_fixed_salary': getattr(emp, 'is_fixed_salary', False),
        }

    def _ser_rows(rows):
        result = []
        for row in rows:
            d = {}
            for k, v in row.items():
                if k == 'employee':
                    d.update(_emp_fields(v))
                else:
                    d[k] = v
            result.append(d)
        return result

    banks = ctx.get('banks', [])
    return {
        'meta': {
            'total_holidays': ctx.get('total_holidays', 0),
            'inr_exchange_rate': ctx.get('inr_exchange_rate'),
        },
        'admin_data': _ser_rows(ctx.get('admin_data', [])),
        'total_admin': ctx.get('total_admin', 0),
        'admin_incentives_total': ctx.get('admin_incentives_total', 0),
        'admin_reductions_total': ctx.get('admin_reductions_total', 0),
        'admin_commission_data': _ser_rows(ctx.get('admin_commission_data', [])),
        'total_admin_commission': ctx.get('total_admin_commission', 0),
        'banks': [
            {
                'id': b.id, 'name': b.name,
                'per_account_charge': float(b.per_account_charge),
                'inr_per_account_charge': float(b.inr_per_account_charge) if b.inr_per_account_charge else None,
            }
            for b in banks
        ],
        'all_sales_data': _ser_rows(ctx.get('all_sales_data', [])),
        'total_sales_inhouse': ctx.get('total_sales_inhouse', 0),
        'total_remote': ctx.get('total_remote', 0),
        'total_sales': ctx.get('total_sales', 0),
        'total_sales_aed': ctx.get('total_sales_aed', 0),
        'total_sales_inr': ctx.get('total_sales_inr', 0),
        'total_sales_commission_aed': ctx.get('total_sales_commission_aed', 0),
        'total_sales_commission_inr': ctx.get('total_sales_commission_inr', 0),
        'sales_incentives_total': ctx.get('sales_incentives_total', 0),
        'sales_reductions_total': ctx.get('sales_reductions_total', 0),
        'total_sales_all_aed': ctx.get('total_sales_all_aed', 0),
        'section3_rows': _ser_rows(ctx.get('section3_rows', [])),
        's3_total_ded': ctx.get('s3_total_ded', 0),
        's3_total_add': ctx.get('s3_total_add', 0),
        's3_net': ctx.get('s3_net', 0),
        's3_total_ded_aed': ctx.get('s3_total_ded_aed', 0),
        's3_total_ded_inr': ctx.get('s3_total_ded_inr', 0),
        's3_total_add_aed': ctx.get('s3_total_add_aed', 0),
        's3_total_add_inr': ctx.get('s3_total_add_inr', 0),
        's3_net_aed': ctx.get('s3_net_aed', 0),
        's3_net_inr': ctx.get('s3_net_inr', 0),
        'final_rows': _ser_rows(ctx.get('final_rows', [])),
        'final_total': ctx.get('final_total', 0),
        'final_total_aed': ctx.get('final_total_aed', 0),
        'final_total_inr': ctx.get('final_total_inr', 0),
        'final_total_combined_aed': ctx.get('final_total_combined_aed', 0),
        'grand_total': ctx.get('grand_total', 0),
        'grand_total_aed': ctx.get('grand_total_aed', 0),
        'grand_total_inr': ctx.get('grand_total_inr', 0),
    }


def _row_to_ns(d):
    """Wrap a serialised row dict in SimpleNamespace so Django template dot-access works."""
    emp = SimpleNamespace(
        id=d.get('employee_id'),
        name=d.get('employee_name', ''),
        designation=d.get('employee_designation'),
        location=d.get('employee_location', ''),
        department=d.get('employee_department', ''),
        currency=d.get('employee_currency', 'AED'),
        is_fixed_salary=d.get('employee_is_fixed_salary', False),
    )
    ns = SimpleNamespace(**{k: v for k, v in d.items()})
    ns.employee = emp
    return ns


# ============================================
# Freeze / Unfreeze Payroll Month
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def freeze_payroll(request):
    """Compute and store an immutable snapshot of payroll for the given month."""
    try:
        data = json.loads(request.body)
        year = int(data['year'])
        month = int(data['month'])
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid request'}, status=400)

    if FrozenPayrollMonth.objects.filter(year=year, month=month).exists():
        return JsonResponse({'success': False, 'error': 'This month is already frozen.'}, status=400)

    # Run the full payroll calculation inline (mirrors payroll_dashboard logic).
    _, days_in_month = calendar.monthrange(year, month)
    month_start = datetime.date(year, month, 1)
    month_end = datetime.date(year, month, days_in_month)
    total_holidays = _count_holidays(year, month, days_in_month)
    banks = list(Bank.objects.filter(is_active=True).order_by('name'))

    admin_employees = list(Employee.objects.filter(department='Admin', is_active=True).order_by('name'))
    admin_data = [
        _get_inhouse_payroll_row(emp, year, month, month_start, month_end, total_holidays)
        for emp in admin_employees
    ]
    total_admin, admin_incentives_total, admin_reductions_total, _ = _build_section_totals(admin_data)

    admin_commission_data = []
    for emp in admin_employees:
        submissions_qs = BankSubmission.objects.filter(employee=emp, year=year, month=month)
        bank_counts = {s.bank_id: s.submission_count for s in submissions_qs}
        bank_counts_list = [bank_counts.get(b.id, 0) for b in banks]
        commission = _get_commission(year, month, employee=emp, currency=emp.currency)
        admin_commission_data.append({
            'employee': emp,
            'employee_type': 'inhouse',
            'currency': emp.currency,
            'bank_counts_list': bank_counts_list,
            'commission': round(commission, 2),
        })
    total_admin_commission = round(sum(r['commission'] for r in admin_commission_data), 2)

    sales_inhouse_employees = Employee.objects.filter(department='Sales', is_active=True).order_by('name')
    sales_inhouse_data = [
        _get_sales_payroll_row(emp, year, month, 'inhouse', banks, days_in_month, total_holidays)
        for emp in sales_inhouse_employees
    ]
    total_sales_inhouse, _, _, _ = _build_section_totals(sales_inhouse_data)

    all_inhouse_tcr_ids = set(
        Employee.objects.filter(is_active=True).exclude(tcr_id='').values_list('tcr_id', flat=True)
    )
    remote_employees = RemoteEmployee.objects.filter(is_active=True).order_by('name')
    if all_inhouse_tcr_ids:
        remote_employees = remote_employees.exclude(tcr_id__in=all_inhouse_tcr_ids)
    remote_data = [
        _get_sales_payroll_row(emp, year, month, 'remote', banks, days_in_month, total_holidays)
        for emp in remote_employees
    ]
    total_remote, _, _, _ = _build_section_totals(remote_data)

    def _has_base_salary(r):
        return r.get('is_fixed_salary') or r.get('is_attendance_based')

    all_sales_data = sorted(
        sales_inhouse_data + remote_data,
        key=lambda r: (0 if _has_base_salary(r) else 1, r['employee'].name.lower())
    )
    all_sales_rows = sales_inhouse_data + remote_data
    total_sales, sales_incentives_total, sales_reductions_total, _ = _build_section_totals(all_sales_rows)
    total_sales_aed = round(sum(r['net_payroll'] for r in all_sales_rows if r.get('currency', 'AED') == 'AED'), 2)
    total_sales_inr = round(sum(r['net_payroll'] for r in all_sales_rows if r.get('currency', 'AED') == 'INR'), 2)

    def _sales_tfoot(rows, currency):
        return round(
            sum(r.get('commission', 0) for r in rows if not _has_base_salary(r) and r.get('currency', 'AED') == currency) +
            sum(r['net_payroll'] for r in rows if _has_base_salary(r) and r.get('currency', 'AED') == currency),
            2
        )
    total_sales_commission_aed = _sales_tfoot(all_sales_rows, 'AED')
    total_sales_commission_inr = _sales_tfoot(all_sales_rows, 'INR')

    inr_exchange_rate = None
    inr_rate_obj = ExchangeRate.objects.filter(currency='INR', year=year, month=month).first()
    if inr_rate_obj:
        inr_exchange_rate = float(inr_rate_obj.rate)

    for row in all_sales_data:
        amount = row.get('net_payroll') if (_has_base_salary(row)) else row.get('commission', 0)
        if row.get('currency', 'AED') == 'INR' and inr_exchange_rate and inr_exchange_rate > 0:
            row['net_payroll_aed'] = round(amount / inr_exchange_rate, 2)
        else:
            row['net_payroll_aed'] = round(amount, 2)
    total_sales_all_aed = round(sum(r['net_payroll_aed'] for r in all_sales_data), 2)

    _month_names_short = {
        1: 'Jan', 2: 'Feb', 3: 'Mar', 4: 'Apr', 5: 'May', 6: 'Jun',
        7: 'Jul', 8: 'Aug', 9: 'Sep', 10: 'Oct', 11: 'Nov', 12: 'Dec',
    }
    # Table-backed since a hard-coded list KeyError'd the whole month the
    # first time a custom type had a real entry. See models.deduction_column_codes.
    _DED_COLS = deduction_column_codes()
    _ADD_COLS = addition_column_codes()
    _ALL_CATS = _DED_COLS + _ADD_COLS
    target_idx = year * 12 + (month - 1)

    active_by_emp = _defaultdict(list)
    for entry in DeductionEntry.objects.select_related('employee', 'remote_employee').order_by('-created_at'):
        emp = entry.employee or entry.remote_employee
        emp_type = 'inhouse' if entry.employee else 'remote'
        start_idx = entry.start_year * 12 + (entry.start_month - 1)
        if start_idx <= target_idx < start_idx + entry.split_months:
            active_by_emp[(emp_type, emp.id)].append(entry)

    inhouse_summaries = {
        s.employee_id: s
        for s in MonthlySummary.objects.filter(year=year, month=month)
    }
    incoming_carryovers = DeductionCarryover.objects.filter(to_year=year, to_month=month).exclude(is_skipped=True)
    carryover_by_emp = {}
    for co in incoming_carryovers:
        key = ('inhouse', co.employee_id) if co.employee_id else ('remote', co.remote_employee_id)
        carryover_by_emp[key] = co.overflow_amount

    _payroll_inhouse = list(Employee.objects.filter(
        is_active=True, department__in=['Admin', 'Sales']
    ).order_by('department', 'name'))
    # Leavers still owing a carryover stay on the deductions/summary roster
    # until settled — same rule as payroll_dashboard, so freezing a month does
    # not make their balance vanish. See services.leavers_with_open_carryover.
    _payroll_inhouse += [e for e in leavers_with_open_carryover(Employee.objects.all(), year, month)
                         if e.id not in {x.id for x in _payroll_inhouse}]
    _ded_remote_employees = list(remote_employees)
    _co_remote_qs = leavers_with_open_carryover(RemoteEmployee.objects.all(), year, month)
    if all_inhouse_tcr_ids:
        _co_remote_qs = _co_remote_qs.exclude(tcr_id__in=all_inhouse_tcr_ids)
    _ded_remote_employees += [e for e in _co_remote_qs
                              if e.id not in {x.id for x in _ded_remote_employees}]
    _payroll_inhouse_ids = {e.id for e in _payroll_inhouse}
    _payroll_inhouse_names = {e.name: e.id for e in _payroll_inhouse}
    _inhouse_dupe_ids = _defaultdict(list)
    for _emp in Employee.objects.filter(is_active=True).exclude(id__in=_payroll_inhouse_ids):
        main_id = _payroll_inhouse_names.get(_emp.name)
        if main_id:
            _inhouse_dupe_ids[main_id].append(_emp.id)

    _remote_ids = {e.id for e in _ded_remote_employees}
    _remote_names = {e.name: e.id for e in _ded_remote_employees}
    _remote_dupe_ids = _defaultdict(list)
    for _emp in RemoteEmployee.objects.filter(is_active=True).exclude(id__in=_remote_ids):
        main_id = _remote_names.get(_emp.name)
        if main_id:
            _remote_dupe_ids[main_id].append(_emp.id)

    section3_rows = []
    for emp in _payroll_inhouse:
        cat = {c: 0.0 for c in _ALL_CATS}
        for ded_entry in active_by_emp.get(('inhouse', emp.id), []):
            cat[ded_entry.category] = round(cat.get(ded_entry.category, 0.0) + float(ded_entry.amount_at(target_idx)), 2)
        for dupe_id in _inhouse_dupe_ids.get(emp.id, []):
            for ded_entry in active_by_emp.get(('inhouse', dupe_id), []):
                cat[ded_entry.category] = round(cat.get(ded_entry.category, 0.0) + float(ded_entry.amount_at(target_idx)), 2)
        summary = inhouse_summaries.get(emp.id)
        if emp.salary and emp.payroll_type != 'performance':
            daily = float(emp.salary) / days_in_month
            bridge_count = len(get_bridge_sunday_days(emp, month_start, month_end))
            base_leave_days = (summary.leave_days if summary else 0) or 0
            base_late_days = 0 if emp.is_fixed_salary else (summary.late_days if summary else 0) or 0
            cat['leave_deduction'] = round(daily * (base_leave_days + bridge_count), 2)
            cat['late_deduction'] = round(daily * (base_late_days // 3) * 0.5, 2)
        _has_attendance_salary = (
            emp.salary and
            getattr(emp, 'payroll_type', 'attendance') != 'performance'
        )
        if emp.department == 'Admin' or _has_attendance_salary:
            ded_cols_for_total = [c for c in _DED_COLS if c not in ('leave_deduction', 'late_deduction')]
        else:
            ded_cols_for_total = _DED_COLS
        total_ded = round(sum(cat[c] for c in ded_cols_for_total), 2)
        carryover_in = float(carryover_by_emp.get(('inhouse', emp.id), 0))
        for dupe_id in _inhouse_dupe_ids.get(emp.id, []):
            carryover_in += float(carryover_by_emp.get(('inhouse', dupe_id), 0))
        total_ded = round(total_ded + carryover_in, 2)
        total_add = round(sum(cat[c] for c in _ADD_COLS), 2)
        row = {'employee': emp, 'employee_type': 'inhouse', 'is_inhouse': True, 'currency': emp.currency}
        row.update(cat)
        row.update({'total_deductions': total_ded, 'total_additions': total_add, 'net': round(total_add - total_ded, 2), 'carryover_in': carryover_in})
        section3_rows.append(row)

    for emp in _ded_remote_employees:
        cat = {c: 0.0 for c in _ALL_CATS}
        for ded_entry in active_by_emp.get(('remote', emp.id), []):
            cat[ded_entry.category] = round(cat.get(ded_entry.category, 0.0) + float(ded_entry.amount_at(target_idx)), 2)
        for dupe_id in _remote_dupe_ids.get(emp.id, []):
            for ded_entry in active_by_emp.get(('remote', dupe_id), []):
                cat[ded_entry.category] = round(cat.get(ded_entry.category, 0.0) + float(ded_entry.amount_at(target_idx)), 2)
        total_ded = round(sum(cat[c] for c in _DED_COLS), 2)
        carryover_in = float(carryover_by_emp.get(('remote', emp.id), 0))
        for dupe_id in _remote_dupe_ids.get(emp.id, []):
            carryover_in += float(carryover_by_emp.get(('remote', dupe_id), 0))
        total_ded = round(total_ded + carryover_in, 2)
        total_add = round(sum(cat[c] for c in _ADD_COLS), 2)
        row = {'employee': emp, 'employee_type': 'remote', 'is_inhouse': False, 'currency': emp.currency}
        row.update(cat)
        row.update({'total_deductions': total_ded, 'total_additions': total_add, 'net': round(total_add - total_ded, 2), 'carryover_in': carryover_in})
        section3_rows.append(row)

    s3_total_ded = round(sum(r['total_deductions'] for r in section3_rows), 2)
    s3_total_add = round(sum(r['total_additions'] for r in section3_rows), 2)
    s3_net = round(s3_total_add - s3_total_ded, 2)
    s3_total_ded_aed = round(sum(r['total_deductions'] for r in section3_rows if r.get('currency', 'AED') == 'AED'), 2)
    s3_total_ded_inr = round(sum(r['total_deductions'] for r in section3_rows if r.get('currency', 'AED') == 'INR'), 2)
    s3_total_add_aed = round(sum(r['total_additions'] for r in section3_rows if r.get('currency', 'AED') == 'AED'), 2)
    s3_total_add_inr = round(sum(r['total_additions'] for r in section3_rows if r.get('currency', 'AED') == 'INR'), 2)
    s3_net_aed = round(s3_total_add_aed - s3_total_ded_aed, 2)
    s3_net_inr = round(s3_total_add_inr - s3_total_ded_inr, 2)

    payroll_by_emp = {}
    for row in admin_data:
        payroll_by_emp[('inhouse', row['employee'].id)] = row
    for row in all_sales_data:
        payroll_by_emp[(row['employee_type'], row['employee'].id)] = row
    ded_by_emp = {}
    for row in section3_rows:
        ded_by_emp[(row['employee_type'], row['employee'].id)] = row

    if month == 12:
        _co_to_month, _co_to_year = 1, year + 1
    else:
        _co_to_month, _co_to_year = month + 1, year

    from payroll.services_corrections import moved_out_by_person
    # A late change to an approved or paid month is paid in a later month
    # (PayCorrection), so it comes off this month's figure here.
    _moved_out = moved_out_by_person(year, month)
    final_rows = []
    for emp in _payroll_inhouse:
        key = ('inhouse', emp.id)
        p = payroll_by_emp.get(key)
        d = ded_by_emp.get(key)
        payroll_net = p['net_payroll'] if p else 0.0
        total_ded = d['total_deductions'] if d else 0.0
        total_add = d['total_additions'] if d else 0.0
        carryover_in = d['carryover_in'] if d else 0.0
        final_salary = round(payroll_net - _moved_out.get(('inhouse', emp.id), 0.0) - total_ded + total_add, 2)
        # Below zero, or below a UAE employee's MOHRE salary: pay the floor
        # and carry the rest (services_mohre_floor).
        final_salary, _carried, _kind = _mohre_floor.settle(emp, year, month, final_salary)
        _mohre_floor.book(emp, True, year, month, _carried, _kind)
        if carryover_in > 0:
            inc_co = incoming_carryovers.filter(employee=emp).first()
            if inc_co:
                inc_co.applied_amount = Decimal(str(min(carryover_in, float(inc_co.overflow_amount))))
                inc_co.save(update_fields=['applied_amount'])
        final_rows.append({
            'employee': emp,
            'employee_type': 'inhouse',
            'department': emp.department or 'In-House',
            'currency': emp.currency,
            'payroll_net': payroll_net,
            'total_deductions': total_ded,
            'total_additions': total_add,
            'final_salary': final_salary,
        })

    for emp in _ded_remote_employees:
        key = ('remote', emp.id)
        p = payroll_by_emp.get(key)
        d = ded_by_emp.get(key)
        payroll_net = p['net_payroll'] if p else 0.0
        total_ded = d['total_deductions'] if d else 0.0
        total_add = d['total_additions'] if d else 0.0
        carryover_in = d['carryover_in'] if d else 0.0
        final_salary = round(payroll_net - _moved_out.get(('remote', emp.id), 0.0) - total_ded + total_add, 2)
        # Below zero, or below a UAE employee's MOHRE salary: pay the floor
        # and carry the rest (services_mohre_floor).
        final_salary, _carried, _kind = _mohre_floor.settle(emp, year, month, final_salary)
        _mohre_floor.book(emp, False, year, month, _carried, _kind)
        if carryover_in > 0:
            inc_co = incoming_carryovers.filter(remote_employee=emp).first()
            if inc_co:
                inc_co.applied_amount = Decimal(str(min(carryover_in, float(inc_co.overflow_amount))))
                inc_co.save(update_fields=['applied_amount'])
        final_rows.append({
            'employee': emp,
            'employee_type': 'remote',
            'department': 'Remote',
            'currency': emp.currency,
            'payroll_net': payroll_net,
            'total_deductions': total_ded,
            'total_additions': total_add,
            'final_salary': final_salary,
        })

    final_total_aed = round(sum(r['final_salary'] for r in final_rows if r.get('currency', 'AED') == 'AED'), 2)
    final_total_inr = round(sum(r['final_salary'] for r in final_rows if r.get('currency', 'AED') == 'INR'), 2)
    final_total = round(sum(r['final_salary'] for r in final_rows), 2)
    if inr_exchange_rate and inr_exchange_rate > 0 and final_total_inr > 0:
        final_total_combined_aed = round(final_total_aed + (final_total_inr / inr_exchange_rate), 2)
    else:
        final_total_combined_aed = final_total_aed

    all_rows = admin_data + all_sales_data
    grand_total_aed = round(sum(r['net_payroll'] for r in all_rows if r.get('currency', 'AED') == 'AED'), 2)
    grand_total_inr = round(sum(r['net_payroll'] for r in all_rows if r.get('currency', 'AED') == 'INR'), 2)
    grand_total = round(total_admin + total_sales, 2)

    snapshot_ctx = {
        'total_holidays': total_holidays,
        'inr_exchange_rate': inr_exchange_rate,
        'banks': banks,
        'admin_data': admin_data,
        'total_admin': total_admin,
        'admin_incentives_total': admin_incentives_total,
        'admin_reductions_total': admin_reductions_total,
        'admin_commission_data': admin_commission_data,
        'total_admin_commission': total_admin_commission,
        'all_sales_data': all_sales_data,
        'total_sales_inhouse': total_sales_inhouse,
        'total_remote': total_remote,
        'total_sales': total_sales,
        'total_sales_aed': total_sales_aed,
        'total_sales_inr': total_sales_inr,
        'total_sales_commission_aed': total_sales_commission_aed,
        'total_sales_commission_inr': total_sales_commission_inr,
        'sales_incentives_total': sales_incentives_total,
        'sales_reductions_total': sales_reductions_total,
        'total_sales_all_aed': total_sales_all_aed,
        'section3_rows': section3_rows,
        's3_total_ded': s3_total_ded,
        's3_total_add': s3_total_add,
        's3_net': s3_net,
        's3_total_ded_aed': s3_total_ded_aed,
        's3_total_ded_inr': s3_total_ded_inr,
        's3_total_add_aed': s3_total_add_aed,
        's3_total_add_inr': s3_total_add_inr,
        's3_net_aed': s3_net_aed,
        's3_net_inr': s3_net_inr,
        'final_rows': final_rows,
        'final_total': final_total,
        'final_total_aed': final_total_aed,
        'final_total_inr': final_total_inr,
        'final_total_combined_aed': final_total_combined_aed,
        'grand_total': grand_total,
        'grand_total_aed': grand_total_aed,
        'grand_total_inr': grand_total_inr,
    }
    snapshot = _serialize_payroll_context(snapshot_ctx)
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    FrozenPayrollMonth.objects.create(
        year=year, month=month,
        frozen_at=now,
        frozen_by=request.user.username,
        snapshot=snapshot,
    )
    logger.info("Payroll frozen for %s/%s by %s", month, year, request.user.username)
    return JsonResponse({'success': True, 'frozen_at': now.isoformat()})


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def unfreeze_payroll(request):
    """Delete the frozen snapshot for a month, reverting to live calculation."""
    try:
        data = json.loads(request.body)
        year = int(data['year'])
        month = int(data['month'])
        password = data.get('password', '')
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid request'}, status=400)

    if not request.user.check_password(password):
        return JsonResponse({'success': False, 'error': 'Incorrect password.'}, status=403)

    # Phase 2 (bhoopal, 12 Dec 2026): an approved month stays frozen; the one
    # way back is Reopen on the run page (super admin, reason, full audit).
    from payroll.services_contests import CLOSED_RUN_STATUSES
    from payroll.models import PayrollRun
    if PayrollRun.objects.filter(year=year, month=month, status__in=CLOSED_RUN_STATUSES).exists():
        return JsonResponse({'success': False, 'error': (
            'This month is approved, so it can\'t be unfrozen. A super admin can reopen it '
            'from the payroll run page, with a reason.')}, status=409)
    reason = (data.get('reason') or '').strip()
    if not reason:
        return JsonResponse({'success': False, 'error': 'Give a reason for unfreezing.'}, status=400)

    frozen = FrozenPayrollMonth.objects.filter(year=year, month=month).first()
    if frozen is None:
        return JsonResponse({'success': False, 'error': 'This month is not frozen.'}, status=400)
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    log_audit(request.user.username, AuditLog.ACTION_DELETE, frozen,
              note=f'Payroll {month:02d}/{year} unfrozen: {reason}'[:255])
    frozen.delete()

    logger.info("Payroll unfrozen for %s/%s by %s", month, year, request.user.username)
    return JsonResponse({'success': True})


# ============================================
# Bank Management
# ============================================

@login_required
@user_passes_test(section_required('banks'), login_url='/report/')
def manage_banks(request):
    """Bank management page — list/add/edit/deactivate banks."""
    banks = Bank.objects.all().order_by('name')
    existing_tiers = {t.currency: t for t in CommissionTierSettings.objects.filter(currency__in=FOREIGN_CURRENCIES)}
    tier_rows = []
    for currency in FOREIGN_CURRENCIES:
        t = existing_tiers.get(currency)
        tier_rows.append({
            'currency': currency,
            'threshold': t.threshold if t else DEFAULT_TIER_THRESHOLD,
            'overflow_rate': t.overflow_rate if t else None,
        })
    return render(request, 'payroll/banks.html', {'banks': banks, 'tier_rows': tier_rows})


BANK_RATES_ON_BUSINESS_RULES = (
    'Banks and their rates per account are set on Business Rules > Payout rates, '
    'where each rate waits for a second person. The rates here follow the approved one.')


@login_required
@user_passes_test(section_required('banks'), login_url='/report/')
@require_http_methods(["GET", "POST"])
def banks_api(request):
    """GET: list active banks. POST: add a new bank."""
    if request.method == 'GET':
        banks = Bank.objects.filter(is_active=True).order_by('name')
        data = [{'id': b.id, 'name': b.name, 'per_account_charge': float(b.per_account_charge)} for b in banks]
        return JsonResponse({'success': True, 'banks': data})

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    # Banks and their rates are added on Business Rules > Payout rates only
    # (bhoopal, 13 Dec 2026: one place per input), where a rate waits for a
    # second person.
    return JsonResponse({'success': False, 'error': BANK_RATES_ON_BUSINESS_RULES}, status=400)
    name = data.get('name', '').strip()
    per_account_charge = data.get('per_account_charge')
    inr_per_account_charge = data.get('inr_per_account_charge')
    npr_per_account_charge = data.get('npr_per_account_charge')

    if not name or per_account_charge is None:
        return JsonResponse({'success': False, 'error': 'Name and per_account_charge are required'}, status=400)

    if Bank.objects.filter(name__iexact=name).exists():
        return JsonResponse({'success': False, 'error': 'A bank with this name already exists'}, status=400)

    try:
        if Decimal(str(per_account_charge)) < 0:
            return JsonResponse({'success': False, 'error': 'AED charge cannot be negative'}, status=400)
    except (ArithmeticError, ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid AED charge'}, status=400)

    try:
        inr_charge = Decimal(str(inr_per_account_charge)) if inr_per_account_charge not in (None, '', 0, '0') else None
        npr_charge = Decimal(str(npr_per_account_charge)) if npr_per_account_charge not in (None, '', 0, '0') else None
        bank = Bank.objects.create(
            name=name,
            per_account_charge=Decimal(str(per_account_charge)),
            inr_per_account_charge=inr_charge,
            npr_per_account_charge=npr_charge,
        )
    except (ValueError, TypeError) as e:
        return JsonResponse({'success': False, 'error': f'Invalid data: {e}'}, status=400)

    logger.info("Bank added: %s (AED %s/account) by %s", bank.name, bank.per_account_charge, request.user.username)
    return JsonResponse({'success': True, 'bank': {
        'id': bank.id, 'name': bank.name,
        'per_account_charge': float(bank.per_account_charge),
        'inr_per_account_charge': float(bank.inr_per_account_charge) if bank.inr_per_account_charge else None,
        'npr_per_account_charge': float(bank.npr_per_account_charge) if bank.npr_per_account_charge else None,
        'is_active': bank.is_active,
    }})


@login_required
@user_passes_test(section_required('banks'), login_url='/report/')
@require_http_methods(["POST"])
def bank_detail_api(request, bank_id):
    """Update or toggle a bank."""
    try:
        bank = Bank.objects.get(id=bank_id)
    except Bank.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Bank not found'}, status=404)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    action = data.get('action')

    if action == 'update':
        name = data.get('name', '').strip()
        per_account_charge = data.get('per_account_charge')
        inr_per_account_charge = data.get('inr_per_account_charge')
        npr_per_account_charge = data.get('npr_per_account_charge')
        if not name or per_account_charge is None:
            return JsonResponse({'success': False, 'error': 'Name and charge are required'}, status=400)
        def _same(field, value):
            stored = getattr(bank, field)
            if value in (None, '', 0, '0') and field != 'per_account_charge':
                return stored is None
            try:
                return stored is not None and Decimal(str(value)) == stored
            except (ArithmeticError, ValueError, TypeError):
                return False
        if not all(_same(f, v) for f, v in (('per_account_charge', per_account_charge),
                                             ('inr_per_account_charge', inr_per_account_charge),
                                             ('npr_per_account_charge', npr_per_account_charge))):
            return JsonResponse({'success': False, 'error': BANK_RATES_ON_BUSINESS_RULES}, status=400)
        # Check uniqueness excluding self
        if Bank.objects.filter(name__iexact=name).exclude(id=bank_id).exists():
            return JsonResponse({'success': False, 'error': 'Another bank with this name already exists'}, status=400)
        try:
            if Decimal(str(per_account_charge)) < 0:
                return JsonResponse({'success': False, 'error': 'AED charge cannot be negative'}, status=400)
        except (ArithmeticError, ValueError, TypeError):
            return JsonResponse({'success': False, 'error': 'Invalid AED charge'}, status=400)
        try:
            _rates_before = {'name': bank.name, 'per_account_charge': bank.per_account_charge,
                             'inr_per_account_charge': bank.inr_per_account_charge,
                             'npr_per_account_charge': bank.npr_per_account_charge}
            bank.name = name
            bank.per_account_charge = Decimal(str(per_account_charge))
            bank.inr_per_account_charge = (
                Decimal(str(inr_per_account_charge))
                if inr_per_account_charge not in (None, '', 0, '0')
                else None
            )
            bank.npr_per_account_charge = (
                Decimal(str(npr_per_account_charge))
                if npr_per_account_charge not in (None, '', 0, '0')
                else None
            )
            bank.save()
        except (ValueError, TypeError) as e:
            return JsonResponse({'success': False, 'error': f'Invalid data: {e}'}, status=400)
        from attendance.audit import audit_fields_changed
        audit_fields_changed(request.user.username, bank, _rates_before, 'Bank rates edited')
        logger.info("Bank updated: %s by %s", bank.name, request.user.username)
        return JsonResponse({'success': True, 'bank': {
            'id': bank.id, 'name': bank.name,
            'per_account_charge': float(bank.per_account_charge),
            'inr_per_account_charge': float(bank.inr_per_account_charge) if bank.inr_per_account_charge else None,
            'npr_per_account_charge': float(bank.npr_per_account_charge) if bank.npr_per_account_charge else None,
            'is_active': bank.is_active,
        }})

    elif action == 'toggle':
        bank.is_active = not bank.is_active
        bank.save()
        logger.info("Bank %s: %s by %s", 'activated' if bank.is_active else 'deactivated', bank.name, request.user.username)
        return JsonResponse({'success': True, 'is_active': bank.is_active})

    return JsonResponse({'success': False, 'error': 'Unknown action'}, status=400)


@login_required
@user_passes_test(section_required('banks'), login_url='/report/')
@require_http_methods(["POST"])
def save_commission_tier(request):
    """Save/update the tiered-commission threshold + flat overflow rate for a foreign currency (INR, NPR, ...)."""
    # Set on Business Rules > Sales targets only, with a second person's
    # approval (bhoopal, 13 Dec 2026: one place per input).
    return JsonResponse({'success': False, 'error': (
        'The account threshold and the rate per extra case are set on Business Rules > '
        'Sales targets, where a change waits for a second person.')}, status=400)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    currency = (data.get('currency') or '').strip().upper()
    threshold = data.get('threshold')
    overflow_rate = data.get('overflow_rate')

    if currency not in FOREIGN_CURRENCIES:
        return JsonResponse({'success': False, 'error': 'Currency must be one of: ' + ', '.join(FOREIGN_CURRENCIES)}, status=400)
    if threshold is None or overflow_rate is None:
        return JsonResponse({'success': False, 'error': 'threshold and overflow_rate are required'}, status=400)

    try:
        threshold_val = int(threshold)
        overflow_val = Decimal(str(overflow_rate))
        if threshold_val < 0 or overflow_val < 0:
            raise ValueError
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'threshold must be a non-negative integer and overflow_rate a non-negative number'}, status=400)

    _prev = CommissionTierSettings.objects.filter(currency=currency).first()
    obj, created = CommissionTierSettings.objects.update_or_create(
        currency=currency,
        defaults={'threshold': threshold_val, 'overflow_rate': overflow_val},
    )
    from attendance.audit import log_audit
    log_audit(request.user.username, 'create' if created else 'update', obj,
              changes={'threshold': [_prev.threshold if _prev else None, threshold_val],
                       'overflow_rate': [str(_prev.overflow_rate) if _prev else None, str(overflow_val)]},
              note=f'Commission tier {currency}')
    logger.info(
        "Commission tier settings saved for %s: threshold=%s overflow_rate=%s by %s",
        currency, threshold_val, overflow_val, request.user.username,
    )
    return JsonResponse({
        'success': True, 'currency': currency,
        'threshold': obj.threshold, 'overflow_rate': float(obj.overflow_rate), 'created': created,
    })


# ============================================
# API: Bank Submissions
# ============================================

def _upsert_bank_submission(bank, year, month, fk_kwargs, count, approved=None):
    """Store one bank's submissions (and, if given, approvals) for a month.

    approved=None keeps the stored approval count. The row is deleted only
    when both figures end up at zero, so clearing submissions can't wipe
    approvals that came from an earlier month's submissions.
    """
    existing = BankSubmission.objects.filter(
        bank=bank, year=year, month=month, **fk_kwargs).first()
    if approved is None:
        approved = existing.approved_count if existing else 0
    if count <= 0 and approved <= 0:
        if existing:
            existing.delete()
        return
    BankSubmission.objects.update_or_create(
        bank=bank, year=year, month=month, **fk_kwargs,
        defaults={'submission_count': count, 'approved_count': approved},
    )


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def get_submissions(request, emp_type, employee_id):
    """Get bank submissions for an employee for a specific month."""
    try:
        year = int(request.GET.get('year', datetime.datetime.now().year))
        month = int(request.GET.get('month', datetime.datetime.now().month))
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'})

    if emp_type == 'inhouse':
        try:
            employee = Employee.objects.get(id=employee_id)
        except Employee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
        submissions_qs = BankSubmission.objects.filter(
            employee=employee, year=year, month=month
        ).select_related('bank')
    else:
        try:
            employee = RemoteEmployee.objects.get(id=employee_id)
        except RemoteEmployee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
        submissions_qs = BankSubmission.objects.filter(
            remote_employee=employee, year=year, month=month
        ).select_related('bank')

    submission_map = {s.bank_id: s.submission_count for s in submissions_qs}
    approved_map = {s.bank_id: s.approved_count for s in submissions_qs}
    banks = list(Bank.objects.filter(is_active=True).order_by('name'))
    emp_currency = employee.currency if hasattr(employee, 'currency') else 'AED'

    if emp_currency != 'AED':
        threshold, overflow_rate = _get_tier_settings(emp_currency)
        pairs = [(submission_map.get(b.id, 0), b.charge_for_currency(emp_currency)) for b in banks]
        total_commission, per_bank_commissions = _calc_tiered_commission(pairs, threshold, overflow_rate)
        data = [
            {
                'bank_id': b.id,
                'bank_name': b.name,
                'per_account_charge': float(b.charge_for_currency(emp_currency)),
                'currency': emp_currency,
                'submission_count': submission_map.get(b.id, 0),
                'approved_count': approved_map.get(b.id, 0),
                'commission': round(per_bank_commissions[i], 2),
            }
            for i, b in enumerate(banks)
        ]
    else:
        data = []
        total_commission = 0.0
        for bank in banks:
            count = submission_map.get(bank.id, 0)
            charge = float(bank.per_account_charge)
            commission = round(count * charge, 2)
            total_commission += commission
            data.append({
                'bank_id': bank.id,
                'bank_name': bank.name,
                'per_account_charge': charge,
                'currency': emp_currency,
                'submission_count': count,
                'approved_count': approved_map.get(bank.id, 0),
                'commission': commission,
            })

    return JsonResponse({
        'success': True,
        'employee_name': employee.name,
        'currency': emp_currency,
        'banks': data,
        'total_commission': round(total_commission, 2),
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def save_submissions(request):
    """Save bank submission counts for an employee for a month."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    emp_type = data.get('emp_type') or data.get('employee_type')
    employee_id = data.get('employee_id')
    year = data.get('year')
    month = data.get('month')
    submissions_raw = data.get('submissions', [])
    # Accept both list [{bank_id, count}] and dict {bank_id: count} formats
    # Optional per-bank approval count ({bank_id, count, approved}). A client
    # that sends no `approved` leaves the stored approvals untouched.
    approvals = {}
    if isinstance(submissions_raw, list):
        submissions = {str(s['bank_id']): s['count'] for s in submissions_raw if 'bank_id' in s}
        approvals = {str(s['bank_id']): s['approved'] for s in submissions_raw
                     if 'bank_id' in s and s.get('approved') is not None}
    else:
        submissions = submissions_raw

    if not all([emp_type, employee_id, year, month]):
        return JsonResponse({'success': False, 'error': 'Missing required fields'}, status=400)

    if emp_type == 'inhouse':
        try:
            employee = Employee.objects.get(id=employee_id)
        except Employee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
        fk_kwargs = {'employee': employee}
    else:
        try:
            employee = RemoteEmployee.objects.get(id=employee_id)
        except RemoteEmployee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
        fk_kwargs = {'remote_employee': employee}

    emp_currency = employee.currency if hasattr(employee, 'currency') else 'AED'

    try:
        year = int(year)
        month = int(month)
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'}, status=400)

    from . import services_submission_approval as subs_approval
    held = locked = from_cases = 0
    for bank_id_str, count_val in submissions.items():
        try:
            bank_id = int(bank_id_str)
            count = max(0, int(count_val))
            bank = Bank.objects.get(id=bank_id, is_active=True)
            approved = approvals.get(bank_id_str)
            approved = None if approved is None else max(0, int(approved))
        except (ValueError, TypeError, Bank.DoesNotExist):
            continue
        # A non-approver's count waits for an approver, first or changed (12 Dec 2026).
        outcome = subs_approval.save_or_request(request.user, bank, year, month, fk_kwargs,
                                                count, approved, 'popup')
        if outcome == subs_approval.HELD:
            held += 1
        elif outcome == subs_approval.LOCKED:
            locked += 1
        elif outcome == subs_approval.FROM_CASES:
            from_cases += 1

    # Re-calculate total commission after saving using the same tiered logic as the dashboard
    total_commission = _get_commission(year, month, currency=emp_currency, **{
        'employee' if emp_type == 'inhouse' else 'remote_employee': employee
    })

    logger.info("Bank submissions saved for %s by %s (%d held for approval)",
                employee.name, request.user.username, held)
    message = []
    if held:
        message.append(f'{held} count(s) are waiting for an approver. '
                       'Saved counts stay as they were until then.')
    if locked:
        message.append(f'{locked} count(s) not changed: ' + subs_approval.LOCKED_MESSAGE)
    if from_cases:
        message.append(subs_approval.FROM_CASES_MESSAGE)
    return JsonResponse({
        'success': True, 'total_commission': round(total_commission, 2), 'held': held,
        'locked': locked, 'message': ' '.join(message),
    })


# ============================================
# API: In-house Employee Adjustments
# ============================================

# Adjustments are closed to new entries (bhoopal, 2 Sep 2026). Reductions went
# first (D21, 27 Aug 2026) and incentives follow, for the same reason: an
# adjustment is money on the payslip that the Deductions & Additions ledger
# never sees. It carries no category, no limit and no month-by-month trail, so
# a payroll total and the ledger meant to explain it could disagree with
# nothing to say which was right.
#
# Everything already recorded stays exactly as it is — still read back by the
# two GET endpoints below, still summed into every payroll month it belongs to
# by `services_payroll_engine`. Only the writes are closed, and the routes are
# kept rather than deleted so a stale browser tab gets this sentence instead of
# a 404 it cannot act on.
_ADJUSTMENTS_RETIRED = (
    "Adjustments are closed to new entries — record it under Deductions & "
    "Additions as an 'Other Addition', where it gets a category, a limit and a "
    "month-by-month trail."
)


def _adjustment_write_retired():
    """The one answer every adjustment write gets now. 410, because the
    capability is gone rather than the request being malformed."""
    return JsonResponse({'success': False, 'error': _ADJUSTMENTS_RETIRED}, status=410)


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def get_adjustments(request, employee_id):
    """Get adjustments for an in-house employee for a specific month."""
    try:
        year = int(request.GET.get('year', datetime.datetime.now().year))
        month = int(request.GET.get('month', datetime.datetime.now().month))
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'})

    try:
        employee = Employee.objects.get(id=employee_id)
    except Employee.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

    adjustments = PayrollAdjustment.objects.filter(
        employee=employee, year=year, month=month
    )
    # `lock_reason` is sent whether or not it applies, so the modal can explain
    # a missing delete button rather than silently not drawing one.
    data = []
    for adj in adjustments:
        blocked = adjustment_delete_block(adj)
        data.append({
            'id': adj.id,
            'type': adj.adjustment_type,
            'amount': float(adj.amount),
            'reason': adj.reason,
            'created_at': adj.created_at.strftime('%Y-%m-%d %H:%M'),
            'can_delete': blocked is None,
            'lock_reason': blocked or '',
        })

    return JsonResponse({
        'success': True,
        'employee_name': employee.name,
        'adjustments': data,
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def add_adjustment(request):
    """Retired — see the note above `_ADJUSTMENTS_RETIRED`."""
    logger.info("Blocked retired adjustment write (in-house) by %s", request.user.username)
    return _adjustment_write_retired()


# ============================================
# API: Remote Employee Adjustments
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def get_remote_adjustments(request, employee_id):
    """Get adjustments for a remote employee for a specific month."""
    try:
        year = int(request.GET.get('year', datetime.datetime.now().year))
        month = int(request.GET.get('month', datetime.datetime.now().month))
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'})

    try:
        employee = RemoteEmployee.objects.get(id=employee_id)
    except RemoteEmployee.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

    adjustments = PayrollAdjustment.objects.filter(
        remote_employee=employee, year=year, month=month
    )
    # `lock_reason` is sent whether or not it applies, so the modal can explain
    # a missing delete button rather than silently not drawing one.
    data = []
    for adj in adjustments:
        blocked = adjustment_delete_block(adj)
        data.append({
            'id': adj.id,
            'type': adj.adjustment_type,
            'amount': float(adj.amount),
            'reason': adj.reason,
            'created_at': adj.created_at.strftime('%Y-%m-%d %H:%M'),
            'can_delete': blocked is None,
            'lock_reason': blocked or '',
        })

    return JsonResponse({
        'success': True,
        'employee_name': employee.name,
        'adjustments': data,
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def add_remote_adjustment(request):
    """Retired — see the note above `_ADJUSTMENTS_RETIRED`."""
    logger.info("Blocked retired adjustment write (remote) by %s", request.user.username)
    return _adjustment_write_retired()


# ============================================
# API: Recalculate Summaries
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def recalculate_summaries(request):
    """Trigger recalculation of monthly summaries for the selected month/year."""
    try:
        data = json.loads(request.body)
        year = int(data.get('year'))
        month = int(data.get('month'))
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'}, status=400)

    if not (1 <= month <= 12) or not (2000 <= year <= 2099):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'}, status=400)

    call_command('recalculate_summaries', year, month, verbosity=0)
    logger.info("Payroll summaries recalculated for %s/%s by %s", year, month, request.user.username)
    return JsonResponse({'success': True})


# ============================================
# API: Delete Adjustment (both types)
# ============================================

# ============================================
# Upload: Bank Submissions XLSX
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def upload_submissions(request):
    """
    Parse a Target vs Achieved XLSX file and upsert BankSubmission records.

    Expected columns (any order, header detection by keyword):
      - Id      → employee TCR ID (optional; used when present)
      - Agent   → employee name (fallback lookup when Id is absent/empty)
      - {BankName} Ach → achieved submission count for each bank

    Each row = one employee. The achieved count for each bank is read directly
    from the "{Bank} Ach" column (Total Ach is ignored).
    Employees are looked up by tcr_id (via Id column) or name (via Agent column)
    across both Employee and RemoteEmployee.
    """
    uploaded_file = request.FILES.get('file')
    if not uploaded_file:
        return JsonResponse({'success': False, 'error': 'No file provided'}, status=400)

    try:
        year = int(request.POST.get('year'))
        month = int(request.POST.get('month'))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'}, status=400)

    if not (1 <= month <= 12) or not (2000 <= year <= 2099):
        return JsonResponse({'success': False, 'error': 'Invalid year/month range'}, status=400)

    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(uploaded_file.read()), read_only=True, data_only=True)
        ws = wb.active
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'Could not read file: {e}'}, status=400)

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return JsonResponse({'success': False, 'error': 'File is empty'}, status=400)

    # Detect columns from header row
    raw_headers = [str(c).strip() if c else '' for c in rows[0]]
    headers_lower = [h.lower() for h in raw_headers]

    agent_col = id_col = None
    # {bank_name_lower: col_index} for "{Bank} Ach" columns (excluding "total ach")
    bank_ach_cols = {}
    # {bank_name_lower: col_index} for optional "{Bank} Appr" / "{Bank} Approved"
    # columns. Without them, stored approvals are left untouched.
    bank_appr_cols = {}

    for i, h in enumerate(headers_lower):
        if h == 'id':
            id_col = i
        elif h == 'agent':
            agent_col = i
        elif h.endswith(' ach') and not h.startswith('total'):
            bank_name = raw_headers[i][:-4].strip()  # strip " Ach" suffix
            bank_ach_cols[bank_name.lower()] = (i, bank_name)
        elif not h.startswith('total'):
            for _suffix in (' approved', ' appr'):
                if h.endswith(_suffix):
                    bank_appr_cols[h[:-len(_suffix)].strip()] = i
                    break

    if agent_col is None:
        return JsonResponse(
            {'success': False, 'error': 'Could not find "Agent" column in header'},
            status=400
        )
    if not bank_ach_cols:
        return JsonResponse(
            {'success': False, 'error': 'Could not find any "{Bank} Ach" columns in header'},
            status=400
        )

    # Preload active banks for fast lookup (case-insensitive)
    bank_map = {b.name.lower(): b for b in Bank.objects.filter(is_active=True)}

    from . import services_submission_approval as subs_approval
    matched = saved = held = locked = corrected = 0
    unmatched_agents = set()
    unmatched_banks = set()

    for row in rows[1:]:
        if not any(row):
            continue

        agent_name = str(row[agent_col]).strip() if row[agent_col] else ''
        tcr_id = str(row[id_col]).strip() if (id_col is not None and row[id_col]) else ''

        if not agent_name and not tcr_id:
            continue

        # Employee lookup: prefer tcr_id, fall back to name
        employee = remote_employee = None
        if tcr_id:
            employee = Employee.objects.filter(tcr_id=tcr_id, is_active=True).first()
            if not employee:
                remote_employee = RemoteEmployee.objects.filter(tcr_id=tcr_id, is_active=True).first()
        if not employee and not remote_employee and agent_name:
            employee = Employee.objects.filter(name__iexact=agent_name, is_active=True).first()
            if not employee:
                remote_employee = RemoteEmployee.objects.filter(name__iexact=agent_name, is_active=True).first()

        if not employee and not remote_employee:
            unmatched_agents.add(tcr_id or agent_name)
            continue

        fk_kwargs = {'employee': employee} if employee else {'remote_employee': remote_employee}

        for bank_lower, (col_idx, bank_display_name) in bank_ach_cols.items():
            try:
                count = int(row[col_idx]) if row[col_idx] is not None else 0
            except (ValueError, TypeError):
                count = 0

            bank = bank_map.get(bank_lower)
            if not bank:
                unmatched_banks.add(bank_display_name)
                continue

            approved = None
            if bank_lower in bank_appr_cols:
                try:
                    _v = row[bank_appr_cols[bank_lower]]
                    approved = max(0, int(_v)) if _v is not None else 0
                except (ValueError, TypeError):
                    approved = 0
            outcome = subs_approval.save_or_request(
                request.user, bank, year, month, fk_kwargs, max(0, count), approved, 'upload')
            if outcome == subs_approval.HELD:
                held += 1
            elif outcome == subs_approval.LOCKED:
                locked += 1
            elif outcome == subs_approval.CORRECTED:
                # A closed month: saved, and the pay difference posted to the
                # next open month as a correction (13 Dec 2026).
                saved += 1
                corrected += 1
            elif outcome == subs_approval.APPLIED:
                saved += 1
            matched += 1

    logger.info(
        "Submission upload for %d/%d: %d saved, %d unmatched agents, %d unmatched banks by %s",
        year, month, matched, len(unmatched_agents), len(unmatched_banks), request.user.username,
    )

    # Upload register (phase 4, 12 Dec 2026).
    from attendance.models import UploadRecord
    from attendance.services_upload_register import register as _register_upload
    _reg = _register_upload(request.user, UploadRecord.KIND_BANK_COUNTS, uploaded_file,
                            period=f'{year}-{month:02d}', rows_saved=saved, rows_held=held,
                            note=(f'{len(unmatched_agents)} unmatched agents, {len(unmatched_banks)} unmatched banks'
                                  if (unmatched_agents or unmatched_banks) else ''))
    return JsonResponse({
        'success': True,
        'duplicate_warning': (_reg.note if _reg is not None and 'Same file as upload' in _reg.note else ''),
        'stats': {
            'matched': matched,
            'saved': saved,
            # A non-approver's counts wait for an approver (12 Dec 2026).
            'held_for_approval': held,
            'locked': locked,
            'corrected': corrected,
            'unmatched_agents': sorted(unmatched_agents),
            'unmatched_banks': sorted(unmatched_banks),
        },
    })


# ============================================
# Payroll Employee Database
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def payroll_employees(request):
    """Redirects to the unified employee management page."""
    return redirect('employee_management')


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def payroll_employee_update(request, emp_type, employee_id):
    """Update payroll-relevant fields (salary, currency, designation, department) for an employee."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    if emp_type == 'inhouse':
        try:
            emp = Employee.objects.get(id=employee_id)
        except Employee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
    elif emp_type == 'remote':
        try:
            emp = RemoteEmployee.objects.get(id=employee_id)
        except RemoteEmployee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
    else:
        return JsonResponse({'success': False, 'error': 'Invalid employee type'}, status=400)

    # Salary is entered on the profile's Salary tab only (decision, 6 Dec 2026).
    from attendance.views.employee_management import (
        _refuse_cycle_change, _refuse_employment_change, _refuse_salary_change,
        _refuse_single_place_fields)
    refused = (_refuse_salary_change(emp, data) or _refuse_cycle_change((emp,), data)
               or _refuse_employment_change((emp,), data) or _refuse_single_place_fields((emp,), data))
    if refused:
        return JsonResponse({'success': False, 'error': refused}, status=400)

    from attendance.audit import audit_pay_fields, pay_snapshot
    _before = pay_snapshot(emp)
    old_currency = emp.currency
    if 'currency' in data:
        if data['currency'] not in ('AED', 'INR', 'NPR'):
            return JsonResponse({'success': False, 'error': 'Currency must be AED, INR, or NPR'}, status=400)
        emp.currency = data['currency']

    if 'designation' in data:
        emp.designation = str(data['designation']).strip() or None

    if 'department' in data:
        dept = str(data['department']).strip()
        if dept not in ('Sales', 'Admin', ''):
            return JsonResponse({'success': False, 'error': 'Invalid department'}, status=400)
        emp.department = dept or None

    if 'payroll_type' in data:
        pt = str(data['payroll_type']).strip()
        if pt not in ('attendance', 'performance'):
            return JsonResponse({'success': False, 'error': 'Invalid payroll type'}, status=400)
        emp.payroll_type = pt

    if 'is_fixed_salary' in data:
        emp.is_fixed_salary = bool(data['is_fixed_salary'])

    if 'visa_provider' in data:
        vp = str(data['visa_provider']).strip()
        if vp and vp not in ('Jumbo', 'OnTime', 'Taamul'):
            return JsonResponse({'success': False, 'error': 'Invalid visa provider'}, status=400)
        emp.visa_provider = vp or None

    emp.save()
    audit_pay_fields(request.user.username, emp, _before, 'Payroll settings edited')
    if old_currency != emp.currency:
        convert_employee_deduction_currency(emp_type, emp.id, old_currency, emp.currency)
        logger.info(
            "Currency changed for %s (%s): %s -> %s, outstanding deductions converted by %s",
            emp.name, emp_type, old_currency, emp.currency, request.user.username,
        )
    logger.info("Payroll employee updated: %s (%s) by %s", emp.name, emp_type, request.user.username)
    return JsonResponse({
        'success': True,
        'salary': float(emp.salary) if emp.salary else None,
        'currency': emp.currency,
        'designation': emp.designation or '',
        'department': emp.department or '',
        'payroll_type': emp.payroll_type,
        'is_fixed_salary': emp.is_fixed_salary,
        'visa_provider': emp.visa_provider or '',
        'salary_cycle_start_day': emp.salary_cycle_start_day,
    })


def _adjustment_person(adj):
    """(person, emp_type) for an adjustment, or (None, None) if neither FK is set."""
    if adj.employee_id:
        return adj.employee, 'inhouse'
    if adj.remote_employee_id:
        return adj.remote_employee, 'remote'
    return None, None


def adjustment_delete_block(adj):
    """Why this adjustment may not be deleted, or None if it may be.

    Adding adjustments is retired, so deleting is the one write still open —
    and only where nothing has been settled against the figure yet. Once a
    month is frozen or the employee has been paid for it, the adjustment is
    part of an explanation that has already gone out, and removing it would
    leave the total it fed standing with nothing behind it. That is the exact
    one-way erasure the retirement was guarding against; a paid month is
    corrected with a new entry under Deductions & Additions, not by deleting
    history.
    """
    if FrozenPayrollMonth.objects.filter(year=adj.year, month=adj.month).exists():
        return (f'{MONTH_NAMES[adj.month]} {adj.year} is frozen. '
                'Unfreeze the month first if this really needs to be removed.')
    person, emp_type = _adjustment_person(adj)
    if person is None:
        return None
    fk = {'employee': person} if emp_type == 'inhouse' else {'remote_employee': person}
    if PaidSalaryRecord.objects.filter(year=adj.year, month=adj.month, **fk).exists():
        return (f'{person.name} has already been marked paid for '
                f'{MONTH_NAMES[adj.month]} {adj.year}. The paid figure counted this '
                'adjustment, so it stays on record — correct it with an entry under '
                'Deductions & Additions instead.')
    return None


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def delete_adjustment(request, adjustment_id):
    """Delete one legacy adjustment — the only adjustment write still open.

    Adds stay retired. Delete was closed alongside them so the record could not
    become one-way erasable, but that left no way to take back a mistyped entry
    at all. It is open again, narrowed to months nothing has been settled
    against yet (see adjustment_delete_block) and audited, since deleting the
    row removes the only other trace of it.
    """
    try:
        adj = PayrollAdjustment.objects.get(id=adjustment_id)
    except PayrollAdjustment.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Adjustment not found'}, status=404)

    blocked = adjustment_delete_block(adj)
    if blocked:
        logger.info("Blocked adjustment delete: id=%s by %s — %s",
                    adjustment_id, request.user.username, blocked)
        return JsonResponse({'success': False, 'error': blocked, 'locked': True}, status=409)

    person, _emp_type = _adjustment_person(adj)
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    # Logged before the delete: this row is about to be the only record that
    # the adjustment ever existed.
    log_audit(
        actor=request.user.username,
        action=AuditLog.ACTION_DELETE,
        instance=adj,
        changes={
            'amount': [str(adj.amount), None],
            'adjustment_type': [adj.adjustment_type, None],
            'reason': [adj.reason, None],
        },
        note=(f'Legacy adjustment deleted for {person.name if person else "?"} — '
              f'{adj.adjustment_type} {adj.amount} '
              f'({MONTH_NAMES[adj.month]} {adj.year})'),
    )
    logger.info("PayrollAdjustment deleted: id=%s (%s %s, %s/%s) by %s",
                adjustment_id, adj.adjustment_type, adj.amount,
                adj.month, adj.year, request.user.username)
    adj.delete()
    return JsonResponse({'success': True})


# ============================================
# API: Deductions & Additions
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def add_deduction(request):
    """Create a new DeductionEntry (deduction or addition) for an employee."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    from payroll import services_deduction_confirm as _dc
    _refused = _dc.entry_refusal(request.user)
    if _refused:
        return JsonResponse({'success': False, 'error': _refused}, status=403)

    emp_type = data.get('emp_type')
    employee_id = data.get('employee_id')
    category = data.get('category')
    total_amount = data.get('total_amount')
    split_months = data.get('split_months', 1)
    start_year = data.get('start_year')
    start_month = data.get('start_month')
    note = data.get('note', '')

    if not all([emp_type, employee_id, category, total_amount, start_year, start_month]):
        return JsonResponse({'success': False, 'error': 'Missing required fields'}, status=400)

    if category not in valid_deduction_codes():
        return JsonResponse({'success': False, 'error': 'Invalid category'}, status=400)

    # Phase 2 — per-type rules from the Deduction Master. `dtype` is None when
    # the master table has not been seeded, in which case no extra rule applies
    # and this behaves exactly as it did before.
    dtype = DeductionType.objects.filter(code=category).first()
    if dtype:
        if not dtype.is_active:
            return JsonResponse({
                'success': False,
                'error': f'{dtype.name} is no longer available for new entries.',
            }, status=400)
        if not dtype.allow_manual_entry:
            # Deliberately generic. Types are off the menu for two different
            # reasons - payroll derives some (leave, late), another module
            # writes others (paid holidays, loans), and one is simply not
            # recorded this way any more (visa status change, now raised on
            # the Loans page) - and the old wording asserted the first reason
            # for all of them, which was untrue for most.
            return JsonResponse({
                'success': False,
                'error': f'{dtype.name} is not available for manual entry.',
            }, status=400)
        if not dtype.allow_split_months and int(split_months or 1) > 1:
            return JsonResponse({
                'success': False,
                'error': f'{dtype.name} cannot be spread over multiple months.',
            }, status=400)
        if dtype.requires_note and not (note or '').strip():
            return JsonResponse({
                'success': False,
                'error': f'{dtype.name} requires a note explaining the entry.',
            }, status=400)

    if emp_type == 'inhouse':
        try:
            employee = Employee.objects.get(id=employee_id)
        except Employee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
        fk_kwargs = {'employee': employee}
    elif emp_type == 'remote':
        try:
            employee = RemoteEmployee.objects.get(id=employee_id)
        except RemoteEmployee.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
        fk_kwargs = {'remote_employee': employee}
    else:
        return JsonResponse({'success': False, 'error': 'Invalid employee type'}, status=400)

    # Phase 2 (12 Dec 2026): nothing new lands in a signed-off month.
    from payroll import services_run_workflow as _wf
    try:
        _closed = _wf.closed_month_for(fk_kwargs, _wf.months_of(start_year, start_month, split_months))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid month'}, status=400)
    if _closed:
        return JsonResponse({'success': False, 'error': _wf.closed_month_message(_closed)}, status=409)
    # 7th-of-month cutoff (bhoopal, 13 Dec 2026).
    from . import services_pay_terms as _pt
    try:
        _late = _pt.cutoff_refusal(request.user, int(start_year), int(start_month), 'This entry')
    except (TypeError, ValueError):
        _late = None
    if _late:
        return JsonResponse({'success': False, 'error': _late}, status=403)

    # ---- Phase 4: deduction limits ------------------------------------
    # Checked BEFORE the entry is written, so a blocking rule refuses rather
    # than creating a breach and reporting it afterwards. With no active rule
    # this is a no-op — the engine ships with nothing enabled.
    try:
        _per_month = Decimal(str(total_amount)) / max(1, int(split_months or 1))
        _blocking, _warning, _uneval = check_proposed_deduction(
            employee, emp_type, category, _per_month,
            int(start_year), int(start_month))
    except Exception:
        # A limits engine must never be the reason payroll data cannot be
        # recorded. Log it and let the entry through rather than blocking on
        # our own failure.
        logger.exception('Deduction rule check failed — entry allowed through')
        _blocking, _warning, _uneval = [], [], []

    if _blocking:
        return JsonResponse({
            'success': False,
            'error': 'Blocked by ' + ('; '.join(
                f'{r.rule.name} ({r.reason})' for r in _blocking)),
            'rule_blocked': True,
        }, status=400)

    try:
        entry = DeductionEntry.objects.create(
            **fk_kwargs,
            category=category,
            total_amount=Decimal(str(total_amount)),
            currency=employee.currency,
            split_months=max(1, int(split_months)),
            start_year=int(start_year),
            start_month=int(start_month),
            note=note,
            status=DeductionEntry.STATUS_PENDING,
            created_by=request.user.username,
        )
    except (ValueError, TypeError) as e:
        return JsonResponse({'success': False, 'error': f'Invalid data: {e}'}, status=400)
    from attendance.audit import log_audit as _la
    from attendance.models import AuditLog as _AL
    _la(request.user.username, _AL.ACTION_CREATE, entry,
        changes={'total_amount': [None, str(entry.total_amount)], 'category': [None, entry.category]},
        note=f'Entered, awaiting HR check: {_dc._describe(entry)}'[:255])

    logger.info(
        "DeductionEntry added: %s %s %s by %s",
        employee.name, category, total_amount, request.user.username,
    )
    return JsonResponse({
        'success': True,
        'pending': True,
        'message': 'Saved. It counts in pay once HR checks and confirms it.',
        # Warn-level breaches and rules that could not be evaluated are
        # surfaced rather than swallowed: the entry was allowed, and the
        # person who made it should know a ceiling was passed.
        'warnings': [f'{r.rule.name}: {r.reason}' for r in _warning],
        'unevaluated': [f'{r.rule.name}: {r.reason}' for r in _uneval],
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def delete_deduction_entry(request, deduction_id):
    """Delete a DeductionEntry."""
    try:
        entry = DeductionEntry.all_objects.get(id=deduction_id)
    except DeductionEntry.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Deduction not found'}, status=404)
    from attendance.views.utils import is_super_admin
    if (entry.status == DeductionEntry.STATUS_CONFIRMED and entry.created_by
            and not is_super_admin(request.user)):
        # Phase 6: a confirmed hand entry is part of checked pay; only a super
        # admin may remove it (bhoopal's delete rule).
        return JsonResponse({'success': False, 'error': (
            'This entry was checked and confirmed by HR. Only a super admin can delete it.')}, status=403)
    if (entry.note or '').startswith('[os-carry:'):
        # Deleting it would lose the balance: the source month no longer
        # counts it as owed. Change the source month's payment instead.
        return JsonResponse({'success': False, 'error': (
            'This is a balance moved from an earlier part-paid month. To change it, '
            'change or unmark that month\'s payment.')}, status=409)

    from payroll import services_run_workflow as _wf
    _fk = {'employee_id': entry.employee_id} if entry.employee_id else {'remote_employee_id': entry.remote_employee_id}
    _closed = _wf.closed_month_for(_fk, _wf.months_of(entry.start_year, entry.start_month, entry.split_months))
    if _closed:
        return JsonResponse({'success': False, 'error': _wf.closed_month_message(_closed)}, status=409)

    logger.info("DeductionEntry deleted: id=%s by %s", deduction_id, request.user.username)
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    log_audit(request.user.username, AuditLog.ACTION_DELETE, entry,
              changes={'category': [entry.category, None], 'total_amount': [str(entry.total_amount), None],
                       'start': [f'{entry.start_year}-{entry.start_month:02d}', None],
                       'split_months': [entry.split_months, None]},
              note='Deduction/addition deleted')
    entry.delete()
    return JsonResponse({'success': True})


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def _dc_pending(co):
    from payroll import services_deduction_confirm as _dc
    return _dc.waiver_pending(co)


def toggle_carryover_skip(request, carryover_id):
    """Waive (or restore) a single carried-over deduction month.

    Skipping excludes the record from live deduction totals (it is treated as
    forgiven, not recovered) without deleting its history. Toggling back
    un-skips it, restoring normal recovery.
    """
    try:
        co = DeductionCarryover.objects.get(id=carryover_id)
    except DeductionCarryover.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Carryover record not found'}, status=404)

    try:
        data = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError:
        data = {}
    skip = data.get('skip', not co.is_skipped)

    from payroll import services_run_workflow as _wf
    _fk = {'employee_id': co.employee_id} if co.employee_id else {'remote_employee_id': co.remote_employee_id}
    _closed = _wf.closed_month_for(_fk, [(co.to_year, co.to_month)])
    if _closed:
        return JsonResponse({'success': False, 'error': _wf.closed_month_message(_closed, 'This carried balance')}, status=409)
    if skip and not co.is_skipped:
        # Phase 6 (12 Dec 2026): one person asks, HR checks and confirms.
        from payroll import services_deduction_confirm as _dc
        if _dc.waiver_pending(co) and co.waiver_requested_by != request.user.username:
            _refused = _dc.confirm_waiver(co, request.user)
            if _refused:
                return JsonResponse({'success': False, 'error': _refused}, status=403)
            return JsonResponse({'success': True, 'is_skipped': True})
        if not (data.get('reason') or '').strip():
            return JsonResponse({'success': False, 'error': 'Give a reason for waiving this balance.'}, status=400)
        _dc.request_waiver(co, request.user, data.get('reason'))
        return JsonResponse({'success': True, 'is_skipped': False, 'pending': True,
                             'message': 'Waiver requested. The balance is still recovered until HR checks and confirms it.'})
    if not skip and _dc_pending(co):
        from payroll import services_deduction_confirm as _dc
        _dc.clear_waiver_request(co, request.user, 'withdrawn')
        return JsonResponse({'success': True, 'is_skipped': False})
    if skip and not (data.get('reason') or '').strip():
        return JsonResponse({'success': False, 'error': 'Give a reason for waiving this balance.'}, status=400)

    co.is_skipped = bool(skip)
    if co.is_skipped:
        co.skipped_at = timezone.now()
        co.skipped_by = request.user.username
        co.skip_reason = (data.get('reason') or '')[:255]
    else:
        co.skipped_at = None
        co.skipped_by = ''
        co.skip_reason = ''
    co.save(update_fields=['is_skipped', 'skipped_at', 'skipped_by', 'skip_reason'])
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    log_audit(request.user.username, AuditLog.ACTION_UPDATE, co,
              changes={'is_skipped': [not co.is_skipped, co.is_skipped]},
              note=(f'Carried balance waived: {co.skip_reason}' if co.is_skipped
                    else 'Carried balance waiver withdrawn')[:255])

    emp = co.employee or co.remote_employee
    logger.info(
        "DeductionCarryover %s: id=%s employee=%s %s/%s by %s",
        'skipped' if co.is_skipped else 'unskipped',
        carryover_id, emp.name if emp else '?', co.from_month, co.from_year, request.user.username,
    )
    return JsonResponse({'success': True, 'is_skipped': co.is_skipped})


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["GET"])
def autofill_deduction(request):
    """Return auto-computed leave/late deduction amounts for an in-house employee."""
    try:
        employee_id = int(request.GET.get('employee_id'))
        year = int(request.GET.get('year'))
        month = int(request.GET.get('month'))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid parameters'}, status=400)

    try:
        employee = Employee.objects.get(id=employee_id)
    except Employee.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

    _, days_in_month = calendar.monthrange(year, month)
    summary = MonthlySummary.objects.filter(employee=employee, year=year, month=month).first()

    if not summary or not employee.salary or employee.payroll_type == 'performance':
        return JsonResponse({'success': True, 'leave_amount': 0.0, 'late_amount': 0.0})

    salary = float(employee.salary)
    daily_rate = salary / days_in_month
    absent_days = summary.leave_days or 0
    late_days = summary.late_days or 0
    late_half_days = late_days // 3

    return JsonResponse({
        'success': True,
        'leave_amount': round(daily_rate * absent_days, 2),
        'late_amount': round(daily_rate * late_half_days * 0.5, 2),
        'daily_rate': round(daily_rate, 2),
        'absent_days': absent_days,
        'late_days': late_days,
        'late_half_days': late_half_days,
    })


# ============================================
# Payslip Download
# ============================================

def _amount_in_words(amount):
    """Convert a numeric amount (integer AED) to English words for payslips."""
    ones = [
        '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
        'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
        'Seventeen', 'Eighteen', 'Nineteen',
    ]
    tens_words = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']

    def below_thousand(n):
        if n == 0:
            return ''
        if n < 20:
            return ones[n]
        if n < 100:
            rem = ones[n % 10]
            return tens_words[n // 10] + (' ' + rem if rem else '')
        rem = below_thousand(n % 100)
        return ones[n // 100] + ' Hundred' + (' ' + rem if rem else '')

    n = int(round(abs(amount)))
    if n == 0:
        return 'Zero Only'

    parts = []
    if n >= 1_000_000:
        parts.append(below_thousand(n // 1_000_000) + ' Million')
        n %= 1_000_000
    if n >= 1000:
        parts.append(below_thousand(n // 1000) + ' Thousand')
        n %= 1000
    if n > 0:
        parts.append(below_thousand(n))
    return ' '.join(parts) + ' Only'


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def download_payslip(request, emp_type, emp_id):
    """Render a printable HTML payslip for one employee for the selected month."""
    selected_month, selected_year = get_selected_month_year(request)
    month_name = MONTH_NAMES[selected_month]

    if emp_type == 'inhouse':
        emp = get_object_or_404(Employee, id=emp_id)
        paid_record = PaidSalaryRecord.objects.filter(
            employee=emp, year=selected_year, month=selected_month
        ).first()
    else:
        emp = get_object_or_404(RemoteEmployee, id=emp_id)
        paid_record = PaidSalaryRecord.objects.filter(
            remote_employee=emp, year=selected_year, month=selected_month
        ).first()

    if paid_record and paid_record.snapshot:
        # Employee's salary for this month is locked via "Mark as Paid" — render
        # from that immutable snapshot instead of recomputing live, so the payslip
        # always matches the locked Payroll Summary figure even if attendance,
        # deductions, salary, or the payroll formula change afterward.
        snap = paid_record.snapshot
        salary = float(snap.get('salary') or 0)
        days_in_month = snap.get('days_in_period') or 0
        absent_days_display = snap.get('absent_days') or 0
        # Locked/paid snapshots never captured a per-component salary
        # breakdown (only the flat gross) — this branch is intentionally left
        # exactly as it always computed, per the rule that PaidSalaryRecord
        # snapshots are never retroactively altered. housing/transport/phone
        # are always 0 here; other_allowance_full carries the same 60% figure
        # this locked payslip always showed.
        if salary:
            basic_full = round(salary * 0.40, 2)
            other_allowance_full = round(salary * 0.60, 2)
        else:
            basic_full = 0.0
            other_allowance_full = 0.0
        housing_full = 0.0
        transport_full = 0.0
        phone_full = 0.0
        # A fixed-salary row's commission was record-only until it began to
        # be paid (fixed_commission_paid, 13 Dec 2026).
        commission = ((snap.get('fixed_commission_amount', snap.get('commission', 0.0))
                       if snap.get('fixed_commission_paid') else 0.0)
                      if snap.get('is_fixed_salary') else snap.get('commission', 0.0))
        incentives = snap.get('incentives', 0.0)
        cat = snap.get('deductions_breakdown', {})
        advance_ded = round(cat.get('advance', 0.0), 2)
        leave_deduction = round(cat.get('leave_deduction', 0.0), 2)
        late_deduction = round(cat.get('late_deduction', 0.0), 2)
        other_ded = round(
            cat.get('other_deduction', 0.0) + cat.get('visa_status_change', 0.0)
            + cat.get('clawback', 0.0) + snap.get('reductions', 0.0), 2
        )
        additions = round(
            cat.get('paid_leave', 0.0) + cat.get('last_month_balance', 0.0)
            + cat.get('other_addition', 0.0), 2
        )
        carryover_ded = round(snap.get('carryover_in', 0.0), 2)
        incentives_commission = round(incentives + commission, 2)
        total_earnings = round(basic_full + housing_full + transport_full + phone_full + other_allowance_full + incentives_commission + additions, 2)
        net_salary = round(snap.get('final_salary', 0.0), 2)
        total_deductions = round(total_earnings - net_salary, 2)
        salary_words = _amount_in_words(net_salary) if net_salary > 0 else 'Zero Only'
        return _render_payslip_response(
            request, emp, emp_type, selected_year, selected_month, month_name,
            days_in_month, absent_days_display, salary,
            basic_full, housing_full, transport_full, phone_full, other_allowance_full,
            incentives_commission, additions, leave_deduction, late_deduction,
            advance_ded, other_ded, carryover_ded, total_earnings, total_deductions,
            net_salary, salary_words,
        )

    salary = float(emp.salary) if emp.salary else 0.0

    # Use the employee's salary cycle as it was for this month — same logic as the payroll dashboard.
    from attendance.services_salary_cycle import get_employee_pay_period
    period_start, period_end, days_in_period, total_holidays = get_employee_pay_period(
        emp, selected_year, selected_month
    )
    days_in_month = days_in_period  # "Total No. of days" on the payslip

    # --- Payroll figures (identical path to the dashboard) ---
    if emp_type == 'inhouse' and emp.department == 'Admin':
        payroll = _get_inhouse_payroll_row(
            emp, selected_year, selected_month,
            period_start, period_end, total_holidays,
            days_in_period=days_in_period,
        )
        daily_rate = payroll['daily_rate']
        absent_days = payroll['absent_days']
        half_days = payroll['half_days']
        late_half_days = payroll['late_half_days']
        incentives = payroll['incentives']
        commission = payroll['commission']
        reductions = payroll['reductions']
        annual_leave_compensation = payroll['annual_leave_compensation']
        annual_leave_extra_deduction = payroll['annual_leave_extra_deduction']
        total_deduction_days = payroll['total_deduction_days']
        absent_days_display = round(total_deduction_days, 2)
        # Real Basic/Housing/Transport/Phone/Other breakdown from the
        # employee's approved SalaryStructure (Phase 5) — no approved
        # structure on file means we can't print an accurate payslip.
        if not payroll['has_salary_structure']:
            return _render_payslip_missing_structure(request, emp, selected_year, selected_month, month_name)
        basic_full = payroll['basic_salary']
        housing_full = payroll['housing_allowance']
        transport_full = payroll['transport_allowance']
        phone_full = payroll['phone_allowance']
        other_allowance_full = payroll['other_allowance_amt']
        # Attendance-based deduction components
        att_leave_ded = round(daily_rate * (absent_days + half_days * 0.5)
                              - annual_leave_compensation + annual_leave_extra_deduction, 2)
        att_late_ded = round(daily_rate * (late_half_days * 0.5), 2)
    else:
        banks = list(Bank.objects.filter(is_active=True).order_by('name'))
        payroll = _get_sales_payroll_row(
            emp, selected_year, selected_month, emp_type, banks,
            days_in_period, total_holidays,
            period_start=period_start, period_end=period_end,
        )
        incentives = payroll['incentives']
        commission = ((payroll.get('fixed_commission_amount', payroll['commission'])
                       if payroll.get('fixed_commission_paid') else 0.0)
                      if payroll.get('is_fixed_salary') else payroll['commission'])
        reductions = payroll['reductions']
        absent_days_display = payroll.get('absent_days', 0)
        raw_salary = payroll.get('salary', 0.0)
        if emp_type == 'inhouse':
            # In-house Sales employee — SalaryStructure applies to them too
            # (it's not Admin-department-specific), so use the real breakdown
            # the same way as the Admin branch above.
            _salary_structure = get_effective_salary_structure(emp, period_end)
            if not _salary_structure:
                return _render_payslip_missing_structure(request, emp, selected_year, selected_month, month_name)
            basic_full = float(_salary_structure.basic)
            housing_full = float(_salary_structure.housing)
            transport_full = float(_salary_structure.transport)
            # Phase E9 — phone is not a salary component; fold any residual
            # amount into Other so the payslip's earnings lines still add up
            # to the gross. See _get_inhouse_payroll_row for the full note.
            phone_full = 0.0
            other_allowance_full = float(_salary_structure.other_allowance) + float(_salary_structure.phone)
        else:
            # Remote employees have no SalaryStructure model to draw from —
            # keep the existing flat-salary Basic 40% / Other Allowance 60%
            # split, unchanged from before this fix.
            if raw_salary:
                basic_full = round(raw_salary * 0.40, 2)
                other_allowance_full = round(raw_salary * 0.60, 2)
            else:
                basic_full = 0.0
                other_allowance_full = 0.0
            housing_full = 0.0
            transport_full = 0.0
            phone_full = 0.0
        al_comp = payroll.get('annual_leave_compensation', 0.0)
        att_leave_ded = max(0.0, payroll.get('deduction', 0.0) - al_comp)
        att_late_ded = 0.0

    # --- Active DeductionEntry records for this month ---
    target_idx = selected_year * 12 + (selected_month - 1)
    if emp_type == 'inhouse':
        deduction_entries = list(DeductionEntry.objects.filter(employee=emp))
    else:
        deduction_entries = list(DeductionEntry.objects.filter(remote_employee=emp))

    advance_ded = 0.0
    leave_ded_manual = 0.0
    late_ded_manual = 0.0
    other_ded_manual = 0.0
    additions = 0.0
    for entry in deduction_entries:
        start_idx = entry.start_year * 12 + (entry.start_month - 1)
        if start_idx <= target_idx < start_idx + entry.split_months:
            amt = float(entry.amount_at(target_idx))
            if entry.category == 'advance':
                advance_ded += amt
            elif entry.category in ('paid_leave', 'last_month_balance', 'other_addition'):
                additions += amt
            elif entry.category == 'leave_deduction':
                leave_ded_manual += amt
            elif entry.category == 'late_deduction':
                late_ded_manual += amt
            elif entry.category in ('visa_status_change', 'clawback', 'other_deduction'):
                other_ded_manual += amt

    advance_ded = round(advance_ded, 2)
    additions = round(additions, 2)
    # Combine attendance-based with manual entries; include PA reductions in other
    leave_deduction = round(att_leave_ded + leave_ded_manual, 2)
    late_deduction = round(att_late_ded + late_ded_manual, 2)
    other_ded = round(other_ded_manual + reductions, 2)

    incentives_commission = round(incentives + commission, 2)
    total_earnings = round(basic_full + housing_full + transport_full + phone_full + other_allowance_full + incentives_commission + additions, 2)

    # Carryover deduction (overflow from prior month that went negative)
    if emp_type == 'inhouse':
        _co = DeductionCarryover.objects.filter(employee=emp, to_year=selected_year, to_month=selected_month).first()
    else:
        _co = DeductionCarryover.objects.filter(remote_employee=emp, to_year=selected_year, to_month=selected_month).first()
    carryover_ded = round(float(_co.overflow_amount), 2) if _co else 0.0

    # Derive net from payroll['net_payroll'] — avoids rounding drift that accumulates
    # when daily_rate (already rounded to 2dp in the dict) is multiplied per-component.
    # Formula mirrors the dashboard's final_salary: net_payroll + bridge_adj - ded_entries - carryover + add_entries.
    # bridge_adj is added back for Admin employees because the payslip excludes bridge Sundays
    # (the dashboard compensates the same way in its final_salary calculation).
    # payroll['net_payroll'] already deducted reductions, so only DeductionEntry items and carryover are subtracted here.
    _ded_entries = advance_ded + leave_ded_manual + late_ded_manual + other_ded_manual
    if emp_type == 'inhouse' and emp.department == 'Admin':
        _bridge_adj = payroll.get('bridge_sunday_count', 0) * payroll['daily_rate']
        net_salary = round(payroll['net_payroll'] + _bridge_adj + additions - _ded_entries - carryover_ded, 2)
    else:
        net_salary = round(payroll['net_payroll'] + additions - _ded_entries - carryover_ded, 2)
    total_deductions = round(total_earnings - net_salary, 2)

    salary_words = _amount_in_words(net_salary) if net_salary > 0 else 'Zero Only'

    return _render_payslip_response(
        request, emp, emp_type, selected_year, selected_month, month_name,
        days_in_month, absent_days_display, salary,
        basic_full, housing_full, transport_full, phone_full, other_allowance_full,
        incentives_commission, additions, leave_deduction, late_deduction,
        advance_ded, other_ded, carryover_ded, total_earnings, total_deductions,
        net_salary, salary_words,
    )


def _render_payslip_missing_structure(request, emp, selected_year, selected_month, month_name):
    """Clear error page instead of a guessed payslip when the employee has no
    approved SalaryStructure covering this pay period (Phase 5 salary revision
    workflow). Registers nothing in GeneratedDocument since no payslip was
    actually produced."""
    logger.warning(
        "Payslip blocked for %s %s/%s — no approved SalaryStructure on file",
        emp.name, selected_month, selected_year,
    )
    return render(request, 'payroll/payslip_missing_structure.html', {
        'emp': emp,
        'month_name': month_name,
        'selected_year': selected_year,
        'selected_month': selected_month,
    }, status=422)


def _render_payslip_response(
    request, emp, emp_type, selected_year, selected_month, month_name,
    days_in_month, absent_days_display, salary,
    basic_full, housing_full, transport_full, phone_full, other_allowance_full,
    incentives_commission, additions, leave_deduction, late_deduction,
    advance_ded, other_ded, carryover_ded, total_earnings, total_deductions,
    net_salary, salary_words,
):
    """Register the GeneratedDocument entry and render the payslip HTML.
    Shared by the live-computed path and the locked-snapshot (Mark as Paid) path."""
    if emp_type == 'inhouse':
        _gdoc, _ = GeneratedDocument.objects.get_or_create(
            doc_type='payslip', employee=emp, year=selected_year, month=selected_month,
            defaults={'remote_employee': None},
        )
    else:
        _gdoc, _ = GeneratedDocument.objects.get_or_create(
            doc_type='payslip', remote_employee=emp, year=selected_year, month=selected_month,
            defaults={'employee': None},
        )

    logger.info("Payslip viewed for %s %s/%s by %s", emp.name, selected_month, selected_year, request.user.username)
    return render(request, 'payroll/payslip.html', {
        'emp': emp,
        'month_name': month_name,
        'selected_month': selected_month,
        'selected_year': selected_year,
        'days_in_month': days_in_month,
        'absent_days_display': absent_days_display,
        'salary': salary,
        'basic_full': basic_full,
        'housing_full': housing_full,
        'transport_full': transport_full,
        'phone_full': phone_full,
        'allowance_full': other_allowance_full,
        'incentives_commission': incentives_commission,
        'additions': additions,
        'leave_deduction': leave_deduction,
        'late_deduction': late_deduction,
        'advance_ded': advance_ded,
        'other_ded': other_ded,
        'carryover_ded': carryover_ded,
        'total_earnings': total_earnings,
        'total_deductions': total_deductions,
        'net_salary': net_salary,
        'salary_words': salary_words,
        'doc_ref': _gdoc.ref,
    })


# ============================================
# Payslip History (searchable archive of Mark-as-Paid records)
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def payslip_history(request):
    """Searchable archive of every payslip ever locked via Mark as Paid, for
    any employee — in-house or remote, active or since left — across all months.
    Each row links to the existing payslip view, which already renders from the
    locked PaidSalaryRecord snapshot when one exists for that employee/month."""
    search = request.GET.get('q', '').strip()
    year_filter = request.GET.get('year', '').strip()
    month_filter = request.GET.get('month', '').strip()
    type_filter = request.GET.get('type', '').strip()

    records = PaidSalaryRecord.objects.select_related('employee', 'remote_employee').filter(
        snapshot__isnull=False
    )

    if search:
        records = records.filter(
            Q(employee__name__icontains=search) | Q(remote_employee__name__icontains=search)
        )
    if year_filter.isdigit():
        records = records.filter(year=int(year_filter))
    if month_filter.isdigit():
        records = records.filter(month=int(month_filter))
    if type_filter == 'inhouse':
        records = records.filter(employee__isnull=False)
    elif type_filter == 'remote':
        records = records.filter(remote_employee__isnull=False)

    records = records.order_by('-year', '-month', 'employee__name', 'remote_employee__name')
    total_count = records.count()

    paginator = Paginator(records, 50)
    page_obj = paginator.get_page(request.GET.get('page', 1))

    rows = []
    for rec in page_obj:
        emp = rec.employee or rec.remote_employee
        emp_type = 'inhouse' if rec.employee_id else 'remote'
        snap = rec.snapshot or {}
        rows.append({
            'record': rec,
            'employee': emp,
            'employee_type': emp_type,
            'department': snap.get('department') or getattr(emp, 'department', '') or '',
            'designation': snap.get('designation', ''),
            'month_name': MONTH_NAMES[rec.month] if 1 <= rec.month <= 12 else rec.month,
            'final_salary': rec.final_salary,
            'currency': rec.currency,
            'paid_at': rec.paid_at,
            'paid_by': rec.paid_by,
        })

    available_years = list(
        PaidSalaryRecord.objects.order_by().values_list('year', flat=True).distinct().order_by('-year')
    )

    return render(request, 'payroll/payslip_history.html', {
        'rows': rows,
        'page_obj': page_obj,
        'search': search,
        'year_filter': year_filter,
        'month_filter': month_filter,
        'type_filter': type_filter,
        'available_years': available_years,
        'months': MONTH_CHOICES,
        'total_count': total_count,
    })


# ============================================
# Advance Payment Voucher (print view)
# ============================================

@login_required
@user_passes_test(section_required('payroll'))
def advance_voucher_download(request):
    """Render a printable payment voucher page for an advance deduction."""
    entry_id = request.GET.get('entry_id')
    try:
        year = int(request.GET.get('year', 0))
        month = int(request.GET.get('month', 0))
    except (TypeError, ValueError):
        from django.http import Http404
        raise Http404("Invalid parameters.")

    entry = get_object_or_404(DeductionEntry, pk=entry_id, category='advance')
    emp = entry.employee or entry.remote_employee
    emp_type = 'inhouse' if entry.employee_id else 'remote'

    _month_full = {
        1: 'January', 2: 'February', 3: 'March', 4: 'April',
        5: 'May', 6: 'June', 7: 'July', 8: 'August',
        9: 'September', 10: 'October', 11: 'November', 12: 'December',
    }

    e_start = entry.start_year * 12 + (entry.start_month - 1)
    target_idx = year * 12 + (month - 1)

    # Register document and get stable reference ID
    _gdoc, _ = GeneratedDocument.objects.get_or_create(
        doc_type='advance_voucher',
        deduction_entry=entry,
        year=year,
        month=month,
        defaults={
            'employee': entry.employee,
            'remote_employee': entry.remote_employee,
        },
    )

    advance_entries = [{
        'voucher_no': _gdoc.ref,
        'date': entry.created_at.date(),
        'towards': entry.note if entry.note else 'Cash Advance',
        'total_amount': float(entry.total_amount),
        'installment_amount': float(entry.installment_amount),
        'split_months': entry.split_months,
        'installment_num': target_idx - e_start + 1,
    }]

    return render(request, 'payroll/advance_voucher.html', {
        'emp': emp,
        'emp_type': emp_type,
        'advance_entries': advance_entries,
        'month': month,
        'year': year,
        'month_name': _month_full.get(month, str(month)),
    })


# ============================================
# Exchange Rate API
# ============================================

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def save_exchange_rate(request):
    """Save or update the exchange rate for a foreign currency (INR, NPR, ...) for a given month."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    currency = (data.get('currency') or 'INR').strip().upper()
    year = data.get('year')
    month = data.get('month')
    rate = data.get('rate')

    if currency not in FOREIGN_CURRENCIES:
        return JsonResponse({'success': False, 'error': 'Currency must be one of: ' + ', '.join(FOREIGN_CURRENCIES)}, status=400)
    if not all([year, month, rate]):
        return JsonResponse({'success': False, 'error': 'year, month, and rate are required'}, status=400)

    try:
        rate_val = Decimal(str(rate))
        if rate_val <= 0:
            raise ValueError
    except (ValueError, Exception):
        return JsonResponse({'success': False, 'error': 'Rate must be a positive number'}, status=400)

    # Phase 3 (12 Dec 2026): a signed-off month's rate is fixed.
    # Standing rule (13 Dec 2026): a new or changed rate waits for a second
    # person (Held changes); the applier re-checks the month and audits.
    from payroll.services_contests import month_closed
    from attendance import services_held_changes as held
    from payroll.services_held_settings import KIND_EXCHANGE_RATE, exchange_rate_target
    _prev = ExchangeRate.objects.filter(currency=currency, year=int(year), month=int(month)).first()
    if _prev is not None and _prev.rate == rate_val:
        return JsonResponse({'success': True, 'currency': currency, 'rate': float(_prev.rate),
                             'created': False, 'unchanged': True})
    if _prev is not None and month_closed(int(year), int(month)):
        return JsonResponse({'success': False, 'error': (
            'This month is approved or frozen, so its exchange rate can no longer change.')}, status=409)
    change = held.request(
        KIND_EXCHANGE_RATE, exchange_rate_target(currency, year, month),
        {'currency': currency, 'year': int(year), 'month': int(month), 'rate': str(rate_val)},
        request.user,
        f"1 AED = {rate_val} {currency} for {int(month):02d}/{year}"
        + (f" (was {_prev.rate})" if _prev else ''),
        previous={'rate': str(_prev.rate)} if _prev else {},
        reason=(data.get('reason') or '').strip())
    return JsonResponse({'success': True, 'held': True, 'held_id': change.pk,
                         'currency': currency, 'message': held.HELD_MESSAGE})


# ============================================
# Test / Simplified Payroll Dashboard
# ============================================

def _snapshot_bank_counts(bank_submissions, banks):
    """Per-bank counts from a paid snapshot, aligned to today's bank columns.

    A snapshot records the banks that were active when the month was paid. The
    dashboard draws one column per bank active *now*, so reading the snapshot
    by position shifts every count once the bank list changes: AFS, added
    after Jan-Sep 2026 were paid and sorting first, put each paid row's
    MASHREQ count under AFS and left the row a cell short. Match by bank id
    instead; a bank absent from the snapshot shows 0.
    """
    by_id = {bs.get('bank_id'): bs.get('count', 0) for bs in bank_submissions}
    return [by_id.get(b.id, 0) for b in banks]


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def payroll_dashboard(request):
    """Payroll dashboard with 4 tables by employee category."""
    selected_month, selected_year = get_selected_month_year(request)

    # Phase 2 — which deduction codes the "Other" column absorbs, read once
    # from the Deduction Master. Deliberately hoisted: this is consulted per
    # employee below, and a query inside that loop would cost one round trip
    # per person on every dashboard load.
    _OTHER_CATS = other_rollup_codes()

    # Legacy frozen-month protection: if this month was previously frozen with the
    # old payroll system, skip carryover mutations so the historical DB state is
    # not overwritten.  PaidSalaryRecord overlay (populated by convert_frozen_to_paid)
    # will display the locked values instead.
    frozen_obj = FrozenPayrollMonth.objects.filter(
        year=selected_year, month=selected_month
    ).first()
    is_frozen = frozen_obj is not None

    # Default pay period (21st prev → 20th current) used for header display
    if selected_month == 1:
        prev_month, prev_year = 12, selected_year - 1
    else:
        prev_month, prev_year = selected_month - 1, selected_year
    default_period_start = datetime.date(prev_year, prev_month, 21)
    default_period_end = datetime.date(selected_year, selected_month, 20)
    default_days = (default_period_end - default_period_start).days + 1
    default_holidays = _count_holidays_in_period(default_period_start, default_period_end)

    # Per-employee pay period cache (keyed by employee pk — a period now
    # depends on that employee's own cycle-change history, not just a
    # shared cycle_start_day, since changes are clipped to an exact date)
    _period_cache = {}

    def _emp_period(emp):
        from attendance.services_salary_cycle import get_employee_pay_period
        if emp.pk not in _period_cache:
            _period_cache[emp.pk] = get_employee_pay_period(emp, selected_year, selected_month)
        return _period_cache[emp.pk]

    banks = list(Bank.objects.filter(is_active=True).order_by('name'))
    banks_json = json.dumps([
        {'id': b.id, 'name': b.name, 'rate': float(b.per_account_charge),
         'inr_rate': float(b.inr_per_account_charge) if b.inr_per_account_charge else None}
        for b in banks
    ])

    # Roster is scoped to who was actually employed at some point during the
    # selected month (joining_date/leaving_date), not `is_active` — otherwise
    # every month shows today's active headcount regardless of which month is
    # selected. See payroll.services.employed_in_month.
    all_inhouse_tcr_ids = set(
        employed_in_month(Employee.objects.all(), selected_year, selected_month)
        .exclude(tcr_id__isnull=True).exclude(tcr_id='')
        .values_list('tcr_id', flat=True)
    )

    # Table 1: Admin In-House
    admin_inhouse_emps = list(employed_in_month(
        Employee.objects.filter(department='Admin'), selected_year, selected_month
    ).order_by('name'))
    admin_inhouse_rows = []
    for emp in admin_inhouse_emps:
        p_start, p_end, p_days, p_hols = _emp_period(emp)
        admin_inhouse_rows.append(
            _get_inhouse_payroll_row(emp, selected_year, selected_month, p_start, p_end, p_hols, days_in_period=p_days)
        )

    # Table 2: Admin Remote
    admin_remote_qs = employed_in_month(
        RemoteEmployee.objects.filter(department='Admin'), selected_year, selected_month
    )
    if all_inhouse_tcr_ids:
        admin_remote_qs = admin_remote_qs.exclude(tcr_id__in=all_inhouse_tcr_ids)
    admin_remote_emps = list(admin_remote_qs.order_by('name'))
    admin_remote_rows = []
    for emp in admin_remote_emps:
        p_start, p_end, p_days, p_hols = _emp_period(emp)
        _row = _get_sales_payroll_row(emp, selected_year, selected_month, 'remote', banks, p_days, p_hols, period_start=p_start, period_end=p_end)
        _attach_gross_breakdown(_row, p_end)
        admin_remote_rows.append(_row)

    # Table 3: Sales - Fixed Salary (is_fixed_salary=True)
    sales_fixed_inhouse_emps = list(employed_in_month(
        Employee.objects.filter(department='Sales', is_fixed_salary=True),
        selected_year, selected_month
    ).order_by('name'))
    sales_fixed_remote_qs = employed_in_month(
        RemoteEmployee.objects.filter(is_fixed_salary=True).exclude(department='Admin'),
        selected_year, selected_month
    )
    if all_inhouse_tcr_ids:
        sales_fixed_remote_qs = sales_fixed_remote_qs.exclude(tcr_id__in=all_inhouse_tcr_ids)
    sales_fixed_remote_emps = list(sales_fixed_remote_qs.order_by('name'))
    sales_fixed_rows = []
    for emp in sales_fixed_inhouse_emps:
        p_start, p_end, p_days, p_hols = _emp_period(emp)
        _row = _get_sales_payroll_row(emp, selected_year, selected_month, 'inhouse', banks, p_days, p_hols, period_start=p_start, period_end=p_end)
        _attach_gross_breakdown(_row, p_end)
        sales_fixed_rows.append(_row)
    for emp in sales_fixed_remote_emps:
        p_start, p_end, p_days, p_hols = _emp_period(emp)
        _row = _get_sales_payroll_row(emp, selected_year, selected_month, 'remote', banks, p_days, p_hols, period_start=p_start, period_end=p_end)
        _attach_gross_breakdown(_row, p_end)
        sales_fixed_rows.append(_row)

    # Table 4: Sales - Performance Based (is_fixed_salary=False)
    sales_perf_inhouse_emps = list(employed_in_month(
        Employee.objects.filter(department='Sales', is_fixed_salary=False),
        selected_year, selected_month
    ).order_by('name'))
    sales_perf_remote_qs = employed_in_month(
        RemoteEmployee.objects.filter(is_fixed_salary=False).exclude(department='Admin'),
        selected_year, selected_month
    )
    if all_inhouse_tcr_ids:
        sales_perf_remote_qs = sales_perf_remote_qs.exclude(tcr_id__in=all_inhouse_tcr_ids)
    sales_perf_remote_emps = list(sales_perf_remote_qs.order_by('name'))
    sales_perf_rows = []
    for emp in sales_perf_inhouse_emps:
        p_start, p_end, p_days, p_hols = _emp_period(emp)
        _row = _get_sales_payroll_row(emp, selected_year, selected_month, 'inhouse', banks, p_days, p_hols, period_start=p_start, period_end=p_end)
        _attach_gross_breakdown(_row, p_end)
        sales_perf_rows.append(_row)
    for emp in sales_perf_remote_emps:
        p_start, p_end, p_days, p_hols = _emp_period(emp)
        _row = _get_sales_payroll_row(emp, selected_year, selected_month, 'remote', banks, p_days, p_hols, period_start=p_start, period_end=p_end)
        _attach_gross_breakdown(_row, p_end)
        sales_perf_rows.append(_row)

    # Table 4 (reference): Sales - Performance TEST — talktime-proportional daily
    # pay ("Method 2"), remote employees only. sales_perf_rows above already uses
    # this same formula (via _get_sales_payroll_row) for months >= July 2026, so
    # for those months this tab is redundant with the live one; it's kept so
    # pre-cutoff months can still be compared against what Method 2 would have paid.
    sales_perf_test_rows = []
    for emp in sales_perf_remote_emps:
        p_start, p_end, p_days, p_hols = _emp_period(emp)
        test_row = _get_sales_performance_test_row(emp, p_start, p_end, p_days, p_hols, year=selected_year, month=selected_month)
        _attach_gross_breakdown(test_row, p_end)
        live_row = _get_sales_payroll_row(
            emp, selected_year, selected_month, 'remote', banks, p_days, p_hols,
            period_start=p_start, period_end=p_end,
        )
        test_row['live_net_payroll'] = live_row['net_payroll']
        test_row['live_commission'] = live_row.get('commission', 0)
        test_row['diff'] = round(test_row['net_payroll_test'] - live_row['net_payroll'], 2)
        sales_perf_test_rows.append(test_row)
    # Totals/diff are finalized below (after the paid-snapshot overlay), since
    # already-paid employees need their "Live Net Payroll" replaced with the
    # locked snapshot value to stay consistent with the real Sales: Performance tab.

    # ---- Deductions & Additions ----
    # Table-backed since a hard-coded list KeyError'd the whole month the
    # first time a custom type had a real entry. See models.deduction_column_codes.
    _DED_COLS = deduction_column_codes()
    _ADD_COLS = addition_column_codes()
    _ALL_CATS = _DED_COLS + _ADD_COLS
    target_idx = selected_year * 12 + (selected_month - 1)
    _mnames = {1:'Jan',2:'Feb',3:'Mar',4:'Apr',5:'May',6:'Jun',7:'Jul',8:'Aug',9:'Sep',10:'Oct',11:'Nov',12:'Dec'}

    active_by_emp = _defaultdict(list)
    all_deductions_list = []
    # Labels come from the Deduction Master, not from the model's own choice
    # list: a type added there is not in DEDUCTION_CATEGORY_CHOICES, so
    # get_category_display() hands back the raw code ("loan_repayment") and
    # the statement reads like a database dump. Django's display stays as the
    # fallback for anything the master doesn't know.
    _ded_type_names = {c: n for c, n, _t in deduction_type_meta()}
    _recovery_map = _build_deduction_recovery_map()
    _today = timezone.localdate()
    _today_idx = _today.year * 12 + (_today.month - 1)
    for entry in DeductionEntry.objects.select_related('employee', 'remote_employee').order_by('-created_at'):
        emp_obj = entry.employee or entry.remote_employee
        emp_type_str = 'inhouse' if entry.employee else 'remote'
        start_idx = entry.start_year * 12 + (entry.start_month - 1)
        is_active_this_month = start_idx <= target_idx < start_idx + entry.split_months
        if is_active_this_month:
            active_by_emp[(emp_type_str, emp_obj.id)].append(entry)
        end_y, end_m = entry.end_month_year()
        end_idx = end_y * 12 + (end_m - 1)
        # "Recovered" only means something once the entry's own installment
        # schedule has actually finished (relative to *today*, not the
        # month being viewed) — an entry still mid-schedule or not yet
        # started is neither recovered nor "pending", it just hasn't run yet.
        is_upcoming = start_idx > _today_idx
        is_finished = end_idx < _today_idx
        is_recovered = is_finished and _entry_is_recovered(
            end_idx, (emp_type_str, emp_obj.id), _recovery_map, _today_idx
        )
        # Status is resolved once, here, so the tab's filter chips, the table
        # cells and the printed report all label an entry identically instead
        # of each re-deriving the same if/elif ladder.
        if is_active_this_month:
            status_key, status_label = 'active', 'Active this month'
        elif is_upcoming:
            status_key, status_label = 'upcoming', 'Upcoming'
        elif not is_finished:
            status_key, status_label = 'progress', 'In progress'
        elif entry.entry_type == 'deduction':
            status_key, status_label = (
                ('recovered', 'Recovered') if is_recovered else ('pending', 'Pending recovery')
            )
        else:
            status_key, status_label = 'completed', 'Completed'
        # Progress is measured against the month being *viewed* (not today), so
        # the column reads as "where this entry stands in the selected month".
        installments_done = max(0, min(entry.split_months, target_idx - start_idx + 1))
        installment_amt = float(entry.amount_at(target_idx))
        all_deductions_list.append({
            'id': entry.id,
            'employee': emp_obj,
            'employee_type': emp_type_str,
            'currency': entry.currency,
            'category_display': (_ded_type_names.get(entry.category)
                                 or entry.get_category_display()),
            'entry_type': entry.entry_type,
            'total_amount': float(entry.total_amount),
            'split_months': entry.split_months,
            'installment_amount': float(entry.installment_amount),
            'start_month_name': _mnames[entry.start_month],
            'start_year': entry.start_year,
            'end_month_name': _mnames[end_m],
            'end_year': end_y,
            'note': entry.note,
            'created_at': entry.created_at.strftime('%d %b %Y'),
            'is_recovered': is_recovered,
            'is_active_this_month': is_active_this_month,
            'is_upcoming': is_upcoming,
            'is_finished': is_finished,
            'status_key': status_key,
            'status_label': status_label,
            'installments_done': installments_done,
            'remaining_amount': round(
                float(entry.total_amount) - installments_done * installment_amt, 2
            ),
            # Signed impact on the selected month only — zero when the entry
            # is dormant that month, so a column of these sums to the month's
            # real net effect on payroll.
            'month_impact': round(
                (-installment_amt if entry.entry_type == 'deduction' else installment_amt)
                if is_active_this_month else 0.0, 2
            ),
            'created_sort': entry.created_at.strftime('%Y%m%d%H%M%S'),
        })

    all_payroll_inhouse = list(employed_in_month(
        Employee.objects.filter(department__in=['Admin', 'Sales']),
        selected_year, selected_month
    ).order_by('department', 'name'))
    all_payroll_remote_qs = employed_in_month(
        RemoteEmployee.objects.all(), selected_year, selected_month
    )
    if all_inhouse_tcr_ids:
        all_payroll_remote_qs = all_payroll_remote_qs.exclude(tcr_id__in=all_inhouse_tcr_ids)
    all_payroll_remote = list(all_payroll_remote_qs.order_by('name'))

    # Leavers still owing a carryover stay on the Deductions/Summary roster
    # until their final settlement exists — with no payroll row their net is 0,
    # so the loop below shows the brought-forward figure, recovers nothing and
    # re-books it into next month. Dropping them (which `employed_in_month`
    # alone did) left the last carryover row pointing at a month that never
    # displayed it. See payroll.services.leavers_with_open_carryover.
    _carry_only_inhouse = list(leavers_with_open_carryover(
        Employee.objects.all(), selected_year, selected_month).order_by('name'))
    _carry_only_remote_qs = leavers_with_open_carryover(
        RemoteEmployee.objects.all(), selected_year, selected_month)
    if all_inhouse_tcr_ids:
        _carry_only_remote_qs = _carry_only_remote_qs.exclude(tcr_id__in=all_inhouse_tcr_ids)
    _carry_only_remote = list(_carry_only_remote_qs.order_by('name'))
    carry_only_keys = ({('inhouse', e.id) for e in _carry_only_inhouse}
                       | {('remote', e.id) for e in _carry_only_remote})
    all_payroll_inhouse += [e for e in _carry_only_inhouse
                            if e.id not in {x.id for x in all_payroll_inhouse}]
    all_payroll_remote += [e for e in _carry_only_remote
                           if e.id not in {x.id for x in all_payroll_remote}]

    incoming_carryovers = DeductionCarryover.objects.filter(
        to_year=selected_year, to_month=selected_month
    ).exclude(is_skipped=True)
    carryover_by_emp = {}
    for co in incoming_carryovers:
        key = ('inhouse', co.employee_id) if co.employee_id else ('remote', co.remote_employee_id)
        carryover_by_emp[key] = float(co.overflow_amount)

    # ---- Deductions tab: employee list + month figures --------------------
    # One summary row per employee who has anything on record, built by
    # services_deduction_ledger from the same instalment expansion the
    # drill-down ledger uses — so a list row and the ledger it opens can never
    # disagree by a rounding cent. The per-employee history itself is NOT built
    # here: it is fetched from /payroll/api/deduction-ledger/ when a row is
    # opened, because rendering every employee's whole history into this page
    # would multiply its size for data almost none of which is read.
    from .services_deduction_ledger import ledger_index
    deduction_employees = ledger_index(selected_year, selected_month)

    # Build lookup from pre-computed payroll rows so leave/late deduction display
    # uses the employee's actual salary-cycle period instead of the calendar month summary.
    _payroll_row_lookup = {}
    for _pr in admin_inhouse_rows + sales_fixed_rows + sales_perf_rows:
        _payroll_row_lookup[('inhouse', _pr['employee'].id)] = _pr

    deduction_rows = []
    for emp in all_payroll_inhouse:
        cat = {c: 0.0 for c in _ALL_CATS}
        for ded_entry in active_by_emp.get(('inhouse', emp.id), []):
            cat[ded_entry.category] = round(cat.get(ded_entry.category, 0.0) + float(ded_entry.amount_at(target_idx)), 2)
        # Auto-fill leave/late for attendance-based employees using pre-computed payroll row
        if emp.salary and emp.payroll_type != 'performance':
            emp_p_start, emp_p_end, emp_p_days, _ = _emp_period(emp)
            daily = float(emp.salary) / emp_p_days
            pr = _payroll_row_lookup.get(('inhouse', emp.id))
            if pr:
                absent_d = pr.get('absent_days', 0) + pr.get('half_days', 0) * 0.5 + pr.get('bridge_sunday_count', 0)
                late_d = pr.get('late_days', 0)
            else:
                absent_d = 0
                late_d = 0
            cat['leave_deduction'] = round(daily * absent_d, 2)
            cat['late_deduction'] = round(daily * (late_d // 3) * 0.5, 2)
        carryover_in = carryover_by_emp.get(('inhouse', emp.id), 0.0)
        _has_salary = emp.salary and emp.payroll_type != 'performance'
        ded_for_total = [c for c in _DED_COLS if c not in ('leave_deduction', 'late_deduction')] if (emp.department == 'Admin' or _has_salary) else _DED_COLS
        total_ded = round(sum(cat[c] for c in ded_for_total) + carryover_in, 2)
        total_add = round(sum(cat[c] for c in _ADD_COLS), 2)
        deduction_rows.append({
            'employee': emp, 'employee_type': 'inhouse', 'currency': emp.currency,
            'categories': cat, 'carryover_in': carryover_in, 'ded_for_total': ded_for_total,
            'total_deductions': total_ded, 'total_additions': total_add,
            'net': round(total_add - total_ded, 2),
        })

    for emp in all_payroll_remote:
        cat = {c: 0.0 for c in _ALL_CATS}
        for ded_entry in active_by_emp.get(('remote', emp.id), []):
            cat[ded_entry.category] = round(cat.get(ded_entry.category, 0.0) + float(ded_entry.amount_at(target_idx)), 2)
        carryover_in = carryover_by_emp.get(('remote', emp.id), 0.0)
        total_ded = round(sum(cat[c] for c in _DED_COLS) + carryover_in, 2)
        total_add = round(sum(cat[c] for c in _ADD_COLS), 2)
        deduction_rows.append({
            'employee': emp, 'employee_type': 'remote', 'currency': emp.currency,
            'categories': cat, 'carryover_in': carryover_in, 'ded_for_total': _DED_COLS,
            'total_deductions': total_ded, 'total_additions': total_add,
            'net': round(total_add - total_ded, 2),
        })

    for row in sales_perf_rows:
        row['combined_deductions'] = round(row.get('deduction', 0) + row.get('reductions', 0), 2)

    # ---- Final Summary ----
    all_payroll_rows = admin_inhouse_rows + admin_remote_rows + sales_fixed_rows + sales_perf_rows
    payroll_by_emp = {}
    for row in all_payroll_rows:
        payroll_by_emp[(row['employee_type'], row['employee'].id)] = row
    ded_by_emp = {(r['employee_type'], r['employee'].id): r for r in deduction_rows}

    if selected_month == 12:
        _co_to_month, _co_to_year = 1, selected_year + 1
    else:
        _co_to_month, _co_to_year = selected_month + 1, selected_year

    # Employees already marked paid for this month have a locked PaidSalaryRecord
    # snapshot (including its own carryover_out at the time of payment). Their
    # carryover rows must not be recomputed/deleted on later page loads using
    # whatever the employee's *current* settings (salary, currency, cycle) are —
    # that silently destroys real debt when those settings change after payment.
    _paid_keys_this_month = set(
        PaidSalaryRecord.objects.filter(year=selected_year, month=selected_month).values_list(
            'employee_id', 'remote_employee_id'
        )
    )
    _paid_emp_keys = {('inhouse', e) for e, r in _paid_keys_this_month if e} | {
        ('remote', r) for e, r in _paid_keys_this_month if r
    }

    # ---- Phase E10: additions, itemized -------------------------------
    # The Summary table used to collapse every addition into a single column
    # labelled "Incentives". Once the deductions module introduced more
    # addition types, that label became false: a paid holiday was reported to
    # the operator as an incentive. The columns are now driven by the same
    # master the menu is, so a new addition type gets its own column instead
    # of being folded into someone else's name.
    # deduction_type_meta() returns a LIST OF TUPLES [(code, name, entry_type)],
    # not a dict. Treating it as a dict raised AttributeError and 500'd this
    # whole page. The sandbox test passed because it stubbed the meta as a dict
    # instead of calling the real function — it tested the stub, not the seam.
    _add_meta = {c: n for c, n, _t in deduction_type_meta()}
    addition_cols_meta = [
        {'code': c, 'name': _add_meta.get(c) or c.replace('_', ' ').title()}
        for c in _ADD_COLS
    ]

    def _add_cols(categories):
        categories = categories or {}
        return [round(float(categories.get(m['code'], 0.0) or 0.0), 2)
                for m in addition_cols_meta]

    # THREE DIFFERENT THINGS, THREE COLUMNS
    # -------------------------------------
    # They arrive by three different mechanisms and must never be added
    # together, because only the first is money added to the payslip:
    #
    #   Paid public holiday -> a DeductionEntry addition. REAL MONEY ADDED,
    #                          so it belongs in the ADDITIONS group and in the
    #                          totals.
    #   Paid leave          -> an approved LeaveRequest. Nothing is added; the
    #                          absence deduction is simply never raised. The
    #                          figure below is the size of that deduction.
    #   Annual leave paid   -> an AnnualLeave span at X%. X% of the daily rate
    #                          is added back INSIDE net_payroll, and the
    #                          (100-X)% owed on Sundays/holidays is charged.
    #
    # The last two are already priced into Net Payroll. They are shown greyed
    # and excluded from every total, the same treatment the Late and Leave
    # cells already get for Admin staff, and for the same reason.

    def _paid_leave_value(p):
        """Approved-leave days x daily rate: the deduction never raised."""
        if not p:
            return 0.0
        daily = float(p.get('daily_rate') or 0.0)
        return round(daily * float(p.get('paid_leave_days') or 0.0), 2)

    def _marked_paid_leave_value(p):
        """Calendar-marked paid leave x daily rate: the other deduction never raised."""
        if not p:
            return 0.0
        daily = float(p.get('daily_rate') or 0.0)
        return round(daily * float(p.get('marked_paid_leave_days') or 0.0), 2)

    def _annual_leave_value(p):
        """Annual-leave compensation, net of the Sunday/holiday charge-back."""
        if not p:
            return 0.0
        return round(float(p.get('annual_leave_compensation') or 0.0)
                     - float(p.get('annual_leave_extra_deduction') or 0.0), 2)

    from payroll.services_corrections import moved_out_by_person
    # A late change to an approved or paid month is paid in a later month
    # (PayCorrection), so it comes off this month's figure here.
    _moved_out = moved_out_by_person(selected_year, selected_month)
    final_rows = []
    for emp in all_payroll_inhouse:
        key = ('inhouse', emp.id)
        p = payroll_by_emp.get(key)
        d = ded_by_emp.get(key)
        payroll_net = p['net_payroll'] if p else 0.0
        total_ded = d['total_deductions'] if d else 0.0
        total_add = d['total_additions'] if d else 0.0
        carryover_in = d['carryover_in'] if d else 0.0
        # Calendar-marked paid leave is already priced into net_payroll on
        # every path (see _get_inhouse_payroll_row). Shown, never added: Mark
        # as Paid and Freeze don't add it either.
        marked_pl = _marked_paid_leave_value(p)
        final_salary = round(payroll_net - _moved_out.get(('inhouse', emp.id), 0.0) - total_ded + total_add, 2)
        # Below zero, or below a UAE employee's MOHRE salary: pay the floor
        # and carry the rest (services_mohre_floor).
        final_salary, carryover_out, _co_kind = _mohre_floor.settle(
            emp, selected_year, selected_month, final_salary, _emp_period(emp))
        if not is_frozen and key not in _paid_emp_keys:
            _mohre_floor.book(emp, True, selected_year, selected_month, carryover_out, _co_kind)
            if carryover_in > 0:
                inc_co = incoming_carryovers.filter(employee=emp).first()
                if inc_co:
                    inc_co.applied_amount = Decimal(str(min(carryover_in, float(inc_co.overflow_amount))))
                    inc_co.save(update_fields=['applied_amount'])
        # Itemized deduction breakdown for the click-through modal on the
        # Deductions figure below — only categories actually counted toward
        # total_ded are included, plus carryover_in, so the modal always
        # reconciles exactly to the total shown in the table.
        _ded_for_total = d.get('ded_for_total', _DED_COLS) if d else _DED_COLS
        _categories = dict(d['categories']) if d else {}
        ded_breakdown_json = json.dumps({
            'items': {c: _categories.get(c, 0.0) for c in _ded_for_total if _categories.get(c, 0.0)},
            'carryover_in': carryover_in,
        })
        # ---- Phase E6: itemized deduction columns --------------------------
        # Only categories inside _ded_for_total are shown as figures. Late and
        # Leave fall OUT of that set for Admin/fixed-salary in-house staff,
        # because their attendance is already priced into net_payroll — showing
        # a number there would read as a second deduction for the same absence
        # and the columns would no longer sum to the Deductions total.
        # `_shown` is therefore the single source of truth for both the value
        # and whether the cell is a figure or a greyed dash.
        def _ded_col(cat):
            return _categories.get(cat, 0.0) if cat in _ded_for_total else None
        _other_total = round(sum(
            _categories.get(c, 0.0) for c in _OTHER_CATS if c in _ded_for_total
        ), 2)
        ded_cols = {
            'late': _ded_col('late_deduction'),
            'leave': _ded_col('leave_deduction'),
            'advance': _ded_col('advance'),
            'other': _other_total,
            'carryover': carryover_in,
        }
        final_rows.append({
            'employee': emp, 'employee_type': 'inhouse',
            'department': emp.department or 'In-House', 'currency': emp.currency,
            'payroll_net': payroll_net, 'total_deductions': total_ded,
            'total_additions': total_add, 'final_salary': final_salary,
            'carryover_in': carryover_in, 'carryover_out': carryover_out,
            'ded_breakdown_json': ded_breakdown_json,
            'ded_cols': ded_cols,
            'add_cols': _add_cols(_categories),
            'paid_leave_value': _paid_leave_value(p),
            # Kept for the snapshot and for audit, no longer for the greyed
            # leave group: the money is in ADDITIONS now, and showing it in both
            # places would read as two payments for one day.
            'marked_paid_leave_value': marked_pl,
            'annual_leave_value': _annual_leave_value(p),
        })

    for emp in all_payroll_remote:
        key = ('remote', emp.id)
        p = payroll_by_emp.get(key)
        d = ded_by_emp.get(key)
        payroll_net = p['net_payroll'] if p else 0.0
        total_ded = d['total_deductions'] if d else 0.0
        total_add = d['total_additions'] if d else 0.0
        carryover_in = d['carryover_in'] if d else 0.0
        # Calendar-marked paid leave is already priced into net_payroll on
        # every path (see _get_inhouse_payroll_row). Shown, never added: Mark
        # as Paid and Freeze don't add it either.
        marked_pl = _marked_paid_leave_value(p)
        final_salary = round(payroll_net - _moved_out.get(('remote', emp.id), 0.0) - total_ded + total_add, 2)
        # Below zero, or below a UAE employee's MOHRE salary: pay the floor
        # and carry the rest (services_mohre_floor).
        final_salary, carryover_out, _co_kind = _mohre_floor.settle(
            emp, selected_year, selected_month, final_salary, _emp_period(emp))
        if not is_frozen and key not in _paid_emp_keys:
            _mohre_floor.book(emp, False, selected_year, selected_month, carryover_out, _co_kind)
            if carryover_in > 0:
                inc_co = incoming_carryovers.filter(remote_employee=emp).first()
                if inc_co:
                    inc_co.applied_amount = Decimal(str(min(carryover_in, float(inc_co.overflow_amount))))
                    inc_co.save(update_fields=['applied_amount'])
        _ded_for_total = d.get('ded_for_total', _DED_COLS) if d else _DED_COLS
        _categories = dict(d['categories']) if d else {}
        ded_breakdown_json = json.dumps({
            'items': {c: _categories.get(c, 0.0) for c in _ded_for_total if _categories.get(c, 0.0)},
            'carryover_in': carryover_in,
        })
        # ---- Phase E6: itemized deduction columns --------------------------
        # Only categories inside _ded_for_total are shown as figures. Late and
        # Leave fall OUT of that set for Admin/fixed-salary in-house staff,
        # because their attendance is already priced into net_payroll — showing
        # a number there would read as a second deduction for the same absence
        # and the columns would no longer sum to the Deductions total.
        # `_shown` is therefore the single source of truth for both the value
        # and whether the cell is a figure or a greyed dash.
        def _ded_col(cat):
            return _categories.get(cat, 0.0) if cat in _ded_for_total else None
        _other_total = round(sum(
            _categories.get(c, 0.0) for c in _OTHER_CATS if c in _ded_for_total
        ), 2)
        ded_cols = {
            'late': _ded_col('late_deduction'),
            'leave': _ded_col('leave_deduction'),
            'advance': _ded_col('advance'),
            'other': _other_total,
            'carryover': carryover_in,
        }
        final_rows.append({
            'employee': emp, 'employee_type': 'remote',
            'department': getattr(emp, 'department', 'Remote') or 'Remote', 'currency': emp.currency,
            'payroll_net': payroll_net, 'total_deductions': total_ded,
            'total_additions': total_add, 'final_salary': final_salary,
            'carryover_in': carryover_in, 'carryover_out': carryover_out,
            'ded_breakdown_json': ded_breakdown_json,
            'ded_cols': ded_cols,
            'add_cols': _add_cols(_categories),
            'paid_leave_value': _paid_leave_value(p),
            # Kept for the snapshot and for audit, no longer for the greyed
            # leave group: the money is in ADDITIONS now, and showing it in both
            # places would read as two payments for one day.
            'marked_paid_leave_value': marked_pl,
            'annual_leave_value': _annual_leave_value(p),
        })

    # Load full paid salary snapshots and overlay onto all rows
    paid_records = {}
    for rec in PaidSalaryRecord.objects.filter(year=selected_year, month=selected_month):
        if rec.employee_id:
            paid_records[('inhouse', rec.employee_id)] = rec
        elif rec.remote_employee_id:
            paid_records[('remote', rec.remote_employee_id)] = rec

    def _overlay_section_row(row):
        key = (row['employee_type'], row['employee'].id)
        rec = paid_records.get(key)
        if not rec or not rec.snapshot:
            row['is_paid'] = False
            row['is_partial'] = False
            row['pay_status'] = 'unpaid'
            return
        snap = rec.snapshot
        row['is_paid'] = True
        row['is_partial'] = rec.is_partial
        row['pay_status'] = 'partial' if rec.is_partial else 'paid'
        row['amount_paid'] = float(rec.effective_amount_paid)
        row['balance_due'] = float(rec.balance_due)
        row['carried_to'] = rec.carried_label
        row['paid_at'] = rec.paid_at
        row['payment_state'] = rec.payment_state
        row['confirmed_by'] = rec.confirmed_by
        row['query_reason'] = rec.query_reason
        row['payment_reference'] = rec.payment_reference
        row['paid_by'] = rec.paid_by
        row['paid_snapshot'] = snap
        row['paid_snapshot_json'] = json.dumps(snap)
        # Replace every computed value with the locked snapshot value
        row['salary'] = snap.get('salary', row.get('salary'))
        row['net_payroll'] = snap.get('net_payroll', row.get('net_payroll', 0))
        row['deduction'] = snap.get('deduction', row.get('deduction', 0))
        row['commission'] = snap.get('commission', row.get('commission', 0))
        row['incentives'] = snap.get('incentives', row.get('incentives', 0))
        row['reductions'] = snap.get('reductions', row.get('reductions', 0))
        if snap.get('full_days') is not None:
            row['full_days'] = snap['full_days']
        if snap.get('half_days') is not None:
            row['half_days'] = snap['half_days']
        if snap.get('absent_days') is not None:
            row['absent_days'] = snap['absent_days']
        if snap.get('late_days') is not None:
            row['late_days'] = snap['late_days']
        row['late_half_days'] = snap.get('late_half_days', row.get('late_half_days', 0))
        if snap.get('present_days') is not None:
            row['present_days'] = snap['present_days']
        if snap.get('bank_submissions'):
            row['bank_counts_list'] = _snapshot_bank_counts(snap['bank_submissions'], banks)
        row['combined_deductions'] = round(snap.get('deduction', 0) + snap.get('reductions', 0), 2)

    for row in admin_inhouse_rows + admin_remote_rows + sales_fixed_rows + sales_perf_rows:
        _overlay_section_row(row)

    for row in final_rows:
        key = (row['employee_type'], row['employee'].id)
        rec = paid_records.get(key)
        if not rec or not rec.snapshot:
            row['is_paid'] = False
            row['is_partial'] = False
            row['pay_status'] = 'unpaid'
            row['amount_paid'] = 0.0
            row['balance_due'] = row.get('final_salary', 0.0)
            row['payment_method'] = ''
            row['payment_method_label'] = ''
            row['payment_splits'] = None
            row['payment_splits_json'] = 'null'
            row['payment_date'] = None
            continue
        snap = rec.snapshot
        row['is_paid'] = True
        row['paid_at'] = rec.paid_at
        row['paid_by'] = rec.paid_by
        # ---- Phase E6: payment execution -------------------------------
        # is_paid stays True for a partial payment — the row IS locked and
        # must keep behaving as locked everywhere else in the page. The new
        # pay_status carries the three-way distinction for display only.
        row['is_partial'] = rec.is_partial
        row['pay_status'] = 'partial' if rec.is_partial else 'paid'
        row['amount_paid'] = float(rec.effective_amount_paid)
        row['balance_due'] = float(rec.balance_due)
        row['carried_to'] = rec.carried_label
        row['payment_method'] = rec.payment_method
        row['payment_splits'] = rec.payment_splits
        row['payment_state'] = rec.payment_state
        row['confirmed_by'] = rec.confirmed_by
        row['query_reason'] = rec.query_reason
        row['payment_reference'] = rec.payment_reference
        row['payment_splits_json'] = json.dumps(rec.payment_splits) if rec.payment_splits else 'null'
        from .services_payment_history import payment_history
        row['payment_history_json'] = json.dumps(payment_history(rec))
        if rec.payment_method == 'mixed' and rec.payment_splits:
            row['payment_method_label'] = ' + '.join(
                _payment_method_label(s['method'], row['employee']) for s in rec.payment_splits
            )
        else:
            row['payment_method_label'] = _payment_method_label(rec.payment_method, row['employee'])
        row['payment_date'] = rec.payment_date or (rec.paid_at.date() if rec.paid_at else None)
        row['paid_snapshot'] = snap
        row['paid_snapshot_json'] = json.dumps(snap)
        row['payroll_net'] = snap.get('net_payroll', row.get('payroll_net', 0))
        row['total_deductions'] = snap.get('total_deductions', row.get('total_deductions', 0))
        row['total_additions'] = snap.get('total_additions', row.get('total_additions', 0))
        row['carryover_in'] = snap.get('carryover_in', row.get('carryover_in', 0))
        row['carryover_out'] = snap.get('carryover_out', row.get('carryover_out', 0))
        row['final_salary'] = snap.get('final_salary', row.get('final_salary', 0))
        # Itemized deduction columns must read from the locked snapshot once a
        # month is paid, same as every other figure on this row. The None-mask
        # (which categories are excluded from the total) is a property of the
        # employee's department/salary type rather than of the payment, so the
        # live mask still applies — only the amounts come from the lock.
        _snap_cat = snap.get('deductions_breakdown')
        _live_cols = row.get('ded_cols')
        if _live_cols:
            if _snap_cat:
                row['ded_cols'] = {
                    'late': None if _live_cols['late'] is None else _snap_cat.get('late_deduction', 0.0),
                    'leave': None if _live_cols['leave'] is None else _snap_cat.get('leave_deduction', 0.0),
                    'advance': None if _live_cols['advance'] is None else _snap_cat.get('advance', 0.0),
                    'other': round(sum(_snap_cat.get(c, 0.0) or 0.0 for c in _OTHER_CATS), 2),
                    'carryover': snap.get('carryover_in', 0) or 0,
                }
            else:
                # No itemized breakdown was captured when this month was locked
                # — true of every PaidSalaryRecord written before Jun 2026.
                #
                # Previously this branch simply did nothing, which left the row
                # reading from two different sources at once: `total_deductions`
                # above comes from the LOCK, while `ded_cols` still held the
                # figures recomputed from today's data. Where the two disagree
                # the row contradicts itself — e.g. Mar 2026 showed an "Other"
                # figure against a locked total of zero.
                #
                # The locked total is authoritative and is not touched. What is
                # genuinely unknown is how it was split, so the itemized cells
                # say so instead of printing a live split that disagrees with
                # the total beside it. None renders as the "not applicable"
                # dash; `ded_cols_uncaptured` drives the explanatory tooltip.
                row['ded_cols'] = dict.fromkeys(
                    ('late', 'leave', 'advance', 'other', 'carryover'), None
                )
                row['ded_cols_uncaptured'] = True

        # The itemized ADDITION columns face exactly the same problem, and the
        # answer has to be the same one. `total_additions` above now comes from
        # the lock; leaving `add_cols` holding today's recomputed split would
        # let the columns disagree with the total beside them.
        # `deductions_breakdown` is misnamed: `cat` covers EVERY category,
        # additions among them (see _compute_deductions). So a locked month can
        # show real itemized additions rather than a row of dashes.
        _snap_add = snap.get('additions_breakdown') or snap.get('deductions_breakdown')
        if row.get('add_cols') is not None:
            if _snap_add:
                row['add_cols'] = [
                    round(float(_snap_add.get(m['code'], 0.0) or 0.0), 2)
                    for m in addition_cols_meta
                ]
            else:
                row['add_cols'] = [None] * len(addition_cols_meta)
                row['add_cols_uncaptured'] = True
        # Neither leave column is part of any total, so a locked month reads
        # them from the lock or says nothing — never a stale live figure.
        row['paid_leave_value'] = snap.get('paid_leave_value')
        row['marked_paid_leave_value'] = snap.get('marked_paid_leave_value')
        row['annual_leave_value'] = snap.get('annual_leave_value')

    # ---- Phase E6b: category label + Gross Pay breakdown on the summary table ----
    # Both are copied from the per-category rows rather than recomputed, so the
    # summary table and the five category tabs can never show different figures
    # for the same employee. An employee absent from every category list (should
    # not happen, but the summary is built from a wider query) simply falls back
    # to a plain label and no breakdown, rather than a fabricated one.
    _cat_label_by_emp = {}
    _gross_by_emp = {}
    # sales_perf_rows is split into its in-house/remote lists further down, so
    # the label is derived from employee_type here rather than referencing those
    # lists before they exist.
    # A None label means "derive it from employee_type" — used by the two
    # sections whose in-house/remote split is made further down, so the label
    # can be worked out here without referencing lists that do not exist yet.
    for _rows, _label in (
        (admin_inhouse_rows, 'Admin: In-House'),
        (admin_remote_rows, 'Admin: Remote'),
        (sales_fixed_rows, ('Sales Fixed: In-House', 'Sales Fixed: Remote')),
        (sales_perf_rows, ('Sales Perf: In-House', 'Sales Perf: Remote')),
    ):
        for _r in _rows:
            _k = (_r['employee_type'], _r['employee'].id)
            if isinstance(_label, tuple):
                _inhouse_label, _remote_label = _label
                _cat_label_by_emp[_k] = (
                    _inhouse_label if _r['employee_type'] == 'inhouse' else _remote_label
                )
            else:
                _cat_label_by_emp[_k] = _label
            if _r.get('has_salary_structure') is not None:
                _gross_by_emp[_k] = {
                    'basic': _r.get('basic_salary', 0.0),
                    'housing': _r.get('housing_allowance', 0.0),
                    'transport': _r.get('transport_allowance', 0.0),
                    'phone': _r.get('phone_allowance', 0.0),
                    'other': _r.get('other_allowance_amt', 0.0),
                    'total': _r.get('salary', 0.0),
                    'has_structure': _r.get('has_salary_structure', False),
                    'is_estimated': _r.get('is_estimated', False),
                    'estimated_reason': _r.get('estimated_reason', ''),
                }

    for row in final_rows:
        _k = (row['employee_type'], row['employee'].id)
        # Left with a balance open: no pay this month, only the carryover.
        row['carry_only'] = _k in carry_only_keys
        row['category_label'] = _cat_label_by_emp.get(_k) or row.get('department') or '—'
        row['category_slug'] = _cat_label_by_emp.get(_k, '').lower().replace(': ', '-').replace(' ', '-') or 'other'
        row['gross'] = _gross_by_emp.get(_k)
        # Two-letter initials for the avatar chip, from the employee's own name.
        _parts = [p for p in (row['employee'].name or '').split() if p]
        row['initials'] = ((_parts[0][0] if _parts else '?') + (_parts[1][0] if len(_parts) > 1 else '')).upper()

    final_total_aed = round(sum(r['final_salary'] for r in final_rows if r['currency'] == 'AED'), 2)
    final_total_inr = round(sum(r['final_salary'] for r in final_rows if r['currency'] == 'INR'), 2)
    final_total_npr = round(sum(r['final_salary'] for r in final_rows if r['currency'] == 'NPR'), 2)

    # Sales Performance Method 2 tab: "Live Net Payroll" shows the Payroll
    # Summary value (final_salary — net payroll plus/minus all deductions and
    # additions, and the locked paid figure if already marked as paid) for
    # each employee, so it's directly comparable to what admins actually see
    # in the Final Summary tab, not just the pre-deductions commission figure.
    final_salary_by_emp = {(row['employee_type'], row['employee'].id): row['final_salary'] for row in final_rows}
    # Bank submissions and commission are carried over from the live remote
    # Sales:Performance row for the same employee, taken *after* the paid
    # snapshot overlay above so an already-paid month shows the counts that
    # were actually paid on rather than whatever BankSubmission holds today.
    # The Method 2 formula ignores commission, but the tab is the only place a
    # remote performance agent's per-bank counts are visible or editable.
    live_perf_by_emp = {
        (row['employee_type'], row['employee'].id): row
        for row in sales_perf_rows if row['employee_type'] == 'remote'
    }
    for test_row in sales_perf_test_rows:
        key = (test_row['employee_type'], test_row['employee'].id)
        if key in final_salary_by_emp:
            test_row['live_net_payroll'] = final_salary_by_emp[key]
        test_row['diff'] = round(test_row['net_payroll_test'] - test_row['live_net_payroll'], 2)
        _live = live_perf_by_emp.get(key)
        if _live:
            test_row['bank_counts_list'] = _live.get('bank_counts_list') or []
            test_row['live_commission'] = _live.get('commission', 0)
        else:
            test_row.setdefault('bank_counts_list', [])
        # Payment status, carried from the same employee's live Sales:Performance
        # row (already overlaid with the locked PaidSalaryRecord above). Method 2
        # rows are not run through _overlay_section_row themselves and must not
        # be: that overlay replaces attendance and net figures with the ones the
        # OTHER calculation was paid on, which would quietly turn this
        # comparison tab into a copy of the tab it exists to be compared
        # against. Only the payment state is copied -- whether this person's
        # month is paid is a fact about the month, not about either formula --
        # so this tab marks paid employees like every other tab does while its
        # own figures stay Method 2's.
        for _pay_field, _default in (
            ('is_paid', False), ('is_partial', False), ('pay_status', 'unpaid'),
            ('amount_paid', 0.0), ('balance_due', 0.0),
            ('paid_at', None), ('paid_by', ''),
        ):
            test_row[_pay_field] = (_live or {}).get(_pay_field, _default)
    sales_perf_test_totals = {
        'test_net_aed': round(sum(r['net_payroll_test'] for r in sales_perf_test_rows if r.get('currency', 'AED') == 'AED'), 2),
        'test_net_inr': round(sum(r['net_payroll_test'] for r in sales_perf_test_rows if r.get('currency') == 'INR'), 2),
        'test_net_npr': round(sum(r['net_payroll_test'] for r in sales_perf_test_rows if r.get('currency') == 'NPR'), 2),
        'live_net_aed': round(sum(r['live_net_payroll'] for r in sales_perf_test_rows if r.get('currency', 'AED') == 'AED'), 2),
        'live_net_inr': round(sum(r['live_net_payroll'] for r in sales_perf_test_rows if r.get('currency') == 'INR'), 2),
        'live_net_npr': round(sum(r['live_net_payroll'] for r in sales_perf_test_rows if r.get('currency') == 'NPR'), 2),
    }

    # Visa provider breakdown
    _visa_order = ['Jumbo', 'OnTime', 'Taamul', 'own']
    _visa_labels = {'Jumbo': 'Jumbo', 'OnTime': 'OnTime', 'Taamul': 'Taamul', 'own': 'Own Visa'}
    _visa_groups = {}
    for _row in final_rows:
        _vp = _row['employee'].visa_provider or 'own'
        if _vp not in _visa_groups:
            _visa_groups[_vp] = {'key': _vp, 'label': _visa_labels.get(_vp, _vp), 'count': 0, 'total_aed': 0.0, 'total_inr': 0.0, 'total_npr': 0.0}
        _visa_groups[_vp]['count'] += 1
        _cur = _row['currency']
        if _cur == 'AED':
            _visa_groups[_vp]['total_aed'] = round(_visa_groups[_vp]['total_aed'] + _row['final_salary'], 2)
        elif _cur == 'NPR':
            _visa_groups[_vp]['total_npr'] = round(_visa_groups[_vp]['total_npr'] + _row['final_salary'], 2)
        else:
            _visa_groups[_vp]['total_inr'] = round(_visa_groups[_vp]['total_inr'] + _row['final_salary'], 2)
    visa_breakdown = [_visa_groups[k] for k in _visa_order if k in _visa_groups]
    visa_breakdown += [v for k, v in _visa_groups.items() if k not in _visa_order]

    inr_exchange_rate = None
    inr_rate_obj = ExchangeRate.objects.filter(currency='INR', year=selected_year, month=selected_month).first()
    if inr_rate_obj:
        inr_exchange_rate = float(inr_rate_obj.rate)

    npr_exchange_rate = None
    npr_rate_obj = ExchangeRate.objects.filter(currency='NPR', year=selected_year, month=selected_month).first()
    if npr_rate_obj:
        npr_exchange_rate = float(npr_rate_obj.rate)

    final_total_inr_aed = round(final_total_inr / inr_exchange_rate, 2) if (inr_exchange_rate and inr_exchange_rate > 0) else None
    final_total_npr_aed = round(final_total_npr / npr_exchange_rate, 2) if (npr_exchange_rate and npr_exchange_rate > 0) else None

    final_total_combined_aed = final_total_aed
    if final_total_inr_aed and final_total_inr > 0:
        final_total_combined_aed += final_total_inr_aed
    if final_total_npr_aed and final_total_npr > 0:
        final_total_combined_aed += final_total_npr_aed
    final_total_combined_aed = round(final_total_combined_aed, 2)

    # ── Summary: Net Payroll split by currency ────────────────────────────
    # The single Net Payroll column stacked AED, INR and NPR figures on top of
    # one another, so the column could not honestly be totalled and two
    # adjacent rows were not comparable. It is now one column per currency
    # plus an AED-equivalent (1 AED = N foreign, so foreign -> AED divides).
    #
    # RATE FALLBACK. The month's own ExchangeRate is used when one exists. When
    # it does not - which is the normal state early in a month, before anyone
    # has entered it - the most recent earlier rate is carried forward rather
    # than leaving the whole column dashed; for a month older than any recorded
    # rate the earliest one is carried back. The label of the month the rate
    # actually came from travels with it (`net_rate_info`) and is shown on the
    # page, so a carried rate is never passed off as this month's official one.
    # Only a currency with no rate ever recorded stays unconvertible.
    _rate_abbr = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul',
                  'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    _this_month_key = (selected_year, selected_month)

    def _resolve_net_rate(currency, exact_rate):
        """(rate, month_label, is_fallback) for converting `currency` to AED."""
        if exact_rate and exact_rate > 0:
            return exact_rate, f'{_rate_abbr[selected_month]} {selected_year}', False
        _rows = [r for r in ExchangeRate.objects.filter(currency=currency)
                 .order_by('-year', '-month') if r.rate and r.rate > 0]
        if not _rows:
            return None, '', False
        _pick = next((r for r in _rows if (r.year, r.month) <= _this_month_key), _rows[-1])
        return float(_pick.rate), f'{_rate_abbr[_pick.month]} {_pick.year}', True

    _inr_net_rate, _inr_rate_label, _inr_rate_fallback = _resolve_net_rate('INR', inr_exchange_rate)
    _npr_net_rate, _npr_rate_label, _npr_rate_fallback = _resolve_net_rate('NPR', npr_exchange_rate)
    _net_rates = {'AED': 1.0, 'INR': _inr_net_rate, 'NPR': _npr_net_rate}

    net_total_aed = net_total_inr = net_total_npr = 0.0
    net_total_aed_equiv = 0.0
    _net_fx_missing = set()
    _net_currencies_present = set()
    for _row in final_rows:
        _cur = _row.get('currency') or 'AED'
        _net = float(_row.get('payroll_net') or 0)
        _net_currencies_present.add(_cur)
        if _cur == 'INR':
            net_total_inr = round(net_total_inr + _net, 2)
        elif _cur == 'NPR':
            net_total_npr = round(net_total_npr + _net, 2)
        elif _cur == 'AED':
            net_total_aed = round(net_total_aed + _net, 2)
        else:
            # A currency outside the three the table has columns for shows a
            # dash in every one of them, so adding it to the AED total would
            # make the footer disagree with the column above it. Flagged
            # rather than absorbed.
            _net_fx_missing.add(_cur or '?')
        _rate = _net_rates.get(_cur)
        if _cur == 'AED':
            _row['payroll_net_aed'] = round(_net, 2)
        elif _rate and _rate > 0:
            _row['payroll_net_aed'] = round(_net / _rate, 2)
        else:
            _row['payroll_net_aed'] = None
            _net_fx_missing.add(_cur)
        if _row['payroll_net_aed'] is not None:
            net_total_aed_equiv = round(net_total_aed_equiv + _row['payroll_net_aed'], 2)
    net_fx_missing = sorted(_net_fx_missing)

    # ── AED equivalent of every own-currency cell on the summary table ─────
    # Most money columns hold the row's OWN currency, so the footer under them
    # was adding AED + INR + NPR together: 28,600 + 735,000 + 245,000 read as a
    # gross payroll of "1,008,600", a number in no currency at all.
    #
    # Each such cell now carries its AED equivalent alongside the figure it
    # displays, converted with the same resolved rates as everything else. The
    # footer and the arrange-subtotals add THOSE up, so a total is always in one
    # currency, and the client-side recompute on filtering reads the same
    # numbers the server did. A row whose currency has no rate at all
    # contributes nothing and is counted in `aed_totals['fx_missing']`, never
    # added at face value.
    _AED_CELL_KEYS = (
        'basic', 'housing', 'transport', 'other_alw', 'gross_total',
        'ded_late', 'ded_leave', 'ded_advance', 'ded_other', 'carryover_in',
        'total_deductions', 'total_additions',
        'paid_leave_value', 'annual_leave_value', 'carryover_out',
        'final_salary',
    )
    aed_totals = {k: 0.0 for k in _AED_CELL_KEYS}
    aed_totals['add_cols'] = [0.0] * len(addition_cols_meta)
    aed_totals['fx_missing'] = 0

    for _row in final_rows:
        _cur = _row.get('currency') or 'AED'
        _rate = 1.0 if _cur == 'AED' else _net_rates.get(_cur)
        _ok = bool(_rate and _rate > 0)
        if not _ok:
            aed_totals['fx_missing'] += 1

        def _conv(v, _r=_rate, _o=_ok):
            if v is None or not _o:
                return None
            return round(float(v) / _r, 2)

        _g = _row.get('gross') or {}
        _dc = _row.get('ded_cols') or {}
        _aed = {
            'basic': _conv(_g.get('basic')),
            'housing': _conv(_g.get('housing')),
            'transport': _conv(_g.get('transport')),
            'other_alw': _conv(_g.get('other')),
            'gross_total': _conv(_g.get('total')),
            'ded_late': _conv(_dc.get('late')),
            'ded_leave': _conv(_dc.get('leave')),
            'ded_advance': _conv(_dc.get('advance')),
            'ded_other': _conv(_dc.get('other')),
            'carryover_in': _conv(_row.get('carryover_in')),
            'total_deductions': _conv(_row.get('total_deductions')),
            'total_additions': _conv(_row.get('total_additions')),
            'paid_leave_value': _conv(_row.get('paid_leave_value')),
            'annual_leave_value': _conv(_row.get('annual_leave_value')),
            'carryover_out': _conv(_row.get('carryover_out')),
            # What is actually payable, converted — the figure every "total"
            # on a payroll document is expected to be.
            'final_salary': _conv(_row.get('final_salary')),
        }
        _add = _row.get('add_cols') or []
        _aed['add_cols'] = [_conv(v) for v in _add] + [None] * (len(addition_cols_meta) - len(_add))
        _row['aed'] = _aed

        for _k in _AED_CELL_KEYS:
            if _aed[_k] is not None:
                aed_totals[_k] = round(aed_totals[_k] + _aed[_k], 2)
        for _i, _v in enumerate(_aed['add_cols'][:len(addition_cols_meta)]):
            if _v is not None:
                aed_totals['add_cols'][_i] = round(aed_totals['add_cols'][_i] + _v, 2)

    # ── Summary: the headline figures, broken down by section ─────────────
    # This replaced a strip of KPI cards. The cards could only carry one
    # figure each, so the page showed a gross total and a to-pay total with
    # nothing to explain the distance between them; the gap is almost entirely
    # commission-paid staff, whose salary field is nominal and whose pay is
    # commission, and that only becomes visible per section.
    #
    # Every money column here is AED-equivalent except the three "to pay"
    # currency columns, which stay in the currency the section is actually
    # paid in. Conversion uses the same resolved rates as the rest of the page
    # (`_net_rates`), carry-forward included, so this table and the per-employee
    # table below cannot disagree.
    _SECTION_ORDER = ['Admin: In-House', 'Admin: Remote',
                      'Sales Fixed: In-House', 'Sales Fixed: Remote',
                      'Sales Perf: In-House', 'Sales Perf: Remote']

    def _blank_section(label):
        return {'label': label, 'count': 0, 'gross': 0.0, 'net': 0.0,
                'deductions': 0.0, 'additions': 0.0, 'carryover_out': 0.0,
                'pay_aed': 0.0, 'pay_inr': 0.0, 'pay_npr': 0.0,
                'pay_equiv': 0.0, 'fx_missing': 0}

    _sections = {}
    for _row in final_rows:
        _label = _row.get('category_label') or _row.get('department') or '—'
        _cur = _row.get('currency') or 'AED'
        _rate = 1.0 if _cur == 'AED' else _net_rates.get(_cur)
        _sec = _sections.setdefault(_label, _blank_section(_label))
        _sec['count'] += 1
        if _cur == 'INR':
            _sec['pay_inr'] = round(_sec['pay_inr'] + float(_row.get('final_salary') or 0), 2)
        elif _cur == 'NPR':
            _sec['pay_npr'] = round(_sec['pay_npr'] + float(_row.get('final_salary') or 0), 2)
        elif _cur == 'AED':
            _sec['pay_aed'] = round(_sec['pay_aed'] + float(_row.get('final_salary') or 0), 2)
        if not _rate or _rate <= 0:
            # No rate ever recorded for this currency: the row is counted in
            # the headcount and in its own currency column, but adding it to
            # an AED column at face value would inflate every AED figure in
            # the row. Flagged instead.
            _sec['fx_missing'] += 1
            continue
        _sec['gross'] = round(_sec['gross'] + float((_row.get('gross') or {}).get('total') or 0) / _rate, 2)
        _sec['net'] = round(_sec['net'] + float(_row.get('payroll_net') or 0) / _rate, 2)
        _sec['deductions'] = round(_sec['deductions'] + float(_row.get('total_deductions') or 0) / _rate, 2)
        _sec['additions'] = round(_sec['additions'] + float(_row.get('total_additions') or 0) / _rate, 2)
        _sec['carryover_out'] = round(_sec['carryover_out'] + float(_row.get('carryover_out') or 0) / _rate, 2)
        _sec['pay_equiv'] = round(_sec['pay_equiv'] + float(_row.get('final_salary') or 0) / _rate, 2)

    summary_sections = [_sections[k] for k in _SECTION_ORDER if k in _sections]
    summary_sections += [v for k, v in _sections.items() if k not in _SECTION_ORDER]
    summary_totals = _blank_section('Total')
    for _sec in summary_sections:
        for _k in ('count', 'gross', 'net', 'deductions', 'additions', 'carryover_out',
                   'pay_aed', 'pay_inr', 'pay_npr', 'pay_equiv', 'fx_missing'):
            summary_totals[_k] = round(summary_totals[_k] + _sec[_k], 2)

    # What the page tells the reader about the rates behind the Total (AED)
    # column - only for currencies actually on screen this month.
    net_rate_info = []
    for _cur, _rate, _label, _is_fb in (('INR', _inr_net_rate, _inr_rate_label, _inr_rate_fallback),
                                        ('NPR', _npr_net_rate, _npr_rate_label, _npr_rate_fallback)):
        if _cur in _net_currencies_present and _rate:
            net_rate_info.append({'currency': _cur, 'rate': _rate,
                                  'month_label': _label, 'is_fallback': _is_fb})
    net_rate_is_fallback = any(r['is_fallback'] for r in net_rate_info)

    all_employees_json = json.dumps(
        [{'id': e.id, 'name': e.name, 'type': 'inhouse', 'dept': e.department or '', 'currency': e.currency}
         for e in all_payroll_inhouse] +
        [{'id': e.id, 'name': e.name, 'type': 'remote', 'dept': 'Remote', 'currency': e.currency}
         for e in all_payroll_remote]
    )

    def _section_totals(rows):
        return {
            'aed': round(sum(r['net_payroll'] for r in rows if r.get('currency', 'AED') == 'AED'), 2),
            'inr': round(sum(r['net_payroll'] for r in rows if r.get('currency', 'AED') == 'INR'), 2),
            'npr': round(sum(r['net_payroll'] for r in rows if r.get('currency', 'AED') == 'NPR'), 2),
        }

    _pmonth_abbr = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    period_label = f"21 {_pmonth_abbr[prev_month]} – 20 {_pmonth_abbr[selected_month]} {selected_year}"

    # Cumulative unpaid salary report — all months up to and including selected
    _frozen_months_qs = FrozenPayrollMonth.objects.filter(
        Q(year__lt=selected_year) | Q(year=selected_year, month__lte=selected_month)
    ).order_by('year', 'month')

    # A partially-paid month is money still owed, and it belongs in this report.
    # The old test was membership of a set of paid keys, so the mere existence
    # of a PaidSalaryRecord closed the month — a person paid half their salary
    # vanished from the report entirely while the Summary tab's "Balance to pay"
    # still counted them, and the two disagreed with no way to tell why.
    #
    # Two outstanding shapes are collected here and kept apart by `status`:
    # an unpaid month contributes its whole `final_salary`, a partial one only
    # its `balance_due`. They are never merged into one figure without a label,
    # because a partial balance read as an untouched salary would overstate
    # what the employee is owed and understate what they have received.
    _paid_recs_all = {}
    for _rec in PaidSalaryRecord.objects.filter(
        Q(year__lt=selected_year) | Q(year=selected_year, month__lte=selected_month)
    ):
        if _rec.employee_id:
            _paid_recs_all[(_rec.year, _rec.month, 'inhouse', _rec.employee_id)] = _rec
        elif _rec.remote_employee_id:
            _paid_recs_all[(_rec.year, _rec.month, 'remote', _rec.remote_employee_id)] = _rec

    _unpaid_entries = []
    _frozen_ym = set()

    for _frozen in _frozen_months_qs:
        _fy, _fm = _frozen.year, _frozen.month
        _frozen_ym.add((_fy, _fm))
        for _fr in _frozen.snapshot.get('final_rows', []):
            _eid = _fr.get('employee_id')
            _etype = _fr.get('employee_type')
            if not _eid or not _etype:
                continue
            _rec = _paid_recs_all.get((_fy, _fm, _etype, _eid))
            if _rec is None:
                _status = 'unpaid'
                _owed = float(_fr.get('final_salary', 0))
                _paid_amt = 0.0
                _outstanding = _owed
            elif _rec.is_partial and _rec.balance_due > 0:
                # A balance moved to a later month is owed there, not here.
                # Read from the locked record, not the frozen snapshot row:
                # `balance_due` is measured against the final_salary that was
                # actually charged at payment time, and only the record has it.
                _status = 'partial'
                _owed = float(_rec.final_salary)
                _paid_amt = float(_rec.effective_amount_paid)
                _outstanding = float(_rec.balance_due)
            else:
                continue
            _unpaid_entries.append({
                'year': _fy,
                'month': _fm,
                'month_label': f"{_pmonth_abbr[_fm]} {_fy}",
                'employee_id': _eid,
                'employee_type': _etype,
                'employee_name': _fr.get('employee_name', ''),
                'department': _fr.get('employee_department', '') or 'Unknown',
                'location': _fr.get('employee_location', '') or 'Other',
                'currency': _fr.get('currency', 'AED'),
                'status': _status,
                'owed': _owed,
                'amount_paid': _paid_amt,
                'outstanding': _outstanding,
            })

    # Current month if not yet frozen
    if (selected_year, selected_month) not in _frozen_ym:
        for _fr in final_rows:
            _status = _fr.get('pay_status', 'unpaid')
            if _status == 'paid' or (_status == 'partial' and _fr.get('carried_to')):
                continue
            _emp = _fr['employee']
            _owed = float(_fr.get('final_salary', 0))
            _outstanding = (_owed if _status == 'unpaid'
                            else float(_fr.get('balance_due', 0) or 0))
            _unpaid_entries.append({
                'year': selected_year,
                'month': selected_month,
                'month_label': f"{_pmonth_abbr[selected_month]} {selected_year}",
                'employee_id': _emp.id,
                'employee_type': _fr['employee_type'],
                'employee_name': _emp.name,
                'department': getattr(_emp, 'department', '') or 'Unknown',
                'location': getattr(_emp, 'location', '') or 'Other',
                'currency': _fr['currency'],
                'status': _status,
                'owed': _owed,
                'amount_paid': float(_fr.get('amount_paid', 0) or 0),
                'outstanding': _outstanding,
            })

    # Enrich with visa_provider from current DB state (snapshot doesn't store it)
    _up_inhouse_ids = {e['employee_id'] for e in _unpaid_entries if e['employee_type'] == 'inhouse'}
    _up_remote_ids = {e['employee_id'] for e in _unpaid_entries if e['employee_type'] == 'remote'}
    _inhouse_visa_map = (
        {e.id: e.visa_provider or 'own' for e in Employee.objects.filter(id__in=_up_inhouse_ids).only('id', 'visa_provider')}
        if _up_inhouse_ids else {}
    )
    _remote_visa_map = (
        {e.id: e.visa_provider or 'own' for e in RemoteEmployee.objects.filter(id__in=_up_remote_ids).only('id', 'visa_provider')}
        if _up_remote_ids else {}
    )
    for _ue in _unpaid_entries:
        _vp = (_inhouse_visa_map if _ue['employee_type'] == 'inhouse' else _remote_visa_map).get(_ue['employee_id'], 'own')
        _ue['visa_provider'] = _vp
        _ue['visa_label'] = _visa_labels.get(_vp, 'Own Visa')

    # Aggregate per employee across all their outstanding months.
    #
    # `total_*` is what the employee is still owed, which is what every figure
    # on this report is about. The unpaid/partial split is carried alongside it
    # rather than instead of it, so a row can say "this much is outstanding, of
    # which this much is the remainder of a month already part-paid" without
    # the two ever being added up twice.
    _MONEY_FIELDS = ('total_aed', 'total_inr', 'total_npr',
                     'full_aed', 'full_inr', 'full_npr',
                     'partial_aed', 'partial_inr', 'partial_npr')
    _CUR_SUFFIX = {'AED': 'aed', 'NPR': 'npr'}

    _emp_agg = {}
    for _ue in _unpaid_entries:
        _ekey = (_ue['employee_type'], _ue['employee_id'])
        if _ekey not in _emp_agg:
            _emp_agg[_ekey] = dict({
                'employee_type': _ue['employee_type'],
                'employee_id': _ue['employee_id'],
                'employee_name': _ue['employee_name'],
                'department': _ue['department'],
                'location': _ue['location'],
                'visa_provider': _ue['visa_provider'],
                'visa_label': _ue['visa_label'],
                'currency': _ue['currency'],
                'months': [],
                'month_details': [],
                'has_partial': False,
                'partial_months': 0,
            }, **{_f: 0.0 for _f in _MONEY_FIELDS})
        _agg = _emp_agg[_ekey]
        _is_part = _ue['status'] == 'partial'
        _agg['months'].append(
            _ue['month_label'] + (' (partial)' if _is_part else ''))
        _agg['month_details'].append({
            'label': _ue['month_label'],
            'status': _ue['status'],
            'owed': _ue['owed'],
            'amount_paid': _ue['amount_paid'],
            'outstanding': _ue['outstanding'],
        })
        if _is_part:
            _agg['has_partial'] = True
            _agg['partial_months'] += 1
        _sfx = _CUR_SUFFIX.get(_ue['currency'], 'inr')
        _agg['total_' + _sfx] = round(_agg['total_' + _sfx] + _ue['outstanding'], 2)
        _bucket = 'partial_' if _is_part else 'full_'
        _agg[_bucket + _sfx] = round(_agg[_bucket + _sfx] + _ue['outstanding'], 2)

    # Sort: department → name
    unpaid_employees = sorted(_emp_agg.values(), key=lambda r: (r['department'], r['employee_name']))

    def _grp_breakdown(entries, key_field, label_field=None):
        grps = {}
        for e in entries:
            k = e.get(key_field) or 'Unknown'
            lbl = e.get(label_field, k) if label_field else k
            if k not in grps:
                grps[k] = dict({'key': k, 'label': lbl, 'emp_count': 0,
                                'partial_emp_count': 0, 'rows': []},
                               **{_f: 0.0 for _f in _MONEY_FIELDS})
            grps[k]['emp_count'] += 1
            if e.get('has_partial'):
                grps[k]['partial_emp_count'] += 1
            for _f in _MONEY_FIELDS:
                grps[k][_f] = round(grps[k][_f] + e.get(_f, 0.0), 2)
            grps[k]['rows'].append(e)
        return sorted(grps.values(), key=lambda g: g['label'])

    unpaid_by_dept = _grp_breakdown(unpaid_employees, 'department')
    unpaid_by_visa = _grp_breakdown(unpaid_employees, 'visa_provider', 'visa_label')
    _visa_sort_idx = {k: i for i, k in enumerate(['Jumbo', 'OnTime', 'Taamul', 'own'])}
    unpaid_by_visa.sort(key=lambda g: _visa_sort_idx.get(g['key'], 99))
    unpaid_by_location = _grp_breakdown(unpaid_employees, 'location')
    unpaid_total_aed = round(sum(e['total_aed'] for e in unpaid_employees), 2)
    unpaid_total_inr = round(sum(e['total_inr'] for e in unpaid_employees), 2)
    unpaid_total_npr = round(sum(e['total_npr'] for e in unpaid_employees), 2)
    unpaid_partial_aed = round(sum(e['partial_aed'] for e in unpaid_employees), 2)
    unpaid_partial_inr = round(sum(e['partial_inr'] for e in unpaid_employees), 2)
    unpaid_partial_npr = round(sum(e['partial_npr'] for e in unpaid_employees), 2)
    unpaid_unique_employees = len(unpaid_employees)
    unpaid_entry_count = len(_unpaid_entries)
    unpaid_full_month_count = sum(1 for _ue in _unpaid_entries if _ue['status'] == 'unpaid')
    unpaid_partial_month_count = unpaid_entry_count - unpaid_full_month_count

    # Carryover schedule — all records, ordered newest-first
    carryover_schedule = []
    for co in DeductionCarryover.objects.select_related('employee', 'remote_employee').order_by('-to_year', '-to_month', '-from_year', '-from_month'):
        emp = co.employee or co.remote_employee
        if not emp:
            continue
        emp_type = 'inhouse' if co.employee else 'remote'
        remaining = round(float(co.overflow_amount) - float(co.applied_amount), 2)
        if co.is_skipped:
            status = 'skipped'
        elif remaining <= 0:
            status = 'cleared'
        elif float(co.applied_amount) > 0:
            status = 'partial'
        else:
            status = 'pending'
        carryover_schedule.append({
            'id': co.id,
            'employee': emp,
            'employee_type': emp_type,
            'currency': co.currency,
            'from_month': co.from_month,
            'from_year': co.from_year,
            'from_label': f"{_pmonth_abbr[co.from_month]} {co.from_year}",
            'to_month': co.to_month,
            'to_year': co.to_year,
            'to_label': f"{_pmonth_abbr[co.to_month]} {co.to_year}",
            'overflow_amount': float(co.overflow_amount),
            'applied_amount': float(co.applied_amount),
            'remaining': remaining,
            'status': status,
            'is_skipped': co.is_skipped,
            'skipped_by': co.skipped_by,
            'skip_reason': co.skip_reason,
            'is_incoming': (co.to_year == selected_year and co.to_month == selected_month),
            'is_outgoing': (co.from_year == selected_year and co.from_month == selected_month),
        })

    carryover_pending_count = sum(1 for c in carryover_schedule if c['status'] not in ('cleared', 'skipped'))
    carryover_pending_aed = round(sum(c['remaining'] for c in carryover_schedule if c['currency'] == 'AED' and c['status'] not in ('cleared', 'skipped')), 2)
    carryover_pending_inr = round(sum(c['remaining'] for c in carryover_schedule if c['currency'] == 'INR' and c['status'] not in ('cleared', 'skipped')), 2)
    carryover_pending_npr = round(sum(c['remaining'] for c in carryover_schedule if c['currency'] == 'NPR' and c['status'] not in ('cleared', 'skipped')), 2)
    carryover_incoming_count = sum(1 for c in carryover_schedule if c['is_incoming'])
    carryover_outgoing_count = sum(1 for c in carryover_schedule if c['is_outgoing'])

    admin_inhouse_totals = _section_totals(admin_inhouse_rows)
    admin_remote_totals = _section_totals(admin_remote_rows)
    sales_fixed_totals = _section_totals(sales_fixed_rows)
    sales_perf_totals = _section_totals(sales_perf_rows)

    # Sales: Fixed rows split by employee type, the same way Admin and Sales
    # Performance already are. `sales_fixed_rows`/`sales_fixed_totals` stay as
    # the combined view on purpose — the deduction matrix, the final-summary
    # table and the cumulative-unpaid report all aggregate across the whole
    # section, and splitting those would change figures rather than presentation.
    sales_fixed_inhouse_rows = [r for r in sales_fixed_rows if r['employee_type'] == 'inhouse']
    sales_fixed_remote_rows = [r for r in sales_fixed_rows if r['employee_type'] == 'remote']
    sales_fixed_inhouse_totals = _section_totals(sales_fixed_inhouse_rows)
    sales_fixed_remote_totals = _section_totals(sales_fixed_remote_rows)

    # Sales: Performance rows split by employee type. In-house gets its own tab
    # (no talktime data, so it was never part of the talktime-proportional model);
    # the remote rows are only counted, since their pay is shown on the live
    # Sales Performance — Remote tab.
    sales_perf_inhouse_rows = [r for r in sales_perf_rows if r['employee_type'] == 'inhouse']
    sales_perf_remote_rows = [r for r in sales_perf_rows if r['employee_type'] == 'remote']
    sales_perf_inhouse_totals = _section_totals(sales_perf_inhouse_rows)


    # ---- Phase E1: Workforce & ledger categories + Payment status summary ----
    # Read-only aggregation over data already computed above (final_rows,
    # admin_inhouse_rows, etc.) — no new queries, no new state. "Payment
    # status" is intentionally a two-bucket Paid/Unpaid split: today's
    # PaidSalaryRecord model only tracks a binary is_paid flag, there is no
    # partial-payment concept yet, so we don't fabricate one here.
    _wf_total_employees = len(final_rows)
    _wf_categories = [
        {'key': 'admin_inhouse', 'label': 'Admin: In-House', 'count': len(admin_inhouse_rows)},
        {'key': 'admin_remote', 'label': 'Admin: Remote', 'count': len(admin_remote_rows)},
        {'key': 'sales_fixed_inhouse', 'label': 'Sales Fixed: In-House', 'count': len(sales_fixed_inhouse_rows)},
        {'key': 'sales_fixed_remote', 'label': 'Sales Fixed: Remote', 'count': len(sales_fixed_remote_rows)},
        {'key': 'sales_perf_remote', 'label': 'Sales Perf: Remote', 'count': len(sales_perf_remote_rows)},
        {'key': 'sales_perf_inhouse', 'label': 'Sales Perf: In-House', 'count': len(sales_perf_inhouse_rows)},
    ]
    for _wf_cat in _wf_categories:
        _wf_cat['pct'] = round((_wf_cat['count'] / _wf_total_employees * 100), 1) if _wf_total_employees else 0

    # ---- Phase E6: three-way payment status --------------------------------
    # "Paid" now means paid IN FULL. A partially-paid employee is its own
    # bucket, reported as amount disbursed against amount owed, and the balance
    # to pay is the sum of every outstanding amount — unpaid rows in full, plus
    # the still-owed remainder of partial ones. Before E6 the balance was just
    # the unpaid total, which would now understate what the business still owes.
    _full = [r for r in final_rows if r.get('pay_status') == 'paid']
    _part = [r for r in final_rows if r.get('pay_status') == 'partial']
    _none = [r for r in final_rows if r.get('pay_status', 'unpaid') == 'unpaid']

    def _sum(rows, field, currency):
        return round(sum(r.get(field, 0) or 0 for r in rows if r['currency'] == currency), 2)

    payment_status_summary = {
        'paid_count': len(_full),
        'partial_count': len(_part),
        'unpaid_count': len(_none),
        'paid_aed': _sum(_full, 'final_salary', 'AED'),
        'paid_inr': _sum(_full, 'final_salary', 'INR'),
        'paid_npr': _sum(_full, 'final_salary', 'NPR'),
        # For partials: what actually went out, and what it was owed against.
        'partial_paid_aed': _sum(_part, 'amount_paid', 'AED'),
        'partial_owed_aed': _sum(_part, 'final_salary', 'AED'),
        'partial_paid_inr': _sum(_part, 'amount_paid', 'INR'),
        'partial_owed_inr': _sum(_part, 'final_salary', 'INR'),
        'partial_paid_npr': _sum(_part, 'amount_paid', 'NPR'),
        'partial_owed_npr': _sum(_part, 'final_salary', 'NPR'),
        'unpaid_aed': _sum(_none, 'final_salary', 'AED'),
        'unpaid_inr': _sum(_none, 'final_salary', 'INR'),
        'unpaid_npr': _sum(_none, 'final_salary', 'NPR'),
        # Balance still to pay = unpaid in full + unrecovered remainder of partials.
        'balance_aed': round(_sum(_none, 'final_salary', 'AED') + _sum(_part, 'balance_due', 'AED'), 2),
        'balance_inr': round(_sum(_none, 'final_salary', 'INR') + _sum(_part, 'balance_due', 'INR'), 2),
        'balance_npr': round(_sum(_none, 'final_salary', 'NPR') + _sum(_part, 'balance_due', 'NPR'), 2),
    }

    # ---- Payment status, broken down by category ---------------------------
    # The status table used to be three counts and one AED figure each, with
    # the foreign currencies relegated to a footnote — so "12 unpaid" gave no
    # clue whether that was the Admin team or thirty commission agents. Each
    # status now carries its own per-category expansion, built from the same
    # buckets the totals come from, so a row and its expansion can never
    # disagree.
    _CATEGORY_ORDER = [c['label'] for c in _wf_categories]

    def _bucket_rows(rows, field):
        """(totals, per-category rows) for one payment status.

        `field` is the amount that status is measured by: what was paid for a
        settled row, what actually went out for a partial one.
        """
        cats = {}
        tot = {'count': 0, 'aed': 0.0, 'inr': 0.0, 'npr': 0.0, 'aed_equiv': 0.0, 'fx_missing': 0}
        for r in rows:
            label = r.get('category_label') or r.get('department') or '—'
            cur = r['currency']
            amt = float(r.get(field, 0) or 0)
            c = cats.setdefault(label, {
                'label': label,
                'slug': r.get('category_slug') or 'other',
                'count': 0, 'aed': 0.0, 'inr': 0.0, 'npr': 0.0, 'aed_equiv': 0.0, 'fx_missing': 0,
            })
            for tgt in (c, tot):
                tgt['count'] += 1
                if cur in ('AED', 'INR', 'NPR'):
                    tgt[cur.lower()] = round(tgt[cur.lower()] + amt, 2)
            rate = 1.0 if cur == 'AED' else _net_rates.get(cur)
            if rate and rate > 0:
                for tgt in (c, tot):
                    tgt['aed_equiv'] = round(tgt['aed_equiv'] + amt / rate, 2)
            else:
                for tgt in (c, tot):
                    tgt['fx_missing'] += 1
        ordered = [cats[k] for k in _CATEGORY_ORDER if k in cats]
        ordered += [v for k, v in cats.items() if k not in _CATEGORY_ORDER]
        return tot, ordered

    def _status_row(key, label, rows, field, note=''):
        tot, cats = _bucket_rows(rows, field)
        tot.update({'key': key, 'label': label, 'note': note, 'categories': cats})
        return tot

    # The balance row measures something different from the other three: for an
    # unpaid row the whole salary is still owed, for a partial one only the
    # remainder. `balance_due` is 0 on a settled row, so passing both lists
    # through one field would understate it — hence the per-row field here.
    for _r in final_rows:
        _r['_still_owed'] = (float(_r.get('final_salary', 0) or 0)
                             if _r.get('pay_status', 'unpaid') == 'unpaid'
                             else float(_r.get('balance_due', 0) or 0))

    payment_status_rows = [
        _status_row('paid', 'Paid in full', _full, 'final_salary'),
        _status_row('partial', 'Partially paid', _part, 'amount_paid',
                    note='amount actually disbursed'),
        _status_row('unpaid', 'Unpaid / pending', _none, 'final_salary'),
    ]
    payment_status_balance = _status_row(
        'balance', 'Balance to pay', _none + _part, '_still_owed',
        note='unpaid salaries in full, plus the outstanding remainder of partial ones')

    # ---- Phase E4: Deductions & Carryovers ledger summary modal ----
    # Read-only aggregation over all_deductions_list (already built above) —
    # no new queries. Carryover figures reuse the carryover_pending_* totals
    # already computed and passed into the context below.
    _ledger_deduction_entries = 0
    _ledger_addition_entries = 0
    _ded_cat_counts = {}
    for _entry in all_deductions_list:
        if _entry['entry_type'] == 'deduction':
            _ledger_deduction_entries += 1
            _ded_cat_counts[_entry['category_display']] = _ded_cat_counts.get(_entry['category_display'], 0) + 1
        else:
            _ledger_addition_entries += 1
    ledger_deduction_categories = sorted(
        ({'label': label, 'count': count} for label, count in _ded_cat_counts.items()),
        key=lambda c: -c['count']
    )

    # Final settlement payments accounted in this month (D19) — post-resignation block
    try:
        from .services_eos import payments_for_month as _eos_payments_for_month
        settlement_payments = list(_eos_payments_for_month(selected_year, selected_month))
    except Exception:
        logger.exception('Settlement payments unavailable for %s-%s', selected_year, selected_month)
        settlement_payments = []
    settlement_payments_total = sum((p.amount for p in settlement_payments), 0)

    # ---- Report output: locked PDF download, or browser print view ----
    # Payroll reports are finished, signed-off documents rather than working
    # datasets, so they are issued as permission-locked PDFs and a print view
    # (the same treatment the payslip has always had) instead of editable
    # spreadsheets. Both outputs render one ReportSpec, so the printed page and
    # the downloaded file can never disagree -- see services_report_pdf.py.
    #
    # 'xlsx' is still accepted and answered with the PDF: old bookmarks and
    # saved links keep working instead of 404ing into the summary tab.
    _out_format = request.GET.get('format')
    if _out_format in ('pdf', 'print', 'xlsx'):
        from .services_report_pdf import (
            Block, Col, ReportSpec, Row, blank, build_pdf, integer, num, text,
        )

        tab = request.GET.get('tab', 'summary')
        month_label = MONTH_NAMES[selected_month]
        _blocks = []

        def _paid(row):
            return bool(row.get('is_paid'))

        def _net_pair(row):
            """Net splits across two columns by currency, as on the dashboard:
            the figure lands in its own currency's column and the other shows
            an em dash, so an AED total is never read off an INR row."""
            net = float(row.get('net_payroll') or 0)
            if row.get('currency') == 'AED':
                return num(net), text('—')
            return text('—'), num(net)

        # ── Summary ──
        if tab == 'summary':
            _report_title = f'Payroll Summary — {period_label}'

            sections = [
                ('Admin In-House', len(admin_inhouse_rows), admin_inhouse_totals['aed'],
                 admin_inhouse_totals['inr'] + admin_inhouse_totals['npr']),
                ('Admin Remote', len(admin_remote_rows), admin_remote_totals['aed'],
                 admin_remote_totals['inr'] + admin_remote_totals['npr']),
                ('Sales Fixed In-House', len(sales_fixed_inhouse_rows), sales_fixed_inhouse_totals['aed'],
                 sales_fixed_inhouse_totals['inr'] + sales_fixed_inhouse_totals['npr']),
                ('Sales Fixed Remote', len(sales_fixed_remote_rows), sales_fixed_remote_totals['aed'],
                 sales_fixed_remote_totals['inr'] + sales_fixed_remote_totals['npr']),
                ('Sales Performance', len(sales_perf_rows), sales_perf_totals['aed'],
                 sales_perf_totals['inr'] + sales_perf_totals['npr']),
            ]
            _blocks.append(Block(
                heading='Section Breakdown',
                accent='blue',
                columns=[
                    Col('Section', weight=2.4), Col('Employees', 'int', 1.0),
                    Col('Net AED', 'num', 1.4), Col('Net INR/NPR', 'num', 1.4),
                ],
                rows=[
                    Row([text(name), integer(cnt), num(aed), num(inr or 0)])
                    for name, cnt, aed, inr in sections
                ],
                total_row=[
                    text('Total'), integer(len(final_rows)), num(final_total_aed),
                    num((final_total_inr + final_total_npr) or 0),
                ],
            ))

            _blocks.append(Block(
                heading='Per-Employee Final Salary',
                accent='purple',
                columns=[
                    Col('Employee', weight=2.6), Col('Section', weight=1.6),
                    Col('Currency', weight=0.9), Col('Net Payroll', 'num', 1.3),
                    Col('Deductions', 'num', 1.3), Col('Additions', 'num', 1.3),
                    Col('Carryover In', 'num', 1.3), Col('Carryover Out', 'num', 1.3),
                    Col('Final Salary', 'num', 1.4), Col('Status', weight=0.9),
                ],
                rows=[
                    Row([
                        text(row['employee'].name), text(row['department']), text(row['currency']),
                        num(row['payroll_net']), num(row['total_deductions'], neg=True),
                        num(row['total_additions']), num(row['carryover_in'], neg=True),
                        num(row['carryover_out']), num(row['final_salary']),
                        text('PAID' if _paid(row) else 'Unpaid'),
                    ], paid=_paid(row))
                    for row in final_rows
                ],
                # The totals sit under the columns they total. The old XLSX
                # export had one blank too many here, which pushed every figure
                # one column right (net payroll appeared under "Deductions").
                total_row=[
                    text('Total'), blank(), blank(),
                    num(sum(row['payroll_net'] for row in final_rows)),
                    num(sum(row['total_deductions'] for row in final_rows)),
                    num(sum(row['total_additions'] for row in final_rows)),
                    num(sum(row['carryover_in'] for row in final_rows)),
                    num(sum(row['carryover_out'] for row in final_rows)),
                    num(sum(row['final_salary'] for row in final_rows)),
                    blank(),
                ],
            ))

        # ── Payroll by Section (the Summary tab's headline table) ──
        elif tab == 'summary-sections':
            _report_title = f'Payroll by Section — {period_label}'
            _blocks.append(Block(
                accent='blue',
                columns=[
                    Col('Section', weight=2.2), Col('Staff', 'int', 0.7),
                    Col('As per Offer Letter', 'num', 1.4), Col('Net (after attendance)', 'num', 1.4),
                    Col('Deductions', 'num', 1.2), Col('Additions', 'num', 1.1),
                    Col('Carryover Out', 'num', 1.2),
                    Col('To Pay AED', 'num', 1.2), Col('To Pay INR', 'num', 1.3),
                    Col('To Pay NPR', 'num', 1.2), Col('Total to Pay (AED)', 'num', 1.4),
                ],
                rows=[
                    Row([
                        text(sec['label']), integer(sec['count']),
                        num(sec['gross']), num(sec['net']),
                        num(sec['deductions'], neg=True), num(sec['additions']),
                        num(sec['carryover_out']),
                        num(sec['pay_aed']), num(sec['pay_inr']), num(sec['pay_npr']),
                        num(sec['pay_equiv']),
                    ])
                    for sec in summary_sections
                ],
                total_row=[
                    text('Total'), integer(summary_totals['count']),
                    num(summary_totals['gross']), num(summary_totals['net']),
                    num(summary_totals['deductions'], neg=True), num(summary_totals['additions']),
                    num(summary_totals['carryover_out']),
                    num(summary_totals['pay_aed']), num(summary_totals['pay_inr']),
                    num(summary_totals['pay_npr']), num(summary_totals['pay_equiv']),
                ],
            ))

        # ── Payment status, with each status' category breakdown ──
        elif tab == 'payment-status':
            _report_title = f'Payment Status — {period_label}'
            _status_cols = [
                Col('Status', weight=2.0), Col('Staff', 'int', 0.8),
                Col('AED', 'num', 1.3), Col('INR', 'num', 1.4),
                Col('NPR', 'num', 1.3), Col('Total (AED)', 'num', 1.4),
            ]
            _all_status = list(payment_status_rows) + [payment_status_balance]
            _blocks.append(Block(
                heading='Payment status',
                accent='blue',
                columns=_status_cols,
                rows=[
                    Row([text(st['label']), integer(st['count']), num(st['aed']),
                         num(st['inr']), num(st['npr']), num(st['aed_equiv'])])
                    for st in _all_status
                ],
            ))
            # One block per status, so the printed page carries the same
            # expansions the screen offers rather than only the collapsed view.
            for st in _all_status:
                if not st['categories']:
                    continue
                _blocks.append(Block(
                    heading=f"{st['label']} — by category",
                    accent='purple',
                    columns=[Col('Category', weight=2.0)] + _status_cols[1:],
                    rows=[
                        Row([text(c['label']), integer(c['count']), num(c['aed']),
                             num(c['inr']), num(c['npr']), num(c['aed_equiv'])])
                        for c in st['categories']
                    ],
                    total_row=[
                        text('Total'), integer(st['count']), num(st['aed']),
                        num(st['inr']), num(st['npr']), num(st['aed_equiv']),
                    ],
                ))

        # ── Per-Employee Final Salary, on its own ──
        elif tab == 'summary-employees':
            # The report answers for exactly what the screen is showing. The
            # table's filters are client-side, so they travel here as query
            # params and are re-applied to the same rows; a report that
            # silently ignored them would be handed round as "the payroll" for
            # a month while covering a different set of people from the screen
            # it was printed from.
            _f_status = request.GET.get('status') or 'all'
            _f_category = request.GET.get('category') or 'all'
            _f_currency = request.GET.get('currency') or 'all'
            _f_provider = request.GET.get('provider') or 'all'
            _f_visa = request.GET.get('visa') or 'all'
            _f_q = (request.GET.get('q') or '').strip().lower()

            def _keep(row):
                if _f_status != 'all' and (row.get('pay_status') or 'unpaid') != _f_status:
                    return False
                if _f_category != 'all' and row.get('category_slug') != _f_category:
                    return False
                if _f_currency != 'all' and row.get('currency') != _f_currency:
                    return False
                _vp = row['employee'].visa_provider or 'own'
                if _f_provider != 'all' and _vp != _f_provider:
                    return False
                if _f_visa != 'all' and _vp != _f_visa:
                    return False
                if _f_q and _f_q not in (row['employee'].name or '').lower():
                    return False
                return True

            _emp_rows = [r for r in final_rows if _keep(r)]

            # What the reader is looking at, stated on the document itself.
            _filter_bits = []
            if _f_status != 'all':
                _filter_bits.append(f'status: {_f_status}')
            if _f_category != 'all':
                _filter_bits.append('category: '
                                    + dict(CATEGORY_LEGEND_ITEMS).get(_f_category, _f_category))
            if _f_currency != 'all':
                _filter_bits.append(f'currency: {_f_currency}')
            _prov = _f_provider if _f_provider != 'all' else (_f_visa if _f_visa != 'all' else None)
            if _prov:
                _filter_bits.append('visa provider: ' + ('Own Visa' if _prov == 'own' else _prov))
            if _f_q:
                _filter_bits.append(f'name contains "{request.GET.get("q").strip()}"')

            _report_title = f'Per-Employee Final Salary — {period_label}'

            def _aed_sum(rows, key):
                """Total one column in AED.

                Every money column on this report is in the employee's own
                currency, so the only honest total is the converted one. The
                per-row AED twins are the same values the dashboard footer
                adds up, so the report and the screen cannot disagree. A row
                whose currency has no recorded rate contributes nothing rather
                than being added at face value.
                """
                return round(sum(
                    (r.get('aed') or {}).get(key) or 0
                    for r in rows if (r.get('aed') or {}).get(key) is not None), 2)

            def _net_aed(rows):
                return round(sum(r['payroll_net_aed'] for r in rows
                                 if r.get('payroll_net_aed') is not None), 2)

            def _emp_total_row(label, rows):
                """A full total line: every column, converted, plus the one
                figure that matters most — what is actually payable."""
                return [
                    text(f'{label} ({len(rows)})'), text('AED equivalent'), blank(),
                    num(_aed_sum(rows, 'gross_total')),
                    num(_net_aed(rows)),
                    num(_net_aed(rows)),
                    num(_aed_sum(rows, 'total_deductions'), neg=True),
                    num(_aed_sum(rows, 'total_additions')),
                    num(_aed_sum(rows, 'carryover_in'), neg=True),
                    num(_aed_sum(rows, 'carryover_out')),
                    num(_aed_sum(rows, 'final_salary')),
                    blank(),
                ]

            _emp_net_aed = _net_aed(_emp_rows)

            # Arrange — the same grouping the screen offers. One block per
            # group, each with its own subtotal, then a grand total: the
            # printed document has to match the arrangement it was printed
            # from, or the two stop being the same report.
            _arrange = request.GET.get('arrange') or 'default'
            if _arrange == 'currency':
                _filter_bits.append('arranged by currency')
                _order = ['AED', 'INR', 'NPR']
                _key = lambda r: r.get('currency') or '—'
                _labels = {c: c for c in _order}
            elif _arrange == 'category':
                _filter_bits.append('arranged by category')
                _order = [slug for slug, _ in CATEGORY_LEGEND_ITEMS]
                _key = lambda r: r.get('category_slug') or '—'
                _labels = dict(CATEGORY_LEGEND_ITEMS)
            else:
                _order, _key, _labels = None, None, {}

            _groups = []
            if _order is not None:
                _seen = set()
                for _k in _order:
                    _members = [r for r in _emp_rows if _key(r) == _k]
                    if _members:
                        _groups.append((_labels.get(_k, _k), _members))
                        _seen.add(_k)
                # A value outside the known list still gets its own group,
                # rather than dropping out of a report that claims to list
                # everyone the filters kept.
                for _r in _emp_rows:
                    _k = _key(_r)
                    if _k not in _seen:
                        _seen.add(_k)
                        _groups.append((_labels.get(_k, _k),
                                        [r for r in _emp_rows if _key(r) == _k]))

            _emp_cols = [
                Col('Employee', weight=2.4), Col('Section', weight=1.5),
                Col('Cur', weight=0.6), Col('As per Offer Letter', 'num', 1.3),
                Col('Net Payroll', 'num', 1.3), Col('Net (AED)', 'num', 1.3),
                Col('Deductions', 'num', 1.2), Col('Additions', 'num', 1.1),
                Col('Carryover In', 'num', 1.2), Col('Carryover Out', 'num', 1.2),
                Col('Final Salary', 'num', 1.3), Col('Status', weight=0.9),
            ]

            def _emp_row_cells(row):
                return Row([
                    text(row['employee'].name),
                    text(row.get('category_label') or row['department']),
                    text(row['currency']),
                    num((row.get('gross') or {}).get('total') or 0),
                    num(row['payroll_net']),
                    num(row['payroll_net_aed']) if row.get('payroll_net_aed') is not None else text('—'),
                    num(row['total_deductions'], neg=True), num(row['total_additions']),
                    num(row['carryover_in'], neg=True), num(row['carryover_out']),
                    num(row['final_salary']),
                    text({'paid': 'PAID', 'partial': 'PARTIAL'}.get(row.get('pay_status'), 'Unpaid')),
                ], paid=_paid(row))

            if _groups:
                _note = ('Filtered — ' + ' · '.join(_filter_bits) + '. ') if _filter_bits else ''
                for _gi, (_glabel, _grows) in enumerate(_groups):
                    _blocks.append(Block(
                        heading=(_note if _gi == 0 else '') + _glabel,
                        accent='purple',
                        columns=_emp_cols,
                        rows=[_emp_row_cells(r) for r in _grows],
                        total_row=_emp_total_row(f'{_glabel} total', _grows),
                    ))
                _blocks.append(Block(
                    heading='All groups — AED equivalent',
                    accent='blue',
                    columns=[Col('Group', weight=2.4), Col('Employees', 'int', 1.0),
                             Col('Offer Letter', 'num', 1.4), Col('Net Payroll', 'num', 1.4),
                             Col('Deductions', 'num', 1.3), Col('Additions', 'num', 1.2),
                             Col('Final Salary (to pay)', 'num', 1.6)],
                    rows=[
                        Row([text(_glabel), integer(len(_grows)),
                             num(_aed_sum(_grows, 'gross_total')), num(_net_aed(_grows)),
                             num(_aed_sum(_grows, 'total_deductions'), neg=True),
                             num(_aed_sum(_grows, 'total_additions')),
                             num(_aed_sum(_grows, 'final_salary'))])
                        for _glabel, _grows in _groups
                    ],
                    total_row=[
                        text('Total'), integer(len(_emp_rows)),
                        num(_aed_sum(_emp_rows, 'gross_total')), num(_emp_net_aed),
                        num(_aed_sum(_emp_rows, 'total_deductions'), neg=True),
                        num(_aed_sum(_emp_rows, 'total_additions')),
                        num(_aed_sum(_emp_rows, 'final_salary')),
                    ],
                ))

            else:
                # Default arrangement: one flat block, the rows in the order
                # the page builds them.
                _blocks.append(Block(
                    heading=(('Filtered — ' + ' · '.join(_filter_bits) + '. ') if _filter_bits else '')
                            + 'Figures are in each employee\'s own currency; '
                              'the Total line converts them and is stated in AED.',
                    accent='purple',
                    columns=_emp_cols,
                    rows=[_emp_row_cells(r) for r in _emp_rows],
                    # Each column above is in the employee's own currency, so
                    # the total line converts first and says so — AED + INR +
                    # NPR added raw is a number in no currency at all.
                    total_row=_emp_total_row('Total', _emp_rows),
                ))

        # ── Unpaid Salary Report (cumulative) ──
        # Grouped exactly as the screen groups it: the sub-tab the operator was
        # looking at travels here as `group`, so the printed document is the
        # arrangement it was printed from rather than a fixed one. The three
        # groupings are the same employees re-bucketed, so the grand total is
        # identical whichever is chosen -- it is printed once, at the end.
        #
        # The money columns are OUTSTANDING: a month never paid contributes its
        # whole salary, a part-paid month only its remaining balance. The
        # partial slice is printed in its own column rather than left implicit,
        # because on paper there is no tooltip to ask.
        elif tab == 'unpaid':
            _u_group_key = request.GET.get('group') or 'dept'
            _u_group_sets = {
                'dept': (unpaid_by_dept, 'Department'),
                'visa': (unpaid_by_visa, 'Visa Provider'),
                'location': (unpaid_by_location, 'Location'),
            }
            _u_groups, _u_group_label = _u_group_sets.get(
                _u_group_key, _u_group_sets['dept'])
            _report_title = (f'Unpaid Salary Report — amounts outstanding, '
                             f'cumulative till {month_label} {selected_year}')

            _u_cols = [
                Col('Employee', weight=2.2), Col('Type', weight=1.0),
                Col('Department', weight=1.4), Col('Visa', weight=1.2),
                Col('Location', weight=1.2), Col('Pending Months', weight=2.8),
                Col('AED', 'num', 1.3), Col('INR', 'num', 1.3),
                Col('NPR', 'num', 1.3), Col('Of which partial', 'num', 1.4),
            ]

            # Each employee's figure sits in its own currency's column and the
            # others show an em dash, as on screen -- an AED total is never
            # read off an INR row, and the three are never added together.
            def _u_money(emp, code):
                if emp['currency'] != code:
                    return text('—')
                return num(emp[{'AED': 'total_aed', 'INR': 'total_inr',
                                'NPR': 'total_npr'}[code]], neg=True)

            # The partial figure is in whichever currency the row's populated
            # money column already names, so it needs no symbol of its own --
            # and an em dash rather than 0.00 when the employee has none, so a
            # blank column never reads as a balance of zero on a real debt.
            def _u_partial(emp):
                _amt = (emp.get('partial_aed', 0.0) + emp.get('partial_inr', 0.0)
                        + emp.get('partial_npr', 0.0))
                return num(_amt, neg=True) if _amt else text('—')

            def _u_row(emp):
                return Row([
                    text(emp['employee_name']),
                    text('In-House' if emp['employee_type'] == 'inhouse' else 'Remote'),
                    text(emp['department']), text(emp['visa_label']),
                    text(emp['location']),
                    text(', '.join(emp['months'])),
                    _u_money(emp, 'AED'), _u_money(emp, 'INR'), _u_money(emp, 'NPR'),
                    _u_partial(emp),
                ])

            # A group subtotal can hold more than one currency, so this cell is
            # spelled out per currency rather than added up -- summing AED onto
            # INR to fill a numeric column would invent a number that means
            # nothing. Per-employee (above) there is only ever one currency.
            def _u_partial_subtotal(g):
                _parts = [f'{_code} {g["partial_" + _code.lower()]:,.2f}'
                          for _code in ('AED', 'INR', 'NPR')
                          if g['partial_' + _code.lower()]]
                return text(' / '.join(_parts) if _parts else '—')

            for _g in _u_groups:
                _blocks.append(Block(
                    heading=f"{_u_group_label}: {_g['label']}",
                    accent='red',
                    columns=_u_cols,
                    rows=[_u_row(_e) for _e in _g['rows']],
                    total_row=[
                        text(f"Subtotal ({_g['emp_count']} employee"
                             f"{'' if _g['emp_count'] == 1 else 's'})"),
                        blank(), blank(), blank(), blank(), blank(),
                        num(_g['total_aed'], neg=True),
                        num(_g['total_inr'], neg=True),
                        num(_g['total_npr'], neg=True),
                        _u_partial_subtotal(_g),
                    ],
                ))

            _blocks.append(Block(
                heading=f'Grand total by {_u_group_label.lower()}',
                accent='blue',
                columns=[
                    Col(_u_group_label, weight=2.4), Col('Employees', 'int', 1.0),
                    Col('AED', 'num', 1.3), Col('INR', 'num', 1.3),
                    Col('NPR', 'num', 1.3),
                    Col('Partial AED', 'num', 1.3), Col('Partial INR', 'num', 1.3),
                    Col('Partial NPR', 'num', 1.3),
                ],
                rows=[
                    Row([text(_g['label']), integer(_g['emp_count']),
                         num(_g['total_aed'], neg=True), num(_g['total_inr'], neg=True),
                         num(_g['total_npr'], neg=True),
                         num(_g['partial_aed'], neg=True), num(_g['partial_inr'], neg=True),
                         num(_g['partial_npr'], neg=True)])
                    for _g in _u_groups
                ],
                total_row=[
                    text('Grand Total'), integer(unpaid_unique_employees),
                    num(unpaid_total_aed, neg=True), num(unpaid_total_inr, neg=True),
                    num(unpaid_total_npr, neg=True),
                    num(unpaid_partial_aed, neg=True), num(unpaid_partial_inr, neg=True),
                    num(unpaid_partial_npr, neg=True),
                ],
                note=(f'{unpaid_unique_employees} employee'
                      f"{'' if unpaid_unique_employees == 1 else 's'}  ·  "
                      f'{unpaid_full_month_count} unpaid month'
                      f"{'' if unpaid_full_month_count == 1 else 's'}  ·  "
                      f'{unpaid_partial_month_count} partially-paid month'
                      f"{'' if unpaid_partial_month_count == 1 else 's'}  ·  "
                      'figures are amounts still owed — unpaid months in full '
                      'plus the remaining balance of part-paid months — '
                      'cumulative across every frozen month up to and '
                      'including this one'),
            ))

        # ── Admin In-House ──
        elif tab == 'admin-inhouse':
            _report_title = f'Admin In-House — {month_label} {selected_year}'
            _blocks.append(Block(
                accent='blue',
                columns=[
                    Col('Name', weight=2.6), Col('Designation', weight=1.8),
                    Col('Salary', 'num', 1.2), Col('Full Days', 'int', 0.9),
                    Col('Half Days', 'int', 0.9), Col('Absent', 'int', 0.85),
                    Col('Late Days', 'int', 0.9), Col('Deduction', 'num', 1.2),
                    Col('Incentives', 'num', 1.2), Col('Reductions', 'num', 1.2),
                    Col('Commission', 'num', 1.2), Col('Net (AED)', 'num', 1.3),
                    Col('Net (INR/NPR)', 'num', 1.3), Col('Status', weight=0.8),
                ],
                rows=[
                    Row([
                        text(row['employee'].name),
                        text(getattr(row['employee'], 'designation', '') or ''),
                        num(row.get('salary')), integer(row.get('full_days', 0)),
                        integer(row.get('half_days', 0)), integer(row.get('absent_days', 0)),
                        integer(row.get('late_days', 0)), num(row.get('deduction'), neg=True),
                        num(row.get('incentives')), num(row.get('reductions'), neg=True),
                        num(row.get('commission')),
                        *_net_pair(row),
                        text('PAID' if _paid(row) else ''),
                    ], paid=_paid(row))
                    for row in admin_inhouse_rows
                ],
                total_row=[
                    text('Total'), blank(), blank(), blank(), blank(), blank(), blank(),
                    num(sum(float(r.get('deduction') or 0) for r in admin_inhouse_rows)),
                    num(sum(float(r.get('incentives') or 0) for r in admin_inhouse_rows)),
                    num(sum(float(r.get('reductions') or 0) for r in admin_inhouse_rows)),
                    num(sum(float(r.get('commission') or 0) for r in admin_inhouse_rows)),
                    num(admin_inhouse_totals['aed']),
                    num((admin_inhouse_totals['inr'] + admin_inhouse_totals['npr']) or 0),
                    blank(),
                ],
            ))

        # ── Admin Remote ──
        elif tab == 'admin-remote':
            _report_title = f'Admin Remote — {month_label} {selected_year}'
            _blocks.append(Block(
                accent='blue',
                columns=[
                    Col('Name', weight=2.6), Col('Currency', weight=1.0),
                    Col('Salary', 'num', 1.2), Col('Present Days', 'int', 1.1),
                    Col('Absent Days', 'int', 1.1), Col('Deduction', 'num', 1.2),
                    Col('Incentives', 'num', 1.2), Col('Reductions', 'num', 1.2),
                    Col('Net (AED)', 'num', 1.3), Col('Net (INR/NPR)', 'num', 1.3),
                    Col('Status', weight=0.8),
                ],
                rows=[
                    Row([
                        text(row['employee'].name), text(row.get('currency', 'AED')),
                        num(row.get('salary')), integer(row.get('present_days', '')),
                        integer(row.get('absent_days', '')), num(row.get('deduction'), neg=True),
                        num(row.get('incentives')), num(row.get('reductions'), neg=True),
                        *_net_pair(row),
                        text('PAID' if _paid(row) else ''),
                    ], paid=_paid(row))
                    for row in admin_remote_rows
                ],
                total_row=[
                    text('Total'), blank(), blank(), blank(),
                    num(sum(float(r.get('absent_days') or 0) for r in admin_remote_rows)),
                    num(sum(float(r.get('deduction') or 0) for r in admin_remote_rows)),
                    num(sum(float(r.get('incentives') or 0) for r in admin_remote_rows)),
                    num(sum(float(r.get('reductions') or 0) for r in admin_remote_rows)),
                    num(admin_remote_totals['aed']),
                    num((admin_remote_totals['inr'] + admin_remote_totals['npr']) or 0),
                    blank(),
                ],
            ))

        # ── Sales Fixed (in-house / remote / both) ──
        # The bare 'sales-fixed' key still resolves to the combined report, so
        # an existing bookmark or saved link keeps working.
        elif tab in ('sales-fixed', 'sales-fixed-inhouse', 'sales-fixed-remote'):
            _sf_rows, _sf_totals, _sf_title = {
                'sales-fixed-inhouse': (sales_fixed_inhouse_rows, sales_fixed_inhouse_totals,
                                        'Sales — Fixed Salary (In-House)'),
                'sales-fixed-remote': (sales_fixed_remote_rows, sales_fixed_remote_totals,
                                       'Sales — Fixed Salary (Remote)'),
            }.get(tab, (sales_fixed_rows, sales_fixed_totals, 'Sales — Fixed Salary'))
            _report_title = f'{_sf_title} — {month_label} {selected_year}'
            _blocks.append(Block(
                accent='green',
                columns=[
                    Col('Name', weight=2.6), Col('Type', weight=1.0),
                    Col('Currency', weight=1.0), Col('Salary', 'num', 1.2),
                    Col('Present Days', 'int', 1.1), Col('Absent Days', 'int', 1.1),
                    Col('Deduction', 'num', 1.2), Col('Commission', 'num', 1.2),
                    Col('Incentives', 'num', 1.2), Col('Reductions', 'num', 1.2),
                    Col('Net (AED)', 'num', 1.3), Col('Net (INR/NPR)', 'num', 1.3),
                    Col('Status', weight=0.8),
                ],
                rows=[
                    Row([
                        text(row['employee'].name), text(row.get('employee_type', '').capitalize()),
                        text(row.get('currency', 'AED')), num(row.get('salary')),
                        integer(row.get('present_days', '')), integer(row.get('absent_days', '')),
                        num(row.get('deduction'), neg=True), num(row.get('commission')),
                        num(row.get('incentives')), num(row.get('reductions'), neg=True),
                        *_net_pair(row),
                        text('PAID' if _paid(row) else ''),
                    ], paid=_paid(row))
                    for row in _sf_rows
                ],
                total_row=[
                    text('Total'), blank(), blank(), blank(), blank(),
                    num(sum(float(r.get('absent_days') or 0) for r in _sf_rows)),
                    num(sum(float(r.get('deduction') or 0) for r in _sf_rows)),
                    num(sum(float(r.get('commission') or 0) for r in _sf_rows)),
                    num(sum(float(r.get('incentives') or 0) for r in _sf_rows)),
                    num(sum(float(r.get('reductions') or 0) for r in _sf_rows)),
                    num(_sf_totals['aed']),
                    num((_sf_totals['inr'] + _sf_totals['npr']) or 0),
                    blank(),
                ],
            ))

        # ── Sales Performance (in-house) ──
        elif tab == 'sales-perf-inhouse':
            _sp_rows, _sp_totals = sales_perf_inhouse_rows, sales_perf_inhouse_totals
            _report_title = f'Sales — Performance In-House — {month_label} {selected_year}'

            def _bank_counts(row):
                counts = row.get('bank_counts_list') or []
                return [counts[i] if i < len(counts) else 0 for i in range(len(banks))]

            _blocks.append(Block(
                accent='red',
                columns=(
                    [Col('Name', weight=2.6), Col('Type', weight=1.0),
                     Col('Currency', weight=1.0), Col('Base Salary', 'num', 1.3),
                     Col('Deductions', 'num', 1.3)]
                    + [Col(b.name, 'int', 1.0) for b in banks]
                    + [Col('Commission', 'num', 1.3), Col('Incentives', 'num', 1.3),
                       Col('Net (AED)', 'num', 1.3), Col('Net (INR/NPR)', 'num', 1.3),
                       Col('Status', weight=0.8)]
                ),
                rows=[
                    Row([
                        text(row['employee'].name), text(row.get('employee_type', '').capitalize()),
                        text(row.get('currency', 'AED')), num(row.get('salary')),
                        num(row.get('combined_deductions'), neg=True),
                        *[integer(c) for c in _bank_counts(row)],
                        num(row.get('commission')), num(row.get('incentives')),
                        *_net_pair(row),
                        text('PAID' if _paid(row) else ''),
                    ], paid=_paid(row))
                    for row in _sp_rows
                ],
                total_row=(
                    [text('Total'), blank(), blank(), blank(),
                     num(sum(float(r.get('combined_deductions') or 0) for r in _sp_rows))]
                    + [integer(sum(_bank_counts(r)[i] for r in _sp_rows)) for i in range(len(banks))]
                    + [num(sum(float(r.get('commission') or 0) for r in _sp_rows)),
                       num(sum(float(r.get('incentives') or 0) for r in _sp_rows)),
                       num(_sp_totals['aed']),
                       num((_sp_totals['inr'] + _sp_totals['npr']) or 0),
                       blank()]
                ),
            ))

        # ── Deductions & Additions ──
        elif tab == 'deductions':
            _report_title = f'Deductions & Additions — {month_label} {selected_year}'

            _ded_rows = []
            for entry in sorted(all_deductions_list, key=lambda e: e['employee'].name.lower()):
                end_period = (f"{entry['end_month_name']} {entry['end_year']}"
                              if entry['split_months'] > 1 else '')
                is_ded = entry['entry_type'] == 'deduction'
                _ded_rows.append(Row([
                    text(entry['employee'].name),
                    text(entry['employee_type'].capitalize()),
                    text(entry['category_display']),
                    text('Deduction' if is_ded else 'Addition'),
                    text(entry['note'] or ''),
                    text(entry['currency']),
                    num(entry['total_amount']),
                    integer(entry['split_months']),
                    num(entry['installment_amount'], neg=is_ded),
                    # The effect on THIS month — zero for an entry that does not
                    # run in it. The old sheet printed the installment on every
                    # row under a "This Month" heading, so dormant entries read
                    # as money being taken.
                    num(abs(entry['month_impact']), neg=is_ded) if entry['month_impact'] else blank(),
                    text(f"{entry['start_month_name']} {entry['start_year']}"),
                    text(end_period),
                    text(entry['status_label']),
                ]))

            _blocks.append(Block(
                accent='purple',
                columns=[
                    Col('Employee', weight=2.4), Col('Emp Type', weight=1.0),
                    Col('Category', weight=1.9), Col('Direction', weight=1.1),
                    Col('Note', weight=2.6), Col('Currency', weight=0.9),
                    Col('Total Amount', 'num', 1.3), Col('Split Months', 'int', 1.0),
                    Col('Per Month', 'num', 1.2),
                    Col(f'Effect on {month_label}', 'num', 1.5),
                    Col('Start Period', weight=1.4), Col('End Period', weight=1.4),
                    Col('Recovery Status', weight=1.5),
                ],
                rows=_ded_rows,
            ))

            # The carryover schedule, as a second block. It used to be its own
            # tab and its own export; the Deductions ledger now shows it, so
            # the Deductions export has to carry it or the printed report would
            # be missing something the screen shows.
            if carryover_schedule:
                _co_status = {
                    'cleared': 'FULLY RECOVERED', 'partial': 'PARTIALLY DEDUCTED',
                    'pending': 'NOT YET DEDUCTED', 'skipped': 'SKIPPED / WAIVED',
                }
                _blocks.append(Block(
                    heading='Payroll carryovers',
                    accent='red',
                    columns=[
                        Col('Employee', weight=2.4), Col('Type', weight=1.0),
                        Col('Currency', weight=0.9), Col('Salary went -ve in', weight=1.6),
                        Col('Deducted from', weight=1.6), Col('Total to Deduct', 'num', 1.4),
                        Col('Already Deducted', 'num', 1.4), Col('Still to Deduct', 'num', 1.4),
                        Col('Status', weight=1.7),
                    ],
                    rows=[
                        Row([
                            text(co['employee'].name), text(co['employee_type'].capitalize()),
                            text(co['currency']), text(co['from_label']), text(co['to_label']),
                            num(co['overflow_amount']), num(co['applied_amount']),
                            num(co['remaining'], neg=(co['remaining'] > 0)),
                            text(_co_status.get(co['status'], co['status'])),
                        ], paid=co['status'] in ('cleared', 'skipped'))
                        for co in carryover_schedule
                    ],
                ))

        # ── Carryovers ──
        # Reached two ways: `tab=carryovers`, which is now only an old bookmark
        # (the tab itself was retired once the Deductions ledger absorbed it),
        # and as a second block appended to the Deductions report below, so the
        # export covers everything the one remaining tab now shows.
        elif tab == 'carryovers':
            _report_title = f'Deduction Carryover Schedule — {month_label} {selected_year}'
            status_map = {
                'cleared': 'FULLY RECOVERED', 'partial': 'PARTIALLY DEDUCTED',
                'pending': 'NOT YET DEDUCTED', 'skipped': 'SKIPPED / WAIVED',
            }
            _blocks.append(Block(
                accent='red',
                columns=[
                    Col('Employee', weight=2.4), Col('Type', weight=1.0),
                    Col('Currency', weight=0.9), Col('Salary went -ve in', weight=1.6),
                    Col('Deducted from', weight=1.6), Col('Total to Deduct', 'num', 1.4),
                    Col('Already Deducted', 'num', 1.4), Col('Still to Deduct', 'num', 1.4),
                    Col('Status', weight=1.7),
                ],
                rows=[
                    Row([
                        text(co['employee'].name), text(co['employee_type'].capitalize()),
                        text(co['currency']), text(co['from_label']), text(co['to_label']),
                        num(co['overflow_amount']), num(co['applied_amount']),
                        num(co['remaining'], neg=(co['remaining'] > 0)),
                        text(status_map.get(co['status'], co['status'])),
                    ], paid=co['status'] in ('cleared', 'skipped'))
                    for co in carryover_schedule
                ],
                note=(f'Pending: {carryover_pending_count} unresolved  ·  '
                      f'AED balance {carryover_pending_aed:,.2f}'),
            ))

        else:
            _report_title = f'Payroll — {month_label} {selected_year}'
            _blocks.append(Block(
                columns=[Col('Notice', weight=4.0)],
                rows=[Row([text(f'No data for tab: {tab}')])],
            ))

        _spec = ReportSpec(
            title=_report_title,
            subtitle=f'Taamul Credit Review Services  ·  Pay period {period_label}',
            blocks=_blocks,
            generated_by=request.user.get_full_name() or request.user.username,
            generated_at=timezone.localtime().strftime('%d %b %Y, %H:%M'),
        )

        safe_tab = tab.replace('-', '_')

        if _out_format == 'print':
            logger.info("Payroll report print view: tab=%s %s/%s by %s",
                        tab, selected_month, selected_year, request.user.username)
            # Carry the whole query string over to the PDF link, only
            # swapping the format. The spec is assembled from more than
            # tab/month/year -- the per-employee table's filters and arrangement,
            # the unpaid report's grouping -- so rebuilding the link from four
            # fixed keys handed back a PDF of a different report than the page
            # it was offered on.
            _q = request.GET.copy()
            _q['format'] = 'pdf'
            return render(request, 'payroll/report_print.html', {
                'spec': _spec,
                'pdf_url': f'?{_q.urlencode()}',
            })

        filename = f"Payroll_{month_label}_{selected_year}_{safe_tab}.pdf"
        response = HttpResponse(build_pdf(_spec), content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        logger.info("Payroll PDF downloaded: tab=%s %s/%s by %s",
                    tab, selected_month, selected_year, request.user.username)
        return response

    return render(request, 'payroll/dashboard.html', {
        'selected_month': selected_month,
        'selected_year': selected_year,
        'settlement_payments': settlement_payments,
        'settlement_payments_total': settlement_payments_total,
        'month_name': MONTH_NAMES[selected_month],
        'period_label': period_label,
        'period_start': default_period_start,
        'period_end': default_period_end,
        'months': MONTH_CHOICES,
        'years': YEAR_RANGE,
        'days_in_month': default_days,
        'total_holidays': default_holidays,
        'banks': banks,
        'banks_json': banks_json,
        'admin_inhouse_rows': admin_inhouse_rows,
        'admin_inhouse_totals': admin_inhouse_totals,
        'admin_remote_rows': admin_remote_rows,
        'admin_remote_totals': admin_remote_totals,
        # Combined list kept for the deduction matrix / final summary, which
        # aggregate across the whole section; the two split lists below drive
        # the tabs.
        'sales_fixed_rows': sales_fixed_rows,
        'sales_fixed_totals': sales_fixed_totals,
        'sales_fixed_inhouse_rows': sales_fixed_inhouse_rows,
        'sales_fixed_inhouse_totals': sales_fixed_inhouse_totals,
        'sales_fixed_remote_rows': sales_fixed_remote_rows,
        'sales_fixed_remote_totals': sales_fixed_remote_totals,
        'sales_perf_rows': sales_perf_rows,
        'sales_perf_totals': sales_perf_totals,
        'sales_perf_bank_totals': [
            sum(row['bank_counts_list'][i] if row.get('bank_counts_list') and i < len(row['bank_counts_list']) else 0
                for row in sales_perf_rows)
            for i in range(len(banks))
        ],
        'sales_perf_inhouse_rows': sales_perf_inhouse_rows,
        'sales_perf_inhouse_totals': sales_perf_inhouse_totals,
        'sales_perf_inhouse_bank_totals': [
            sum(row['bank_counts_list'][i] if row.get('bank_counts_list') and i < len(row['bank_counts_list']) else 0
                for row in sales_perf_inhouse_rows)
            for i in range(len(banks))
        ],
        'sales_perf_test_rows': sales_perf_test_rows,
        'sales_perf_test_totals': sales_perf_test_totals,
        'sales_perf_remote_bank_totals': [
            sum(row['bank_counts_list'][i] if row.get('bank_counts_list') and i < len(row['bank_counts_list']) else 0
                for row in sales_perf_test_rows)
            for i in range(len(banks))
        ],
        # Per currency, like sales_perf_test_totals: these rows are paid in
        # AED, INR and NPR, so one summed figure would add rupees to dirhams.
        'sales_perf_remote_commission_totals': {
            cur: round(sum(r.get('live_commission') or 0 for r in sales_perf_test_rows
                           if r.get('currency', 'AED') == cur), 2)
            for cur in ('AED', 'INR', 'NPR')
        },
        'deduction_rows': deduction_rows,
        'all_deductions_list': all_deductions_list,
        'deduction_employees': deduction_employees,
        'final_rows': final_rows,
        # Phase E10 — itemized addition columns. The footer totals are computed
        # here rather than in the template because the column set is dynamic:
        # a `dictsumby` per hard-coded name is exactly what made the old single
        # "Incentives" column impossible to extend without editing markup.
        'addition_cols_meta': addition_cols_meta,
        'addition_col_totals': [
            round(sum((r.get('add_cols') or [0] * len(addition_cols_meta))[i] or 0.0
                      for r in final_rows), 2)
            for i in range(len(addition_cols_meta))
        ],
        'final_total_aed': final_total_aed,
        'final_total_inr': final_total_inr,
        'final_total_npr': final_total_npr,
        'final_total_inr_aed': final_total_inr_aed,
        'final_total_npr_aed': final_total_npr_aed,
        'final_total_combined_aed': final_total_combined_aed,
        'visa_breakdown': visa_breakdown,
        'unpaid_employees': unpaid_employees,
        'unpaid_by_dept': unpaid_by_dept,
        'unpaid_by_visa': unpaid_by_visa,
        'unpaid_by_location': unpaid_by_location,
        'unpaid_total_aed': unpaid_total_aed,
        'unpaid_total_inr': unpaid_total_inr,
        'unpaid_total_npr': unpaid_total_npr,
        'unpaid_partial_aed': unpaid_partial_aed,
        'unpaid_partial_inr': unpaid_partial_inr,
        'unpaid_partial_npr': unpaid_partial_npr,
        'unpaid_unique_employees': unpaid_unique_employees,
        'unpaid_entry_count': unpaid_entry_count,
        'unpaid_full_month_count': unpaid_full_month_count,
        'unpaid_partial_month_count': unpaid_partial_month_count,
        'inr_exchange_rate': inr_exchange_rate,
        'npr_exchange_rate': npr_exchange_rate,
        # Summary — Net Payroll split by currency + AED equivalent
        'net_total_aed': net_total_aed,
        'net_total_inr': net_total_inr,
        'net_total_npr': net_total_npr,
        'net_total_aed_equiv': net_total_aed_equiv,
        'net_fx_missing': net_fx_missing,
        'aed_totals': aed_totals,
        'net_rate_info': net_rate_info,
        'net_rate_is_fallback': net_rate_is_fallback,
        'summary_sections': summary_sections,
        'summary_totals': summary_totals,
        'all_employees_json': all_employees_json,
        'DEDUCTION_CATEGORY_CHOICES': DEDUCTION_CATEGORY_CHOICES,
        'DEDUCTION_TYPE_GROUPS': deduction_type_groups(),
        'DEDUCTION_TYPE_META': deduction_type_meta(),
        'carryover_schedule': carryover_schedule,
        'carryover_pending_count': carryover_pending_count,
        'carryover_pending_aed': carryover_pending_aed,
        'carryover_pending_inr': carryover_pending_inr,
        'carryover_pending_npr': carryover_pending_npr,
        'carryover_incoming_count': carryover_incoming_count,
        'carryover_outgoing_count': carryover_outgoing_count,
        'is_frozen': is_frozen,
        'frozen_at': frozen_obj.frozen_at if frozen_obj else None,
        'frozen_by': frozen_obj.frozen_by if frozen_obj else None,
        # Phase E1 — Workforce & ledger categories / Payment status summary
        'wf_categories': _wf_categories,
        'wf_total_employees': _wf_total_employees,
        'ledger_deductions_count': len(all_deductions_list),
        'ledger_carryovers_count': len(carryover_schedule),
        'payment_status_summary': payment_status_summary,
        'payment_status_rows': payment_status_rows,
        'payment_status_balance': payment_status_balance,
        # Phase E10 — the category colour key. Defined once here so the legend
        # include, the avatar chips and the row stripes can never list a
        # different set of categories from one another.
        'category_legend_items': CATEGORY_LEGEND_ITEMS,
        # Phase E4 — Deductions & Carryovers ledger summary modal
        'ledger_deduction_categories': ledger_deduction_categories,
        'ledger_deduction_entries': _ledger_deduction_entries,
        'deductions_awaiting_count': (DeductionEntry.all_objects.filter(status='pending').count()
                                      + DeductionCarryover.objects.exclude(waiver_requested_by='').filter(is_skipped=False).count()
                                      + LoanInstallment.objects.exclude(waiver_requested_by='')
                                      .filter(status__in=['scheduled', 'posted']).count()),
        'ledger_addition_entries': _ledger_addition_entries,
    })


def _payment_method_label(method, emp):
    """Human label for a payment method (Phase E6).

    Bank Transfer is qualified with the employee's manpower visa provider —
    'Bank Transfer (Jumbo)' — because in practice that is what distinguishes
    one transfer run from another. Own-visa employees have no provider set, so
    they stay plain 'Bank Transfer' rather than showing an empty bracket.
    """
    if not method:
        return ''
    if method != 'bank_transfer':
        return dict(PAYMENT_METHOD_CHOICES).get(method, method)
    provider = getattr(emp, 'visa_provider', None)
    return f'Bank Transfer ({provider})' if provider else 'Bank Transfer'


def _sync_wps_shortfall_advance(emp, emp_type, year, month, final_salary,
                                amount_paid, payment_method, actor):
    """A WPS shortfall is money still owed TO the employee — never an advance.

    When WPS disburses less than the computed final salary (typically the
    registered figure, with an incentive or addition on top), the rest is
    simply unpaid: it stays on the month as PaidSalaryRecord.balance_due and
    is settled through Add Payment, exactly like a short Cash or Bank Transfer
    payment.

    Until 30 Sep 2026 this function booked the gap as an 'advance'
    DeductionEntry in the following month. That deducted money the business
    owed, so the employee lost it twice: once unpaid in month N, once deducted
    in month N+1 (e.g. an AED 625 incentive for 8/2026 turned into a 625
    deduction for 9/2026). It now only cleans up: any advance it auto-raised
    for this month (identified by the `[wps-shortfall:YYYY-MM]` note marker) is
    removed whenever the month's payment is saved again — unless the month it
    was deducted in is already paid, because that deduction is then part of a
    locked snapshot and removing it would make the ledger disagree with what
    was actually paid. Those need a human decision, so they are only logged.
    """
    marker = f'[wps-shortfall:{year}-{month:02d}]'
    emp_filter = (
        {'employee': emp, 'remote_employee': None} if emp_type == 'inhouse'
        else {'remote_employee': emp, 'employee': None}
    )
    for existing in DeductionEntry.objects.filter(
        category='advance', note__startswith=marker, **emp_filter
    ):
        if PaidSalaryRecord.objects.filter(
            year=existing.start_year, month=existing.start_month, **emp_filter
        ).exists():
            logger.warning(
                'Legacy WPS shortfall advance #%s for %s %s/%s left in place: '
                'it was already deducted in paid month %s/%s',
                existing.pk, emp.name, month, year,
                existing.start_month, existing.start_year,
            )
            continue
        logger.info(
            'Legacy WPS shortfall advance #%s retracted for %s %s/%s by %s',
            existing.pk, emp.name, month, year, actor or 'system',
        )
        existing.delete()

@login_required
@user_passes_test(section_required('payroll'))
def mark_paid_salary(request):
    """
    Re-compute the full payroll for the given employees and lock every value
    into an immutable snapshot. Future changes to attendance, employee settings,
    bank rates, or deductions will not affect the stored figures.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        data = json.loads(request.body)
        year = int(data['year'])
        month = int(data['month'])
        emp_list = data['employees']  # [{id, type, amount?}]
    except (KeyError, ValueError, json.JSONDecodeError) as e:
        return JsonResponse({'error': str(e)}, status=400)

    # Accounts records payments, and only for a month HR has checked and
    # Management approved (bhoopal, 12 Dec 2026). HR then confirms each one.
    from payroll.services_run_workflow import payment_refusal
    _refused = payment_refusal(request.user, year, month)
    if _refused:
        return JsonResponse({'error': _refused}, status=403)
    payment_reference = (data.get('payment_reference') or '').strip()[:100]

    # ---- Phase E6: payment execution details --------------------------------
    # Method and value date apply to the whole batch (one "Mark as Paid" action
    # settles a selection the same way); the disbursed amount is per employee,
    # since a partial payment is an individual decision. An omitted amount means
    # "pay in full", which keeps every pre-E6 caller working unchanged.
    payment_method = (data.get('payment_method') or '').strip()
    # 'mixed' is a derived value (set automatically when an employee's payment
    # is split across methods below) — never a method someone can pick directly.
    _valid_methods = {m[0] for m in PAYMENT_METHOD_CHOICES if m[0] != 'mixed'}
    if payment_method and payment_method not in _valid_methods:
        return JsonResponse({'error': f'Unknown payment method: {payment_method}'}, status=400)

    payment_date = None
    if data.get('payment_date'):
        try:
            payment_date = datetime.datetime.strptime(data['payment_date'], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return JsonResponse({'error': 'payment_date must be YYYY-MM-DD'}, status=400)

    # Per-employee disbursed amount, keyed the same way as the employee list.
    # A blank/absent value is full payment; a negative one is rejected outright
    # rather than silently clamped, since it would corrupt the balance figures.
    #
    # An employee may instead carry `splits: [{method, amount}, ...]` — the
    # same payment settled across more than one method (e.g. part WPS, part
    # cash). Its total becomes that employee's disbursed amount and overrides
    # `amount`/the batch-level payment_method for that employee only.
    _split_date = str(payment_date or datetime.date.today())

    amount_by_key = {}
    splits_by_key = {}
    for e in emp_list:
        key = (e['type'], int(e['id']))
        raw_splits = e.get('splits')
        if raw_splits:
            parsed = []
            total = Decimal('0')
            for s in raw_splits:
                method = (s.get('method') or '').strip()
                if method not in _valid_methods:
                    return JsonResponse({'error': f'Unknown payment method: {method}'}, status=400)
                try:
                    amt = Decimal(str(s.get('amount')))
                except (ArithmeticError, ValueError, TypeError):
                    return JsonResponse({'error': f"Invalid split amount for employee {e.get('id')}"}, status=400)
                if amt < 0:
                    return JsonResponse({'error': 'Paid amount cannot be negative'}, status=400)
                if amt == 0:
                    continue
                parsed.append({'method': method, 'amount': str(amt), 'date': _split_date})
                total += amt
            if not parsed:
                return JsonResponse({'error': f"At least one payment method with an amount is required for employee {e.get('id')}"}, status=400)
            splits_by_key[key] = parsed
            amount_by_key[key] = total
            continue
        if e.get('amount') in (None, ''):
            continue
        try:
            amt = Decimal(str(e['amount']))
        except (ArithmeticError, ValueError, TypeError):
            return JsonResponse({'error': f"Invalid amount for employee {e.get('id')}"}, status=400)
        if amt < 0:
            return JsonResponse({'error': 'Paid amount cannot be negative'}, status=400)
        amount_by_key[key] = amt

    # Phase 5 (12 Dec 2026): money sent through the bank needs its evidence.
    _bank_methods = {'wps', 'bank_transfer'}
    _uses_bank = payment_method in _bank_methods or any(
        sp['method'] in _bank_methods for sps in splits_by_key.values() for sp in sps)
    if _uses_bank and not payment_reference:
        return JsonResponse({'error': 'A WPS or bank transfer payment needs its bank or WPS reference '
                                      '(the SIF / batch / transfer number). Enter it and try again.'}, status=400)

    from payroll.models import PayrollRun
    sealed = None
    _run = PayrollRun.objects.filter(year=year, month=month).first()
    if _run is not None and _run.sealed_at:
        sealed = _run.sealed_figures or {}
    _res = _paid_salary_engine(
        request.user.username, year, month, emp_list,
        amount_by_key=amount_by_key, splits_by_key=splits_by_key,
        payment_method=payment_method, payment_date=payment_date,
        payment_reference=payment_reference, sealed=sealed, actor_user=request.user)
    count, skipped = _res['count'], _res['skipped']
    if skipped and not count:
        return JsonResponse(
            {'error': 'Nothing was marked as paid. ' + ' '.join(skipped), 'skipped': skipped},
            status=400,
        )
    return JsonResponse({'success': True, 'count': count, 'skipped': skipped})


class _SealMismatch(Exception):
    """A payment whose figure no longer matches the approved, sealed one."""


def _paid_salary_engine(actor, year, month, emp_list, *, amount_by_key=None,
                        splits_by_key=None, payment_method='', payment_date=None,
                        payment_reference='', seal_only=False, sealed=None, actor_user=None):
    """Compute each listed person's month exactly as Mark as Paid does.

    seal_only=True returns {'inhouse:<id>': final_salary} without writing
    anything; it is what approval seals (phase 2, 12 Dec 2026). Otherwise it
    records payments, refusing any whose figure differs from `sealed`.
    """
    amount_by_key = amount_by_key or {}
    splits_by_key = splits_by_key or {}
    figures = {}
    inhouse_ids = {int(e['id']) for e in emp_list if e['type'] == 'inhouse'}
    remote_ids = {int(e['id']) for e in emp_list if e['type'] == 'remote'}

    banks = list(Bank.objects.filter(is_active=True).order_by('name'))

    # Table-backed since a hard-coded list KeyError'd the whole month the
    # first time a custom type had a real entry. See models.deduction_column_codes.
    _DED_COLS = deduction_column_codes()
    _ADD_COLS = addition_column_codes()
    _ALL_CATS = _DED_COLS + _ADD_COLS
    target_idx = year * 12 + (month - 1)

    _period_cache = {}
    def _emp_period_mp(emp):
        from attendance.services_salary_cycle import get_employee_pay_period
        if emp.pk not in _period_cache:
            _period_cache[emp.pk] = get_employee_pay_period(emp, year, month)
        return _period_cache[emp.pk]

    # Active deduction entries for this month
    active_by_emp = _defaultdict(list)
    for entry in DeductionEntry.objects.select_related('employee', 'remote_employee'):
        emp_obj = entry.employee or entry.remote_employee
        if not emp_obj:
            continue
        et = 'inhouse' if entry.employee_id else 'remote'
        start_idx = entry.start_year * 12 + (entry.start_month - 1)
        if start_idx <= target_idx < start_idx + entry.split_months:
            active_by_emp[(et, emp_obj.id)].append(entry)

    # Incoming carryovers
    incoming_carryovers = DeductionCarryover.objects.filter(to_year=year, to_month=month).exclude(is_skipped=True)
    carryover_by_emp = {}
    for co in incoming_carryovers:
        key = ('inhouse', co.employee_id) if co.employee_id else ('remote', co.remote_employee_id)
        carryover_by_emp[key] = float(co.overflow_amount)

    inhouse_summaries = {
        s.employee_id: s for s in MonthlySummary.objects.filter(year=year, month=month)
    }

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    count = 0

    def _build_bank_submissions(row):
        result = []
        counts = row.get('bank_counts_list') or []
        for i, b in enumerate(banks):
            result.append({
                'bank_id': b.id, 'bank_name': b.name,
                'count': counts[i] if i < len(counts) else 0,
                'rate_aed': float(b.per_account_charge),
                'rate_inr': float(b.inr_per_account_charge) if b.inr_per_account_charge else None,
            })
        return result

    def _compute_deductions(emp, emp_type, p_start, p_end, p_days):
        cat = {c: 0.0 for c in _ALL_CATS}
        for ded_entry in active_by_emp.get((emp_type, emp.id), []):
            cat[ded_entry.category] = round(cat.get(ded_entry.category, 0.0) + float(ded_entry.amount_at(target_idx)), 2)
        carryover_in = carryover_by_emp.get((emp_type, emp.id), 0.0)
        if emp_type == 'inhouse':
            summary = inhouse_summaries.get(emp.id)
            if emp.salary and emp.payroll_type != 'performance':
                daily = float(emp.salary) / p_days
                bridge_count = len(get_bridge_sunday_days(emp, p_start, p_end))
                cat['leave_deduction'] = round(daily * ((summary.leave_days if summary else 0) + bridge_count), 2)
                _base_late = 0 if emp.is_fixed_salary else (summary.late_days if summary else 0)
                cat['late_deduction'] = round(daily * (_base_late // 3) * 0.5, 2)
            _has_salary = emp.salary and emp.payroll_type != 'performance'
            ded_for_total = [c for c in _DED_COLS if c not in ('leave_deduction', 'late_deduction')] if (emp.department == 'Admin' or _has_salary) else _DED_COLS
        else:
            ded_for_total = _DED_COLS
        total_ded = round(sum(cat[c] for c in ded_for_total) + carryover_in, 2)
        total_add = round(sum(cat[c] for c in _ADD_COLS), 2)
        return cat, carryover_in, total_ded, total_add

    def _save_snapshot(emp, emp_type, row, cat, carryover_in, total_ded, total_add, p_start, p_end, p_days, p_hols):
        from payroll.services_corrections import moved_out_of as _moved_out_of
        payroll_net = row['net_payroll']
        corrections_moved = round(_moved_out_of(emp, emp_type == 'inhouse', year, month), 2)
        final_salary = round(payroll_net - corrections_moved - total_ded + total_add, 2)
        # Below zero, or below a UAE employee's MOHRE salary: pay the floor
        # and carry the rest (services_mohre_floor).
        final_salary, carryover_out, _co_kind = _mohre_floor.settle(
            emp, year, month, final_salary, (p_start, p_end, p_days, p_hols))

        _seal_key = f'{emp_type}:{emp.id}'
        if seal_only:
            figures[_seal_key] = final_salary
            return
        if sealed is not None:
            # Phase 2 (bhoopal, 12 Dec 2026): pay exactly what was approved.
            if _seal_key not in sealed:
                raise _SealMismatch(f'{emp.name}: not in the figures approved for this month. '
                                    'Send the month back or reopen it to add them.')
            if abs(float(sealed[_seal_key]) - final_salary) > 0.01:
                raise _SealMismatch(
                    f'{emp.name}: the salary is now {final_salary:,.2f} but '
                    f'{float(sealed[_seal_key]):,.2f} was approved. Something changed after '
                    'approval; reopen the month to correct it.')

        snapshot = {
            # Identity & settings at lock time
            'employee_name': emp.name,
            'employee_type': emp_type,
            'department': emp.department or '',
            'currency': emp.currency,
            'designation': getattr(emp, 'designation', '') or '',
            'salary': float(emp.salary or 0),
            'payroll_type': emp.payroll_type or 'attendance',
            'is_fixed_salary': emp.is_fixed_salary,
            # Pay period
            'pay_period_start': str(p_start),
            'pay_period_end': str(p_end),
            'days_in_period': p_days,
            'total_holidays': p_hols,
            # Attendance
            'full_days': row.get('full_days'),
            'half_days': row.get('half_days'),
            'absent_days': row.get('absent_days'),
            'late_days': row.get('late_days'),
            'late_half_days': row.get('late_half_days', 0),
            'present_days': row.get('present_days'),
            'is_fixed_salary_attendance': row.get('is_fixed_salary', False),
            'fixed_commission_paid': row.get('fixed_commission_paid', False),
            'fixed_commission_amount': row.get('fixed_commission_amount', 0.0),
            'is_attendance_based': row.get('is_attendance_based', False),
            # Payroll line items
            'net_payroll': payroll_net,
            # Late changes paid in a later month (PayCorrection), not here.
            'corrections_moved': corrections_moved,
            'deduction': row.get('deduction', 0),
            'commission': row.get('commission', 0),
            'incentives': row.get('incentives', 0),
            'reductions': row.get('reductions', 0),
            'bank_submissions': _build_bank_submissions(row),
            # Deductions & additions breakdown
            'deductions_breakdown': cat,
            # Leave already priced into net_payroll. Stored separately so a
            # locked month can still tell approved leave from annual leave;
            # neither is ever added to a total.
            'paid_leave_value': round(
                float(row.get('daily_rate') or 0) * float(row.get('paid_leave_days') or 0), 2),
            'marked_paid_leave_value': round(
                float(row.get('daily_rate') or 0)
                * float(row.get('marked_paid_leave_days') or 0), 2),
            'annual_leave_value': round(
                float(row.get('annual_leave_compensation') or 0)
                - float(row.get('annual_leave_extra_deduction') or 0), 2),
            'carryover_in': carryover_in,
            'total_deductions': total_ded,
            'total_additions': total_add,
            # Final
            'carryover_out': carryover_out,
            'final_salary': final_salary,
        }

        # ---- Phase E6: what was actually disbursed --------------------------
        # Default to the full computed salary so an unspecified amount behaves
        # exactly as "Mark as Paid" always has. An amount above the computed
        # salary is capped rather than rejected: over-disbursement is a real
        # thing that happens, but recording it here would make balance_due
        # negative and corrupt the "balance to pay" totals.
        _final_dec = Decimal(str(final_salary))
        _amount_paid = amount_by_key.get((emp_type, emp.id), _final_dec)
        if _amount_paid > _final_dec:
            _amount_paid = _final_dec

        # A per-employee split overrides the batch-level method for that
        # employee only; 'mixed' is set automatically once more than one
        # distinct method is actually used (a split with every leg on the
        # same method — e.g. two WPS instalments — stays that single method).
        _splits = splits_by_key.get((emp_type, emp.id))
        if _splits:
            _distinct_methods = {s['method'] for s in _splits}
            _pm = _distinct_methods.pop() if len(_distinct_methods) == 1 else 'mixed'
        else:
            _pm = payment_method

        _defaults = {
            'final_salary': _final_dec,
            'currency': emp.currency,
            'paid_by': actor,
            'paid_at': now_utc,
            'snapshot': snapshot,
            'amount_paid': _amount_paid,
            'payment_method': _pm,
            'payment_date': payment_date or now_utc.date(),
            'payment_splits': _splits,
            'payment_reference': payment_reference,
            # Recorded again: HR checks it again, and any open query is answered.
            'confirmed_by': '', 'confirmed_at': None,
            'query_reason': '', 'queried_by': '', 'queried_at': None,
        }

        if emp_type == 'inhouse':
            _rec, _created = PaidSalaryRecord.objects.update_or_create(
                employee_id=emp.id, remote_employee=None, year=year, month=month,
                defaults=_defaults,
            )
        else:
            _rec, _created = PaidSalaryRecord.objects.update_or_create(
                remote_employee_id=emp.id, employee=None, year=year, month=month,
                defaults=_defaults,
            )
        # What was carried out of this month is owed from the next one, even
        # if nobody opened the dashboard after the last change.
        _mohre_floor.book(emp, emp_type == 'inhouse', year, month, carryover_out, _co_kind)
        from attendance.audit import log_audit
        from attendance.models import AuditLog
        log_audit(actor,
                  AuditLog.ACTION_CREATE if _created else AuditLog.ACTION_UPDATE, _rec,
                  changes={'final_salary': [None, str(_final_dec)],
                           'amount_paid': [None, str(_amount_paid)],
                           'payment_method': [None, _pm or ''],
                           'payment_reference': [None, payment_reference]},
                  note=(f'Payment recorded for {month:02d}/{year}, awaiting HR confirmation'
                        if _created else f'Payment re-recorded for {month:02d}/{year}, awaiting HR confirmation'))
        # Anything left unpaid moves to the next open month's pay as a
        # Previous Month Balance (bhoopal, 12 Dec 2026).
        from payroll import services_balance_carry
        services_balance_carry.sync(_rec, actor)

        _sync_wps_shortfall_advance(
            emp, emp_type, year, month, _final_dec, _amount_paid,
            _pm, actor,
        )

    # Anyone the caller asked for but we can't lock. Previously the roster here
    # filtered on `is_active=True` while the dashboard lists whoever was
    # employed during the month (see payroll.services.employed_in_month), so a
    # deactivated leaver was shown, selected, silently dropped, and the UI
    # reloaded onto the same unpaid row with no error. Same rule both sides
    # now, and whatever still can't be saved is reported back by name.
    skipped = []

    _month_start = datetime.date(year, month, 1)
    _month_end = datetime.date(year, month, calendar.monthrange(year, month)[1])
    _month_label = f'{calendar.month_name[month]} {year}'

    def _explain_missing(model, emp_id):
        emp = model.objects.filter(id=emp_id).first()
        if emp is None:
            return f'Employee #{emp_id} no longer exists.'
        if not emp.joining_date:
            return f'{emp.name}: no joining date on record, so {_month_label} cannot be verified.'
        if emp.joining_date > _month_end:
            return f'{emp.name}: joined {emp.joining_date} — after {_month_label} ended.'
        if emp.leaving_date and emp.leaving_date < _month_start:
            return f'{emp.name}: left {emp.leaving_date} — before {_month_label} started.'
        return f'{emp.name}: not part of the {_month_label} payroll roster.'

    def _process(emp, emp_type):
        """Lock one employee. A failure is reported, never silently swallowed."""
        nonlocal count
        from payroll import services_balance_carry
        _fk = {'employee': emp} if emp_type == 'inhouse' else {'remote_employee': emp}
        _existing = (None if seal_only else
                     PaidSalaryRecord.objects.filter(year=year, month=month, **_fk).first())
        if _existing is not None and _existing.confirmed_at:
            skipped.append(f'{emp.name}: not changed, because HR has already confirmed this payment.')
            return
        if not seal_only and actor_user is not None:
            from payroll.services_run_workflow import own_record
            if own_record(actor_user, emp):
                skipped.append(f'{emp.name}: not recorded, because this is your own salary. '
                               f'Someone else in Accounts must record it.')
                return
        _why = services_balance_carry.blocker(_existing)
        if _why:
            skipped.append(f'{emp.name}: not changed, because {_why}.')
            return
        try:
            with transaction.atomic():
                _mark_one(emp, emp_type)
        except _SealMismatch as exc:
            skipped.append(str(exc))
            return
        except Exception as exc:
            logger.exception('mark_paid_salary failed for %s %s (%s/%s)', emp_type, emp.id, month, year)
            skipped.append(f'{emp.name}: payroll calculation failed — {exc}')
            return
        count += 1

    def _mark_one(emp, emp_type):
        p_start, p_end, p_days, p_hols = _emp_period_mp(emp)
        if emp_type == 'inhouse' and emp.department == 'Admin':
            row = _get_inhouse_payroll_row(emp, year, month, p_start, p_end, p_hols, days_in_period=p_days)
        else:
            row = _get_sales_payroll_row(emp, year, month, emp_type, banks, p_days, p_hols, period_start=p_start, period_end=p_end)
        cat, carryover_in, total_ded, total_add = _compute_deductions(emp, emp_type, p_start, p_end, p_days)
        _save_snapshot(emp, emp_type, row, cat, carryover_in, total_ded, total_add, p_start, p_end, p_days, p_hols)

    # Process inhouse employees
    if inhouse_ids:
        found = list(employed_in_month(Employee.objects.filter(id__in=inhouse_ids), year, month))
        for emp in found:
            _process(emp, 'inhouse')
        for missing_id in sorted(inhouse_ids - {e.id for e in found}):
            skipped.append(_explain_missing(Employee, missing_id))

    # Process remote employees
    if remote_ids:
        found = list(employed_in_month(RemoteEmployee.objects.filter(id__in=remote_ids), year, month))
        for emp in found:
            _process(emp, 'remote')
        for missing_id in sorted(remote_ids - {e.id for e in found}):
            skipped.append(_explain_missing(RemoteEmployee, missing_id))

    return {'count': count, 'skipped': skipped, 'figures': figures}



@login_required
@user_passes_test(section_required('payroll'))
def unmark_paid_salary(request):
    """Remove the paid lock for selected employees for a given month."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        data = json.loads(request.body)
        year = int(data['year'])
        month = int(data['month'])
        employees = data['employees']
    except (KeyError, ValueError, json.JSONDecodeError) as e:
        return JsonResponse({'error': str(e)}, status=400)

    # Removing a paid record destroys the only copy of what was paid, so it
    # needs a reason, leaves a full copy in the audit log, and is refused once
    # the month's payroll run is locked or later - reopening a locked month is
    # services_payroll_rerun.reopen_run's job (Payroll Run page), which has
    # its own reason and audit trail.
    reason = (data.get('reason') or '').strip()
    if not reason:
        return JsonResponse({'error': 'Give a reason for removing the paid lock.'}, status=400)
    from payroll.models import PayrollRun
    from payroll.services_run_workflow import ROLE_ACCOUNTS, has_role
    from attendance.views.utils import is_super_admin
    if not has_role(request.user, ROLE_ACCOUNTS):
        return JsonResponse({'error': 'Removing a recorded payment is Accounts\' step.'}, status=403)
    run = PayrollRun.objects.filter(year=year, month=month).first()
    if run and run.status in (PayrollRun.STATUS_PAID, PayrollRun.STATUS_POSTED):
        return JsonResponse({'error': (
            f'The {month:02d}/{year} payroll run is {run.get_status_display()}. '
            'Reopen it from the Payroll Run page instead.')}, status=409)
    _confirmed = Q(year=year, month=month, confirmed_at__isnull=False) & (
        Q(employee_id__in=[int(e['id']) for e in employees if e.get('type') == 'inhouse'])
        | Q(remote_employee_id__in=[int(e['id']) for e in employees if e.get('type') != 'inhouse']))
    if not is_super_admin(request.user) and PaidSalaryRecord.objects.filter(_confirmed).exists():
        return JsonResponse({'error': (
            'HR has already confirmed this payment. Only a super admin can remove it.')}, status=409)

    from attendance.audit import log_audit
    from attendance.models import AuditLog
    from payroll import services_balance_carry
    actor = request.user.username
    removed = 0
    try:
        with transaction.atomic():
            for emp in employees:
                emp_id = int(emp['id'])
                emp_type = emp['type']
                if emp_type == 'inhouse':
                    recs = PaidSalaryRecord.objects.filter(employee_id=emp_id, year=year, month=month)
                else:
                    recs = PaidSalaryRecord.objects.filter(remote_employee_id=emp_id, year=year, month=month)
                for rec in recs:
                    entry = log_audit(actor, AuditLog.ACTION_DELETE, rec, changes={
                        'final_salary': [str(rec.final_salary), None],
                        'amount_paid': [str(rec.amount_paid) if rec.amount_paid is not None else None, None],
                        'payment_method': [rec.payment_method or '', None],
                        'payment_date': [str(rec.payment_date) if rec.payment_date else None, None],
                        'payment_splits': [rec.payment_splits, None],
                        'paid_by': [getattr(rec, 'paid_by', '') or '', None],
                        'snapshot': [rec.snapshot, None],
                        'reason': [None, reason],
                    }, note=f'Paid lock removed for {month:02d}/{year}: {reason}')
                    if entry is None:
                        # No audit row means no record of what was paid: keep it.
                        raise RuntimeError('audit write failed')
                    # Its carried balance goes too, unless that month is paid.
                    services_balance_carry.undo(rec)
                    rec.delete()
                    removed += 1
    except RuntimeError:
        return JsonResponse({'error': 'Could not write the audit record, so the paid lock was kept. Try again.'}, status=500)
    except services_balance_carry.CarryLocked as exc:
        return JsonResponse({'error': f'Paid lock kept: {exc}. Unmark that month first.'}, status=409)

    # A no-op unmark used to report success, leaving the UI to reload onto an
    # unchanged row with nothing to explain it.
    if employees and not removed:
        return JsonResponse(
            {'error': 'No paid record found for this employee in the selected month.'}, status=404)
    return JsonResponse({'success': True, 'count': removed})


@login_required
@user_passes_test(section_required('payroll'))
def add_partial_payment(request):
    """Record an additional installment against an employee already marked
    partially paid for a month — without touching the locked payroll snapshot.

    Unlike mark_paid_salary (which recomputes and overwrites the whole row),
    this only adds to amount_paid and appends to payment_splits, so an earlier
    partial payment's method/date is preserved alongside the new one. Only
    valid against a record that is still partial; a fully-paid month has
    nothing left to add.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        data = json.loads(request.body)
        year = int(data['year'])
        month = int(data['month'])
        emp_type = data['employee_type']
        emp_id = int(data['employee_id'])
        raw_splits = data['splits']
    except (KeyError, ValueError, json.JSONDecodeError) as e:
        return JsonResponse({'error': str(e)}, status=400)

    if emp_type not in ('inhouse', 'remote'):
        return JsonResponse({'error': f'Unknown employee type: {emp_type}'}, status=400)

    from payroll.services_run_workflow import payment_refusal
    _refused = payment_refusal(request.user, year, month)
    if _refused:
        return JsonResponse({'error': _refused}, status=403)

    payment_date = datetime.date.today()
    if data.get('payment_date'):
        try:
            payment_date = datetime.datetime.strptime(data['payment_date'], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return JsonResponse({'error': 'payment_date must be YYYY-MM-DD'}, status=400)

    _valid_methods = {m[0] for m in PAYMENT_METHOD_CHOICES if m[0] != 'mixed'}
    new_splits = []
    new_total = Decimal('0')
    for s in raw_splits:
        method = (s.get('method') or '').strip()
        if method not in _valid_methods:
            return JsonResponse({'error': f'Unknown payment method: {method}'}, status=400)
        try:
            amt = Decimal(str(s.get('amount')))
        except (ArithmeticError, ValueError, TypeError):
            return JsonResponse({'error': 'Invalid payment amount'}, status=400)
        if amt < 0:
            return JsonResponse({'error': 'Paid amount cannot be negative'}, status=400)
        if amt == 0:
            continue
        new_splits.append({'method': method, 'amount': str(amt), 'date': str(payment_date)})
        new_total += amt
    if not new_splits:
        return JsonResponse({'error': 'At least one payment method with an amount is required'}, status=400)
    if any(sp['method'] in ('wps', 'bank_transfer') for sp in new_splits) and not (
            data.get('payment_reference') or '').strip():
        return JsonResponse({'error': 'A WPS or bank transfer payment needs its bank or WPS reference '
                                      '(the SIF / batch / transfer number). Enter it and try again.'}, status=400)

    emp_filter = (
        {'employee_id': emp_id, 'remote_employee': None} if emp_type == 'inhouse'
        else {'remote_employee_id': emp_id, 'employee': None}
    )
    try:
        rec = PaidSalaryRecord.objects.get(year=year, month=month, **emp_filter)
    except PaidSalaryRecord.DoesNotExist:
        return JsonResponse({'error': 'No payment record found for this employee/month — use Mark as Paid first.'}, status=404)

    from payroll.services_run_workflow import own_record as _own, OWN_RECORD_MSG as _OWN
    if _own(request.user, employee_id=rec.employee_id, remote_employee_id=rec.remote_employee_id):
        return JsonResponse({'error': _OWN}, status=403)
    if not rec.is_partial:
        return JsonResponse({'error': 'This employee is already paid in full for this month.'}, status=400)
    if rec.carried_to:
        return JsonResponse({'error': (
            f'This balance was moved to {rec.carried_label} pay as a Previous Month Balance. '
            f'Pay it with {rec.carried_label}.')}, status=409)

    # A record with no split history yet was paid via a single method — fold
    # that original payment in as the first entry so the ledger is complete.
    prior_splits = rec.payment_splits or [{
        'method': rec.payment_method or 'cash',
        'amount': str(rec.effective_amount_paid),
        'date': str(rec.payment_date or (rec.paid_at.date() if rec.paid_at else payment_date)),
    }]
    all_splits = prior_splits + new_splits

    combined_total = rec.effective_amount_paid + new_total
    if combined_total > rec.final_salary:
        combined_total = rec.final_salary

    distinct_methods = {s['method'] for s in all_splits}
    new_pm = distinct_methods.pop() if len(distinct_methods) == 1 else 'mixed'

    prev_paid = rec.effective_amount_paid
    rec.amount_paid = combined_total
    rec.payment_method = new_pm
    rec.payment_splits = all_splits
    rec.payment_date = payment_date
    _fields = ['amount_paid', 'payment_method', 'payment_splits', 'payment_date']
    _ref = (data.get('payment_reference') or '').strip()[:100]
    if _ref:
        rec.payment_reference = (f'{rec.payment_reference}; {_ref}' if rec.payment_reference else _ref)[:100]
        _fields.append('payment_reference')
    # A further payment is new money HR has not matched yet.
    _fields += rec.clear_confirmation()
    rec.save(update_fields=_fields)
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    log_audit(request.user.username, AuditLog.ACTION_UPDATE, rec,
              changes={'amount_paid': [str(prev_paid), str(combined_total)]},
              note=f'Further payment of {new_total} recorded for {month:02d}/{year}, awaiting HR confirmation')

    if emp_type == 'inhouse':
        emp = Employee.objects.filter(id=emp_id).first()
    else:
        emp = RemoteEmployee.objects.filter(id=emp_id).first()
    if emp:
        _sync_wps_shortfall_advance(
            emp, emp_type, year, month, rec.final_salary, combined_total,
            new_pm, request.user.username,
        )

    return JsonResponse({
        'success': True,
        'amount_paid': str(combined_total),
        'balance_due': str(rec.balance_due),
        'is_partial': rec.is_partial,
    })


def _paid_records_for(year, month, employees):
    """The month's PaidSalaryRecords for [{id, type}], in the order given."""
    out = []
    for e in employees:
        fk = ({'employee_id': int(e['id'])} if e.get('type') == 'inhouse'
              else {'remote_employee_id': int(e['id'])})
        rec = PaidSalaryRecord.objects.filter(year=year, month=month, **fk).first()
        out.append((e, rec))
    return out


@login_required
@user_passes_test(section_required('payroll'))
@require_http_methods(["POST"])
def confirm_payment(request):
    """HR confirms recorded payments after matching them to the bank statement
    or WPS acknowledgement (bhoopal, 12 Dec 2026). Body: {year, month,
    employees: [{id, type}]}. The person who recorded a payment can't confirm it."""
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    from payroll.services_run_workflow import confirm_refusal
    try:
        data = json.loads(request.body)
        year, month = int(data['year']), int(data['month'])
        employees = data['employees']
    except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
        return JsonResponse({'error': str(e)}, status=400)

    confirmed, skipped = 0, []
    now = timezone.now()
    for e, rec in _paid_records_for(year, month, employees):
        if rec is None:
            skipped.append(f"Employee {e.get('id')}: no payment recorded.")
            continue
        name = (rec.employee or rec.remote_employee).name
        why = confirm_refusal(request.user, rec)
        if why:
            skipped.append(f'{name}: {why}')
            continue
        if rec.confirmed_at:
            continue
        rec.confirmed_by, rec.confirmed_at = request.user.username, now
        rec.query_reason, rec.queried_by, rec.queried_at = '', '', None
        rec.save(update_fields=['confirmed_by', 'confirmed_at', 'query_reason', 'queried_by', 'queried_at'])
        log_audit(request.user.username, AuditLog.ACTION_UPDATE, rec,
                  changes={'confirmed_by': ['', request.user.username]},
                  note=f'Payment confirmed by HR for {month:02d}/{year}')
        confirmed += 1
    if skipped and not confirmed:
        return JsonResponse({'error': ' '.join(skipped), 'skipped': skipped}, status=403)
    return JsonResponse({'success': True, 'count': confirmed, 'skipped': skipped})


@login_required
@user_passes_test(section_required('payroll'))
@require_http_methods(["POST"])
def query_payment(request):
    """HR queries a recorded payment (it shows red) with a reason. Accounts
    answers by correcting it: re-recording or adding a payment clears the query.
    Body: {year, month, employee: {id, type}, reason}."""
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    from payroll.services_run_workflow import confirm_refusal
    try:
        data = json.loads(request.body)
        year, month = int(data['year']), int(data['month'])
        employee = data['employee']
    except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
        return JsonResponse({'error': str(e)}, status=400)
    reason = (data.get('reason') or '').strip()
    if not reason:
        return JsonResponse({'error': 'Give a reason for the query.'}, status=400)
    (_e, rec), = _paid_records_for(year, month, [employee])
    if rec is None:
        return JsonResponse({'error': 'No payment recorded for this employee and month.'}, status=404)
    why = confirm_refusal(request.user, rec)
    if why:
        return JsonResponse({'error': why}, status=403)
    if rec.confirmed_at:
        return JsonResponse({'error': 'This payment is already confirmed.'}, status=409)
    rec.query_reason, rec.queried_by, rec.queried_at = reason, request.user.username, timezone.now()
    rec.save(update_fields=['query_reason', 'queried_by', 'queried_at'])
    log_audit(request.user.username, AuditLog.ACTION_UPDATE, rec,
              changes={'query_reason': ['', reason]},
              note=f'Payment queried by HR for {month:02d}/{year}: {reason}'[:255])
    return JsonResponse({'success': True})
