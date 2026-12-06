"""Salary advances are entered on Payroll -> Deductions only.

Decision of 6 Dec 2026: the profile's Add Recoverable form no longer offers
or accepts "Salary Advance"; the profile lists the employee's Advance
deduction entries read-only instead.
"""
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee, Recoverable, RemoteEmployee
from payroll.models import DeductionEntry


class AdvanceDeductionsOnlyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.client = Client()
        self.client.force_login(self.user)
        self.emp = Employee.objects.create(person_id='701', name='In House', department='Admin')
        self.remote = RemoteEmployee.objects.create(extension_id='9701', name='Remote', department='Sales')

    def _add_rec(self, rtype):
        return self.client.post('/employees/701/profile/?section=recoverable', {
            'recoverable_type': rtype, 'description': 'x', 'total_amount': '500',
            'currency': 'AED', 'monthly_recovery': '100',
            'recovery_start_year': '2026', 'recovery_start_month': '12',
        })

    def test_profile_refuses_salary_advance(self):
        res = self._add_rec('advance')
        self.assertEqual(res.status_code, 400)
        self.assertIn('Deductions', res.json()['error'])
        self.assertFalse(Recoverable.objects.exists())

    def test_profile_still_adds_other_recoverables(self):
        res = self._add_rec('visa_cost')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(Recoverable.objects.filter(employee=self.emp, recoverable_type='visa_cost').exists())

    def test_form_does_not_offer_advance(self):
        res = self.client.get('/employees/701/profile/')
        self.assertEqual(res.status_code, 200)
        self.assertNotIn(b'<option value="advance">', res.content)

    def test_profile_lists_advances_read_only(self):
        DeductionEntry.objects.create(
            remote_employee=self.remote, category='advance', total_amount=Decimal('900'),
            currency='INR', split_months=3, start_year=2026, start_month=11, note='Diwali advance',
        )
        res = self.client.get('/employees/remote/9701/profile/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Diwali advance')
        self.assertContains(res, '300.00')
        # Not shown on someone else's profile.
        self.assertNotContains(self.client.get('/employees/701/profile/'), 'Diwali advance')
