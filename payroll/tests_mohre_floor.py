"""MOHRE salary floor for UAE employees (bhoopal, 13 Dec 2026).

Pay below the MOHRE salary is topped up to it, and the top-up is recovered
from later months without ever paying below the floor again:
MOHRE 4,000; earned 2,500 -> paid 4,000, carry 1,500; earned 5,000 -> paid
4,000, carry 500; earned 6,000 -> paid 5,500.
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from attendance.models import Employee
from payroll import services_mohre_floor as floor
from payroll.models import DeductionCarryover, PaidSalaryRecord, PayrollRun, PayTerms


def _terms(person, region='uae', mohre='4000', year=2026, month=1):
    return PayTerms.objects.create(
        employee=person, effective_year=year, effective_month=month, region=region,
        pay_type='variable', regular_salary=Decimal('3000'),
        mohre_salary=Decimal(mohre) if mohre else None, reason='test',
        status=PayTerms.STATUS_APPROVED, requested_by='t', decided_by='t')


class MohreFloorChainTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.c = Client()
        self.c.force_login(self.user)
        # Admin on performance pay: the month's pay is exactly the salary on
        # file, so setting it stands in for what they earned that month.
        self.e = Employee.objects.create(
            person_id='1', name='Asha', department='Admin', salary=2500, currency='AED',
            payroll_type='performance', salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)
        _terms(self.e)

    def _earn_and_pay(self, month, earned):
        Employee.objects.filter(pk=self.e.pk).update(salary=Decimal(earned))
        PayrollRun.objects.update_or_create(year=2026, month=month,
                                            defaults={'status': PayrollRun.STATUS_APPROVED})
        r = self.c.post('/payroll/api/mark-paid/', json.dumps({
            'year': 2026, 'month': month, 'payment_method': 'wps', 'payment_reference': 'SIF-1',
            'employees': [{'id': self.e.id, 'type': 'inhouse'}]}), content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        return PaidSalaryRecord.objects.get(employee=self.e, year=2026, month=month)

    def _carried_out_of(self, month):
        co = DeductionCarryover.objects.filter(employee=self.e, from_year=2026, from_month=month).first()
        return (float(co.overflow_amount), co.kind) if co else None

    def test_worked_example_recovers_over_three_months(self):
        r1 = self._earn_and_pay(3, '2500')
        self.assertEqual(float(r1.final_salary), 4000.0)
        self.assertEqual(self._carried_out_of(3), (1500.0, 'mohre_floor'))

        r2 = self._earn_and_pay(4, '5000')
        self.assertEqual(float(r2.final_salary), 4000.0)
        self.assertEqual(r2.snapshot['carryover_in'], 1500.0)
        self.assertEqual(self._carried_out_of(4), (500.0, 'mohre_floor'))

        r3 = self._earn_and_pay(5, '6000')
        self.assertEqual(float(r3.final_salary), 5500.0)
        self.assertIsNone(self._carried_out_of(5))

    def test_dashboard_shows_the_floor_and_books_the_carry(self):
        ctx = self.c.get('/payroll/?year=2026&month=3').context
        row = [r for r in ctx['final_rows'] if r['employee'].id == self.e.id][0]
        self.assertEqual((row['final_salary'], row['carryover_out']), (4000.0, 1500.0))
        self.assertEqual(self._carried_out_of(3), (1500.0, 'mohre_floor'))

    def test_pay_above_the_floor_is_untouched(self):
        r = self._earn_and_pay(3, '4500')
        self.assertEqual(float(r.final_salary), 4500.0)
        self.assertIsNone(self._carried_out_of(3))


class MohreFloorRuleTests(TestCase):
    def setUp(self):
        self.e = Employee.objects.create(
            person_id='2', name='Bina', department='Admin', salary=3000, currency='AED',
            salary_cycle_start_day=1, joining_date=datetime.date(2025, 1, 1))
        self.period = (datetime.date(2026, 3, 1), datetime.date(2026, 3, 31), 31, 0)

    def test_outside_uae_or_no_mohre_salary_has_no_floor(self):
        _terms(self.e, region='outside_uae')
        self.assertEqual(floor.settle(self.e, 2026, 3, 2500.0, self.period), (2500.0, 0.0, ''))
        self.assertEqual(floor.settle(self.e, 2026, 3, -200.0, self.period), (0.0, 200.0, 'negative'))

    def test_deductions_below_zero_pay_the_whole_floor(self):
        _terms(self.e)
        self.assertEqual(floor.settle(self.e, 2026, 3, -300.0, self.period),
                         (4000.0, 4300.0, 'mohre_floor'))

    def test_joiner_floor_is_prorated(self):
        _terms(self.e, mohre='3100')
        self.e.joining_date = datetime.date(2026, 3, 22)   # 10 of 31 days
        self.assertEqual(floor.mohre_floor(self.e, 2026, 3, self.period), 1000.0)

    def test_no_floor_after_leaving(self):
        _terms(self.e)
        self.e.leaving_date = datetime.date(2026, 2, 20)
        self.assertIsNone(floor.mohre_floor(self.e, 2026, 3, self.period))

    def test_pay_terms_card_saves_mohre_salary_for_uae_only(self):
        from payroll.services_pay_terms import request_change
        boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        base = dict(region='uae', pay_type='variable', regular_salary='3000',
                    effective_year=datetime.date.today().year,
                    effective_month=datetime.date.today().month, reason='MOHRE contract')
        t, _ = request_change(self.e, dict(base, mohre_salary='4000'), boss)
        self.assertEqual(t.mohre_salary, Decimal('4000.00'))
        t, _ = request_change(self.e, dict(base, region='outside_uae', mohre_salary='4000'), boss)
        self.assertIsNone(t.mohre_salary)
