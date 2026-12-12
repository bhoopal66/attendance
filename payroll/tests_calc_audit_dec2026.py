"""Calculation check of 12 Dec 2026 (bhoopal: "check the calculation").

1. A split deduction's months add up to its total exactly: the last month
   takes the remainder (1000 over 3 = 333.33 + 333.33 + 333.34).
2. A bank with no rate in the employee's currency blocks the payroll run,
   because commission would otherwise pay the AED rate as rupees.
"""
import datetime as dt
from decimal import Decimal

from django.test import TestCase

from attendance.models import RemoteEmployee
from payroll.models import Bank, BankSubmission, DeductionEntry
from payroll.services_deduction_ledger import _instalments


class SplitDeductionTotals(TestCase):
    def setUp(self):
        self.rem = RemoteEmployee.objects.create(extension_id='5', name='R', department='Sales', currency='AED')

    def _entry(self, total, n, y=2026, m=11):
        return DeductionEntry.objects.create(remote_employee=self.rem, category='advance', total_amount=Decimal(total),
                                             split_months=n, start_year=y, start_month=m, currency='AED')

    def test_months_add_up_to_total(self):
        for total, n in (('1000', 3), ('200', 3), ('100', 7), ('999.99', 4), ('500', 1)):
            e = self._entry(total, n)
            months = [e.amount_at(2026 * 12 + 10 + i) for i in range(n)]
            self.assertEqual(sum(months), Decimal(total), (total, n, months))

    def test_last_month_takes_remainder_across_year_end(self):
        e = self._entry('1000', 3, 2026, 12)
        self.assertEqual([e.amount_in(2026, 12), e.amount_in(2027, 1), e.amount_in(2027, 2)],
                         [Decimal('333.33'), Decimal('333.33'), Decimal('333.34')])
        self.assertEqual(e.amount_in(2027, 3), Decimal('0'))
        self.assertEqual(e.amount_in(2026, 11), Decimal('0'))

    def test_ledger_months_add_up(self):
        e = self._entry('200', 3)
        by_month = _instalments([e], {})
        self.assertAlmostEqual(sum(r['deduction'] for rows in by_month.values() for r in rows), 200.0, places=2)


class MissingBankRate(TestCase):
    def test_missing_inr_rate_blocks_run(self):
        from payroll.views_payroll_run import _build_exception_report
        bank = Bank.objects.create(name='ADCB', per_account_charge=Decimal('150'))
        rem = RemoteEmployee.objects.create(extension_id='6', name='Agent INR', department='Sales', currency='INR')
        BankSubmission.objects.create(remote_employee=rem, bank=bank, year=2026, month=11, submission_count=2)
        rep = _build_exception_report(2026, 11)
        checks = {b['check']: b for b in rep['blockers']}
        self.assertIn('Bank rate missing for a currency', checks)
        self.assertIn('ADCB: no INR rate', checks['Bank rate missing for a currency']['items'][0])

    def test_rate_set_no_blocker(self):
        from payroll.views_payroll_run import _build_exception_report
        bank = Bank.objects.create(name='ADCB', per_account_charge=Decimal('150'), inr_per_account_charge=Decimal('2000'))
        rem = RemoteEmployee.objects.create(extension_id='7', name='Agent INR', department='Sales', currency='INR')
        BankSubmission.objects.create(remote_employee=rem, bank=bank, year=2026, month=11, submission_count=2)
        rep = _build_exception_report(2026, 11)
        self.assertNotIn('Bank rate missing for a currency', [b['check'] for b in rep['blockers']])
