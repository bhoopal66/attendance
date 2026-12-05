"""Payments this month: order, running balance, by-method totals, lateness.

Uses real (unsaved) PaidSalaryRecord instances rather than a stub, so the
effective_amount_paid fallback is the real one.
"""
import datetime
from decimal import Decimal

from django.test import SimpleTestCase

from payroll.models import PaidSalaryRecord
from payroll.services_payment_history import payment_history, wage_due_date


def _rec(splits, final='4903.23', amount_paid=None, year=2026, month=11, **kw):
    return PaidSalaryRecord(year=year, month=month, final_salary=Decimal(final),
                            amount_paid=Decimal(amount_paid) if amount_paid else None,
                            payment_splits=splits, **kw)


class PaymentHistoryTests(SimpleTestCase):
    def test_due_date_is_first_of_next_month(self):
        self.assertEqual(wage_due_date(2026, 11), datetime.date(2026, 12, 1))
        self.assertEqual(wage_due_date(2026, 12), datetime.date(2027, 1, 1))

    def test_three_payments_two_methods(self):
        h = payment_history(_rec([
            {'method': 'wps', 'amount': '4000', 'date': '2026-11-30'},
            {'method': 'cash', 'amount': '500', 'date': '2026-11-30'},
            {'method': 'bank_transfer', 'amount': '403.23', 'date': '2026-12-10'},
        ], amount_paid='4903.23'))
        self.assertEqual([p['balance_after'] for p in h['payments']], [903.23, 403.23, 0.0])
        self.assertEqual([p['days_late'] for p in h['payments']], [0, 0, 9])
        self.assertTrue(h['paid_in_full'])
        self.assertEqual({m['method']: m['amount'] for m in h['by_method']},
                         {'wps': 4000.0, 'cash': 500.0, 'bank_transfer': 403.23})
        self.assertEqual(h['on_time_pct'], 91.8)
        self.assertFalse(h['below_on_time_threshold'])

    def test_payments_are_shown_in_date_order(self):
        h = payment_history(_rec([
            {'method': 'cash', 'amount': '100', 'date': '2026-12-05'},
            {'method': 'wps', 'amount': '4000', 'date': '2026-11-28'},
        ], amount_paid='4100'))
        self.assertEqual([p['date'] for p in h['payments']], ['2026-11-28', '2026-12-05'])
        self.assertAlmostEqual(h['balance_due'], 803.23)
        self.assertFalse(h['paid_in_full'])

    def test_mostly_late_month_is_flagged_below_85_percent(self):
        h = payment_history(_rec([
            {'method': 'wps', 'amount': '2000', 'date': '2026-12-01'},
            {'method': 'wps', 'amount': '2903.23', 'date': '2026-12-15'},
        ], amount_paid='4903.23'))
        self.assertTrue(h['below_on_time_threshold'])
        self.assertEqual(h['payments'][1]['days_late'], 14)

    def test_single_payment_without_split_list(self):
        h = payment_history(_rec(None, final='3000', payment_method='wps',
                                 payment_date=datetime.date(2026, 11, 29)))
        self.assertEqual(len(h['payments']), 1)
        self.assertEqual(h['payments'][0]['method_label'], 'WPS')
        self.assertEqual(h['payments'][0]['amount'], 3000.0)
        self.assertTrue(h['paid_in_full'])
