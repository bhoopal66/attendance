"""Every bank statement line is kept with its match result (bhoopal, 13 Dec 2026)."""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from attendance.models import Employee, UploadRecord
from payroll.models import BankStatementLine, PaidSalaryRecord, PayrollRun


class StatementLinesTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        a = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('5000'),
                                    joining_date=datetime.date(2025, 1, 1))
        b = Employee.objects.create(person_id='2', name='Bravo', salary=Decimal('4000'),
                                    joining_date=datetime.date(2025, 1, 1))
        PayrollRun.objects.create(year=2026, month=11, status='approved', sealed_at=timezone.now(),
                                  sealed_figures={f'inhouse:{a.pk}': '5000.00', f'inhouse:{b.pk}': '4000.00'})
        now = timezone.now()
        for emp, amt, ref in ((a, '5000', 'SIF-11'), (b, '4000', 'TRX-2')):
            PaidSalaryRecord.objects.create(employee=emp, year=2026, month=11, final_salary=Decimal(amt),
                                            paid_at=now, paid_by='acc', snapshot={}, amount_paid=Decimal(amt),
                                            payment_method='wps', payment_reference=ref,
                                            confirmed_by='hr', confirmed_at=now)
        self.client.force_login(self.boss)

    def _post(self, body, name='stmt.csv'):
        return self.client.post('/payroll/payments/2026/11/',
                                {'statement': SimpleUploadedFile(name, body, content_type='text/csv')})

    def test_every_line_is_saved_with_its_result(self):
        # SIF-11 arrives as two lines that add up; TRX-2 is short; X-9 is unknown to the app.
        self._post(b'Reference,Amount\nSIF-11,3000\nSIF-11,2000\nTRX-2,3999\nX-9,50\n')
        lines = list(BankStatementLine.objects.order_by('line_no'))
        self.assertEqual([(l.line_no, l.reference, l.amount, l.result) for l in lines], [
            (1, 'SIF-11', Decimal('3000.00'), 'Matched'),
            (2, 'SIF-11', Decimal('2000.00'), 'Matched'),
            (3, 'TRX-2', Decimal('3999.00'), 'Amounts differ'),
            (4, 'X-9', Decimal('50.00'), 'Only on the statement'),
        ])
        self.assertEqual(lines[2].app_amount, Decimal('4000.00'))
        self.assertIsNone(lines[3].app_amount)
        upload = UploadRecord.objects.get()
        self.assertTrue(all(l.upload_id == upload.pk and l.checked_by == 'boss'
                            and (l.year, l.month) == (2026, 11) for l in lines))
        self.assertEqual(len({l.checked_at for l in lines}), 1)

    def test_saved_checks_show_on_the_page_later(self):
        self._post(b'Reference,Amount\nSIF-11,5000\nX-9,50\n', name='nov.csv')
        page = self.client.get('/payroll/payments/2026/11/')
        self.assertContains(page, 'Statement checks saved for this month')
        self.assertContains(page, 'nov.csv')
        self.assertContains(page, '1 not matched')
        self.assertContains(page, 'X-9')
        # another month shows nothing
        other = self.client.get('/payroll/payments/2026/10/')
        self.assertNotContains(other, 'Statement checks saved for this month')

    def test_two_checks_stay_separate(self):
        self._post(b'Reference,Amount\nSIF-11,5000\n', name='first.csv')
        self._post(b'Reference,Amount\nSIF-11,5000\nTRX-2,4000\n', name='second.csv')
        self.assertEqual(BankStatementLine.objects.count(), 3)
        page = self.client.get('/payroll/payments/2026/11/')
        self.assertContains(page, '1 line, all matched')
        self.assertContains(page, '2 lines, all matched')

    def test_unreadable_statement_saves_no_lines(self):
        self._post(b'a,b\n1,2\n')
        self.assertFalse(BankStatementLine.objects.exists())
