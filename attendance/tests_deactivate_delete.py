"""Deactivate / Reactivate for everyone, Delete for super admins only.

bhoopal, 5 Dec 2026: "no delete exempt for super admin". Every admin-console
user is a Django superuser; staff are narrowed with sections_restricted. Those
restricted users may deactivate but must be refused a delete by the server,
not just by a hidden button.
"""
import datetime
import json

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, Employee, RemoteEmployee, UserProfile


class DeleteIsSuperAdminOnlyTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(person_id='77', name='Priya Nair')
        self.full = User.objects.create_superuser('root', 'r@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.hr, defaults={'sections_restricted': True, 'allowed_sections': ['employees']})

    def _delete(self):
        return self.client.post('/employees/delete/', json.dumps(
            {'id': self.emp.id, 'type': 'inhouse', 'password': 'pw'}), content_type='application/json')

    def test_restricted_admin_is_refused(self):
        self.client.force_login(self.hr)
        r = self._delete()
        self.assertEqual(r.status_code, 403)
        self.assertTrue(Employee.objects.filter(id=self.emp.id).exists())

    def test_restricted_admin_sees_no_delete_button(self):
        self.client.force_login(self.hr)
        page = self.client.get('/employees/').content.decode()
        self.assertIn('openDeactivateModal(', page)
        self.assertNotIn('openDeleteModal(%d' % self.emp.id, page)

    def test_super_admin_can_delete_and_it_is_audited(self):
        self.client.force_login(self.full)
        self.assertIn('openDeleteModal(%d' % self.emp.id, self.client.get('/employees/').content.decode())
        r = self._delete()
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(Employee.objects.filter(id=self.emp.id).exists())
        self.assertTrue(AuditLog.objects.filter(
            action=AuditLog.ACTION_DELETE, object_id=str(self.emp.id), actor='root').exists())


class DeactivateTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(
            person_id='9', name='Bilal Ahmed', joining_date=datetime.date(2025, 1, 1))
        self.remote = RemoteEmployee.objects.create(extension_id='500', name='Ravi Kumar')
        hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=hr, defaults={'sections_restricted': True, 'allowed_sections': ['employees']})
        self.client.force_login(hr)

    def _post(self, url, **body):
        r = self.client.post(url, json.dumps(body), content_type='application/json')
        # Standing rule (bhoopal, 13 Dec 2026): it waits for a second person.
        from attendance import services_held_changes as held
        checker = User.objects.get_or_create(username='status_checker', defaults={
            'is_superuser': True, 'is_staff': True})[0]
        for c in held.pending():
            held.decide(c, checker, True)
        return r

    def test_deactivate_keeps_the_record_and_audits_the_reason(self):
        r = self._post('/employees/deactivate/', id=self.emp.id, type='inhouse',
                       last_working_day='2026-12-31', reason='resigned')
        self.assertEqual(r.status_code, 200, r.content)
        self.emp.refresh_from_db()
        self.assertFalse(self.emp.is_active)
        self.assertEqual(self.emp.leaving_date, datetime.date(2026, 12, 31))
        self.assertEqual(self.emp.employment_status, 'relieved')
        log = AuditLog.objects.get(action=AuditLog.ACTION_TRANSITION, object_id=str(self.emp.id))
        self.assertIn('Resigned', log.note)
        self.assertEqual(log.actor, 'status_checker')
        self.assertEqual(log.changes['asked_by'], [None, 'hr'])

    def test_remote_employee_can_be_deactivated(self):
        r = self._post('/employees/deactivate/', id=self.remote.id, type='remote',
                       last_working_day='2026-12-15', reason='contract_ended')
        self.assertEqual(r.status_code, 200, r.content)
        self.remote.refresh_from_db()
        self.assertFalse(self.remote.is_active)

    def test_reason_and_date_are_required(self):
        self.assertEqual(self._post('/employees/deactivate/', id=self.emp.id, type='inhouse',
                                    last_working_day='2026-12-31', reason='').status_code, 400)
        self.assertEqual(self._post('/employees/deactivate/', id=self.emp.id, type='inhouse',
                                    reason='resigned').status_code, 400)
        self.assertEqual(self._post('/employees/deactivate/', id=self.emp.id, type='inhouse',
                                    last_working_day='2024-01-01', reason='resigned').status_code, 400)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.is_active)

    def test_absence_report_needs_its_reference(self):
        r = self._post('/employees/deactivate/', id=self.emp.id, type='inhouse',
                       last_working_day='2026-12-31', reason='absence_reported')
        self.assertEqual(r.status_code, 400)

    def test_reactivate_undoes_it(self):
        self._post('/employees/deactivate/', id=self.emp.id, type='inhouse',
                   last_working_day='2026-12-31', reason='resigned')
        r = self._post('/employees/reactivate/', id=self.emp.id, type='inhouse')
        self.assertEqual(r.status_code, 200, r.content)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.is_active)
        self.assertIsNone(self.emp.leaving_date)
        self.assertEqual(self.emp.employment_status, 'active')
