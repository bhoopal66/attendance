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


class DayScorer:
    """How one punched in-house day scores: 'full', 'half' or None (no
    attendance evidence), plus whether it was late.

    ONE rule for the calendar, the 1st-of-month payroll cycle (via compute())
    and the 21st cross-month payroll cycle (payroll.views._get_inhouse_payroll_row).
    Until 12 Dec 2026 the cross-month branch kept its own copy, which applied
    no late deduction, paid a punch-in with no punch-out as a full day and
    made a Saturday after-noon arrival a half day; the same month paid AED
    9,000 on one cycle and 8,370 on the other (bhoopal chose one set of rules).

    Stateful: the 10-minute grace is allowed at most 3 times per scoring run
    (a calendar month for compute(), a pay period for payroll). Leave,
    half-day leave, paid-leave and employment-window handling stay with the
    caller, which decides those before asking about the punches.
    """

    GRACE_PER_RUN = 3

    def __init__(self, employee, start, end):
        from .views.utils import (
            get_active_special_periods_for_month, get_employee_shift_for_date,
            get_saturday_shift,
        )
        self.employee = employee
        self._shift_for = get_employee_shift_for_date
        self._shift_cache = {}
        self.sat_start, self.sat_end = get_saturday_shift()
        self.special_periods = get_active_special_periods_for_month(start, end)
        self.grace_uses = 0
        self.last = (None, False, False)

    def _emp_shift(self, date):
        # Resolved once per calendar month, at its 1st, as compute() always has.
        key = (date.year, date.month)
        if key not in self._shift_cache:
            self._shift_cache[key] = self._shift_for(
                self.employee, datetime.date(date.year, date.month, 1))
        return self._shift_cache[key]

    def score(self, record):
        """Returns (kind, late, manual) for a record on a working day, and
        keeps it in self.last. Call once per day, in date order (the grace
        allowance is counted as days are scored).

        kind: 'full' | 'half' | None. manual: the half day was marked by hand.
        """
        self.last = self._score(record)
        return self.last

    def _score(self, record):
        if record.is_manual_half_day:
            return 'half', False, True
        if record.is_work_from_home:
            return 'full', False, False
        if self.employee.is_fixed_salary:
            return ('full' if record.first_in else None), False, False
        total_secs = record.work_duration.total_seconds() if record.work_duration else 0
        if total_secs == 0:
            # A blank row, or a punch-in with no punch-out: not attendance.
            return None, False, False

        is_saturday = record.date.weekday() == 5
        arrived_after_noon = bool(
            record.first_in and record.first_in.hour >= 12 and not is_saturday)

        active_period = next(
            (p for p in self.special_periods if p.start_date <= record.date <= p.end_date),
            None)
        if is_saturday:
            if active_period and active_period.sat_shift_start:
                day_shift_start = active_period.sat_shift_start
            else:
                day_shift_start = self.sat_start
        elif active_period:
            day_shift_start = active_period.shift_start
        else:
            day_shift_start = self._emp_shift(record.date)[0]

        grace_cutoff = (
            datetime.datetime.combine(datetime.date.min, day_shift_start)
            + datetime.timedelta(minutes=10)
        ).time()
        fi_hm = (record.first_in.hour, record.first_in.minute) if record.first_in else None
        shift_hm = (day_shift_start.hour, day_shift_start.minute)
        grace_hm = (grace_cutoff.hour, grace_cutoff.minute)
        in_grace_window = fi_hm is not None and shift_hm < fi_hm <= grace_hm
        if in_grace_window:
            self.grace_uses += 1
            time_in_ok = self.grace_uses <= self.GRACE_PER_RUN
        else:
            time_in_ok = bool(fi_hm is not None and fi_hm <= shift_hm)

        late = bool(record.first_in and not time_in_ok and not arrived_after_noon)
        return ('half' if arrived_after_noon else 'full'), late, False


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
    from .views.utils import get_approved_leave_days, get_half_day_leave_dates

    month_start, month_end, days_in_month = _month_bounds(year, month)

    if holiday_dates is None:
        holiday_dates = set(Holiday.objects.filter(
            date__gte=month_start, date__lte=month_end
        ).values_list('date', flat=True))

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
    scorer = DayScorer(employee, month_start, month_end)

    for record in records:
        weekday = record.date.weekday()
        is_sunday = weekday == 6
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

        kind, late, manual = scorer.score(record)
        if kind is None:
            continue
        working_days += 1
        if kind == 'half':
            half_days += 1
            if manual:
                manual_half_days += 1
        if late:
            late_days += 1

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
