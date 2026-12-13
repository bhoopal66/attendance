"""Item 4 of "Build 1 to 9": one balance account per person, read by settlements.

An advance entered on the Deductions tab without a Recoverable used to be
left out of the final settlement entirely."""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import Employee
from payroll import services_eos_adapters as A
from payroll.models import DeductionEntry, PaidSalaryRecord
from payroll.services_balance_account import account


class BalanceAccountTests(TestCase):
    def setUp(self):
        self.e = Employee.objects.create(person_id='1', name='Asha', department='Admin',
                                         salary=6000, currency='AED', salary_cycle_start_day=1,
                                         joining_date=datetime.date(2025, 1, 1))

    def _advance(self, total, months, **kw):
        return DeductionEntry.objects.create(employee=self.e, category='advance',
                                             total_amount=Decimal(total), split_months=months,
                                             start_year=2026, start_month=10, currency='AED', **kw)

    def test_unpaid_instalments_of_an_advance_count(self):
        self._advance('900', 3)                 # Oct, Nov, Dec at 300
        PaidSalaryRecord.objects.create(employee=self.e, year=2026, month=10,
                                        final_salary=Decimal('5700'), snapshot={},
                                        paid_at=datetime.datetime(2026, 11, 2, tzinfo=datetime.timezone.utc))
        self.assertEqual(A.deduction_entries_outstanding(self.e), Decimal('600'))

    def test_counted_elsewhere_and_other_currency(self):
        DeductionEntry.objects.create(employee=self.e, category='loan_repayment',
                                      total_amount=Decimal('500'), split_months=1,
                                      start_year=2026, start_month=11, currency='AED')
        DeductionEntry.objects.create(employee=self.e, category='other_addition',
                                      total_amount=Decimal('500'), split_months=1,
                                      start_year=2026, start_month=11, currency='AED')
        self.assertEqual(A.deduction_entries_outstanding(self.e), Decimal('0'))
        self._advance('100', 1, )
        DeductionEntry.objects.filter(category='advance').update(currency='INR')
        self.assertIsNone(A.deduction_entries_outstanding(self.e))
        acc = account(self.e)
        self.assertFalse(acc['complete'])

    def test_pending_entry_is_not_counted(self):
        self._advance('300', 1, status='pending')
        self.assertEqual(A.deduction_entries_outstanding(self.e), Decimal('0'))

    def test_settlement_preview_has_the_line(self):
        from payroll import services_eos
        self._advance('750', 1)
        settlement = services_eos.preview(self.e, datetime.date(2026, 11, 30))[0]
        line = [l for l in settlement.lines if l.code == 'deduction_entries'][0]
        self.assertEqual(line.amount, Decimal('-750.00'))
        self.assertEqual(account(self.e)['total'], Decimal('-750'))

    def test_profile_shows_the_card(self):
        boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self._advance('750', 1)
        self.client.force_login(boss)
        r = self.client.get(f'/employees/{self.e.person_id}/profile/')
        self.assertContains(r, 'Balance account')
        self.assertContains(r, 'Advances and other deductions not yet recovered')
