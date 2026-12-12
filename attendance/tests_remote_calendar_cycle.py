"""New remote employees are paid on the calendar month (bhoopal, 12 Dec 2026).

"Remote is 1 to last day of calendar and UAE employees is 21 to 20", and a
new remote employee starts on day 1 whatever the Pay Cycle page says.
"""
import datetime as dt
from decimal import Decimal

from django.test import TestCase

from attendance.models import Employee, RemoteEmployee, SalaryCycleHistory
from attendance.services_salary_cycle import get_employee_pay_period, set_group_cycle


def _remote(ext, **kw):
    kw.setdefault('joining_date', dt.date(2026, 12, 1))
    return RemoteEmployee.objects.create(extension_id=ext, name=f'R {ext}', department='Sales',
                                         currency='INR', salary=Decimal('30000'), **kw)


class RemoteCalendarCycle(TestCase):
    def test_new_remote_is_paid_on_the_calendar_month(self):
        r = _remote('1')
        r.refresh_from_db()
        self.assertEqual(r.salary_cycle_start_day, 1)
        start, end, *_ = get_employee_pay_period(r, 2027, 1)
        self.assertEqual((start, end), (dt.date(2027, 1, 1), dt.date(2027, 1, 31)))

    def test_new_remote_beats_an_older_group_entry_of_21(self):
        set_group_cycle('sales_perf', 21, dt.date(2026, 7, 21), actor='t')
        r = _remote('2')
        r.refresh_from_db()
        start, end, *_ = get_employee_pay_period(r, 2027, 1)
        self.assertEqual((start, end), (dt.date(2027, 1, 1), dt.date(2027, 1, 31)))
        self.assertEqual(r.salary_cycle_start_day, 1)
        self.assertTrue(SalaryCycleHistory.objects.filter(
            remote_employee=r, cycle_start_day=1, effective_date=dt.date(2026, 12, 1)).exists())

    def test_no_extra_row_when_day_1_already_resolves(self):
        r = _remote('3')
        self.assertFalse(SalaryCycleHistory.objects.filter(remote_employee=r).exists())

    def test_remote_created_on_day_21_on_purpose_is_left_alone(self):
        r = _remote('4', salary_cycle_start_day=21)
        r.refresh_from_db()
        self.assertEqual(r.salary_cycle_start_day, 21)
        self.assertFalse(SalaryCycleHistory.objects.filter(remote_employee=r).exists())

    def test_uae_in_house_staff_stay_on_the_21st(self):
        e = Employee.objects.create(person_id='9', name='UAE', department='Admin',
                                    salary=Decimal('9000'), joining_date=dt.date(2026, 1, 1))
        start, end, *_ = get_employee_pay_period(e, 2027, 1)
        self.assertEqual((start, end), (dt.date(2026, 12, 21), dt.date(2027, 1, 20)))
