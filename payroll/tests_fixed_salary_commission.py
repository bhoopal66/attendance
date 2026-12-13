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


class CommissionScheduleTests(TestCase):
    """Management sets when commission starts and stops and at what share of
    the sales rate, on the pay terms (bhoopal, 13 Dec 2026)."""

    def setUp(self):
        self.bank = Bank.objects.create(name='NBF', per_account_charge=Decimal('150'))
        self.e = Employee.objects.create(
            person_id='51', name='Ops', department='Admin', designation='Operations Executive',
            salary=Decimal('5000'), currency='AED', payroll_type='attendance',
            salary_cycle_start_day=1, joining_date=datetime.date(2025, 1, 1), is_active=True)
        for y, m in ((2026, 12), (2027, 1), (2027, 2), (2027, 3)):
            BankSubmission.objects.create(employee=self.e, bank=self.bank, year=y, month=m,
                                          submission_count=2)

    def _terms(self, **kw):
        from payroll.models import PayTerms
        data = dict(employee=self.e, effective_year=2026, effective_month=12, region='uae',
                    pay_type='fixed', regular_salary=Decimal('5000'), reason='x',
                    requested_by='boss', status='approved')
        data.update(kw)
        return PayTerms.objects.create(**data)

    def _commission(self, y, m):
        return calculate_employee_payroll(self.e, 'inhouse', y, m)['commission']

    def test_start_and_stop_months(self):
        self._terms(commission_from_year=2027, commission_from_month=1,
                    commission_until_year=2027, commission_until_month=2)
        self.assertEqual([self._commission(2026, 12), self._commission(2027, 1),
                          self._commission(2027, 2), self._commission(2027, 3)],
                         [0.0, 300.0, 300.0, 0.0])

    def test_percentage_of_the_sales_rate(self):
        self._terms(commission_percent=Decimal('50'))
        self.assertEqual(self._commission(2027, 1), 150.0)

    def test_fixed_salary_payslip_figure_follows_the_percentage(self):
        self.e.department, self.e.is_fixed_salary = 'Sales', True
        self.e.save()
        self._terms(commission_percent=Decimal('50'))
        row = calculate_employee_payroll(self.e, 'inhouse', 2027, 1)
        self.assertEqual((row['fixed_commission_amount'], row['commission_earned']), (150.0, 300.0))

    def test_card_checks_months(self):
        from django.contrib.auth.models import User
        from payroll.services_pay_terms import request_change
        boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        today = datetime.date.today()
        base = dict(region='uae', pay_type='fixed', regular_salary='5000', reason='ops commission',
                    effective_year=today.year, effective_month=today.month)
        t, _ = request_change(self.e, dict(base, commission_from='2027-04', commission_until='2027-09',
                                           commission_percent='75'), boss)
        self.assertEqual((t.commission_from_month, t.commission_until_month, t.commission_percent),
                         (4, 9, Decimal('75.00')))
        with self.assertRaises(ValueError):
            request_change(self.e, dict(base, commission_from='2027-09', commission_until='2027-04'), boss)
