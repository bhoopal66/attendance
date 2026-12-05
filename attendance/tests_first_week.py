"""First-week plan on the profile: right plan per kind, ticks stamped, nothing else lost."""
import datetime as dt

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase

from attendance.models import Employee, RemoteEmployee
from attendance.services_first_week import (
    DAY_KEYS, PLAN_OFFICE, PLAN_REMOTE, apply_ticks, should_show)


class Rules(SimpleTestCase):
    def test_tick_keeps_first_stamp_and_other_keys(self):
        c = {'offer_letter': True}
        c = apply_ticks(c, {'d1'}, 'hr1', today=dt.date(2026, 12, 1))
        c = apply_ticks(c, {'d1', 'd2'}, 'hr2', today=dt.date(2026, 12, 2))
        self.assertTrue(c['offer_letter'])
        self.assertEqual(c['first_week']['d1'], {'by': 'hr1', 'on': '2026-12-01'})
        self.assertEqual(c['first_week']['d2'], {'by': 'hr2', 'on': '2026-12-02'})
        c = apply_ticks(c, {'d2'}, 'hr3')
        self.assertNotIn('d1', c['first_week'])

    def test_shown_for_30_days_and_until_done(self):
        j = dt.date(2026, 11, 1)
        self.assertTrue(should_show(j, {}, today=dt.date(2026, 12, 1)))
        self.assertFalse(should_show(j, {}, today=dt.date(2026, 12, 2)))
        self.assertTrue(should_show(j, {}, today=dt.date(2026, 12, 2), force=True))
        all_done = {'first_week': {k: {'by': 'x', 'on': '2026-11-01'} for k in DAY_KEYS}}
        self.assertFalse(should_show(j, all_done, today=dt.date(2026, 11, 2)))
        self.assertTrue(should_show(None, {}))

    def test_remote_plan_has_no_employee_leave_or_wps(self):
        text = ' '.join(t for _, _, ts in PLAN_REMOTE['days'] for t in ts)
        self.assertNotIn('WPS', text)
        self.assertNotIn('apply for leave', text)
        self.assertIn('contractor', PLAN_REMOTE['title'])
        self.assertIn('WPS', ' '.join(t for _, _, ts in PLAN_OFFICE['days'] for t in ts))


class ProfilePage(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        self.client.force_login(self.user)
        today = dt.date.today()
        self.emp = Employee.objects.create(person_id='501', name='Office New', joining_date=today,
                                           onboarding_checklist={'offer_letter': True})
        self.rem = RemoteEmployee.objects.create(extension_id='901', name='Remote New', joining_date=today)

    def test_office_gets_plan_a_remote_gets_plan_b(self):
        a = self.client.get('/employees/501/profile/').content.decode()
        b = self.client.get('/employees/remote/901/profile/').content.decode()
        self.assertIn('Plan A: Dubai office', a)
        self.assertNotIn('Plan B', a)
        self.assertIn('Plan B: Remote sales (independent contractor)', b)

    def test_saving_first_week_keeps_onboarding_ticks(self):
        r = self.client.post('/employees/501/profile/?section=first_week', {'fw_d1': 'on'})
        self.assertEqual(r.status_code, 200)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.onboarding_checklist['offer_letter'])
        self.assertEqual(self.emp.onboarding_checklist['first_week']['d1']['by'], 'hr')

    def test_saving_onboarding_keeps_first_week_ticks(self):
        self.client.post('/employees/remote/901/profile/?section=first_week', {'fw_d2': 'on'})
        self.client.post('/employees/remote/901/profile/?section=onboarding', {'checklist_it_access': 'on'})
        self.rem.refresh_from_db()
        self.assertIn('d2', self.rem.onboarding_checklist['first_week'])
        self.assertTrue(self.rem.onboarding_checklist['it_access'])
