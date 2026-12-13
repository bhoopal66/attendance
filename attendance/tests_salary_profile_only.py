"""Salary is entered on the employee's profile, Salary tab, only.

Decision of 6 Dec 2026: the Employees page popup and the payroll employee API
must not change salary, so every change goes through the profile, which
creates a SalaryStructure revision and a history entry.
"""
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee, RemoteEmployee, SalaryStructure


class SalaryProfileOnlyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.client = Client()
        self.client.force_login(self.user)
        self.inhouse = Employee.objects.create(
            person_id='501', name='In House', salary=Decimal('8000'),
            currency='AED', department='Admin',
        )
        self.remote = RemoteEmployee.objects.create(
            extension_id='9501', name='Remote One', salary=Decimal('30000'),
            currency='INR', department='Sales',
        )

    def _post(self, url, body):
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def test_employees_popup_refuses_inhouse_salary_change(self):
        res = self._post('/employees/update/', {
            'id': self.inhouse.id, 'type': 'inhouse', 'name': 'In House',
            'salary': '9000', 'salary_loaded': 8000,
        })
        self.assertEqual(res.status_code, 400)
        self.inhouse.refresh_from_db()
        self.assertEqual(self.inhouse.salary, Decimal('8000'))
        self.assertFalse(SalaryStructure.objects.filter(employee=self.inhouse).exists())

    def test_employees_popup_accepts_unchanged_salary(self):
        res = self._post('/employees/update/', {
            'id': self.inhouse.id, 'type': 'inhouse', 'name': 'In House',
            'phone': '0501111111', 'salary': '8000.00', 'salary_loaded': 8000,
        })
        self.assertEqual(res.status_code, 200)
        self.inhouse.refresh_from_db()
        self.assertEqual(self.inhouse.phone, '0501111111')
        self.assertEqual(self.inhouse.salary, Decimal('8000'))

    def test_linked_save_refuses_salary_change(self):
        self.inhouse.tcr_id = 'TCR1'
        self.inhouse.save()
        self.remote.tcr_id = 'TCR1'
        self.remote.save()
        res = self._post('/employees/update/', {
            'id': self.inhouse.id, 'type': 'linked', 'linked_remote_id': self.remote.id,
            'name': 'In House', 'tcr_id': 'TCR1',
            'salary': '9500', 'salary_loaded': 8000,
        })
        self.assertEqual(res.status_code, 400)
        self.inhouse.refresh_from_db()
        self.assertEqual(self.inhouse.salary, Decimal('8000'))

    def test_payroll_api_refuses_salary_change(self):
        res = self._post(f'/payroll/api/employee/remote/{self.remote.id}/update/',
                         {'salary': '31000'})
        self.assertEqual(res.status_code, 400)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.salary, Decimal('30000'))

    def test_payroll_api_still_saves_other_fields(self):
        res = self._post(f'/payroll/api/employee/remote/{self.remote.id}/update/',
                         {'salary': '30000', 'payroll_type': 'attendance'})
        # Every field this API wrote now has one home on the profile
        # (designation/visa 6 Dec, payroll type 13 Dec 2026, Pay terms card),
        # so only an unchanged echo goes through.
        self.assertEqual(res.status_code, 200)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.payroll_type, 'attendance')
        self.assertEqual(self.remote.salary, Decimal('30000'))
