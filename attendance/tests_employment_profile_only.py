"""Department, designation and visa provider are changed on the profile only.

Decision of 6 Dec 2026: the Employees popup, its bulk update and the payroll
employee API refuse changes to them; the profile's Employment card changes
them and writes an EmploymentHistory row for each (visa provider included).
"""
import json

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee, EmploymentHistory, RemoteEmployee


class EmploymentProfileOnlyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.client = Client()
        self.client.force_login(self.user)
        self.emp = Employee.objects.create(person_id='801', name='In House', department='Admin',
                                           designation='Clerk', visa_provider='Jumbo')
        self.remote = RemoteEmployee.objects.create(extension_id='9801', name='Remote', department='Sales')

    def _post(self, url, body):
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def test_popup_refuses_each_field(self):
        for field, value in (('department', 'Sales'), ('designation', 'Manager'), ('visa_provider', 'Taamul')):
            res = self._post('/employees/update/', {
                'id': self.emp.id, 'type': 'inhouse', 'name': 'In House', field: value})
            self.assertEqual(res.status_code, 400, field)
        self.emp.refresh_from_db()
        self.assertEqual((self.emp.department, self.emp.designation, self.emp.visa_provider),
                         ('Admin', 'Clerk', 'Jumbo'))

    def test_popup_accepts_unchanged_echo(self):
        res = self._post('/employees/update/', {
            'id': self.emp.id, 'type': 'inhouse', 'name': 'In House', 'phone': '0503333333',
            'department': 'Admin', 'designation': 'Clerk', 'visa_provider': 'Jumbo'})
        self.assertEqual(res.status_code, 200)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.phone, '0503333333')

    def test_popup_blank_echo_matches_none(self):
        res = self._post('/employees/update/', {
            'id': self.remote.id, 'type': 'remote', 'name': 'Remote',
            'department': 'Sales', 'designation': None, 'visa_provider': ''})
        self.assertEqual(res.status_code, 200)

    def test_bulk_department_refused(self):
        res = self._post('/employees/bulk-update/', {
            'employees': [{'id': self.emp.id, 'type': 'inhouse'}], 'updates': {'department': 'Sales'}})
        self.assertEqual(res.status_code, 400)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.department, 'Admin')

    def test_payroll_api_refuses(self):
        res = self._post(f'/payroll/api/employee/remote/{self.remote.id}/update/', {'department': 'Admin'})
        self.assertEqual(res.status_code, 400)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.department, 'Sales')

    def test_profile_changes_and_records_history(self):
        res = self.client.post('/employees/801/profile/?section=employment', {
            'employment_status': 'active', 'designation': 'Senior Clerk', 'department': 'Admin',
            'visa_provider': 'Taamul', 'history_reason': 'promotion'})
        self.assertEqual(res.status_code, 200, res.content[:200])
        # Standing rule (13 Dec 2026): a second person approves.
        from attendance.helpers_for_tests import second_person_approves
        self.emp.refresh_from_db()
        self.assertNotEqual(self.emp.visa_provider, 'Taamul')
        second_person_approves()
        self.emp.refresh_from_db()
        self.assertEqual((self.emp.designation, self.emp.visa_provider), ('Senior Clerk', 'Taamul'))
        types = set(EmploymentHistory.objects.filter(employee=self.emp).values_list('change_type', flat=True))
        self.assertEqual(types, {'designation', 'visa_provider'})

    def test_profile_refuses_unknown_department(self):
        res = self.client.post('/employees/801/profile/?section=employment', {
            'employment_status': 'active', 'department': 'HR'})
        self.assertEqual(res.status_code, 400)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.department, 'Admin')
