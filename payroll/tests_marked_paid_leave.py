"""A day marked PAID LEAVE on the attendance calendar is excused exactly once.

Code review, 5 Dec 2026: the in-house calendar-month path charged the day as
an absence, the cross-month and sales paths didn't, and the dashboard added
the day back on top of net pay - which Mark as Paid and Freeze never did. So
the dashboard showed more than was paid, and on the 21st-cycle path it added
a day that had never been taken away.
"""
from datetime import date, time, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AttendanceRecord, Employee, LeaveRequest
from payroll.services_payroll_engine import calculate_employee_payroll

Y, M = 2026, 9


def punch(emp, start, end, skip=()):
    d = start
    while d <= end:
        if d.weekday() != 6 and d not in skip:
            AttendanceRecord.objects.create(
                employee=emp, date=d, first_in=time(9, 55), last_out=time(19, 5),
                work_duration=timedelta(hours=9, minutes=10))
        d += timedelta(days=1)


def row(emp):
    return calculate_employee_payroll(emp, 'inhouse', Y, M)


class MarkedPaidLeaveIsExcusedOnce(TestCase):
    def _check(self, emp):
        base = row(emp)
        daily = float(base['daily_rate'])
        self.assertGreater(daily, 0)
        AttendanceRecord.objects.create(employee=emp, date=date(Y, M, 14), is_paid_leave=True)
        after = row(emp)
        self.assertAlmostEqual(float(after['net_payroll']) - float(base['net_payroll']), daily, delta=0.02)
        self.assertEqual(after['marked_paid_leave_days'], 1.0)
        return after

    def test_calendar_month_path(self):
        emp = Employee.objects.create(name='Cal', person_id='MP1', department='Admin',
                                      salary=Decimal('3000'), salary_cycle_start_day=1,
                                      joining_date=date(2025, 1, 1))
        punch(emp, date(Y, M, 1), date(Y, M, 30), skip={date(Y, M, 14)})
        self._check(emp)

    def test_cross_month_path(self):
        emp = Employee.objects.create(name='Cyc', person_id='MP2', department='Admin',
                                      salary=Decimal('3100'), salary_cycle_start_day=21,
                                      joining_date=date(2025, 1, 1))
        punch(emp, date(2026, 8, 21), date(Y, M, 20), skip={date(Y, M, 14)})
        self._check(emp)

    def test_marked_day_that_is_also_approved_leave_counts_once(self):
        emp = Employee.objects.create(name='Both', person_id='MP3', department='Admin',
                                      salary=Decimal('3000'), salary_cycle_start_day=1,
                                      joining_date=date(2025, 1, 1))
        punch(emp, date(Y, M, 1), date(Y, M, 30), skip={date(Y, M, 14)})
        LeaveRequest.objects.create(employee=emp, leave_type='casual', start_date=date(Y, M, 14),
                                    end_date=date(Y, M, 14), reason='t', requested_days=1,
                                    status='approved')
        with_leave = float(row(emp)['net_payroll'])
        AttendanceRecord.objects.create(employee=emp, date=date(Y, M, 14), is_paid_leave=True)
        self.assertAlmostEqual(float(row(emp)['net_payroll']), with_leave, delta=0.01)


class DashboardAddsNothingBack(TestCase):
    def test_final_salary_equals_net_pay(self):
        emp = Employee.objects.create(name='Dash', person_id='MP4', department='Admin',
                                      salary=Decimal('3100'), salary_cycle_start_day=21,
                                      joining_date=date(2025, 1, 1))
        punch(emp, date(2026, 8, 21), date(Y, M, 20), skip={date(Y, M, 14)})
        AttendanceRecord.objects.create(employee=emp, date=date(Y, M, 14), is_paid_leave=True)
        self.client.force_login(User.objects.create_superuser('hr', 'h@x.com', 'pw'))
        r = self.client.get(f'/payroll/?month={M}&year={Y}')
        self.assertEqual(r.status_code, 200)
        fr = next(x for x in r.context['final_rows'] if x['employee'].pk == emp.pk)
        self.assertAlmostEqual(fr['final_salary'], fr['payroll_net'], delta=0.01)
        self.assertAlmostEqual(fr['payroll_net'], float(row(emp)['net_payroll']), delta=0.01)
