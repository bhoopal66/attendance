"""Collapsible column groups on the Payroll tab (bhoopal, 12 Dec 2026).

Groups fold in the browser only: every column must still be in the page, and
each table must mark its groups so the dashboard script can fold them.
"""
import datetime
import re

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee, RemoteEmployee


class ColumnGroupTests(TestCase):
    def setUp(self):
        u = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.c = Client()
        self.c.force_login(u)
        j = datetime.date(2025, 1, 1)
        Employee.objects.create(person_id='1', name='A', department='Admin', salary=9000,
                                currency='AED', salary_cycle_start_day=1, joining_date=j)
        RemoteEmployee.objects.create(extension_id='9', name='R', department='Sales', salary=4000,
                                      currency='AED', is_fixed_salary=True,
                                      salary_cycle_start_day=1, joining_date=j)
        self.html = self.c.get('/payroll/?year=2026&month=11').content.decode()

    def _table(self, table_id):
        m = re.search(r'<table id="%s".*?</thead>' % table_id, self.html, re.S)
        self.assertIsNotNone(m, table_id)
        return m.group(0)

    def test_each_table_marks_its_groups(self):
        expected = {
            'finalTable': {'net': 'keep', 'ded': 'keep', 'add': 'keep', 'leave': 'sum'},
            'adminInhouseTable': {'gross': 'keep', 'att': 'keep', 'adj': 'sum'},
            'adminRemoteTable': {'gross': 'keep', 'att': 'keep', 'adj': 'sum'},
            'salesFixedInhouseTable': {'gross': 'keep', 'att': 'keep', 'earn': 'sum'},
            'salesFixedRemoteTable': {'gross': 'keep', 'att': 'keep', 'earn': 'sum'},
            'salesPerfRemoteTable': {'gross': 'keep', 'att': 'list', 'banks': 'sum'},
            'salesPerfInhouseTable': {'gross': 'keep', 'banks': 'sum', 'earn': 'sum'},
        }
        for tid, groups in expected.items():
            head = self._table(tid)
            found = dict(re.findall(r'data-cg="(\w+)" data-cg-mode="(\w+)"', head))
            self.assertEqual(found, groups, tid)

    def test_reductions_are_subtracted_in_the_summary(self):
        for tid in ('adminInhouseTable', 'adminRemoteTable', 'salesFixedInhouseTable'):
            self.assertIn('data-cg-sign="-1">Reductions<', self._table(tid), tid)

    def test_no_column_is_removed(self):
        """Grouping hides nothing server-side: the kept columns are all still rendered."""
        final = self._table('finalTable')
        for col in ('>Approved Leave<', '>Annual Leave<', '>Advance<', '>Carryover<',
                    '>Date Paid<', '>Method<', 'Net Salary (INR/NPR)'):
            self.assertIn(col, final, col)
        admin = self._table('adminInhouseTable')
        for col in ('>Incentives<', 'Reductions<', '>Commission<', 'Net (INR/NPR)<'):
            self.assertIn(col, admin, col)

    def test_script_folds_groups(self):
        self.assertIn('(function cgInit()', self.html)
        self.assertIn('Open all groups', self.html)
