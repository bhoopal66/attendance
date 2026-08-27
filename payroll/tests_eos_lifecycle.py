"""
D19/D22 lifecycle tests against the REAL models (not the sandbox stubs):
multiple payments by method, voucher numbering, paid -> closed (HR, six months
after the last payment) -> reopened (admin) -> corrected -> closed again.
Run: python manage.py test payroll.tests_eos_lifecycle
"""
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from attendance.models import Employee
from payroll import services_eos as S
from payroll.models_eos import FinalSettlement, FinalSettlementLine, SETTLEMENT_CLOSE_AFTER_DAYS


def _today(d):
    """Patch 'today' as the services and models see it."""
    return mock.patch.object(timezone, "localdate", return_value=d)


class SettlementLifecycleTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(
            tcr_id="T-EOS-1", person_id="P-EOS-1", name="Test Leaver",
            joining_date=date(2022, 1, 1), labour_jurisdiction="mohre")
        self.exit = date(2026, 3, 31)
        fs = FinalSettlement(employee=self.emp, resignation_date=self.exit, status="draft",
                             regime="statutory", labour_jurisdiction="mohre", prepared_by="tester")
        fs.save()
        FinalSettlementLine.objects.create(settlement=fs, kind="auto", code="gratuity", label="Gratuity",
                                           amount=D("10000.00"), status="computed", sort_order=1)
        S._recompute_totals(fs)
        fs.refresh_from_db()
        S.approve(fs, "hr.user")
        self.fs = FinalSettlement.objects.get(pk=fs.pk)
        self.assertEqual(self.fs.status, "approved")

    def test_multiple_payments_by_method_then_paid(self):
        fs = self.fs
        p1, pos = S.record_payment(fs, self.exit + timedelta(days=5), D("4000"), "acct", method="wps", reference="WPS-1")
        self.assertEqual(fs.status, "partly_paid"); self.assertEqual(p1.voucher_number, "SV-00001")
        p2, pos = S.record_payment(fs, self.exit + timedelta(days=10), D("5000"), "acct", method="bank", reference="TT-9")
        self.assertEqual(fs.status, "partly_paid"); self.assertEqual(p2.voucher_number, "SV-00002")
        p3, pos = S.record_payment(fs, self.exit + timedelta(days=20), D("1000"), "acct", method="cash")
        self.assertEqual(fs.status, "paid"); self.assertEqual(p3.voucher_number, "SV-00003")
        self.assertEqual(fs.outstanding, D("0"))
        self.assertEqual(fs.last_payment_date, self.exit + timedelta(days=20))
        self.assertEqual({p.method for p in fs.payments.all()}, {"wps", "bank", "cash"})

    def test_close_refused_before_six_months_then_allowed(self):
        fs = self.fs
        last = self.exit + timedelta(days=10)
        S.record_payment(fs, last, D("10000"), "acct", method="bank")
        self.assertEqual(fs.status, "paid")
        self.assertEqual(fs.close_eligible_from, last + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS))
        with _today(last + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS - 1)):
            self.assertFalse(fs.can_close)
            with self.assertRaises(S.SettlementError):
                S.close(fs, "hr.user")
        with _today(last + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS)):
            self.assertTrue(fs.can_close)
            S.close(fs, "hr.user", note="Archived")
        self.assertEqual(fs.status, "closed"); self.assertEqual(fs.closed_by, "hr.user")
        # closed is immutable
        with self.assertRaises(S.SettlementError):
            S.add_manual_line(fs, "Late claim", D("100"), "should fail", "acct")
        with self.assertRaises(Exception):
            S.record_payment(fs, last + timedelta(days=200), D("1"), "acct")

    def test_close_refused_while_outstanding(self):
        fs = self.fs
        S.record_payment(fs, self.exit + timedelta(days=10), D("6000"), "acct")
        with _today(self.exit + timedelta(days=400)):
            with self.assertRaises(S.SettlementError):
                S.close(fs, "hr.user")

    def test_reopen_correct_and_close_again(self):
        fs = self.fs
        last = self.exit + timedelta(days=10)
        S.record_payment(fs, last, D("10000"), "acct")
        with _today(last + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS)):
            S.close(fs, "hr.user")
        with self.assertRaises(S.SettlementError):
            S.reopen(fs, "it.admin", "")          # reason mandatory
        S.reopen(fs, "it.admin", "Air ticket claim received late")
        self.assertEqual(fs.status, "reopened"); self.assertEqual(fs.reopened_by, "it.admin")
        # correction line raises net; new outstanding; a further payment settles it
        S.add_manual_line(fs, "Air ticket", D("1500"), "Ticket invoice #77", "acct")
        fs.refresh_from_db()
        self.assertEqual(fs.net_amount, D("11500")); self.assertEqual(fs.outstanding, D("1500"))
        pay_day = last + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS + 5)
        p, pos = S.record_payment(fs, pay_day, D("1500"), "acct", method="cash")
        self.assertEqual(fs.status, "paid"); self.assertEqual(p.voucher_number, "SV-00002")
        # six months now count from the NEW last payment
        self.assertEqual(fs.close_eligible_from, pay_day + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS))
        with _today(pay_day + timedelta(days=30)):
            with self.assertRaises(S.SettlementError):
                S.close(fs, "hr.user")
        with _today(pay_day + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS)):
            S.close(fs, "hr.user")
        self.assertEqual(fs.status, "closed")

    def test_paid_cannot_take_lines_without_reopen(self):
        fs = self.fs
        S.record_payment(fs, self.exit + timedelta(days=3), D("10000"), "acct")
        with self.assertRaises(S.SettlementError):
            S.add_manual_line(fs, "x", D("1"), "r", "acct")
        with self.assertRaises(S.SettlementError):
            S.reopen(fs, "it.admin", "not closed yet")


class UnpaidSalarySeamTests(TestCase):
    """services_payroll_engine.unpaid_salary_to_date — the D11 seam."""
    def setUp(self):
        self.exit = date(2026, 3, 25)
        self.emp = Employee.objects.create(
            tcr_id="T-EOS-2", person_id="P-EOS-2", name="Seam Leaver",
            joining_date=date(2022, 1, 1), labour_jurisdiction="mohre", leaving_date=self.exit)

    def _period(self, y, m):
        from payroll.services_payroll_engine import PayPeriod
        import calendar
        return PayPeriod(date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1]), calendar.monthrange(y, m)[1], 0)

    def test_none_without_matching_leaving_date(self):
        from payroll.services_payroll_engine import unpaid_salary_to_date
        self.emp.leaving_date = None
        self.assertIsNone(unpaid_salary_to_date(self.emp, self.exit))
        self.emp.leaving_date = self.exit + timedelta(days=1)
        self.assertIsNone(unpaid_salary_to_date(self.emp, self.exit))

    def test_engine_row_for_leaving_period(self):
        from payroll import services_payroll_engine as eng
        with mock.patch.object(eng, "get_pay_period", side_effect=lambda e, y, m: self._period(y, m)), \
             mock.patch.object(eng, "calculate_employee_payroll", return_value={"net_payroll": 4032.258}) as calc:
            v = eng.unpaid_salary_to_date(self.emp, self.exit)
        self.assertEqual(v, D("4032.26"))
        self.assertEqual(calc.call_args.args[:4], (self.emp, "inhouse", 2026, 3))

    def test_zero_when_period_already_paid(self):
        from payroll import services_payroll_engine as eng
        from payroll.models import PaidSalaryRecord
        PaidSalaryRecord.objects.create(employee=self.emp, year=2026, month=3, final_salary=D("5000"),
                                        paid_at=timezone.now())
        with mock.patch.object(eng, "get_pay_period", side_effect=lambda e, y, m: self._period(y, m)), \
             mock.patch.object(eng, "calculate_employee_payroll") as calc:
            v = eng.unpaid_salary_to_date(self.emp, self.exit)
        self.assertEqual(v, D("0")); calc.assert_not_called()

    def test_adapter_passes_through(self):
        from payroll import services_eos_adapters as A, services_payroll_engine as eng
        with mock.patch.object(eng, "unpaid_salary_to_date", return_value=D("1234.50")):
            self.assertEqual(A.unpaid_salary_to_last_day(self.emp, self.exit), D("1234.50"))
