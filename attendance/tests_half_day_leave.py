"""Half-day leave: one rule, applied at every site that scores a leave day.

An approved half-day `LeaveRequest` covers half of one day. Attendance on that
day makes it a full day (no late / after-noon / half-day penalty); no
attendance makes it a half day — half a day deducted, never a whole one, and
never a full paid-leave day either. These tests pin that rule end to end:
summary calculator, every payroll path, Method 2, bridge Sundays, leave
balance, EOS absence, the portal form, the approval endpoint and the pages.

Month under test: September 2026 (Sep 1 is a Tuesday; Sundays 6/13/20/27).
"""
import datetime
from datetime import date, time, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import Client, TestCase

from attendance.models import (
    AttendanceRecord, Employee, Holiday, LeaveRequest, RemoteCallRecord,
    RemoteEmployee,
)
from attendance.services_summary import compute
from attendance.views.utils import (
    compute_sales_performance_v2_days, get_approved_leave_days,
    get_bridge_sunday_days,
)
from payroll.services_eos_absence import unpaid_absence
from payroll.services_leave_earnings import annual_leave_days_taken
from payroll.services_payroll_engine import calculate_employee_payroll

Y, M = 2026, 9
SEP = lambda d: date(Y, M, d)  # noqa: E731


def working_days(start, end, skip=()):
    d = start
    while d <= end:
        if d.weekday() != 6 and d not in skip:
            yield d
        d += timedelta(days=1)


def punch_month(emp, start, end, skip=()):
    for d in working_days(start, end, skip):
        AttendanceRecord.objects.create(
            employee=emp, date=d, first_in=time(9, 55), last_out=time(19, 5),
            work_duration=timedelta(hours=9, minutes=10))


def call_month(emp, start, end, skip=(), minutes=120):
    for d in working_days(start, end, skip):
        RemoteCallRecord.objects.create(
            employee=emp, date=d, answered_calls=10,
            total_talk_duration=timedelta(minutes=minutes))


def half_leave(person, day, status='approved', leave_type='casual'):
    kw = ({'employee': person} if isinstance(person, Employee)
          else {'remote_employee': person})
    return LeaveRequest.objects.create(
        leave_type=leave_type, start_date=day, end_date=day, reason='t',
        requested_days=1, status=status, is_half_day=True,
        half_day_session='first_half', **kw)


def full_leave(person, start, end=None, leave_type='casual'):
    kw = ({'employee': person} if isinstance(person, Employee)
          else {'remote_employee': person})
    return LeaveRequest.objects.create(
        leave_type=leave_type, start_date=start, end_date=end or start,
        reason='t', requested_days=1, status='approved', **kw)


def net(person, kind):
    return float(calculate_employee_payroll(person, kind, Y, M)['net_payroll'])


class ModelTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(name='Model Emp', person_id='HM1')

    def test_half_day_is_worth_half(self):
        lr = half_leave(self.emp, SEP(14))
        self.assertEqual(lr.get_effective_days(), 0.5)
        self.assertEqual(lr.duration_display, '0.5 day (First Half)')

    def test_full_day_unchanged(self):
        lr = full_leave(self.emp, SEP(14), SEP(16))
        self.assertEqual(lr.get_effective_days(), 3)

    def test_clean_rejects_multi_day_half(self):
        lr = LeaveRequest(employee=self.emp, leave_type='casual', start_date=SEP(14),
                          end_date=SEP(15), reason='x', requested_days=2,
                          is_half_day=True, half_day_session='first_half')
        with self.assertRaises(ValidationError):
            lr.full_clean()

    def test_clean_requires_session(self):
        lr = LeaveRequest(employee=self.emp, leave_type='casual', start_date=SEP(14),
                          end_date=SEP(14), reason='x', requested_days=1, is_half_day=True)
        with self.assertRaises(ValidationError):
            lr.full_clean()

    def test_clean_rejects_session_on_full_day(self):
        lr = LeaveRequest(employee=self.emp, leave_type='casual', start_date=SEP(14),
                          end_date=SEP(14), reason='x', requested_days=1,
                          half_day_session='first_half')
        with self.assertRaises(ValidationError):
            lr.full_clean()


class InhouseSummaryTests(TestCase):
    """services_summary.compute — the calendar-month in-house calculator."""

    def setUp(self):
        self.emp = Employee.objects.create(
            name='Sum Emp', person_id='HS1', department='Admin',
            salary=Decimal('3000'), salary_cycle_start_day=1,
            joining_date=date(2025, 1, 1))
        punch_month(self.emp, SEP(1), SEP(30), skip={SEP(14)})

    def test_unworked_half_leave_is_half_day_not_absence(self):
        base = compute(self.emp, Y, M)
        self.assertEqual(base['leave_days'], 1)
        half_leave(self.emp, SEP(14))
        after = compute(self.emp, Y, M)
        self.assertEqual(after['leave_days'], 0)
        self.assertEqual(after['half_days'], 1)
        # survives the fixed-salary exemption in payroll
        self.assertEqual(after['manual_half_days'], 1)

    def test_afternoon_arrival_with_half_leave_is_full_day(self):
        r = AttendanceRecord.objects.get(employee=self.emp, date=SEP(15))
        r.first_in = time(13, 5)
        r.work_duration = timedelta(hours=6)
        r.save()
        self.assertEqual(compute(self.emp, Y, M)['half_days'], 1)
        half_leave(self.emp, SEP(15))
        self.assertEqual(compute(self.emp, Y, M)['half_days'], 0)

    def test_late_arrival_with_half_leave_is_not_late(self):
        r = AttendanceRecord.objects.get(employee=self.emp, date=SEP(15))
        r.first_in = time(10, 45)
        r.save()
        self.assertEqual(compute(self.emp, Y, M)['late_days'], 1)
        half_leave(self.emp, SEP(15))
        self.assertEqual(compute(self.emp, Y, M)['late_days'], 0)

    def test_pending_or_rejected_half_leave_has_no_effect(self):
        base = compute(self.emp, Y, M)
        half_leave(self.emp, SEP(14), status='pending')
        half_leave(self.emp, SEP(14), status='rejected')
        self.assertEqual(compute(self.emp, Y, M), base)

    def test_admin_marked_paid_leave_outranks_half_leave(self):
        AttendanceRecord.objects.create(employee=self.emp, date=SEP(14), is_paid_leave=True)
        half_leave(self.emp, SEP(14))
        after = compute(self.emp, Y, M)
        self.assertEqual(after['half_days'], 0)
        self.assertEqual(after['leave_days'], 0)


class PayrollPathTests(TestCase):
    """Every payroll path: half-day leave restores exactly half a day."""

    def _assert_half(self, person, kind, absent_day, worked_day):
        base = net(person, kind)
        daily = float(calculate_employee_payroll(person, kind, Y, M)['daily_rate'])
        self.assertGreater(daily, 0)

        lr = half_leave(person, absent_day)
        self.assertAlmostEqual(net(person, kind) - base, daily / 2, delta=0.02)
        lr.delete()

        lr = full_leave(person, absent_day)
        self.assertAlmostEqual(net(person, kind) - base, daily, delta=0.02)
        lr.delete()

        half_leave(person, worked_day)
        self.assertAlmostEqual(net(person, kind) - base, 0, delta=0.01)

    def test_inhouse_admin_calendar_month(self):
        emp = Employee.objects.create(
            name='Adm Cal', person_id='HP1', department='Admin', salary=Decimal('3000'),
            salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        punch_month(emp, SEP(1), SEP(30), skip={SEP(14)})
        self._assert_half(emp, 'inhouse', SEP(14), SEP(15))

    def test_inhouse_admin_cross_month_cycle(self):
        emp = Employee.objects.create(
            name='Adm Cyc', person_id='HP2', department='Admin', salary=Decimal('3100'),
            salary_cycle_start_day=21, joining_date=date(2025, 1, 1))
        punch_month(emp, date(2026, 8, 21), SEP(20), skip={SEP(14)})
        self._assert_half(emp, 'inhouse', SEP(14), SEP(15))

    def test_inhouse_admin_cross_month_afternoon_arrival(self):
        emp = Employee.objects.create(
            name='Adm Aft', person_id='HP3', department='Admin', salary=Decimal('3100'),
            salary_cycle_start_day=21, joining_date=date(2025, 1, 1))
        punch_month(emp, date(2026, 8, 21), SEP(20))
        r = AttendanceRecord.objects.get(employee=emp, date=SEP(15))
        r.first_in = time(13, 0)
        r.save()
        base = net(emp, 'inhouse')
        daily = float(calculate_employee_payroll(emp, 'inhouse', Y, M)['daily_rate'])
        half_leave(emp, SEP(15))
        self.assertAlmostEqual(net(emp, 'inhouse') - base, daily / 2, delta=0.02)

    def test_inhouse_fixed_salary_sales(self):
        emp = Employee.objects.create(
            name='Fix In', person_id='HP4', department='Sales', salary=Decimal('3000'),
            is_fixed_salary=True, salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        punch_month(emp, SEP(1), SEP(30), skip={SEP(14)})
        self._assert_half(emp, 'inhouse', SEP(14), SEP(15))

    def test_remote_fixed_salary(self):
        rem = RemoteEmployee.objects.create(
            name='Fix Rem', extension_id='HR1', department='Admin', salary=Decimal('3000'),
            is_fixed_salary=True, salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        call_month(rem, SEP(1), SEP(30), skip={SEP(14)})
        self._assert_half(rem, 'remote', SEP(14), SEP(15))

    def test_remote_method2(self):
        rem = RemoteEmployee.objects.create(
            name='M2 Rem', extension_id='HR2', department='Sales', salary=Decimal('3000'),
            currency='AED', salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        call_month(rem, SEP(1), SEP(30), skip={SEP(15)})
        self._assert_half(rem, 'remote', SEP(15), SEP(16))

    def test_method2_half_leave_after_leaving_pays_nothing(self):
        rem = RemoteEmployee.objects.create(
            name='M2 Leaver', extension_id='HR3', department='Sales', salary=Decimal('3000'),
            currency='AED', salary_cycle_start_day=1, joining_date=date(2025, 1, 1),
            leaving_date=SEP(10))
        call_month(rem, SEP(1), SEP(10))
        base = net(rem, 'remote')
        half_leave(rem, SEP(15))
        self.assertAlmostEqual(net(rem, 'remote'), base, delta=0.01)


class Method2ClassificationTests(TestCase):
    def setUp(self):
        self.rem = RemoteEmployee.objects.create(
            name='M2 Class', extension_id='HC1', department='Sales', salary=Decimal('3000'),
            joining_date=date(2025, 1, 1))

    def _call(self, d, minutes):
        RemoteCallRecord.objects.create(employee=self.rem, date=d, answered_calls=1,
                                        total_talk_duration=timedelta(minutes=minutes))

    def test_thresholds(self):
        # Mon-Thu: half-day target (45) completes the day; Fri/Sat: 15.
        cases = {SEP(14): (0, 'half'), SEP(15): (50, 'full'), SEP(16): (40, 'half'),
                 SEP(18): (15, 'full'), SEP(19): (10, 'half')}
        for d, (mins, _) in cases.items():
            if mins:
                self._call(d, mins)
            half_leave(self.rem, d)
        days = compute_sales_performance_v2_days(self.rem, SEP(1), SEP(30), set())['days']
        for d, (_, expected) in cases.items():
            self.assertEqual(days[d]['regime'], 'half_leave', d)
            self.assertEqual(days[d]['classification'], expected, d)


class LeaveSetTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(name='Bridge Emp', person_id='HB1')

    def test_half_leave_is_not_a_full_leave_day(self):
        half_leave(self.emp, SEP(14))
        self.assertEqual(get_approved_leave_days(self.emp, SEP(1), SEP(30)), set())

    def test_half_leave_never_bridges_a_sunday(self):
        full_leave(self.emp, SEP(14))           # Monday
        half_leave(self.emp, SEP(12))           # Saturday
        self.assertEqual(get_bridge_sunday_days(self.emp, SEP(1), SEP(30)), set())
        full_leave(self.emp, SEP(12))
        self.assertEqual(get_bridge_sunday_days(self.emp, SEP(1), SEP(30)), {13})


class BalanceAndEosTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(
            name='Bal Emp', person_id='HE1', joining_date=date(2026, 9, 1))
        punch_month(self.emp, SEP(1), SEP(30), skip={SEP(14), SEP(15)})

    def test_annual_half_day_counts_half(self):
        full_leave(self.emp, SEP(21), leave_type='annual')
        half_leave(self.emp, SEP(22), leave_type='annual')
        half_leave(self.emp, SEP(21), leave_type='annual')  # inside a full day: no extra
        self.assertEqual(annual_leave_days_taken(self.emp, until=SEP(30)), 1.5)

    def test_eos_absence_counts_half(self):
        base = unpaid_absence(self.emp, 'inhouse', SEP(30)).auto_days
        self.assertEqual(base, 2)
        half_leave(self.emp, SEP(14))
        self.assertEqual(unpaid_absence(self.emp, 'inhouse', SEP(30)).auto_days, 1.5)


class PortalAndAdminFlowTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(
            name='Portal Emp', person_id='HF1', department='Admin', salary=Decimal('3000'),
            salary_cycle_start_day=1, joining_date=date(2025, 1, 1))
        punch_month(self.emp, SEP(1), SEP(30), skip={SEP(14)})
        self.portal = Client()
        s = self.portal.session
        s['employee_id'] = self.emp.id
        s['employee_type'] = 'inhouse'
        s['employee_name'] = self.emp.name
        s.save()
        self.admin = Client()
        self.admin.force_login(User.objects.create_superuser('boss', 'b@x.com', 'pw'))

    def _apply(self, **extra):
        data = {'leave_type': 'casual', 'duration': 'half_day', 'half_day_session': 'second_half',
                'start_date': '2026-10-13', 'reason': 'dentist'}
        data.update(extra)
        return self.portal.post('/portal/leave-request/', data).json()

    def test_submit_half_day(self):
        self.assertTrue(self._apply()['success'])
        lr = LeaveRequest.objects.get(employee=self.emp)
        self.assertTrue(lr.is_half_day)
        self.assertEqual(lr.half_day_session, 'second_half')
        self.assertEqual(lr.start_date, lr.end_date)
        self.assertEqual(lr.status, 'pending')
        # my-requests shows it as a half day
        req = self.portal.get('/portal/api/my-requests/').json()['leave'][0]
        self.assertTrue(req['is_half_day'])
        self.assertEqual(req['duration_display'], '0.5 day (Second Half)')

    def test_end_date_ignored_for_half_day(self):
        self.assertTrue(self._apply(end_date='2026-10-20')['success'])
        lr = LeaveRequest.objects.get(employee=self.emp)
        self.assertEqual(lr.end_date, date(2026, 10, 13))

    def test_rejections(self):
        self.assertFalse(self._apply(half_day_session='')['success'])
        self.assertFalse(self._apply(start_date='2026-10-11')['success'])   # Sunday
        Holiday.objects.create(date=date(2026, 10, 14), name='H')
        self.assertFalse(self._apply(start_date='2026-10-14')['success'])   # holiday
        self.assertTrue(self._apply()['success'])
        self.assertFalse(self._apply(half_day_session='first_half')['success'])  # duplicate
        full_leave(self.emp, date(2026, 10, 19), date(2026, 10, 21))
        self.assertFalse(self._apply(start_date='2026-10-20')['success'])   # inside a full leave
        self.assertEqual(LeaveRequest.objects.filter(is_half_day=True).count(), 1)

    def test_full_day_still_works(self):
        r = self.portal.post('/portal/leave-request/', {
            'leave_type': 'casual', 'duration': 'full_day', 'start_date': '2026-10-20',
            'end_date': '2026-10-22', 'reason': 'trip'}).json()
        self.assertTrue(r['success'])
        lr = LeaveRequest.objects.get(employee=self.emp)
        self.assertFalse(lr.is_half_day)
        self.assertEqual(lr.half_day_session, '')
        self.assertEqual(lr.requested_days, 3)

    def test_approve_keeps_single_day(self):
        self._apply()
        lr = LeaveRequest.objects.get(employee=self.emp)
        r = self.admin.post(f'/leave/{lr.id}/approve/', {
            'start_date': '2026-10-15', 'end_date': '2026-10-22', 'approved_days': '6'}).json()
        self.assertTrue(r['success'])
        self.assertIn('0.5 day', r['message'])
        lr.refresh_from_db()
        self.assertEqual((lr.status, lr.start_date, lr.end_date),
                         ('approved', date(2026, 10, 15), date(2026, 10, 15)))
        self.assertEqual(lr.get_effective_days(), 0.5)

    def test_pages_render(self):
        half_leave(self.emp, SEP(14))
        rem = RemoteEmployee.objects.create(
            name='Page Rem', extension_id='HF2', department='Sales', salary=Decimal('3000'),
            joining_date=date(2025, 1, 1))
        call_month(rem, SEP(1), SEP(30), skip={SEP(15)})
        half_leave(rem, SEP(15))

        r = self.admin.get('/report/?month=9&year=2026')
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertGreaterEqual(html.count('½ Leave · ½ Abs'), 2)  # in-house + remote

        self.assertContains(self.portal.get('/portal/?month=9&year=2026'), 'Half-Day Leave (½ absent)')

        rp = Client()
        s = rp.session
        s['employee_id'] = rem.id
        s['employee_type'] = 'remote'
        s['employee_name'] = rem.name
        s.save()
        self.assertContains(rp.get('/portal/?month=9&year=2026'), 'Half-Day Leave (½ absent)')

        self.assertContains(self.admin.get('/leave-requests/?status=approved'), 'half-day-badge')
        for url in (f'/report/download/?month=9&year=2026',
                    f'/report/download/employee/{self.emp.id}/?month=9&year=2026',
                    f'/report/remote/download/?month=9&year=2026',
                    f'/report/remote/download/employee/{rem.id}/?month=9&year=2026',
                    f'/report/remote/download/employee/{rem.id}/talktime/?month=9&year=2026',
                    f'/employees/{self.emp.person_id}/profile/'):
            self.assertEqual(self.admin.get(url).status_code, 200, url)


class ContextProcessorWithoutUserTests(TestCase):
    """A request rejected before AuthenticationMiddleware (e.g. a disallowed
    Host header) still renders the 400 page through these processors; they
    must not assume `request.user` exists, or the 400 becomes a 500."""

    def test_processors_tolerate_missing_user(self):
        from django.test import RequestFactory
        from attendance import context_processors as cp
        req = RequestFactory().get('/report/')
        self.assertFalse(hasattr(req, 'user'))
        self.assertEqual(cp.pending_requests_processor(req)['nav_pending_count'], 0)
        self.assertEqual(cp.nav_sections_processor(req), {'nav_sections': set()})
        self.assertEqual(cp.global_period_processor(req), {})
