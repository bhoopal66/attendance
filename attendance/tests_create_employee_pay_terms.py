"""A new employee's salary and pay type go through Pay terms only
(bhoopal, 13-14 Dec 2026)."""
import json

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import Employee


class CreateEmployeePayTermsTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('hr', 'h@x.test', 'pw'))

    def _create(self, **extra):
        body = {'name': 'Zara', 'department': 'Admin', 'tcr_id': 'TCR1000999', **extra}
        return self.client.post('/employees/create/', data=json.dumps(body),
                                content_type='application/json')

    def test_salary_or_pay_type_is_refused(self):
        for extra in ({'salary': '4000'}, {'currency': 'INR'},
                      {'payroll_type': 'performance'}, {'is_fixed_salary': True}):
            r = self._create(**extra)
            self.assertEqual(r.status_code, 400, extra)
            self.assertIn('Pay terms', r.json()['error'])
        self.assertFalse(Employee.objects.exists())

    def test_plain_create_works_with_default_echoes(self):
        r = self._create(currency='AED', payroll_type='attendance')
        self.assertTrue(r.json()['success'], r.content)
        e = Employee.objects.get()
        self.assertIsNone(e.salary)
        self.assertFalse(e.is_fixed_salary)
