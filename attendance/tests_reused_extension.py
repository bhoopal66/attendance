"""A reused extension must not hand the previous holder's days to a new joiner.

When someone resigns their extension goes to a new joiner, and the phone
system's monthly report prints the new name against the whole month. Call data
therefore counts only from the joining date, at every reader, and a day before
joining is neither present nor absent.

September 2026: the 14th is a Monday and the joining date used here.
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from attendance.models import RemoteCallRecord, RemoteEmployee, RemoteMonthlySummary
from attendance.views.employee_portal import _build_remote_portal_data
from attendance.views.utils import build_calendar_grid, compute_sales_performance_v2_days
from payroll.services_payroll_engine import calculate_employee_payroll

JOINED = date(2026, 9, 14)


class ReusedExtensionTests(TestCase):
    def _joiner(self, ext='2859', joining=JOINED, fixed=False):
        emp = RemoteEmployee.objects.create(
            name=f'New Joiner {ext}', extension_id=ext, department='Sales',
            salary=Decimal('3000'), is_fixed_salary=fixed,
            salary_cycle_start_day=1, joining_date=joining)
        for day in range(1, 31):
            d = date(2026, 9, day)
            if d.weekday() != 6:
                RemoteCallRecord.objects.create(
                    employee=emp, date=d, answered_calls=10,
                    total_talk_duration=timedelta(minutes=120))
        return emp

    def _drop_old_days(self, emp):
        RemoteCallRecord.objects.filter(employee=emp, date__lt=JOINED).delete()

    def _pay(self, emp, month=9):
        return calculate_employee_payroll(emp, 'remote', 2026, month)

    def _client(self):
        User.objects.create_superuser('admin', password='x')
        self.client.login(username='admin', password='x')
        return self.client

    def test_joining_day_itself_is_kept(self):
        emp = self._joiner()
        dates = RemoteCallRecord.objects.from_joining().filter(employee=emp)
        self.assertEqual(min(r.date for r in dates), JOINED)

    def test_blank_joining_date_hides_nothing(self):
        emp = self._joiner(joining=None)
        self.assertEqual(RemoteCallRecord.objects.from_joining().filter(employee=emp).count(), 26)

    def test_correcting_the_joining_date_brings_days_back(self):
        emp = self._joiner()
        emp.joining_date = date(2026, 9, 10)
        emp.save()
        dates = RemoteCallRecord.objects.from_joining().filter(employee=emp)
        self.assertEqual(min(r.date for r in dates), date(2026, 9, 10))

    def test_method2_pay_ignores_old_days(self):
        emp = self._joiner()
        with_old = self._pay(emp)['net_payroll']
        self._drop_old_days(emp)
        self.assertEqual(with_old, self._pay(emp)['net_payroll'])

    def test_fixed_salary_pay_ignores_old_days(self):
        emp = self._joiner(fixed=True)
        # Two real absences after joining, which old days used to cancel out.
        RemoteCallRecord.objects.filter(
            employee=emp, date__in=[date(2026, 9, 15), date(2026, 9, 16)]).delete()
        with_old = self._pay(emp)
        self._drop_old_days(emp)
        self.assertEqual(with_old['net_payroll'], self._pay(emp)['net_payroll'])
        # 14-30 Sep is 17 of 30 days, less the two absences.
        self.assertAlmostEqual(with_old['net_payroll'], 1500, delta=0.02)

    def test_pre_method2_pay_ignores_old_days(self):
        emp = self._joiner()
        emp.joining_date = date(2026, 6, 15)
        emp.save()
        for day in range(1, 31):
            d = date(2026, 6, day)
            if d.weekday() != 6:
                RemoteCallRecord.objects.create(
                    employee=emp, date=d, total_talk_duration=timedelta(minutes=120))
        with_old = self._pay(emp, 6)['net_payroll']
        RemoteCallRecord.objects.filter(employee=emp, date__lt=emp.joining_date).delete()
        self.assertEqual(with_old, self._pay(emp, 6)['net_payroll'])

    def test_method2_classifier_ignores_old_days(self):
        emp = self._joiner()
        days = compute_sales_performance_v2_days(
            emp, date(2026, 9, 1), date(2026, 9, 30), set())['days']
        self.assertEqual(days[date(2026, 9, 10)]['tvm'], 0)
        self.assertEqual(days[JOINED]['tvm'], 120)

    def test_report_calendar_is_blank_before_joining(self):
        # fixed -> plain scoring; not fixed -> Method 2
        for ext, fixed in (('R1', True), ('R2', False)):
            self._joiner(ext, fixed=fixed)
        response = self._client().get(
            reverse('report'), {'month': 9, 'year': 2026, 'type': 'remote'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['employees']), 2)
        for emp in response.context['employees']:
            for day in range(1, 14):
                cell = emp.calendar_data[day]
                self.assertEqual((cell['status'], cell['record'], cell['talk_minutes']), ('', None, 0))
            self.assertEqual(emp.calendar_data[14]['status'], 'present')
            self.assertEqual(emp.summary['absent_days'], 0)
            self.assertEqual(emp.summary['present_days'], 15)

    def test_portal_is_blank_before_joining(self):
        for ext, fixed in (('P1', True), ('P2', False)):
            emp = self._joiner(ext, fixed=fixed)
            calendar_data, summary = _build_remote_portal_data(
                emp, 2026, 9, build_calendar_grid(2026, 9), set(), 32)
            self.assertEqual(min(calendar_data), 14)
            self.assertEqual((summary['present_days'], summary['absent_days']), (15, 0))

    def test_downloads_show_not_joined(self):
        from io import BytesIO
        from openpyxl import load_workbook
        emp = self._joiner()
        client = self._client()
        q = {'month': 9, 'year': 2026}
        response = client.get(reverse('download_remote_employee_report', args=[emp.id]), q)
        ws = load_workbook(BytesIO(response.content)).active
        status = {r[0]: r[4] for r in ws.iter_rows(min_row=5, values_only=True) if r[0]}
        self.assertEqual(status['2026-09-13'], 'Not Joined')
        self.assertEqual(status['2026-09-14'], 'Present')
        response = client.get(reverse('download_remote_report'), q)
        ws = load_workbook(BytesIO(response.content)).active
        line = next(r for r in ws.iter_rows(min_row=4, values_only=True) if r[0] == emp.name)
        self.assertEqual((line[1], line[4]), (15, 0))

    def test_monthly_summary_ignores_old_days(self):
        emp = self._joiner()
        call_command('recalculate_summaries', 2026, 9, remote=True, verbosity=0)
        self.assertEqual(RemoteMonthlySummary.objects.get(employee=emp, month=9).present_days, 15)

    def test_day_before_joining_cannot_be_edited(self):
        emp = self._joiner()
        client = self._client()
        for day, code in (('2026-09-11', 400), ('2026-09-14', 200)):
            response = client.post(
                reverse('update_remote_attendance'),
                json.dumps({'employee_id': emp.id, 'date': day, 'talk_minutes': 5, 'answered_calls': 1}),
                content_type='application/json')
            self.assertEqual(response.status_code, code, response.content)
