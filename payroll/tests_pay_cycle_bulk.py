"""Change the pay cycle for a chosen set of employees at once (bhoopal, 12 Dec 2026).

Payroll > Pay Cycle > Selected Employees. Each chosen person gets their own
dated, audited entry (the same entry the profile writes), so it shows on
their profile timeline; people already on that day are skipped.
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

    def test_changes_chosen_people_only(self):
        res = self._post(self._body([{'type': 'inhouse', 'id': self.a.id},
                                     {'type': 'remote', 'id': self.r.id}]))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['changed'], 2)
        self.assertTrue(SalaryCycleHistory.objects.filter(employee=self.a, cycle_start_day=1,
                                                          effective_date=datetime.date(2027, 1, 1)).exists())
        self.assertTrue(SalaryCycleHistory.objects.filter(remote_employee=self.r, cycle_start_day=1).exists())
        self.assertFalse(SalaryCycleHistory.objects.filter(employee=self.b).exists())
        row = SalaryCycleHistory.objects.get(employee=self.a)
        self.assertIn('Move to calendar month', row.note)
        # Feb 2027 is now a calendar month for Alpha, still 21st–20th for Bravo.
        self.assertEqual(get_employee_pay_period(self.a, 2027, 2)[:2],
                         (datetime.date(2027, 2, 1), datetime.date(2027, 2, 28)))
        self.assertEqual(get_employee_pay_period(self.b, 2027, 2)[:2],
                         (datetime.date(2027, 1, 21), datetime.date(2027, 2, 20)))

    def test_people_already_on_that_day_are_skipped(self):
        res = self._post(self._body([{'type': 'inhouse', 'id': self.c.id},
                                     {'type': 'inhouse', 'id': self.a.id}]))
        data = res.json()
        self.assertEqual((data['changed'], data['skipped']), (1, 1))
        self.assertEqual(data['skipped_names'], ['Charlie'])
        self.assertFalse(SalaryCycleHistory.objects.filter(employee=self.c).exists())

    def test_reason_is_required(self):
        res = self._post(self._body([{'type': 'inhouse', 'id': self.a.id}], note='  '))
        self.assertEqual(res.status_code, 400)
        self.assertFalse(SalaryCycleHistory.objects.exists())

    def test_empty_list_refused(self):
        self.assertEqual(self._post(self._body([])).status_code, 400)

    def test_bad_day_rolls_back_whole_batch(self):
        res = self._post(self._body([{'type': 'inhouse', 'id': self.a.id},
                                     {'type': 'inhouse', 'id': self.b.id}], cycle_start_day=40))
        self.assertEqual(res.status_code, 400)
        self.assertFalse(SalaryCycleHistory.objects.exists())

    def test_page_shows_selected_tab(self):
        res = self.client.get('/payroll/pay-cycle/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Selected Employees')
        self.assertContains(res, 'Remo')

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
