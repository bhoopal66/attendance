"""HR's hand-marked Half Day / Absent on a remote day.

The remote day editor used to reach a status by faking talk minutes, which
could not produce a half day for fixed-salary staff or on a Method 2
Friday/Saturday at all, and an Absent that zeroed the call figures was undone
by the next CSV upload. `RemoteCallRecord.manual_status` is a stored mark that
outranks the call figures at every scoring site; these tests pin that.

Month under test: September 2026 (Sep 14 is a Monday, 18 Friday, 19 Saturday).
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import (
    AnnualLeave, AuditLog, Holiday, LeaveRequest, RemoteCallRecord, RemoteEmployee,
)
from attendance.views.utils import compute_sales_performance_v2_days
from payroll.services_eos_absence import unpaid_absence
from payroll.services_payroll_engine import calculate_employee_payroll

MON, FRI, SAT, SUN = date(2026, 9, 14), date(2026, 9, 18), date(2026, 9, 19), date(2026, 9, 20)


def call_month(emp, year=2026, month=9, minutes=120):
    d = date(year, month, 1)
    while d.month == month:
        if d.weekday() != 6:
            RemoteCallRecord.objects.create(
                employee=emp, date=d, answered_calls=10,
                total_talk_duration=timedelta(minutes=minutes))
        d += timedelta(days=1)


def mark(emp, day, status):
    record = RemoteCallRecord.objects.get(employee=emp, date=day)
    record.manual_status = status
    record.save()


def row(emp, year=2026, month=9):
    return calculate_employee_payroll(emp, 'remote', year, month)


def half_leave(emp, day):
    return LeaveRequest.objects.create(
        remote_employee=emp, leave_type='casual', start_date=day, end_date=day,
        reason='t', requested_days=1, status='approved', is_half_day=True,
        half_day_session='first_half')


class PayrollTests(TestCase):
    def _make(self, ext, fixed):
        emp = RemoteEmployee.objects.create(
            name=f'Remote {ext}', extension_id=ext, department='Admin',
            salary=Decimal('3000'), is_fixed_salary=fixed,
            salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        call_month(emp)
        return emp

    def _assert_marks_move_pay(self, emp, day):
        base = row(emp)['net_payroll']
        daily = 3000 / 30

        mark(emp, day, RemoteCallRecord.MANUAL_HALF_DAY)
        self.assertAlmostEqual(base - row(emp)['net_payroll'], daily / 2, delta=0.02)

        mark(emp, day, RemoteCallRecord.MANUAL_ABSENT)
        self.assertAlmostEqual(base - row(emp)['net_payroll'], daily, delta=0.02)

        mark(emp, day, None)
        self.assertAlmostEqual(row(emp)['net_payroll'], base, delta=0.01)

    def test_fixed_salary_weekday(self):
        self._assert_marks_move_pay(self._make('F1', True), MON)

    def test_fixed_salary_saturday(self):
        self._assert_marks_move_pay(self._make('F2', True), SAT)

    def test_method2_weekday(self):
        self._assert_marks_move_pay(self._make('M1', False), MON)

    def test_method2_friday_has_a_half_day_once_marked(self):
        self._assert_marks_move_pay(self._make('M2', False), FRI)

    def test_pre_method2_month(self):
        emp = RemoteEmployee.objects.create(
            name='Old', extension_id='P1', department='Admin', salary=Decimal('3000'),
            salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        call_month(emp, 2026, 6)
        base = row(emp, 2026, 6)['net_payroll']
        mark(emp, date(2026, 6, 15), RemoteCallRecord.MANUAL_HALF_DAY)
        self.assertAlmostEqual(base - row(emp, 2026, 6)['net_payroll'], 50, delta=0.02)
        mark(emp, date(2026, 6, 15), RemoteCallRecord.MANUAL_ABSENT)
        self.assertAlmostEqual(base - row(emp, 2026, 6)['net_payroll'], 100, delta=0.02)

    def test_marked_half_on_a_half_leave_day_is_a_full_day(self):
        # The leave covers one half, the mark says the other was worked.
        for ext, fixed in (('H1', True), ('H2', False)):
            emp = self._make(ext, fixed)
            base = row(emp)['net_payroll']
            half_leave(emp, MON)
            mark(emp, MON, RemoteCallRecord.MANUAL_HALF_DAY)
            self.assertAlmostEqual(row(emp)['net_payroll'], base, delta=0.02)

    def test_marked_absent_on_a_half_leave_day_keeps_the_leave_half(self):
        for ext, fixed in (('H3', True), ('H4', False)):
            emp = self._make(ext, fixed)
            base = row(emp)['net_payroll']
            half_leave(emp, MON)
            mark(emp, MON, RemoteCallRecord.MANUAL_ABSENT)
            self.assertAlmostEqual(base - row(emp)['net_payroll'], 50, delta=0.02)

    def test_pre_method2_half_mark_on_a_half_leave_day_is_a_full_day(self):
        emp = RemoteEmployee.objects.create(
            name='Old HL', extension_id='P2', department='Admin', salary=Decimal('3000'),
            salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        call_month(emp, 2026, 6)
        base = row(emp, 2026, 6)['net_payroll']
        half_leave(emp, date(2026, 6, 15))
        mark(emp, date(2026, 6, 15), RemoteCallRecord.MANUAL_HALF_DAY)
        self.assertAlmostEqual(row(emp, 2026, 6)['net_payroll'], base, delta=0.02)

    def test_leave_approved_after_a_half_mark_pays_the_full_day(self):
        # Fixed, Method 2, pre-Method 2: the mark predates the approval.
        cases = (('L1', True, 2026, 9, MON), ('L2', False, 2026, 9, MON),
                 ('L3', False, 2026, 6, date(2026, 6, 15)))
        for ext, fixed, year, month, day in cases:
            emp = RemoteEmployee.objects.create(
                name=f'Lv {ext}', extension_id=ext, department='Admin',
                salary=Decimal('3000'), is_fixed_salary=fixed,
                salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
            call_month(emp, year, month)
            base = row(emp, year, month)['net_payroll']
            mark(emp, day, RemoteCallRecord.MANUAL_HALF_DAY)
            LeaveRequest.objects.create(
                remote_employee=emp, leave_type='sick', start_date=day, end_date=day,
                reason='t', requested_days=1, status='approved')
            self.assertAlmostEqual(row(emp, year, month)['net_payroll'], base, delta=0.02, msg=ext)

    def test_fixed_salary_present_days_stays_whole_without_marks(self):
        self.assertIsInstance(row(self._make('W1', True))['present_days'], int)

    def test_method2_mark_keeps_the_days_regime_and_spends_no_grace(self):
        emp = self._make('M3', False)
        mark(emp, FRI, RemoteCallRecord.MANUAL_HALF_DAY)
        mark(emp, MON, RemoteCallRecord.MANUAL_ABSENT)
        days = compute_sales_performance_v2_days(emp, date(2026, 9, 1), date(2026, 9, 30), set())['days']
        self.assertEqual((days[FRI]['regime'], days[FRI]['classification']), ('friday_saturday', 'half'))
        self.assertEqual((days[MON]['regime'], days[MON]['classification']), ('standard', 'leave'))

    def test_eos_absence_honours_a_marked_absence(self):
        emp = self._make('E1', True)
        before = unpaid_absence(emp, 'remote', date(2026, 9, 30)).auto_days
        mark(emp, MON, RemoteCallRecord.MANUAL_ABSENT)
        self.assertEqual(unpaid_absence(emp, 'remote', date(2026, 9, 30)).auto_days, before + 1)


class StoredStatusTests(TestCase):
    def test_mark_survives_a_csv_reupload_and_keeps_the_call_figures(self):
        emp = RemoteEmployee.objects.create(
            name='Csv', extension_id='C1', is_fixed_salary=True)
        RemoteCallRecord.objects.create(
            employee=emp, date=MON, answered_calls=5, manual_status='absent',
            total_talk_duration=timedelta(minutes=30))
        # What both upload paths do.
        RemoteCallRecord.objects.update_or_create(
            employee=emp, date=MON,
            defaults={'answered_calls': 7, 'total_talk_duration': timedelta(minutes=40)})
        record = RemoteCallRecord.objects.get(employee=emp, date=MON)
        self.assertEqual(record.manual_status, 'absent')
        self.assertEqual(record.attendance_status, 'absent')
        self.assertEqual(record.answered_calls, 7)

    def test_fixed_salary_half_day_is_stored_as_the_status(self):
        emp = RemoteEmployee.objects.create(
            name='Fx', extension_id='C2', is_fixed_salary=True)
        record = RemoteCallRecord.objects.create(
            employee=emp, date=MON, answered_calls=5, manual_status='half_day')
        self.assertEqual(record.attendance_status, 'half_day')


class EditorTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('hr', 'hr@example.com', 'pw')
        self.client = Client()
        self.client.force_login(self.admin)
        self.emp = RemoteEmployee.objects.create(
            name='Editor Emp', extension_id='ED1', department='Admin',
            salary=Decimal('3000'), is_fixed_salary=True, salary_cycle_start_day=1,
            joining_date=date(2025, 1, 1))
        RemoteCallRecord.objects.create(
            employee=self.emp, date=MON, answered_calls=4,
            total_talk_duration=timedelta(minutes=33))

    def _post(self, day=MON, **extra):
        body = {'employee_id': self.emp.id, 'date': day.isoformat(),
                'talk_minutes': 33, 'answered_calls': 4, **extra}
        resp = self.client.post('/api/remote/attendance/update/', json.dumps(body),
                                content_type='application/json')
        # Standing rule (bhoopal, 13 Dec 2026): every hand mark waits for a
        # second person, an approver's own included; stand in for them here.
        from attendance.helpers_for_tests import second_person_approves
        second_person_approves()
        return resp

    def _stored(self, day=MON):
        return RemoteCallRecord.objects.get(employee=self.emp, date=day)

    def test_marks_keep_figures_and_are_audited(self):
        resp = self._post(manual_status='half_day')
        self.assertEqual(resp.status_code, 200)
        record = self._stored()
        self.assertEqual(record.attendance_status, 'half_day')
        self.assertEqual(record.total_talk_duration, timedelta(minutes=33))
        self.assertEqual(record.answered_calls, 4)
        entry = AuditLog.objects.get(model_name='remotecallrecord')
        self.assertEqual(entry.actor, 'second_checker')
        self.assertIn('requested by hr', entry.note)
        self.assertEqual(entry.changes['mark'][1], 'half_day')

    def test_saving_a_mark_keeps_seconds_and_subminute_talk(self):
        record = RemoteCallRecord.objects.get(employee=self.emp, date=MON)
        record.total_talk_duration = timedelta(minutes=33, seconds=47)
        record.save()
        self._post(manual_status='absent')
        record.refresh_from_db()
        self.assertEqual(record.total_talk_duration, timedelta(minutes=33, seconds=47))

        record.total_talk_duration, record.answered_calls = timedelta(seconds=40), 0
        record.save()
        self._post(talk_minutes=0, answered_calls=0, manual_status=None)
        record.refresh_from_db()
        self.assertEqual(record.total_talk_duration, timedelta(seconds=40))
        self.assertEqual(record.attendance_status, 'present')

    def test_a_request_without_the_key_leaves_the_mark_alone(self):
        self._post(manual_status='absent')
        self._post()
        self.assertEqual(self._stored().manual_status, 'absent')
        self.assertEqual(AuditLog.objects.filter(model_name='remotecallrecord').count(), 1)

    def test_clearing_returns_to_the_call_figures(self):
        self._post(manual_status='absent')
        self.assertEqual(self._stored().attendance_status, 'absent')
        self._post(manual_status=None)
        self.assertEqual(self._stored().attendance_status, 'present')

    def test_mark_on_a_day_with_no_call_record(self):
        self.assertEqual(self._post(day=date(2026, 9, 15), manual_status='half_day').status_code, 200)
        self.assertEqual(
            RemoteCallRecord.objects.get(employee=self.emp, date=date(2026, 9, 15)).attendance_status,
            'half_day')

    def test_rejects_unknown_status_sunday_and_approved_leave(self):
        self.assertEqual(self._post(manual_status='bogus').status_code, 400)
        self.assertEqual(self._post(day=SUN, manual_status='absent').status_code, 400)
        LeaveRequest.objects.create(
            remote_employee=self.emp, leave_type='casual', start_date=FRI, end_date=FRI,
            reason='t', requested_days=1, status='approved')
        self.assertEqual(self._post(day=FRI, manual_status='absent').status_code, 400)
        Holiday.objects.create(date=date(2026, 9, 16), name='H')
        self.assertEqual(self._post(day=date(2026, 9, 16), manual_status='absent').status_code, 400)
        AnnualLeave.objects.create(
            remote_employee=self.emp, start_date=date(2026, 9, 21), end_date=date(2026, 9, 22))
        self.assertEqual(self._post(day=date(2026, 9, 21), manual_status='half_day').status_code, 400)

    def test_method2_friday_calendar_shows_a_marked_half(self):
        self.emp.is_fixed_salary = False
        self.emp.save()
        RemoteCallRecord.objects.create(
            employee=self.emp, date=FRI, answered_calls=4,
            total_talk_duration=timedelta(minutes=100))
        self.assertEqual(self._post(day=FRI, talk_minutes=100, manual_status='half_day').status_code, 200)
        html = self.client.get('/report/?month=9&year=2026').content.decode()
        self.assertIn('Half · HR', html)

    def test_calendar_shows_the_mark_and_hands_it_to_the_editor(self):
        self._post(manual_status='half_day')
        html = self.client.get('/report/?month=9&year=2026').content.decode()
        self.assertIn('Half · HR', html)
        self.assertIn(", 'half_day')", html)
