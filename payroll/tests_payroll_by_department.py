"""Org department and country of work: reported by department, never change pay."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import Department, Employee, RemoteEmployee
from payroll.services_payroll_by_department import (
    BOTH, FIXED, VARIABLE, pay_type, payroll_by_department,
)
from payroll.services_payroll_engine import SECTION_ADMIN_INHOUSE, SECTION_SALES_PERF, build_all_sections


def _totals(sections):
    return {s: [(r['employee'].pk, str(r.get('net_payroll'))) for r in rows] for s, rows in sections.items()}


class PayTypeTests(TestCase):
    def test_pay_type_from_section_and_row(self):
        self.assertEqual(pay_type(SECTION_SALES_PERF, {'salary': 0, 'commission': 5}), VARIABLE)
        self.assertEqual(pay_type(SECTION_SALES_PERF, {'salary': 3000}), BOTH)
        self.assertEqual(pay_type(SECTION_ADMIN_INHOUSE, {'salary': 6000, 'commission': 0}), FIXED)
        self.assertEqual(pay_type(SECTION_ADMIN_INHOUSE, {'salary': 6000, 'commission': 200}), BOTH)


class ByDepartmentTests(TestCase):
    def setUp(self):
        self.hr = Department.objects.get(name='HR')            # seeded by migration 0079
        self.it = Department.objects.get(name='IT')
        j = datetime.date(2025, 1, 1)
        self.a = Employee.objects.create(person_id='1', name='Aisha', department='Admin',
                                         salary=Decimal('6000'), joining_date=j)
        self.b = Employee.objects.create(person_id='2', name='Bilal', department='Admin',
                                         salary=Decimal('7000'), joining_date=j)
        self.r = RemoteEmployee.objects.create(extension_id='500', name='Ravi', department='Sales',
                                               currency='INR', joining_date=j)

    def test_seeded_departments_exist(self):
        names = set(Department.objects.values_list('name', flat=True))
        self.assertTrue({'HR', 'Accounting', 'Admin', 'IT', 'Operations', 'Sales', 'Marketing'} <= names)

    def test_setting_org_fields_moves_no_payroll_figure(self):
        before = _totals(build_all_sections(2026, 11))
        self.assertGreaterEqual(sum(len(v) for v in before.values()), 3)
        self.a.org_department = self.hr; self.a.country_of_work = 'AE'; self.a.save()
        self.r.org_department = self.it; self.r.country_of_work = 'IN'; self.r.save()
        self.assertEqual(before, _totals(build_all_sections(2026, 11)))

    def test_grouping_and_filters(self):
        self.a.org_department = self.hr; self.a.country_of_work = 'AE'; self.a.save()
        self.b.country_of_work = 'AE'; self.b.save()
        data = payroll_by_department(2026, 11)
        by = {d['name']: d for d in data['departments']}
        self.assertEqual(by['HR']['headcount'], 1)
        self.assertEqual(by['Marketing']['headcount'], 0)          # empty departments still shown
        self.assertEqual(by['No org department']['headcount'], 2)
        self.assertEqual(data['departments'][-1]['name'], 'No org department')
        self.assertEqual(data['total']['headcount'], 3)

        india = payroll_by_department(2026, 11, country='')       # '' = not recorded
        self.assertEqual(india['total']['headcount'], 1)
        uae = payroll_by_department(2026, 11, country='AE')
        self.assertEqual(uae['total']['headcount'], 2)

    def test_page_and_bulk_update(self):
        self.client.force_login(User.objects.create_superuser('root', 'r@x.com', 'pw'))
        self.assertEqual(self.client.get('/payroll/by-department/?month=11&year=2026').status_code, 200)
        r = self.client.post('/employees/bulk-update/', json.dumps({
            'employees': [{'id': self.a.id, 'type': 'inhouse'}, {'id': self.r.id, 'type': 'remote'}],
            'updates': {'org_department': self.it.id}}), content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        self.r.refresh_from_db(); self.a.refresh_from_db()
        self.assertEqual((self.a.org_department, self.r.org_department), (self.it, self.it))
        r = self.client.post('/employees/bulk-update/', json.dumps({
            'employees': [{'id': self.a.id, 'type': 'inhouse'}],
            'updates': {'country_of_work': 'XX'}}), content_type='application/json')
        self.assertEqual(r.status_code, 400)
