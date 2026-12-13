"""December 2026 payroll end to end on dummy data (bhoopal, 13 Dec 2026).

One roster with UAE fixed and variable staff (MOHRE floor), a fixed-salary
salesperson who made a sale, remote sales staff in INR, a sales coordinator
with no commission, an operations person on 50% commission, and someone
outside the UAE whose deductions exceed their pay. December is computed on
the dashboard, sealed at approval and marked paid; January then recovers what
December carried.
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee, RemoteEmployee
from payroll.models import (Bank, BankSubmission, DeductionCarryover, DeductionEntry, ExchangeRate,
                            PaidSalaryRecord, PayrollRun, PayTerms)
from payroll.services_payroll_engine import calculate_employee_payroll
from payroll.services_run_workflow import compute_seal

JOINED = datetime.date(2025, 1, 1)


def _terms(person, region, pay_type, **kw):
    fk = {'employee': person} if isinstance(person, Employee) else {'remote_employee': person}
    return PayTerms.objects.create(
        effective_year=2026, effective_month=12, region=region, pay_type=pay_type,
        regular_salary=person.salary or Decimal('0'), currency=person.currency, reason='setup',
        requested_by='boss', decided_by='boss', status=PayTerms.STATUS_APPROVED, **fk, **kw)


class DecemberPayrollEndToEnd(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.c = Client()
        self.c.force_login(self.user)
        self.nbf = Bank.objects.create(name='NBF', per_account_charge=Decimal('150'),
                                       inr_per_account_charge=Decimal('2000'))
        ExchangeRate.objects.create(currency='INR', year=2026, month=12, rate=Decimal('22.5'))
        ExchangeRate.objects.create(currency='INR', year=2027, month=1, rate=Decimal('22.5'))

        def inhouse(pid, name, dept, salary, **kw):
            return Employee.objects.create(
                person_id=pid, name=name, department=dept, salary=Decimal(salary), currency='AED',
                salary_cycle_start_day=1, joining_date=JOINED, is_active=True, **kw)

        # UAE fixed, MOHRE 4,000, a 2,500 advance comes off in December.
        self.fixed_uae = inhouse('1', 'Fixed UAE', 'Admin', '6000', payroll_type='performance')
        _terms(self.fixed_uae, 'uae', 'fixed', mohre_salary=Decimal('4000'))
        DeductionEntry.objects.create(employee=self.fixed_uae, category='advance',
                                      total_amount=Decimal('2500'), start_year=2026, start_month=12)
        # UAE variable: earned 2,500 in December against a 4,000 MOHRE salary.
        self.variable_uae = inhouse('2', 'Variable UAE', 'Admin', '2500', payroll_type='performance')
        _terms(self.variable_uae, 'uae', 'variable', mohre_salary=Decimal('4000'))
        # Fixed-salary salesperson with 2 accounts: commission on top.
        self.sales_fixed = inhouse('3', 'Sales Fixed', 'Sales', '3000', is_fixed_salary=True,
                                   payroll_type='attendance')
        _terms(self.sales_fixed, 'uae', 'fixed')
        # Operations on 50% of the sales rate.
        self.ops = inhouse('4', 'Ops Exec', 'Admin', '5000', payroll_type='performance',
                           designation='Operations Executive')
        _terms(self.ops, 'uae', 'fixed', commission_percent=Decimal('50'))
        # Outside the UAE, deductions above pay: nothing paid, rest carried.
        self.outside = inhouse('5', 'Outside', 'Admin', '1000', payroll_type='performance')
        _terms(self.outside, 'outside_uae', 'fixed')
        DeductionEntry.objects.create(employee=self.outside, category='advance',
                                      total_amount=Decimal('1500'), start_year=2026, start_month=12)

        def remote(ext, name, designation):
            return RemoteEmployee.objects.create(
                extension_id=ext, name=name, department='Sales', designation=designation,
                salary=Decimal('30000'), currency='INR', is_fixed_salary=True,
                salary_cycle_start_day=1, joining_date=JOINED, is_active=True)

        self.remote_sales = remote('31', 'Remote Telesales', 'Telesales')
        _terms(self.remote_sales, 'outside_uae', 'fixed')
        self.coordinator = remote('32', 'Remote Coordinator', 'Sales Coordinator')

        for person, n in ((self.sales_fixed, 2), (self.ops, 2), (self.remote_sales, 2),
                          (self.coordinator, 1)):
            fk = {'employee': person} if isinstance(person, Employee) else {'remote_employee': person}
            BankSubmission.objects.create(bank=self.nbf, year=2026, month=12,
                                          submission_count=n, **fk)

    # --- helpers -----------------------------------------------------------
    def _rows(self, year, month):
        r = self.c.get(f'/payroll/?year={year}&month={month}')
        self.assertEqual(r.status_code, 200)
        return {(row['employee_type'], row['employee'].id): row for row in r.context['final_rows']}

    @staticmethod
    def _key(person):
        return ('inhouse' if isinstance(person, Employee) else 'remote', person.id)

    def _carry(self, person, month, year=2026):
        fk = {'employee': person} if isinstance(person, Employee) else {'remote_employee': person}
        co = DeductionCarryover.objects.filter(from_year=year, from_month=month, **fk).first()
        return (float(co.overflow_amount), co.kind) if co else None

    def _pay_all(self, year, month, people):
        figures, skipped = compute_seal(year, month)
        self.assertEqual(skipped, [])
        PayrollRun.objects.update_or_create(year=year, month=month, defaults={
            'status': PayrollRun.STATUS_APPROVED, 'sealed_figures': figures})
        r = self.c.post('/payroll/api/mark-paid/', json.dumps({
            'year': year, 'month': month, 'payment_method': 'wps', 'payment_reference': 'SIF-DEC',
            'employees': [{'id': p.id, 'type': self._key(p)[0]} for p in people]}),
            content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json().get('skipped', []), [], r.content)
        return figures

    # --- the run -------------------------------------------------------------
    def test_december_then_january(self):
        people = [self.fixed_uae, self.variable_uae, self.sales_fixed, self.ops, self.outside,
                  self.remote_sales, self.coordinator]
        dec = self._rows(2026, 12)
        final = {p.name: dec[self._key(p)]['final_salary'] for p in people}

        # MOHRE floor: 6,000 - 2,500 = 3,500 -> 4,000, carry 500.
        self.assertEqual(final['Fixed UAE'], 4000.0)
        self.assertEqual(self._carry(self.fixed_uae, 12), (500.0, 'mohre_floor'))
        # Variable earned 2,500 -> 4,000, carry 1,500.
        self.assertEqual(final['Variable UAE'], 4000.0)
        self.assertEqual(self._carry(self.variable_uae, 12), (1500.0, 'mohre_floor'))
        # Outside the UAE: 1,000 - 1,500 -> 0, carry 500 as before.
        self.assertEqual(final['Outside'], 0.0)
        self.assertEqual(self._carry(self.outside, 12), (500.0, 'negative'))
        # Ops at 50% of 2 x 150.
        self.assertEqual(final['Ops Exec'], 5150.0)
        # Fixed-salary salesperson: 2 x 150 on top of their attendance pay.
        sf = calculate_employee_payroll(self.sales_fixed, 'inhouse', 2026, 12)
        self.assertEqual(sf['fixed_commission_amount'], 300.0)
        self.assertAlmostEqual(final['Sales Fixed'], sf['net_payroll'], places=2)
        # Remote telesales are paid commission; the coordinator is not.
        rs = calculate_employee_payroll(self.remote_sales, 'remote', 2026, 12)
        self.assertGreater(rs['fixed_commission_amount'], 0)
        co = calculate_employee_payroll(self.coordinator, 'remote', 2026, 12)
        self.assertFalse(co['fixed_commission_paid'])
        self.assertGreater(co['commission_earned'], 0)

        # Approval seals the same figures the dashboard shows, and Mark as
        # Paid records exactly them.
        figures = self._pay_all(2026, 12, people)
        for p in people:
            k = f'{self._key(p)[0]}:{p.id}'
            self.assertAlmostEqual(figures[k], final[p.name], places=2, msg=p.name)
            fk = {'employee': p} if isinstance(p, Employee) else {'remote_employee': p}
            rec = PaidSalaryRecord.objects.get(year=2026, month=12, **fk)
            self.assertAlmostEqual(float(rec.final_salary), final[p.name], places=2, msg=p.name)

        # January: the variable person earns 5,000.
        Employee.objects.filter(pk=self.variable_uae.pk).update(salary=Decimal('5000'))
        jan = self._rows(2027, 1)
        self.assertEqual(jan[self._key(self.fixed_uae)]['final_salary'], 5500.0)   # 6,000 - 500
        self.assertIsNone(self._carry(self.fixed_uae, 1, 2027))
        self.assertEqual(jan[self._key(self.variable_uae)]['final_salary'], 4000.0)  # 5,000 - 1,500
        self.assertEqual(self._carry(self.variable_uae, 1, 2027), (500.0, 'mohre_floor'))
        self.assertEqual(jan[self._key(self.outside)]['final_salary'], 500.0)       # 1,000 - 500
        # Ops commission keeps running at 50%; no sales in January, so none.
        self.assertEqual(jan[self._key(self.ops)]['final_salary'], 5000.0)
