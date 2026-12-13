"""Employee Management popup must not undo a salary changed elsewhere.

On 3 Nov 2026 a profile salary revision (30,000 -> 35,000) was reverted by a
save from an Employee Management popup opened before the revision: the popup
resent the 30,000 it had loaded. update_employee now refuses a salary/currency
write whose loaded value no longer matches the record.
"""
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import RemoteEmployee


class StaleSalaryEditTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.client = Client()
        self.client.force_login(self.user)
        # Revised on the profile to 35,000 after the popup loaded 30,000.
        self.emp = RemoteEmployee.objects.create(
            extension_id='9001', name='Test Remote', salary=Decimal('35000'),
            currency='INR', department='Sales',
        )

    def _post(self, **fields):
        body = {'id': self.emp.id, 'type': 'remote', 'name': 'Test Remote', **fields}
        return self.client.post('/employees/update/', json.dumps(body),
                                content_type='application/json')

    def test_stale_salary_is_refused(self):
        res = self._post(salary='31000', salary_loaded=30000)
        self.assertEqual(res.status_code, 409)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.salary, Decimal('35000'))

    def test_salary_without_loaded_value_is_refused(self):
        res = self._post(salary='30000')
        self.assertEqual(res.status_code, 409)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.salary, Decimal('35000'))

    def test_save_without_salary_leaves_it_alone(self):
        res = self._post(phone='0500000000')
        self.assertEqual(res.status_code, 200)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.salary, Decimal('35000'))
        self.assertEqual(self.emp.phone, '0500000000')

    def test_fresh_salary_change_is_refused(self):
        # Salary is entered on the profile's Salary tab only (decision, 6 Dec
        # 2026): even a fresh change from this popup is refused.
        res = self._post(salary='36000', salary_loaded=35000)
        self.assertEqual(res.status_code, 400)
        self.assertIn('Pay terms card', res.json()['error'])
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.salary, Decimal('35000'))

    def test_stale_currency_is_refused(self):
        res = self._post(currency='AED', currency_loaded='AED')
        self.assertEqual(res.status_code, 409)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.currency, 'INR')
