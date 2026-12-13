"""An employee's own pay cycle day is set on the profile only.

Decision of 6 Dec 2026: the Employees page popup, its add-entry endpoint and
the payroll employee API no longer change it. The profile's Payroll & Bank
card does, and its "Delete" undoes the latest entry for both employee kinds.
"""
import json

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee, RemoteEmployee, SalaryCycleHistory


class CycleProfileOnlyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.client = Client()
        self.client.force_login(self.user)
        self.inhouse = Employee.objects.create(
            person_id='601', name='In House', department='Admin', salary_cycle_start_day=21,
        )
        self.remote = RemoteEmployee.objects.create(
            extension_id='9601', name='Remote One', department='Sales', salary_cycle_start_day=21,
        )

    def _post(self, url, body):
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def test_popup_save_refuses_cycle_change(self):
        res = self._post('/employees/update/', {
            'id': self.inhouse.id, 'type': 'inhouse', 'name': 'In House',
            'salary_cycle_start_day': 1, 'salary_cycle_effective_date': '2026-12-01',
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn('profile', res.json()['error'])
        self.assertFalse(SalaryCycleHistory.objects.exists())

    def test_popup_save_accepts_unchanged_cycle(self):
        res = self._post('/employees/update/', {
            'id': self.remote.id, 'type': 'remote', 'name': 'Remote One',
            'phone': '0502222222', 'salary_cycle_start_day': 21,
        })
        self.assertEqual(res.status_code, 200)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.phone, '0502222222')
        self.assertFalse(SalaryCycleHistory.objects.exists())

    def test_linked_save_refuses_cycle_change(self):
        res = self._post('/employees/update/', {
            'id': self.inhouse.id, 'type': 'linked', 'linked_remote_id': self.remote.id,
            'name': 'In House', 'salary_cycle_start_day': 1,
        })
        self.assertEqual(res.status_code, 400)
        self.assertFalse(SalaryCycleHistory.objects.exists())

    def test_popup_add_entry_endpoint_is_retired(self):
        res = self._post(f'/employees/remote/{self.remote.id}/salary-cycle/add/',
                         {'cycle_start_day': 1, 'effective_date': '2026-12-01'})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(SalaryCycleHistory.objects.exists())

    def test_payroll_endpoints_refuse_cycle_change(self):
        res = self._post(f'/payroll/api/employee/inhouse/{self.inhouse.id}/update/',
                         {'salary_cycle_start_day': 1})
        self.assertEqual(res.status_code, 400)
        res = self._post(f'/payroll/api/employee/inhouse/{self.inhouse.id}/salary-cycle/add/',
                         {'cycle_start_day': 1, 'effective_date': '2026-12-01'})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(SalaryCycleHistory.objects.exists())

    def test_profile_no_longer_sets_cycle(self):
        # Spec change, 13 Dec 2026 (bhoopal): the pay cycle is set by
        # approving Pay terms (payroll.tests_pay_terms PayTermsSetCycleTests).
        url = f'/employees/remote/{self.remote.extension_id}/profile/?section=bank'
        res = self.client.post(url, {'salary_cycle_start_day': '1', 'salary_cycle_effective_date': '2026-12-01',
                                     'salary_cycle_note': 'moved to calendar month'})
        self.assertFalse(res.json().get('ok'), res.content[:300])
        self.assertFalse(SalaryCycleHistory.objects.filter(remote_employee=self.remote).exists())
        res = self.client.post(url, {'salary_cycle_start_day': str(self.remote.salary_cycle_start_day),
                                     'bank_name': ''})
        self.assertTrue(res.json().get('ok'), res.content[:300])
