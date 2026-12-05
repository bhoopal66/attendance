"""
Single source of truth for in-house monthly attendance aggregates.

Background — the bug this module exists to prevent
--------------------------------------------------
`MonthlySummary` is a cache of "how many days did this person work / miss in
month X". Payroll reads it for every employee on a calendar-month salary
cycle (`payroll/views.py:_get_inhouse_payroll_row`), so a stale row is not a
cosmetic reporting glitch — it is a wrong salary.

Historically the cache had two independent implementations (this logic,
copy-pasted into `management/commands/recalculate_summaries.py` and into
`views/api.py:recalculate_monthly_summary`) and **no invalidation**: nothing
recomputed it when annual leave was assigned, when a leave request was
approved, when a holiday was declared, or after an XLS upload. A month could
therefore be summarised, have unpaid leave attached to it afterwards, and be
paid out against the pre-leave numbers.

So: one implementation, imported everywhere, plus `attendance/signals.py`
which re-runs it whenever anything it depends on changes. `compute()` is the
pure calculation (no writes) and is what payroll calls live, so payroll is
correct even if the stored row is somehow stale anyway.
"""

import calendar
import datetime
import logging

logger = logging.getLogger('attendance')


def _month_bounds(year, month):
    days_in_month = calendar.monthrange(year, month)[1]
    return (
        datetime.date(year, month, 1),
        datetime.date(year, month, days_in_month),
        days_in_month,
    )


def compute(employee, year, month, holiday_dates=None):
    """Compute one employee's monthly attendance aggregates. Pure — writes nothing.

    Returns {'working_days', 'leave_days', 'late_days', 'half_days',
    'manual_half_days'}. `manual_half_days` is the subset of `half_days` that
    was marked by hand (AttendanceRecord.is_half_day or .is_training_day)
    rather than inferred from an after-noon arrival — payroll needs the split because it discards
    the inferred half days for fixed-salary employees but must honour the
    marked ones.

    `holiday_dates` may be passed in (a set of dates covering at least this
    month) by callers looping over many employees, to avoid re-querying
    Holiday once per employee.
    """
    from .models import AnnualLeave, AttendanceRecord, Holiday
    from .views.utils import (
        get_active_special_periods_for_month, get_approved_leave_days,
        get_employee_shift_for_date, get_half_day_leave_dates,
        get_saturday_shift,
    )

    month_start, month_end, days_in_month = _month_bounds(year, month)

    if holiday_dates is None:
        holiday_dates = set(Holiday.objects.filter(
            date__gte=month_start, date__lte=month_end
        ).values_list('date', flat=True))

    emp_shift_start, emp_shift_end = get_employee_shift_for_date(employee, month_start)
    sat_start, sat_end = get_saturday_shift()
    special_periods = get_active_special_periods_for_month(month_start, month_end)

    total_workdays = sum(
        1 for day in range(1, days_in_month + 1)
        if datetime.date(year, month, day).weekday() != 6
        and datetime.date(year, month, day) not in holiday_dates
    )

    records = list(AttendanceRecord.objects.filter(
        employee=employee, date__year=year, date__month=month
    ).order_by('date'))
    approved_leave_days = get_approved_leave_days(employee, month_start, month_end)
    half_leave_dates = get_half_day_leave_dates(employee, month_start, month_end)

    working_days = 0
    late_days = 0
    half_days = 0
    manual_half_days = 0
    paid_leave_count = 0
    grace_uses = 0  # the 10-min grace is allowed at most 3 times per month

    for record in records:
        weekday = record.date.weekday()
        is_sunday = weekday == 6
        is_saturday = weekday == 5
        is_holiday = record.date in holiday_dates
        is_paid_leave = record.date.day in approved_leave_days

        if is_paid_leave:
            if not is_sunday and not is_holiday:
                paid_leave_count += 1
            continue

        if is_sunday or is_holiday:
            continue

        # Approved half-day leave: the leave pays for half the day, so any
        # attendance at all makes it a full day — not late, not an after-noon
        # half day, not a hand-marked half day. No attendance is handled
        # after this loop (half a day, not an absence).
        if record.date in half_leave_dates:
            if (record.first_in or record.is_work_from_home
                    or record.is_manual_half_day or record.is_paid_leave):
                working_days += 1
            continue

        # Marked by hand as a half day (or a training day, which scores
        # identically). Checked before every other rule — WFH, the
        # fixed-salary shortcut and the after-noon punch rule all decide the
        # day from evidence, and this is someone overriding that evidence on
        # purpose. Counted as worked (at half value by the half_days column)
        # and never also as late.
        if record.is_manual_half_day:
            working_days += 1
            half_days += 1
            manual_half_days += 1
            continue

        # WFH: always a full working day, punch times irrelevant.
        if record.is_work_from_home:
            working_days += 1
            continue

        total_secs = record.work_duration.total_seconds() if record.work_duration else 0

        # Fixed salary: punch-in alone = present, no late/half-day penalty.
        if employee.is_fixed_salary:
            if record.first_in:
                working_days += 1
            continue

        # A blank row (uploaded with no punch) is not attendance evidence.
        if total_secs == 0:
            continue

        working_days += 1

        arrived_after_noon = (
            record.first_in and record.first_in.hour >= 12 and not is_saturday
        )

        # Resolve the shift for this specific day (respects SpecialShiftPeriod).
        active_period = next(
            (p for p in special_periods if p.start_date <= record.date <= p.end_date),
            None
        )
        if is_saturday:
            if active_period and active_period.sat_shift_start:
                day_shift_start = active_period.sat_shift_start
                day_shift_end = active_period.sat_shift_end
            else:
                day_shift_start = sat_start
                day_shift_end = sat_end
        else:
            if active_period:
                day_shift_start = active_period.shift_start
                day_shift_end = active_period.shift_end
            else:
                day_shift_start = emp_shift_start
                day_shift_end = emp_shift_end

        grace_cutoff = (
            datetime.datetime.combine(datetime.date.min, day_shift_start)
            + datetime.timedelta(minutes=10)
        ).time()
        # Compare on hour:minute only (ignore seconds).
        fi_hm = (record.first_in.hour, record.first_in.minute) if record.first_in else None
        shift_hm = (day_shift_start.hour, day_shift_start.minute)
        grace_hm = (grace_cutoff.hour, grace_cutoff.minute)
        in_grace_window = (
            fi_hm is not None and fi_hm > shift_hm and fi_hm <= grace_hm
        )
        if in_grace_window:
            grace_uses += 1
            time_in_ok = grace_uses <= 3
        else:
            time_in_ok = bool(fi_hm is not None and fi_hm <= shift_hm)

        if record.first_in and not time_in_ok and not arrived_after_noon:
            late_days += 1

        if arrived_after_noon:
            half_days += 1

    # Approved leave with no attendance record at all still counts as paid.
    record_dates = {r.date for r in records}
    for day_num in approved_leave_days:
        date = datetime.date(year, month, day_num)
        if (date.weekday() != 6 and date not in holiday_dates
                and date not in record_dates):
            paid_leave_count += 1

    # Approved half-day leave with no attendance: half a day worked by the
    # leave, half missed. Counted as worked + half day so it costs 0.5, and
    # into manual_half_days too, because payroll's fixed-salary exemption
    # must not wipe it (it is not an inference from punch times).
    worked_dates = {
        r.date for r in records
        if r.first_in or r.is_work_from_home or r.is_manual_half_day
        or r.is_paid_leave
    }
    for date in half_leave_dates:
        if (date.weekday() != 6 and date not in holiday_dates
                and date.day not in approved_leave_days
                and date not in worked_dates):
            working_days += 1
            half_days += 1
            manual_half_days += 1

    leave_days = max(0, total_workdays - working_days - paid_leave_count)

    # Sundays and custom holidays inside an AnnualLeave span are folded in so
    # leave_days matches the full calendar duration of the leave. Payroll
    # strips these back out again (they are charged separately, at
    # (100 - salary_percentage)%, by annual_leave_extra_deduction) — the two
    # halves of that contract must stay in step.
    for al in AnnualLeave.objects.filter(
        employee=employee,
        start_date__lte=month_end,
        end_date__gte=month_start,
    ):
        curr = max(al.start_date, month_start)
        end_al = min(al.end_date, month_end)
        while curr <= end_al:
            if curr.weekday() == 6 or curr in holiday_dates:
                leave_days += 1
            curr += datetime.timedelta(days=1)

    return {
        'working_days': working_days,
        'leave_days': leave_days,
        'late_days': late_days,
        'half_days': half_days,
        'manual_half_days': manual_half_days,
    }


def store(employee, year, month, holiday_dates=None):
    """Compute and persist one employee's MonthlySummary. Returns the values."""
    from .models import MonthlySummary

    values = compute(employee, year, month, holiday_dates=holiday_dates)
    # manual_half_days is a breakdown of half_days for payroll's benefit, not
    # a column on the cache — pass only the fields the model actually has.
    stored = {k: v for k, v in values.items() if k != 'manual_half_days'}
    MonthlySummary.objects.update_or_create(
        employee=employee, year=year, month=month, defaults=stored,
    )
    return values


def store_range(employee, start_date, end_date):
    """Recompute every calendar month touched by [start_date, end_date].

    Used by the invalidation signals: a leave span or a holiday can move
    numbers in more than one month.
    """
    if start_date is None or end_date is None:
        return
    if end_date < start_date:
        start_date, end_date = end_date, start_date

    year, month = start_date.year, start_date.month
    while (year, month) <= (end_date.year, end_date.month):
        store(employee, year, month)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
