"""
Monthly remote call upload from ONE combined PBX report (Communication Type
"All") — for extensions with no separate Inbound/Outbound exports. The
two-file Inbound + Outbound path is covered by tests_remote_monthly_two_files.
"""
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from attendance.models import RemoteCallRecord


def _csv(direction, rows):
    head = (
        '﻿Name,Extension Call Activity\n'
        'Time Range,11/2026\n'
        'Extensions/Extension Groups,"2809-Karthikeyan,2814-Umme Kulsum,2816-Anubhuti Banerjee"\n'
        f'Communication Type,{direction}\n'
        'Date,Extension,Answered,No Answered,Busy,Abandoned,Failed,Voicemail,Total Ring Time,Total Talk Time\n'
    )
    return (head + '\n'.join(rows) + '\n').encode('utf-8')


ROWS = [
    '11/03/2026,2809-Karthikeyan,11,8,0,2,0,8,00:05:16,01:24:49',
    '11/03/2026,2814-Umme Kulsum,20,10,0,4,0,10,00:07:04,01:29:29',
    '11/03/2026,Total,31,18,0,6,0,18,00:12:20,02:54:18',
    '11/04/2026,2809-Karthikeyan,4,1,0,1,0,1,00:01:04,00:19:12',
    '11/04/2026,Total,4,1,0,1,0,1,00:01:04,00:19:12',
    'Total,,35,19,0,7,0,19,00:13:24,03:13:30',
]


class SingleReportUploadTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('admin', 'a@example.com', 'pw'))
        self.url = reverse('upload_remote_monthly_single')

    def _post(self, content, month='2026-11'):
        data = {'remote_single_month': month}
        if content is not None:
            data['remote_monthly_single_file'] = SimpleUploadedFile('all.csv', content, content_type='text/csv')
        return self.client.post(self.url, data, follow=True)

    def test_all_report_stored_as_is(self):
        resp = self._post(_csv('All', ROWS))
        self.assertContains(resp, 'Processed 3 records across 2 days')
        rec = RemoteCallRecord.objects.get(employee__extension_id='2809', date=date(2026, 11, 3))
        self.assertEqual(rec.total_talk_duration, timedelta(hours=1, minutes=24, seconds=49))
        self.assertEqual(rec.total_ring_duration, timedelta(minutes=5, seconds=16))
        self.assertEqual(rec.answered_calls, 11)
        self.assertEqual(rec.no_answered, 8)
        self.assertEqual(rec.voicemail, 8)
        self.assertEqual(RemoteCallRecord.objects.count(), 3)

    def test_reupload_overwrites_not_adds(self):
        self._post(_csv('All', ROWS))
        self._post(_csv('All', ROWS))
        rec = RemoteCallRecord.objects.get(employee__extension_id='2814', date=date(2026, 11, 3))
        self.assertEqual(rec.total_talk_duration, timedelta(hours=1, minutes=29, seconds=29))
        self.assertEqual(RemoteCallRecord.objects.count(), 3)

    def test_report_without_metadata_accepted(self):
        content = ('Date,Extension,Answered,No Answered,Busy,Failed,Voicemail,'
                   'Total Ring Duration,Total Talk Duration\n'
                   '11/03/2026,2809-Karthikeyan,1,0,0,0,0,00:00:10,00:50:00\n').encode()
        self._post(content)
        self.assertEqual(RemoteCallRecord.objects.get().total_talk_duration, timedelta(minutes=50))

    def test_one_direction_report_rejected_without_writing(self):
        for direction in ('Inbound', 'Outbound'):
            resp = self._post(_csv(direction, ROWS))
            self.assertContains(resp, f'has Communication Type &quot;{direction}&quot;')
        self.assertEqual(RemoteCallRecord.objects.count(), 0)

    def test_missing_file_rejected(self):
        resp = self._post(None)
        self.assertContains(resp, 'Please select the call activity report')

    def test_upload_page_offers_both_monthly_options(self):
        resp = self.client.get(reverse('upload'))
        self.assertContains(resp, reverse('upload_remote_monthly_single'))
        self.assertContains(resp, reverse('upload_remote_monthly'))
