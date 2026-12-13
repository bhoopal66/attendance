"""Phase 5 (12 Dec 2026): payment evidence and the payment check page."""
import datetime
import io
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from attendance.models import Employee, UploadRecord
from payroll.models import PaidSalaryRecord, PayrollRun


class PaymentCheckTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.a = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('5000'),
                                         joining_date=datetime.date(2025, 1, 1))
        self.b = Employee.objects.create(person_id='2', name='Bravo', salary=Decimal('4000'),
                                         joining_date=datetime.date(2025, 1, 1))
        PayrollRun.objects.create(year=2026, month=11, status='approved', sealed_at=timezone.now(),
                                  sealed_figures={f'inhouse:{self.a.pk}': '5000.00', f'inhouse:{self.b.pk}': '3900.00'})
        now = timezone.now()
        PaidSalaryRecord.objects.create(employee=self.a, year=2026, month=11, final_salary=Decimal('5000'),
                                        paid_at=now, paid_by='acc', snapshot={}, amount_paid=Decimal('5000'),
                                        payment_method='wps', payment_reference='SIF-11',
                                        confirmed_by='hr', confirmed_at=now)
        PaidSalaryRecord.objects.create(employee=self.b, year=2026, month=11, final_salary=Decimal('4000'),
                                        paid_at=now, paid_by='acc', snapshot={}, amount_paid=Decimal('4000'),
                                        payment_method='bank_transfer', payment_reference='')
        self.client.force_login(self.boss)

    def test_flags_missing_reference_unconfirmed_and_seal_difference(self):
        page = self.client.get('/payroll/payments/2026/11/')
        self.assertContains(page, 'No bank/WPS reference')
        self.assertContains(page, 'Awaiting HR confirmation')
        self.assertContains(page, 'differs from approved 3900.00')
        self.assertContains(page, '1 flagged')

    def test_statement_match(self):
        csv = b'Date,Reference,Amount\n2026-12-01,SIF-11,"5,000.00"\n2026-12-01,TRX-9,4000\n'
        page = self.client.post('/payroll/payments/2026/11/',
                                {'statement': SimpleUploadedFile('stmt.csv', csv, content_type='text/csv')})
        self.assertContains(page, 'Matched')
        self.assertContains(page, 'Only on the statement')
        reg = UploadRecord.objects.get()
        self.assertEqual((reg.kind, reg.rows_saved), ('bank_statement', 2))

    def test_statement_without_columns_is_refused(self):
        page = self.client.post('/payroll/payments/2026/11/',
                                {'statement': SimpleUploadedFile('s.csv', b'a,b\n1,2\n', content_type='text/csv')})
        self.assertContains(page, 'needs a reference column')

    def _xlsx(self, rows):
        import openpyxl
        wb = openpyxl.Workbook()
        for r in rows:
            wb.active.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def test_excel_statement_with_bank_header_rows(self):
        # 13 Dec 2026 (bhoopal): bank statements come as Excel. The bank's
        # account details sit above the table, and the columns are named
        # "Narration" / "Debit (AED)"; amounts are numeric cells.
        data = self._xlsx([
            ['Account Statement'], ['Account No', '1012345678'], ['Period', 'Dec 2026'], [],
            ['Txn Date', 'Value Date', 'Narration', 'Debit (AED)', 'Credit (AED)', 'Balance'],
            ['01/12/2026', '01/12/2026', 'SIF-11', 5000.0, None, 100000],
            ['02/12/2026', '02/12/2026', 'Opening interest', None, 12.5, 100012.5],
        ])
        page = self.client.post('/payroll/payments/2026/11/', {'statement': SimpleUploadedFile(
            'stmt.xlsx', data,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')})
        self.assertNotContains(page, 'tp-msg err')
        self.assertContains(page, 'Matched')
        reg = UploadRecord.objects.get()
        self.assertEqual((reg.kind, reg.rows_saved, reg.status), ('bank_statement', 1, UploadRecord.STATUS_OK))
        # The check is kept as a record of what matched and what didn't.
        self.assertIn('1 references matched', reg.note)

    def test_html_saved_as_xls_statement(self):
        html = (b'<html><body><table><tr><td>Reference</td><td>Amount</td></tr>'
                b'<tr><td>SIF-11</td><td>5,000.00</td></tr></table></body></html>')
        page = self.client.post('/payroll/payments/2026/11/', {'statement': SimpleUploadedFile(
            'stmt.xls', html, content_type='application/vnd.ms-excel')})
        self.assertContains(page, 'Matched')

    def test_unreadable_excel_is_refused(self):
        page = self.client.post('/payroll/payments/2026/11/', {'statement': SimpleUploadedFile(
            'stmt.xlsx', b'PK\x03\x04 not really a workbook', content_type='application/octet-stream')})
        self.assertContains(page, 'could not be read')
        self.assertEqual(UploadRecord.objects.get().status, UploadRecord.STATUS_FAILED)


class ReferenceRequiredTests(TestCase):
    def test_wps_mark_paid_without_reference_is_refused(self):
        from attendance.models import UserProfile
        acc = User.objects.create_superuser('acc', 'a@x.com', 'pw')
        UserProfile.objects.update_or_create(user=acc, defaults={'role': 'accounts'})
        e = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('5000'),
                                    joining_date=datetime.date(2025, 1, 1))
        PayrollRun.objects.create(year=2026, month=11, status='approved')
        self.client.force_login(acc)
        import json
        r = self.client.post('/payroll/api/mark-paid/', json.dumps({
            'year': 2026, 'month': 11, 'payment_method': 'wps',
            'employees': [{'id': e.id, 'type': 'inhouse'}]}), content_type='application/json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('reference', r.json()['error'])
        self.assertFalse(PaidSalaryRecord.objects.exists())
