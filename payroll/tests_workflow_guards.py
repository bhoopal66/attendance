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
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = _user('hr', role='hr_admin')
        self.director = _user('director', role='exec_director')
        self.run = PayrollRun.get_or_create_for_month(2026, 11)
        self.run.status = PayrollRun.STATUS_REVIEW
        self.run.save()

    def _post(self, user, **data):
        self.client.force_login(user)
        return self.client.post(URL, data)

    def _blocker(self):
        # An active AED employee without bank details is a blocker.
        Employee.objects.create(person_id='1', name='No Bank', salary=Decimal('3000'),
                                joining_date=datetime.date(2025, 1, 1))

    def test_hr_cannot_approve(self):
        r = self._post(self.hr, action='advance')
        self.assertEqual(r.status_code, 403)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, PayrollRun.STATUS_REVIEW)

    def test_director_approves_when_clear(self):
        r = self._post(self.director, action='advance')
        self.assertTrue(r.json()['ok'], r.content)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, PayrollRun.STATUS_APPROVED)

    def test_blockers_stop_the_director(self):
        self._blocker()
        r = self._post(self.director, action='advance')
        self.assertEqual(r.status_code, 409)
        self.assertIn('Missing bank details', r.json()['error'])
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, PayrollRun.STATUS_REVIEW)

    def test_super_admin_overrides_blockers_only_with_reason(self):
        self._blocker()
        r = self._post(self.boss, action='advance')
        self.assertTrue(r.json()['needs_override'])
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, PayrollRun.STATUS_REVIEW)
        r = self._post(self.boss, action='advance', override_reason='Bank form arriving Monday')
        self.assertTrue(r.json()['ok'], r.content)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, PayrollRun.STATUS_APPROVED)
        from attendance.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(note__contains='Bank form arriving Monday').exists())

    def test_other_steps_unchanged_for_hr(self):
        self.run.status = PayrollRun.STATUS_DRAFT
        self.run.save()
        r = self._post(self.hr, action='advance')
        self.assertTrue(r.json()['ok'], r.content)

    def test_only_super_admin_reruns(self):
        r = self._post(self.director, action='reopen', reason='Wrong figures')
        self.assertEqual(r.status_code, 403)
        self.client.force_login(self.hr)
        self.assertNotContains(self.client.get(URL), 'Re-run this month')
        r = self._post(self.boss, action='reopen', reason='Wrong figures')
        self.assertTrue(r.json()['ok'], r.content)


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
