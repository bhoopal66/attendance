"""File uploads into a closed pay month become next-month corrections
(bhoopal, 13 Dec 2026: "corrections to a closed month don't cover file
uploads yet ... fix").

Fingerprint and call-figure uploads, and the bank-count Excel upload, write
their rows as before. When a row lands in a pay month that is approved,
frozen or paid, that month keeps its approved figure and the difference the
file makes is posted to the person's next open month for HR's check: one
correction per person and month, not one per row.
"""
import datetime
import io
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AttendanceRecord, Employee, RemoteEmployee
from payroll import services_corrections as corr
from payroll import services_submission_approval as subs
from payroll.models import (Bank, BankSubmission, BankSubmissionChangeRequest as Req,
                            DeductionEntry, PaidSalaryRecord, PayCorrection, PayrollRun)

Y, M = 2026, 11
DAY = datetime.date(2026, 11, 10)   # a Tuesday


def _fingerprint_file(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(['Person ID', 'Name', 'First-In', 'Last-Out'])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    buf.name = 'punches.xlsx'
    return buf


class FingerprintUploadTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.e = Employee.objects.create(
            person_id='1', name='Asha', department='Admin', salary=6000, currency='AED',
            payroll_type='attendance', salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)
        self.client.force_login(self.boss)

    def _upload(self):
        return self.client.post('/', {'file': _fingerprint_file([['1', 'Asha', '09:00', '18:00']]),
                                      'date': DAY.isoformat()}, follow=True)

    def test_open_month_upload_posts_no_correction(self):
        self._upload()
        self.assertTrue(AttendanceRecord.objects.filter(employee=self.e, date=DAY).exists())
        self.assertFalse(PayCorrection.objects.exists())

    def test_upload_into_approved_month_moves_difference_to_next_month(self):
        before = corr._pay(self.e, True, Y, M)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        res = self._upload()
        # The punches are stored: the calendar shows what happened.
        rec = AttendanceRecord.objects.get(employee=self.e, date=DAY)
        self.assertEqual(rec.first_in, datetime.time(9, 0))
        c = PayCorrection.objects.get()
        self.assertEqual((c.source_year, c.source_month, c.target_year, c.target_month), (Y, M, Y, 12))
        self.assertEqual(c.pay_before, before)
        self.assertGreater(c.amount, 0)            # an absent day became a worked day
        self.assertEqual(c.created_by, 'boss')
        self.assertIn('Fingerprint upload', c.reason)
        entry = DeductionEntry.all_objects.get(pk=c.deduction_entry_id)
        self.assertEqual((entry.category, entry.status), ('other_addition', DeductionEntry.STATUS_PENDING))
        self.assertIn('correction(s)', res.content.decode())

    def test_same_file_again_posts_nothing_more(self):
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        self._upload()
        self._upload()
        self.assertEqual(PayCorrection.objects.count(), 1)


class RemoteCallUploadBatchTests(TestCase):
    """One correction per person and month, however many rows the file has."""

    def setUp(self):
        from attendance.models import RemoteCallRecord
        self.Rec = RemoteCallRecord
        self.r = RemoteEmployee.objects.create(
            extension_id='77', name='Ravi', department='Admin', salary=4000, currency='AED',
            is_fixed_salary=True, salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)

    def test_many_rows_one_correction(self):
        PaidSalaryRecord.objects.create(remote_employee=self.r, year=Y, month=M,
                                        final_salary=Decimal('1'), snapshot={},
                                        paid_at=datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc))
        batch = corr.LateUploadBatch('boss', 'Monthly call figures upload')
        for d in (10, 11, 12):
            day = datetime.date(Y, M, d)
            batch.write(self.r, False, day, lambda day=day: self.Rec.objects.update_or_create(
                employee=self.r, date=day, defaults={'answered_calls': 5,
                                                     'total_talk_duration': datetime.timedelta(hours=2)}))
        posted = batch.finish()
        self.assertEqual(len(posted), 1)
        self.assertEqual(PayCorrection.objects.count(), 1)
        self.assertGreater(posted[0].amount, 0)
        self.assertEqual(self.Rec.objects.filter(employee=self.r).count(), 3)


from attendance.helpers_for_tests import second_person_approves  # noqa: E402


class BankCountUploadTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.bank = Bank.objects.create(name='NBF', per_account_charge=Decimal('100'))
        self.e = Employee.objects.create(
            person_id='5', name='Agent One', tcr_id='TCR9', department='Sales', currency='AED',
            salary_cycle_start_day=1, joining_date=datetime.date(2025, 1, 1), is_active=True)
        self.fk = {'employee': self.e}

    def _file(self, n):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Id', 'Agent', 'NBF Ach'])
        ws.append(['TCR9', 'Agent One', n])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = 'counts.xlsx'
        return buf

    def _stored(self):
        bs = BankSubmission.objects.filter(employee=self.e, bank=self.bank, year=Y, month=M).first()
        return bs.submission_count if bs else None

    def test_upload_into_closed_month_becomes_correction(self):
        subs.save_or_request(self.boss, self.bank, Y, M, self.fk, 3, None, 'popup')
        second_person_approves()   # standing rule (13 Dec 2026)
        before = corr._pay(self.e, True, Y, M)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        self.client.force_login(self.boss)
        stats = self.client.post('/payroll/api/upload-submissions/',
                                 {'file': self._file(7), 'year': Y, 'month': M}).json()['stats']
        # Held for a second person (13 Dec 2026); corrected once approved.
        self.assertEqual((stats['locked'], stats['saved'], stats['held_for_approval']), (0, 0, 1))
        self.assertEqual(self._stored(), 3)
        second_person_approves()
        self.assertEqual(self._stored(), 7)
        c = PayCorrection.objects.get()
        self.assertEqual(c.pay_before, before)
        self.assertEqual(c.amount, c.pay_after - c.pay_before)
        self.assertNotEqual(c.amount, 0)
        self.assertEqual((c.target_year, c.target_month), (Y, 12))

    def test_typed_count_in_closed_month_is_still_refused(self):
        subs.save_or_request(self.boss, self.bank, Y, M, self.fk, 3, None, 'popup')
        second_person_approves()   # standing rule (13 Dec 2026)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        out = subs.save_or_request(self.boss, self.bank, Y, M, self.fk, 6, None, 'popup')
        self.assertEqual(out, subs.LOCKED)
        self.assertEqual(self._stored(), 3)
        self.assertFalse(PayCorrection.objects.exists())

    def test_held_upload_for_closed_month_corrects_when_approved(self):
        from attendance.models import UserProfile
        hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=hr, defaults={'sections_restricted': True, 'allowed_sections': ['payroll']})
        subs.save_or_request(self.boss, self.bank, Y, M, self.fk, 3, None, 'popup')
        second_person_approves()   # standing rule (13 Dec 2026)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        self.assertEqual(subs.save_or_request(hr, self.bank, Y, M, self.fk, 8, None, 'upload'), subs.HELD)
        self.assertEqual(self._stored(), 3)
        subs.approve(Req.objects.get(status='pending'), 'boss')
        self.assertEqual(self._stored(), 8)
        self.assertEqual(PayCorrection.objects.count(), 1)
