"""Unpaid absence days for Art. 51(4), counted from the attendance record.

Art. 51(4) excludes days of unpaid absence from the period of service, which
makes the figure a real input to gratuity rather than a formality. It used to be
typed in by hand on the settlement form, from memory, with no way to check it.

This module derives it instead, from the same attendance data payroll already
deducts against — so the days that cost the employee pay are exactly the days
that shorten their service. Two figures that describe one fact should not be
worked out two different ways.

THE GAP IS THE POINT. Attendance only goes back so far (this system's earliest
record is 31 Dec 2025), and people were employed before that. Anything before
the data starts cannot be derived and is NOT quietly assumed to be zero — a
silent zero would overstate service and overpay gratuity for every long-serving
employee. The uncovered window is reported, and the form asks for that stretch
as a separate number the preparer supplies and owns.

`total = auto (from the data) + manual (before the data)`, each shown
separately so a settlement can always say which part came from where.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Optional

from django.db.models import Min, Q

from attendance.models import (
    AttendanceRecord, RemoteCallRecord, Holiday, AnnualLeave,
    MANUAL_HALF_DAY_Q,
)


@dataclass
class AbsenceCount:
    """What was counted, over what window, and what could not be reached."""
    auto_days: float = 0  # 0.5 steps: an unworked half-day leave day is half absent
    manual_days: int = 0
    data_start: Optional[datetime.date] = None
    counted_from: Optional[datetime.date] = None
    counted_to: Optional[datetime.date] = None
    gap_from: Optional[datetime.date] = None
    gap_to: Optional[datetime.date] = None
    partial_leave_days: int = 0
    notes: list = field(default_factory=list)

    @property
    def needs_manual(self) -> bool:
        """True when employment began before the attendance data does."""
        return self.gap_from is not None

    @property
    def total_days(self) -> float:
        return self.auto_days + self.manual_days


def attendance_data_start(kind: str) -> Optional[datetime.date]:
    """Earliest date this system holds attendance for, for this employee kind.

    Deliberately system-wide rather than per-employee. An individual's first
    record tells you when they were first uploaded, not when the data begins —
    someone absent for their first fortnight would look as though their data
    started late, and their real absences would fall in the 'no data' gap and be
    silently dropped.
    """
    model = AttendanceRecord if kind == 'inhouse' else RemoteCallRecord
    return model.objects.aggregate(first=Min('date'))['first']


def _annual_leave_spans(person, kind, start, end):
    """[(start, end, is_unpaid, salary_percentage)] overlapping the window."""
    fk = {'employee': person} if kind == 'inhouse' else {'remote_employee': person}
    out = []
    for al in AnnualLeave.objects.filter(
        start_date__lte=end, end_date__gte=start, **fk
    ):
        pct = float(al.salary_percentage or 0) if al.is_paid else 0.0
        out.append((al.start_date, al.end_date, pct <= 0, pct))
    return out


def unpaid_absence(person, kind, upto_date, manual_days=0) -> AbsenceCount:
    """Count unpaid absence days up to and including `upto_date`.

    A day is counted when the employee was employed, it was a working day, and
    they were neither present nor paid to be away. The three ways a day can be
    excused are all honoured, because payroll honours all three (see
    `payroll.views.marked_paid_leave_dates` for why they are not interchangeable):

        AttendanceRecord.is_paid_leave   admin marked the day paid
        LeaveRequest status='approved'   the employee applied and it was granted
        AnnualLeave at 0% / is_paid=False   assigned leave, genuinely unpaid

    Annual leave at a *partial* percentage is reported but never counted. Half a
    day's pay is not a day of unpaid absence, and guessing which way to round it
    would move a gratuity figure on nothing better than a preference.
    """
    res = AbsenceCount(manual_days=max(0, int(manual_days or 0)))

    joining = getattr(person, 'joining_date', None)
    if joining is None:
        res.notes.append(
            'No joining date on record, so the service period cannot be placed '
            'in time. Nothing was counted automatically.')
        return res

    data_start = attendance_data_start(kind)
    res.data_start = data_start
    if data_start is None:
        res.gap_from, res.gap_to = joining, upto_date
        res.notes.append(
            'No attendance data exists at all for this employee kind. The whole '
            'service period must be supplied by hand.')
        return res

    # The stretch of employment that predates the data. Reported, never guessed.
    if joining < data_start:
        res.gap_from = joining
        res.gap_to = min(data_start - datetime.timedelta(days=1), upto_date)

    leaving = getattr(person, 'leaving_date', None)
    start = max(joining, data_start)
    end = min(upto_date, leaving) if leaving else upto_date
    if start > end:
        res.notes.append('No part of the service period falls inside the attendance data.')
        return res
    res.counted_from, res.counted_to = start, end

    holidays = set(Holiday.objects.filter(
        date__gte=start, date__lte=end).values_list('date', flat=True))

    if kind == 'inhouse':
        # A day marked by hand as a half day or a training day counts as
        # attended here. It is half a day of work in payroll, but this counter
        # only asks whether the day was an *unexcused absence*, and it was not
        # — treating it as one would dock a full day at settlement.
        present = set(AttendanceRecord.objects.filter(
            employee=person, date__gte=start, date__lte=end,
        ).filter(
            Q(first_in__isnull=False) | Q(is_work_from_home=True)
            | Q(is_paid_leave=True) | MANUAL_HALF_DAY_Q
        ).values_list('date', flat=True))
        from .views import approved_leave_dates, half_day_leave_dates
        excused = approved_leave_dates(person, 'inhouse', start, end, holidays)
        half_excused = half_day_leave_dates(person, 'inhouse', start, end, holidays)
    else:
        present = {
            r.date for r in RemoteCallRecord.objects.filter(
                employee=person, date__gte=start, date__lte=end,
            ).only('date', 'answered_calls', 'total_talk_duration', 'manual_status')
            if r.counts_as_worked
        }
        # Remote staff raise leave from the portal too — LeaveRequest carries a
        # remote FK — so an approved request excuses the day here just as it
        # does in-house. Their admin-assigned leave still arrives as AnnualLeave.
        from .views import approved_leave_dates, half_day_leave_dates
        excused = approved_leave_dates(person, 'remote', start, end, holidays)
        half_excused = half_day_leave_dates(person, 'remote', start, end, holidays)

    spans = _annual_leave_spans(person, kind, start, end)

    day = start
    while day <= end:
        if day.weekday() == 6 or day in holidays or day in present or day in excused:
            day += datetime.timedelta(days=1)
            continue
        on_partial_leave = False
        for s, e, is_unpaid, pct in spans:
            if s <= day <= e and not is_unpaid:
                on_partial_leave = True
                break
        if on_partial_leave:
            res.partial_leave_days += 1
        elif day in half_excused:
            # Approved half-day leave with no attendance: half absent.
            res.auto_days += 0.5
        else:
            res.auto_days += 1
        day += datetime.timedelta(days=1)

    if res.partial_leave_days:
        res.notes.append(
            f'{res.partial_leave_days} day(s) of part-paid annual leave were left out '
            'of the count. Add them by hand below if your policy treats them as unpaid.')
    return res
