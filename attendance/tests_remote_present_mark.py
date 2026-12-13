"""The stored remote status always matches the call figures, and HR's Present mark.

1. A CSV re-upload (update_or_create) used to save new call figures but keep the
   status from the first upload, so the calendar showed a no-call day Present
   while payroll deducted it (Priyanka 7 Nov, Pooja 11 Nov 2026).
2. HR marks a day worked even without calls. That used to fake talk minutes,
   which the next upload overwrote; it is now a stored mark every scoring site
   honours, exactly like Half Day and Absent.

Month under test: September 2026 (Sep 14 is a Monday, 18 Friday).
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import LeaveRequest, RemoteCallRecord, RemoteEmployee
from attendance.views.utils import compute_sales_performance_v2_days
from payroll.services_eos_absence import unpaid_absence
from payroll.services_payroll_engine import calculate_employee_payroll

MON, FRI = date(2026, 9, 14), date(2026, 9, 18)
PRESENT = RemoteCallRecord.MANUAL_PRESENT


def call_month(emp, year=2026, month=9, minutes=120, skip=()):
    d = date(year, month, 1)
    while d.month == month:
        if d.weekday() != 6:
            no_calls = d in skip
            RemoteCallRecord.objects.create(
                employee=emp, date=d, answered_calls=0 if no_calls else 10,
                total_talk_duration=None if no_calls else timedelta(minutes=minutes))
        d += timedelta(days=1)


def make(ext, fixed, year=2026, month=9, skip=()):
    emp = RemoteEmployee.objects.create(
        name=f'Remote {ext}', extension_id=ext, department='Admin',
        salary=Decimal('3000'), is_fixed_salary=fixed,
        salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
    call_month(emp, year, month, skip=skip)
    return emp


def mark(emp, day, status):
    r = RemoteCallRecord.objects.get(employee=emp, date=day)
    r.manual_status = status
    r.save()


def net(emp, year=2026, month=9):
    return calculate_employee_payroll(emp, 'remote', year, month)['net_payroll']


class ReuploadKeepsStatusInStep(TestCase):
    def test_reupload_without_calls_stores_absent(self):
        emp = RemoteEmployee.objects.create(name='Fx', extension_id='U1', is_fixed_salary=True)
        RemoteCallRecord.objects.create(employee=emp, date=MON, answered_calls=1,
                                        total_talk_duration=timedelta(minutes=2))
        # Exactly what both CSV upload paths do.
        RemoteCallRecord.objects.update_or_create(
            employee=emp, date=MON,
            defaults={'answered_calls': 0, 'total_talk_duration': None})
        self.assertEqual(RemoteCallRecord.objects.get(employee=emp, date=MON).attendance_status, 'absent')

    def test_reupload_with_calls_stores_present(self):
        emp = RemoteEmployee.objects.create(name='Fx2', extension_id='U2', is_fixed_salary=True)
        RemoteCallRecord.objects.create(employee=emp, date=MON, answered_calls=0)
        RemoteCallRecord.objects.update_or_create(
            employee=emp, date=MON, defaults={'answered_calls': 3})
        self.assertEqual(RemoteCallRecord.objects.get(employee=emp, date=MON).attendance_status, 'present')


class PresentMarkPays(TestCase):
    def _assert_present_mark_pays_a_no_call_day(self, emp, day, year=2026, month=9):
        full = net(emp, year, month)
        r = RemoteCallRecord.objects.get(employee=emp, date=day)
        r.answered_calls, r.total_talk_duration = 0, None
        r.save()
        self.assertLess(net(emp, year, month), full - 1)      # no calls: deducted
        mark(emp, day, PRESENT)
        self.assertAlmostEqual(net(emp, year, month), full, delta=0.02)
        self.assertEqual(RemoteCallRecord.objects.get(employee=emp, date=day).attendance_status, 'present')

    def test_fixed_salary(self):
        self._assert_present_mark_pays_a_no_call_day(make('P1', True), MON)

    def test_method2_weekday(self):
        self._assert_present_mark_pays_a_no_call_day(make('P2', False), MON)

    def test_method2_friday(self):
        self._assert_present_mark_pays_a_no_call_day(make('P3', False), FRI)

    def test_pre_method2_month(self):
        self._assert_present_mark_pays_a_no_call_day(
            make('P4', False, 2026, 6), date(2026, 6, 15), 2026, 6)

    def test_present_mark_survives_a_reupload_without_calls(self):
        emp = make('P5', True)
        full = net(emp)
        mark(emp, MON, PRESENT)
        RemoteCallRecord.objects.update_or_create(
            employee=emp, date=MON, defaults={'answered_calls': 0, 'total_talk_duration': None})
        r = RemoteCallRecord.objects.get(employee=emp, date=MON)
        self.assertEqual((r.manual_status, r.attendance_status), (PRESENT, 'present'))
        self.assertAlmostEqual(net(emp), full, delta=0.02)

    def test_present_mark_on_a_half_leave_day_is_a_full_day(self):
        for ext, fixed in (('P6', True), ('P7', False)):
            emp = make(ext, fixed, skip={MON})
            full_without_gap = net(emp) + 100  # one daily rate (3000/30)
            LeaveRequest.objects.create(
                remote_employee=emp, leave_type='casual', start_date=MON, end_date=MON,
                reason='t', requested_days=1, status='approved', is_half_day=True,
                half_day_session='first_half')
            mark(emp, MON, PRESENT)
            self.assertAlmostEqual(net(emp), full_without_gap, delta=0.02, msg=ext)

    def test_method2_classifies_marked_day_full(self):
        emp = make('P8', False, skip={MON})
        mark(emp, MON, PRESENT)
        day = compute_sales_performance_v2_days(emp, date(2026, 9, 1), date(2026, 9, 30), set())['days'][MON]
        self.assertEqual((day['regime'], day['classification']), ('standard', 'full'))

    def test_eos_absence_does_not_count_a_marked_present_day(self):
        emp = make('P9', True, skip={MON})
        before = unpaid_absence(emp, 'remote', date(2026, 9, 30)).auto_days
        mark(emp, MON, PRESENT)
        self.assertEqual(unpaid_absence(emp, 'remote', date(2026, 9, 30)).auto_days, before - 1)


class EditorPresentMark(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.force_login(User.objects.create_superuser('hr', 'hr@example.com', 'pw'))
        self.emp = make('E1', True, skip={MON})

    def _post(self, **extra):
        body = {'employee_id': self.emp.id, 'date': MON.isoformat(),
                'talk_minutes': 0, 'answered_calls': 0, **extra}
        resp = self.client.post('/api/remote/attendance/update/', json.dumps(body),
                                content_type='application/json')
        # Standing rule (13 Dec 2026): a second person approves every mark.
        from attendance.helpers_for_tests import second_person_approves
        second_person_approves()
        return resp

    def test_present_mark_is_stored_and_shown(self):
        resp = self._post(manual_status='present')
        self.assertEqual(resp.status_code, 200)
        r = RemoteCallRecord.objects.get(employee=self.emp, date=MON)
        self.assertEqual((r.manual_status, r.answered_calls, r.total_talk_duration), (PRESENT, 0, None))
        html = self.client.get('/report/?month=9&year=2026').content.decode()
        self.assertIn('Present · HR', html)
        self.assertIn(", 'present')", html)

    def test_present_mark_refused_on_a_sunday(self):
        self.assertEqual(self._post(date='2026-09-20', manual_status='present').status_code, 400)
