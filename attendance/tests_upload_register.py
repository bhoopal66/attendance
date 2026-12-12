"""Upload register (phase 4, 12 Dec 2026)."""
import datetime
import io
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from attendance.models import RemoteEmployee, UploadRecord, UserProfile

CSV = (b'Extension,Answered,No Answered,Busy,Failed,Voicemail,Total Ring Duration,Total Talk Duration\n'
       b'101-Agent One,5,1,0,0,0,00:01:00,01:40:00\n')


class UploadRegisterTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        RemoteEmployee.objects.create(extension_id='101', name='Agent One', salary=Decimal('3000'),
                                      tcr_id='TCR9', joining_date=datetime.date(2025, 1, 1))
        self.client.force_login(self.boss)

    def _calls(self):
        f = SimpleUploadedFile('calls.csv', CSV, content_type='text/csv')
        return self.client.post('/upload/remote/', {'remote_file': f, 'remote_date': '2026-11-10'}, follow=True)

    def test_call_upload_is_registered_with_fingerprint(self):
        self._calls()
        rec = UploadRecord.objects.get()
        self.assertEqual((rec.kind, rec.status, rec.file_name, rec.period, rec.uploaded_by),
                         ('calls_daily', 'ok', 'calls.csv', '2026-11-10', 'boss'))
        self.assertEqual(rec.rows_saved, 1)
        self.assertEqual(len(rec.sha256), 64)

    def test_same_file_twice_is_flagged(self):
        self._calls()
        page = self._calls()
        self.assertContains(page, 'Same file as upload #')
        self.assertIn('Same file as upload #', UploadRecord.objects.order_by('-id').first().note)

    def test_bank_count_upload_is_registered_with_held_rows(self):
        hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(user=hr, defaults={'sections_restricted': True,
                                                                'allowed_sections': ['payroll']})
        from payroll.models import Bank
        Bank.objects.create(name='NBF', per_account_charge=Decimal('100'))
        wb = openpyxl.Workbook(); ws = wb.active
        ws.append(['Id', 'Agent', 'NBF Ach']); ws.append(['TCR9', 'Agent One', 7])
        buf = io.BytesIO(); wb.save(buf); buf.seek(0); buf.name = 'counts.xlsx'
        self.client.force_login(hr)
        self.client.post('/payroll/api/upload-submissions/', {'file': buf, 'year': 2026, 'month': 11})
        rec = UploadRecord.objects.get()
        self.assertEqual((rec.kind, rec.rows_saved, rec.rows_held, rec.uploaded_by, rec.period),
                         ('bank_counts', 0, 1, 'hr', '2026-11'))

    def test_register_page_lists_uploads(self):
        self._calls()
        page = self.client.get('/uploads/register/')
        self.assertContains(page, 'calls.csv')
        self.assertContains(page, 'Call statistics (one day)')
