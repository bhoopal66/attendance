"""A part-paid month's balance is added to the next month's pay (bhoopal, 12 Dec 2026).

Nov salary 6,000, paid 4,000: the 2,000 becomes a Previous Month Balance in
Dec, so Dec is due 8,000, and Nov no longer counts it as owed.
"""
import datetime
import json
from decimal import Decimal
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client, TestCase

from attendance.models import Employee, RemoteEmployee
from payroll.models import DeductionEntry, FrozenPayrollMonth, PaidSalaryRecord, PayrollRun


class BalanceCarryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@x.com', 'pw')
        self.c = Client()
        self.c.force_login(self.user)
        self.e = Employee.objects.create(
            person_id='1', name='Asha', department='Admin', salary=6000, currency='AED',
            payroll_type='performance', salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)

    def _post(self, url, body):
        return self.c.post(url, json.dumps(body), content_type='application/json')

    def _pay(self, month, amount=None, year=2026):
        # Payments are recorded only for a month approved for payment (12 Dec 2026).
        PayrollRun.objects.update_or_create(year=year, month=month,
                                            defaults={'status': PayrollRun.STATUS_APPROVED})
        emp = {'id': self.e.id, 'type': 'inhouse'}
        if amount is not None:
            emp['amount'] = str(amount)
        return self._post('/payroll/api/mark-paid/', {
            'year': year, 'month': month, 'payment_method': 'wps', 'payment_reference': 'SIF-1',
            'employees': [emp]})

    def _rec(self, month, year=2026):
        return PaidSalaryRecord.objects.get(employee=self.e, year=year, month=month)

    def _dec_row(self):
        ctx = self.c.get('/payroll/?year=2026&month=12').context
        return [r for r in ctx['final_rows'] if r['employee'].id == self.e.id][0]

    def test_part_payment_moves_balance_to_next_month(self):
        self.assertEqual(self._pay(11, 4000).status_code, 200)
        nov = self._rec(11)
        self.assertEqual(nov.balance_due, Decimal('0'))
        self.assertEqual((nov.balance_carried, nov.carried_to), (Decimal('2000.00'), '2026-12'))
        entry = DeductionEntry.objects.get(employee=self.e, category='last_month_balance')
        self.assertEqual((entry.start_year, entry.start_month, entry.total_amount),
                         (2026, 12, Decimal('2000.00')))
        self.assertEqual(self._dec_row()['final_salary'], 8000.0)

    def test_full_payment_carries_nothing(self):
        self._pay(11)
        self.assertFalse(DeductionEntry.objects.filter(employee=self.e).exists())
        self.assertEqual(self._dec_row()['final_salary'], 6000.0)

    def test_chain_dec_part_paid_moves_on_to_jan(self):
        self._pay(11, 4000)
        self._pay(12, 7000)  # of 8,000
        dec = self._rec(12)
        self.assertEqual(dec.final_salary, Decimal('8000.00'))
        self.assertEqual((dec.balance_carried, dec.carried_to), (Decimal('1000.00'), '2027-01'))

    def test_skips_paid_or_frozen_months(self):
        self._pay(12)
        FrozenPayrollMonth.objects.create(year=2027, month=1, snapshot={},
                                          frozen_at=datetime.datetime.now(datetime.timezone.utc))
        self._pay(11, 4000)
        self.assertEqual(self._rec(11).carried_to, '2027-02')

    def test_add_payment_on_carried_month_refused(self):
        self._pay(11, 4000)
        res = self._post('/payroll/api/add-payment/', {
            'year': 2026, 'month': 11, 'employee_type': 'inhouse', 'employee_id': self.e.id,
            'splits': [{'method': 'cash', 'amount': '2000'}]})
        self.assertEqual(res.status_code, 409)
        self.assertIn('Dec 2026', res.json()['error'])

    def test_unmark_removes_the_carried_line(self):
        self._pay(11, 4000)
        res = self._post('/payroll/api/unmark-paid/', {
            'year': 2026, 'month': 11, 'reason': 'wrong amount',
            'employees': [{'id': self.e.id, 'type': 'inhouse'}]})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(DeductionEntry.objects.filter(employee=self.e).exists())

    def test_unmark_refused_once_target_month_is_paid(self):
        self._pay(11, 4000)
        self._pay(12)
        res = self._post('/payroll/api/unmark-paid/', {
            'year': 2026, 'month': 11, 'reason': 'wrong amount',
            'employees': [{'id': self.e.id, 'type': 'inhouse'}]})
        self.assertEqual(res.status_code, 409)
        self.assertTrue(PaidSalaryRecord.objects.filter(employee=self.e, month=11).exists())
        self.assertTrue(DeductionEntry.objects.filter(employee=self.e).exists())

    def test_remark_with_new_amount_updates_line(self):
        self._pay(11, 4000)
        self._pay(11, 5500)
        entry = DeductionEntry.objects.get(employee=self.e, category='last_month_balance')
        self.assertEqual(entry.total_amount, Decimal('500.00'))
        self._pay(11)
        self.assertFalse(DeductionEntry.objects.filter(employee=self.e).exists())
        self.assertEqual(self._rec(11).carried_to, '')

    def test_remark_refused_once_target_month_is_paid(self):
        self._pay(11, 4000)
        self._pay(12)
        res = self._pay(11, 5000)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self._rec(11).effective_amount_paid, Decimal('4000.00'))

    def test_leaver_keeps_balance_for_settlement(self):
        self.e.leaving_date = datetime.date(2026, 11, 30)
        self.e.save()
        self._pay(11, 4000)
        nov = self._rec(11)
        self.assertEqual((nov.carried_to, nov.balance_due), ('', Decimal('2000.00')))
        self.assertFalse(DeductionEntry.objects.filter(employee=self.e).exists())

    def test_remote_employee_in_their_currency(self):
        r = RemoteEmployee.objects.create(
            extension_id='9001', name='Ravi', department='Admin', salary=30000, currency='INR',
            payroll_type='performance', is_fixed_salary=True, salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)
        from payroll import services_balance_carry
        rec = PaidSalaryRecord.objects.create(
            remote_employee=r, year=2026, month=11, final_salary=Decimal('30000'),
            currency='INR', paid_at=datetime.datetime.now(datetime.timezone.utc),
            snapshot={}, amount_paid=Decimal('25000'))
        services_balance_carry.sync(rec)
        entry = DeductionEntry.objects.get(remote_employee=r)
        self.assertEqual((entry.currency, entry.total_amount, entry.start_month),
                         ('INR', Decimal('5000.00'), 12))

    def test_backfill_command_dry_run_then_apply(self):
        PaidSalaryRecord.objects.create(
            employee=self.e, year=2026, month=10, final_salary=Decimal('6000'), currency='AED',
            paid_at=datetime.datetime.now(datetime.timezone.utc), snapshot={},
            amount_paid=Decimal('5000'))
        out = StringIO()
        call_command('carry_open_balances', stdout=out)
        self.assertIn('Would carry: 1', out.getvalue())
        self.assertFalse(DeductionEntry.objects.exists())
        call_command('carry_open_balances', '--apply', stdout=out)
        self.assertEqual(DeductionEntry.objects.get().start_month, 11)

    def test_carried_line_cannot_be_deleted_by_hand(self):
        self._pay(11, 4000)
        entry = DeductionEntry.objects.get(employee=self.e)
        res = self.c.post(f'/payroll/api/deductions/delete/{entry.id}/')
        self.assertIn(res.status_code, (409,), res.content[:200])
        self.assertTrue(DeductionEntry.objects.filter(id=entry.id).exists())
