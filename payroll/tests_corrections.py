"""Pay month lock: late changes become next-month corrections (13 Dec 2026).

A month that is approved, frozen or paid keeps the figure that was approved.
A change approved later for a day in it is priced, and the difference is
posted to the person's next open month as an entry waiting for HR's check.
"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance import services_mark_approval as marks
from attendance.models import AttendanceMarkRequest, AttendanceRecord, Employee
from payroll import services_corrections as corr
from payroll.models import DeductionEntry, PaidSalaryRecord, PayCorrection, PayrollRun

Y, M = 2026, 11
DAY = datetime.date(2026, 11, 10)   # a Tuesday


class CorrectionTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.e = Employee.objects.create(
            person_id='1', name='Asha', department='Admin', salary=6000, currency='AED',
            payroll_type='attendance', salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)

    def _ask_half_day(self):
        return marks.request_mark(self.e, True, DAY, AttendanceMarkRequest.MARK_NONE,
                                  AttendanceMarkRequest.MARK_HALF_DAY, 'hr')

    def test_open_month_changes_in_place(self):
        self.assertEqual(corr.period_state(self.e, True, Y, M), corr.OPEN)
        marks.approve(self._ask_half_day(), 'boss')
        self.assertTrue(AttendanceRecord.objects.get(employee=self.e, date=DAY).is_half_day)
        self.assertFalse(PayCorrection.objects.exists())

    def test_approved_month_moves_difference_to_next_month(self):
        before = corr._pay(self.e, True, Y, M)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        self.assertEqual(corr.period_state(self.e, True, Y, M), corr.SEALED)
        marks.approve(self._ask_half_day(), 'boss')
        c = PayCorrection.objects.get()
        self.assertEqual((c.source_year, c.source_month), (Y, M))
        self.assertEqual((c.target_year, c.target_month), (Y, 12))
        self.assertEqual(c.pay_before, before)
        self.assertGreater(c.amount, 0)          # an absent day became a half day
        self.assertEqual(c.amount, c.pay_after - c.pay_before)
        entry = DeductionEntry.all_objects.get(pk=c.deduction_entry_id)
        self.assertEqual(entry.category, 'other_addition')
        self.assertEqual(entry.status, DeductionEntry.STATUS_PENDING)
        self.assertEqual(entry.total_amount, c.amount)
        self.assertEqual((entry.start_year, entry.start_month), (Y, 12))
        self.assertIn('[correction:2026-11]', entry.note)
        # The closed month still totals what was approved.
        self.assertAlmostEqual(float(c.pay_after) - corr.moved_out_of(self.e, True, Y, M),
                               float(before), places=2)

    def test_paid_month_and_removed_mark_is_a_deduction(self):
        AttendanceRecord.objects.create(employee=self.e, date=DAY, is_half_day=True)
        PaidSalaryRecord.objects.create(employee=self.e, year=Y, month=M,
                                        final_salary=Decimal('1'), snapshot={},
                                        paid_at=datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc))
        self.assertEqual(corr.period_state(self.e, True, Y, M), corr.PAID)
        req = marks.request_mark(self.e, True, DAY, AttendanceMarkRequest.MARK_HALF_DAY,
                                 AttendanceMarkRequest.MARK_NONE, 'hr')
        marks.approve(req, 'boss')
        c = PayCorrection.objects.get()
        self.assertLess(c.amount, 0)
        self.assertEqual(DeductionEntry.all_objects.get(pk=c.deduction_entry_id).category,
                         'other_deduction')

    def test_rejected_correction_stays_in_source_month(self):
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        marks.approve(self._ask_half_day(), 'boss')
        c = PayCorrection.objects.get()
        self.assertNotEqual(corr.moved_out_of(self.e, True, Y, M), 0)
        DeductionEntry.all_objects.filter(pk=c.deduction_entry_id).update(status='rejected')
        self.assertEqual(corr.moved_out_of(self.e, True, Y, M), 0)
        self.assertEqual(corr.moved_out_by_person(Y, M), {})

    def test_seal_still_matches_after_a_late_change(self):
        """Mark as Paid of a sealed month pays the sealed figure, not the
        changed one: the difference is already in the next month."""
        from payroll.services_run_workflow import compute_seal
        figures, _failed = compute_seal(Y, M)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED,
                                  sealed_figures=figures)
        sealed = figures[f'inhouse:{self.e.id}']
        marks.approve(self._ask_half_day(), 'boss')
        self.assertTrue(PayCorrection.objects.exists())
        again, _failed = compute_seal(Y, M)
        self.assertAlmostEqual(again[f'inhouse:{self.e.id}'], sealed, places=2)

    def test_dashboard_shows_approved_figure_for_source_month(self):
        before = float(corr._pay(self.e, True, Y, M))
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        marks.approve(self._ask_half_day(), 'boss')
        self.client.force_login(self.boss)
        ctx = self.client.get(f'/payroll/?year={Y}&month={M}').context
        row = [r for r in ctx['final_rows'] if r['employee'].id == self.e.id][0]
        self.assertAlmostEqual(row['final_salary'], before, places=2)
