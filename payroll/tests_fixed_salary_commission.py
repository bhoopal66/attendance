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


class CommissionEligibleTests(TestCase):
    """Commission is paid only to someone eligible (bhoopal, 13 Dec 2026):
    sales operations coordinators and analysts are not, until their pay
    terms switch it on."""

    def setUp(self):
        from attendance.models import RemoteEmployee
        self.bank = Bank.objects.create(name='NBF', per_account_charge=Decimal('150'))
        self.r = RemoteEmployee.objects.create(
            extension_id='31', name='Coord', department='Sales', designation='Sales Coordinator',
            salary=Decimal('2000'), currency='AED', is_fixed_salary=True,
            salary_cycle_start_day=1, joining_date=datetime.date(2025, 1, 1), is_active=True)
        BankSubmission.objects.create(remote_employee=self.r, bank=self.bank, year=2026, month=12,
                                      submission_count=2)

    def _terms(self, eligible):
        from payroll.models import PayTerms
        PayTerms.objects.create(remote_employee=self.r, effective_year=2026, effective_month=12,
                                region='outside_uae', pay_type='fixed', regular_salary=Decimal('2000'),
                                commission_eligible=eligible, reason='x', requested_by='boss',
                                status='approved')

    def test_coordinator_has_no_commission_by_default(self):
        row = calculate_employee_payroll(self.r, 'remote', 2026, 12)
        self.assertFalse(row['fixed_commission_paid'])
        self.assertEqual(row['commission_earned'], 300.0)

    def test_switched_on_coordinator_is_paid_on_a_sale(self):
        without = calculate_employee_payroll(self.r, 'remote', 2026, 12)['net_payroll']
        self._terms(True)
        row = calculate_employee_payroll(self.r, 'remote', 2026, 12)
        self.assertTrue(row['fixed_commission_paid'])
        self.assertAlmostEqual(row['net_payroll'] - without, 300.0, places=2)

    def test_switched_off_salesperson_is_not_paid(self):
        self.r.designation = 'Telesales'
        self.r.save()
        self.assertTrue(calculate_employee_payroll(self.r, 'remote', 2026, 12)['fixed_commission_paid'])
        self._terms(False)
        self.assertFalse(calculate_employee_payroll(self.r, 'remote', 2026, 12)['fixed_commission_paid'])

    def test_inhouse_admin_analyst_commission_stops_from_december(self):
        e = Employee.objects.create(
            person_id='41', name='Ana', department='Admin', designation='Data Analyst',
            salary=Decimal('5000'), currency='AED', payroll_type='attendance',
            salary_cycle_start_day=1, joining_date=datetime.date(2025, 1, 1), is_active=True)
        for m in (11, 12):
            BankSubmission.objects.create(employee=e, bank=self.bank, year=2026, month=m,
                                          submission_count=1)
        self.assertEqual(calculate_employee_payroll(e, 'inhouse', 2026, 11)['commission'], 150.0)
        self.assertEqual(calculate_employee_payroll(e, 'inhouse', 2026, 12)['commission'], 0.0)
