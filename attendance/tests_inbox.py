"""One inbox for every check by a second person (bhoopal, 13 Dec 2026)."""
import datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from attendance import services_inbox
from attendance.models import AttendanceMarkRequest, Employee, UserProfile

DAY = datetime.date(2026, 11, 10)


class InboxTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.hr, defaults={'sections_restricted': True, 'allowed_sections': ['employees'],
                                    'role': 'hr_admin'})
        self.acc = User.objects.create_superuser('acc', 'a@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.acc, defaults={'sections_restricted': True, 'allowed_sections': ['payroll'],
                                     'role': 'accounts'})
        self.emp = Employee.objects.create(person_id='1', name='In A', salary=Decimal('3000'),
                                           joining_date=datetime.date(2025, 1, 1))

    def _mark(self, by='hr'):
        return AttendanceMarkRequest.objects.create(
            employee=self.emp, date=DAY, requested_mark='half_day', requested_by=by)

    def _keys(self, user):
        return {g['key']: g for g in services_inbox.groups_for(user)}

    def test_approver_sees_marks_with_link_to_decision_page(self):
        self._mark()
        g = self._keys(self.boss)['marks']
        self.assertEqual(g['count'], 1)
        self.assertEqual(g['url'], '/mark-approvals/')
        self.assertEqual(g['rows'][0]['person'], 'In A')

    def test_non_approver_and_requester_do_not_see_marks(self):
        self._mark(by='hr')
        self.assertNotIn('marks', self._keys(self.hr))     # no Approvals section
        self._mark(by='boss')
        self.assertEqual(self._keys(self.boss)['marks']['count'], 1)  # not their own

    def test_hand_entry_goes_to_hr_not_to_its_maker(self):
        from payroll.models import DeductionEntry
        DeductionEntry.all_objects.create(employee=self.emp, category='other_deduction',
                                          total_amount=Decimal('100'), currency='AED',
                                          split_months=1, start_year=2026, start_month=11,
                                          status='pending', created_by='acc')
        self.assertEqual(self._keys(self.hr)['hand_entries']['count'], 1)
        self.assertNotIn('hand_entries', self._keys(self.acc))

    def test_payroll_month_waits_on_the_right_signer(self):
        from payroll.models import PayrollRun
        PayrollRun.objects.create(year=2026, month=11, status=PayrollRun.STATUS_REVIEW)
        PayrollRun.objects.create(year=2026, month=10, status=PayrollRun.STATUS_CHECKED)
        hr_runs = self._keys(self.hr)['runs']
        self.assertEqual(hr_runs['count'], 1)
        self.assertEqual(hr_runs['url'], '/payroll/run/2026/11/')
        self.assertEqual(self._keys(self.boss)['runs']['count'], 2)   # super admin stands in for HR too
        self.assertNotIn('runs', self._keys(self.acc))

    def test_one_broken_kind_does_not_hide_the_others(self):
        self._mark()

        def boom(user):
            raise RuntimeError('boom')
        with mock.patch.object(services_inbox, 'KINDS', [boom, services_inbox._marks]):
            keys = self._keys(self.boss)
        self.assertIn('marks', keys)

    def test_page_badge_and_single_banner(self):
        self._mark()
        self.client.force_login(self.boss)
        page = self.client.get('/inbox/')
        self.assertContains(page, 'Waiting for you (1)')
        self.assertContains(page, 'href="/mark-approvals/"')
        other = self.client.get('/annual-leave/')
        self.assertContains(other, '1 item waiting for your check or approval')
        self.assertContains(other, 'href="/inbox/"')

    def test_empty_inbox(self):
        self.client.force_login(self.acc)
        self.assertContains(self.client.get('/inbox/'), 'Nothing is waiting for you.')

    def test_hr_change_request_listed_for_hr(self):
        from attendance import services_hr_requests as hr
        hr.submit_salary(self.emp, {'basic': Decimal('4000'), 'reason': 'raise'}, 'clerk')
        g = self._keys(self.hr)['hr_changes']
        self.assertEqual(g['count'], 1)
        self.assertEqual(g['url'], '/hr-requests/')
        self.assertTrue(g['rows'][0]['what'])
