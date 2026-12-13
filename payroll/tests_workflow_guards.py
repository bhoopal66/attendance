"""Guards from the HRMS workflow diagram (bhoopal, 12 Dec 2026).

Flow 2 step 5: clear the exception centre, then the Director approves the
payroll run; only a super admin re-runs a month (it deletes paid records).
Flow 3 step 2: input opens only on a Director-approved target sheet, and a
target changed after approval is no longer approved.
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import Employee, UserProfile
from payroll.models import PayrollRun, PmsCycle, PmsKpi, PmsProfile, PmsTarget

URL = '/payroll/run/2026/11/'


def _user(name, role='', sections=('payroll',)):
    u = User.objects.create_superuser(name, name + '@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': True, 'allowed_sections': list(sections), 'role': role})
    return u


class PayrollRunGuardTests(TestCase):
    """bhoopal, 12 Dec 2026: Accounts prepares, HR checks, a super admin
    approves; nobody signs two of those steps of one month."""

    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.boss2 = User.objects.create_superuser('boss2', 'b2@x.com', 'pw')
        self.acc = _user('acc', role='accounts')
        self.hr = _user('hr', role='hr_admin')
        self.director = _user('director', role='exec_director')
        self.run = PayrollRun.get_or_create_for_month(2026, 11)
        # Accounts checks the month's pay terms before submitting (13 Dec 2026).
        from payroll.models import PayTermsReview
        PayTermsReview.objects.create(year=2026, month=11, confirmed_by='acc', no_changes=True)

    def _post(self, user, **data):
        self.client.force_login(user)
        return self.client.post(URL, data)

    def _status(self):
        self.run.refresh_from_db()
        return self.run.status

    def _blocker(self):
        # An active AED employee without bank details is a blocker.
        Employee.objects.create(person_id='1', name='No Bank', salary=Decimal('3000'),
                                joining_date=datetime.date(2025, 1, 1))

    def _to(self, status, **stamps):
        PayrollRun.objects.filter(pk=self.run.pk).update(status=status, **stamps)

    def test_full_flow_by_three_people(self):
        self.assertTrue(self._post(self.acc, action='advance').json()['ok'])
        self.assertEqual(self._status(), PayrollRun.STATUS_REVIEW)
        self.assertTrue(self._post(self.hr, action='advance').json()['ok'])
        self.assertEqual(self._status(), PayrollRun.STATUS_CHECKED)
        self.assertTrue(self._post(self.boss, action='advance').json()['ok'])
        self.assertEqual(self._status(), PayrollRun.STATUS_APPROVED)
        # Each stage stamps its own field (the old code stamped the one before).
        self.assertEqual((self.run.prepared_by, self.run.checked_by, self.run.approved_by),
                         ('acc', 'hr', 'boss'))

    def test_only_accounts_prepares(self):
        r = self._post(self.hr, action='advance')
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._status(), PayrollRun.STATUS_DRAFT)

    def test_only_hr_checks(self):
        self._to(PayrollRun.STATUS_REVIEW, prepared_by='acc')
        self.assertEqual(self._post(self.acc, action='advance').status_code, 403)
        self.assertEqual(self._post(self.director, action='advance').status_code, 403)
        self.assertEqual(self._status(), PayrollRun.STATUS_REVIEW)

    def test_director_cannot_approve(self):
        self._to(PayrollRun.STATUS_CHECKED, prepared_by='acc', checked_by='hr')
        self.assertEqual(self._post(self.director, action='advance').status_code, 403)
        self.assertEqual(self._post(self.hr, action='advance').status_code, 403)
        self.assertEqual(self._status(), PayrollRun.STATUS_CHECKED)

    def test_super_admin_cannot_sign_two_steps(self):
        self.assertTrue(self._post(self.boss, action='advance').json()['ok'])   # prepares
        r = self._post(self.boss, action='advance')                            # checks?
        self.assertEqual(r.status_code, 403)
        self.assertIn('someone else', r.json()['error'])
        self.assertTrue(self._post(self.hr, action='advance').json()['ok'])
        r = self._post(self.boss, action='advance')                            # approves?
        self.assertEqual(r.status_code, 403)
        self.assertTrue(self._post(self.boss2, action='advance').json()['ok'])
        self.assertEqual(self._status(), PayrollRun.STATUS_APPROVED)

    def test_blockers_need_a_reason_to_approve(self):
        self._to(PayrollRun.STATUS_CHECKED, prepared_by='acc', checked_by='hr')
        self._blocker()
        r = self._post(self.boss, action='advance')
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.json()['needs_override'])
        self.assertIn('Missing bank details', r.json()['error'])
        self.assertEqual(self._status(), PayrollRun.STATUS_CHECKED)
        r = self._post(self.boss, action='advance', override_reason='Bank form arriving Monday')
        self.assertTrue(r.json()['ok'], r.content)
        from attendance.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(note__contains='Bank form arriving Monday').exists())

    def test_hr_sends_back_with_reason(self):
        self._to(PayrollRun.STATUS_REVIEW, prepared_by='acc')
        self.assertEqual(self._post(self.hr, action='send_back').status_code, 400)
        r = self._post(self.hr, action='send_back', reason='Bank counts missing')
        self.assertTrue(r.json()['ok'], r.content)
        self.assertEqual(self._status(), PayrollRun.STATUS_DRAFT)
        self.assertEqual(self.run.prepared_by, '')
        self.assertEqual(self._post(self.acc, action='send_back', reason='x').status_code, 403)

    def test_close_as_paid_waits_for_hr_confirmation(self):
        from django.utils import timezone
        from payroll.models import PaidSalaryRecord
        self._to(PayrollRun.STATUS_APPROVED, prepared_by='acc', checked_by='hr', approved_by='boss')
        emp = Employee.objects.create(person_id='9', name='Paid', joining_date=datetime.date(2025, 1, 1))
        rec = PaidSalaryRecord.objects.create(employee=emp, year=2026, month=11, final_salary='100',
                                              paid_at=timezone.now(), paid_by='acc', snapshot={'x': 1})
        r = self._post(self.hr, action='advance')
        self.assertEqual(r.status_code, 409)
        self.assertIn('not yet confirmed', r.json()['error'])
        rec.confirmed_at, rec.confirmed_by = timezone.now(), 'hr'
        rec.save()
        self.assertTrue(self._post(self.hr, action='advance').json()['ok'])
        self.assertEqual(self._status(), PayrollRun.STATUS_PAID)
        self.assertEqual(self.run.paid_by, 'hr')

    def test_only_super_admin_reruns(self):
        r = self._post(self.director, action='reopen', reason='Wrong figures')
        self.assertEqual(r.status_code, 403)
        self.client.force_login(self.hr)
        self.assertNotContains(self.client.get(URL), 'Re-run this month')
        r = self._post(self.boss, action='reopen', reason='Wrong figures')
        self.assertTrue(r.json()['ok'], r.content)

    def test_old_rows_show_names_against_the_right_step(self):
        from payroll.views_payroll_run import _audit_trail
        self._to(PayrollRun.STATUS_POSTED, prepared_by='a', reviewed_by='approver',
                 approved_by='locker', locked_by='payer', paid_by='poster')
        self.run.refresh_from_db()
        trail = {label: by for label, by, _at in _audit_trail(self.run)}
        self.assertEqual(trail['Approved'], 'approver')
        self.assertEqual(trail['Marked as paid'], 'payer')
        self.assertEqual(trail['Posted to finance'], 'poster')


class PmsTargetGateTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.client.force_login(self.boss)
        self.cycle = PmsCycle.objects.create(month=datetime.date(2026, 12, 1))
        emp = Employee.objects.create(person_id='5', name='Agent', joining_date=datetime.date(2025, 1, 1))
        self.profile = PmsProfile.objects.create(employee=emp, role_code='TC')
        self.kpi = PmsKpi.objects.create(role_code='TC', seq=1, label='Accounts',
                                         category=PmsKpi.CATEGORY_CHOICES[0][0], weight=Decimal('1.00'))

    def _advance(self):
        return self.client.post('/payroll/pms/%d/advance/' % self.cycle.pk)

    def _save(self, value):
        return self.client.post('/payroll/pms/%d/targets/save/' % self.cycle.pk,
                                json.dumps({'profile_id': self.profile.pk, 'kpi_id': self.kpi.pk,
                                            'value': value}), content_type='application/json')

    def test_input_waits_for_targets_and_approval(self):
        r = self._advance()
        self.assertEqual(r.status_code, 409)
        self.assertIn('Set the targets', r.json()['error'])
        self._save('10')
        r = self._advance()
        self.assertEqual(r.status_code, 409)
        self.assertIn('not approved', r.json()['error'])
        self.client.post('/payroll/pms/%d/targets/approve/' % self.cycle.pk)
        r = self._advance()
        self.assertTrue(r.json()['ok'], r.content)
        self.cycle.refresh_from_db()
        self.assertEqual(self.cycle.status, 'input')

    def test_changed_target_loses_approval(self):
        self._save('10')
        self.client.post('/payroll/pms/%d/targets/approve/' % self.cycle.pk)
        self._save('10')                       # same figure: still approved
        self.assertIsNotNone(PmsTarget.objects.get().approved_at)
        self._save('12')
        t = PmsTarget.objects.get()
        self.assertEqual((t.target_value, t.approved_at, t.approved_by), (Decimal('12'), None, ''))
