"""One set of attendance rules for both pay cycles (bhoopal, 12 Dec 2026).

The 21st cross-month cycle used to score punches with its own copy of the
rules: no late deduction, a punch-in with no punch-out paid as a full day,
and a Saturday after-noon arrival as a half day. It now uses
attendance.services_summary.DayScorer, the rule the calendar and the
1st-of-month cycle use.
"""
import datetime as dt
from decimal import Decimal

from django.test import TestCase

from attendance.models import AttendanceRecord, Employee
from payroll.services_payroll_engine import calculate_employee_payroll, get_pay_period


def _rec(emp, d, first_in, last_out=None):
    wd = None
    if last_out:
        wd = dt.datetime.combine(d, last_out) - dt.datetime.combine(d, first_in)
    AttendanceRecord.objects.create(employee=emp, date=d, first_in=first_in,
                                    last_out=last_out, work_duration=wd)


class OneRuleBothCycles(TestCase):
    def _month(self, cycle, special):
        """Every working day on time, except the days `special` maps to
        'late', 'absent', 'punch_in_only' or 'sat_1230' (by index)."""
        emp = Employee.objects.create(
            person_id=f'p{cycle}', name=f'Emp {cycle}', department='Admin',
            salary=Decimal('9300'), joining_date=dt.date(2025, 1, 1),
            salary_cycle_start_day=cycle, currency='AED', is_active=True)
        ps, pe, *_ = get_pay_period(emp, 2026, 11)
        working = [ps + dt.timedelta(i) for i in range((pe - ps).days + 1)
                   if (ps + dt.timedelta(i)).weekday() != 6]
        saturdays = [d for d in working if d.weekday() == 5]
        weekdays = [d for d in working if d.weekday() != 5]
        plan = {}
        for kind, n in special.items():
            pool = saturdays if kind == 'sat_1230' else weekdays
            for d in [d for d in pool if d not in plan][:n]:
                plan[d] = kind
        for d in working:
            kind = plan.get(d)
            out = dt.time(14, 5) if d.weekday() == 5 else dt.time(18, 35)
            if kind == 'absent':
                continue
            if kind == 'punch_in_only':
                _rec(emp, d, dt.time(8, 55))
            elif kind == 'late':
                _rec(emp, d, dt.time(10, 30), out)
            elif kind == 'sat_1230':
                _rec(emp, d, dt.time(12, 30), out)
            else:
                _rec(emp, d, dt.time(8, 55), out)
        row = calculate_employee_payroll(emp, 'inhouse', 2026, 11)
        return row, (pe - ps).days + 1

    def _check(self, special, expected_days_off):
        for cycle in (21, 1):
            row, days = self._month(cycle, special)
            expected = round(9300 - 9300 / days * expected_days_off, 2)
            self.assertAlmostEqual(row['net_payroll'], expected, places=2,
                                   msg=f'cycle {cycle}: {row.get("late_days")} late, '
                                       f'{row.get("absent_days")} absent, {row.get("half_days")} half')

    def test_three_lates_cost_half_a_day_on_both_cycles(self):
        self._check({'late': 4}, 0.5)

    def test_punch_in_without_punch_out_is_absent_on_both_cycles(self):
        self._check({'punch_in_only': 2}, 2)

    def test_saturday_after_noon_is_late_not_half_on_both_cycles(self):
        # 3 Saturday 12:30 arrivals = 3 lates = half a day, not 1.5 days.
        self._check({'sat_1230': 3}, 0.5)

    def test_mixed_month_matches_hand_calculation(self):
        self._check({'late': 4, 'absent': 2}, 2.5)
