"""The Selected Employees bulk pay-cycle change (12 Dec 2026) is retired
(bhoopal, 13 Dec 2026: one place per input): a person's pay cycle is set by
approving their Pay terms. The endpoint refuses and writes nothing.
"""
import datetime
import json

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee, RemoteEmployee, SalaryCycleHistory
from attendance.services_salary_cycle import get_employee_pay_period

URL = '/payroll/api/pay-cycle-bulk/'


class PayCycleBulkTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.client = Client()
        self.client.force_login(self.user)
        self.a = Employee.objects.create(person_id='701', name='Alpha', department='Admin',
                                         salary_cycle_start_day=21)
        self.b = Employee.objects.create(person_id='702', name='Bravo', department='Sales',
                                         salary_cycle_start_day=21)
        self.r = RemoteEmployee.objects.create(extension_id='9701', name='Remo', department='Sales',
                                               salary_cycle_start_day=21)
        self.c = Employee.objects.create(person_id='703', name='Charlie', department='Admin',
                                         salary_cycle_start_day=1)

    def _post(self, body):
        return self.client.post(URL, json.dumps(body), content_type='application/json')

    def _body(self, people, **kw):
        body = {'people': people, 'cycle_start_day': 1, 'effective_date': '2027-01-01',
                'note': 'Move to calendar month'}
        body.update(kw)
        return body

    def test_bulk_change_is_refused(self):
        res = self._post(self._body([{'type': 'inhouse', 'id': self.a.id},
                                     {'type': 'remote', 'id': self.r.id}]))
        self.assertEqual(res.status_code, 400, res.content)
        self.assertIn('Pay terms', res.json()['error'])
        self.assertFalse(SalaryCycleHistory.objects.exists())
        self.assertEqual(get_employee_pay_period(self.a, 2027, 2)[:2],
                         (datetime.date(2027, 1, 21), datetime.date(2027, 2, 20)))

    def test_page_no_longer_offers_selected_tab(self):
        res = self.client.get('/payroll/pay-cycle/')
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'Selected Employees <span')

    def test_user_without_payroll_section_refused(self):
        from attendance.models import UserProfile
        u = User.objects.create_superuser('limited', 'l@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=u, defaults={'sections_restricted': True, 'allowed_sections': ['employees']})
        c = Client()
        c.force_login(u)
        res = c.post(URL, json.dumps(self._body([{'type': 'inhouse', 'id': self.a.id}])),
                     content_type='application/json')
        self.assertNotEqual(res.status_code, 200)
        self.assertFalse(SalaryCycleHistory.objects.exists())
