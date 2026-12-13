"""A fixed-salary Sales person who makes a sale is paid that month's
commission on top of the salary, worked out as for salespeople (bhoopal,
13 Dec 2026), from December 2026. Earlier months keep the old rule: the
counts were record-only."""
import datetime
from decimal import Decimal

from django.test import TestCase

from attendance.models import Employee
from payroll.models import Bank, BankSubmission
from payroll.services_payroll_engine import calculate_employee_payroll


class FixedSalaryCommissionTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='NBF', per_account_charge=Decimal('150'))
        self.e = Employee.objects.create(
            person_id='8', name='Seller', department='Sales', salary=Decimal('3000'),
            currency='AED', is_fixed_salary=True, payroll_type='attendance',
            salary_cycle_start_day=1, joining_date=datetime.date(2025, 1, 1), is_active=True)

    def _row(self, year, month, accounts):
        BankSubmission.objects.update_or_create(
            employee=self.e, bank=self.bank, year=year, month=month,
            defaults={'submission_count': accounts})
        return calculate_employee_payroll(self.e, 'inhouse', year, month)

    def test_sale_in_december_adds_commission_to_pay(self):
        without = calculate_employee_payroll(self.e, 'inhouse', 2026, 12)['net_payroll']
        row = self._row(2026, 12, 2)
        self.assertEqual(row['commission'], 300.0)
        self.assertTrue(row['fixed_commission_paid'])
        self.assertAlmostEqual(row['net_payroll'] - without, 300.0, places=2)

    def test_months_before_december_keep_counts_record_only(self):
        without = calculate_employee_payroll(self.e, 'inhouse', 2026, 11)['net_payroll']
        row = self._row(2026, 11, 2)
        self.assertFalse(row['fixed_commission_paid'])
        self.assertAlmostEqual(row['net_payroll'], without, places=2)
