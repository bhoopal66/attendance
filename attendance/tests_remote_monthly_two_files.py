"""
Monthly remote call upload takes two PBX exports — Inbound and Outbound — and
stores their per-employee per-day figures added together.
"""
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from attendance.models import RemoteCallRecord, RemoteEmployee
from attendance.views.upload import (
    _combine_remote_monthly_rows,
    _remote_csv_communication_type,
)


def _csv(direction, rows):
    head = (
        '﻿Name,Extension Call Activity\n'
        'Time Range,11/2026\n'
        'Extensions/Extension Groups,"2810-Ananthu,2847-Yukta"\n'
        f'Communication Type,{direction}\n'
        'Date,Extension,Answered,No Answered,Busy,Abandoned,Failed,Voicemail,Total Ring Time,Total Talk Time\n'
    )
    return (head + '\n'.join(rows) + '\n').encode('utf-8')


OUTBOUND = _csv('Outbound', [
    '11/02/2026,2810-Ananthu,10,1,0,0,0,0,00:02:20,00:40:00',
    '11/02/2026,2847-Yukta,3,0,0,0,0,0,00:01:00,00:10:00',
    '11/02/2026,Total,13,1,0,0,0,0,00:03:20,00:50:00',
    'Total,,13,1,0,0,0,0,00:03:20,00:50:00',
])
INBOUND = _csv('Inbound', [
    '11/02/2026,2810-Ananthu,4,2,1,0,0,0,00:00:40,00:55:30',
    '11/03/2026,2810-Ananthu,1,0,0,0,0,0,00:00:10,00:05:00',
    '11/03/2026,Total,1,0,0,0,0,0,00:00:10,00:05:00',
])


class CommunicationTypeTests(TestCase):
    def test_reads_direction_from_metadata(self):
        self.assertEqual(_remote_csv_communication_type(SimpleUploadedFile('a.csv', INBOUND)), 'inbound')
        self.assertEqual(_remote_csv_communication_type(SimpleUploadedFile('a.csv', OUTBOUND)), 'outbound')

    def test_missing_metadata_is_blank(self):
        f = SimpleUploadedFile('a.csv', b'Date,Extension,Answered\n11/02/2026,2810-A,1\n')
        self.assertEqual(_remote_csv_communication_type(f), '')


class CombineRowsTests(TestCase):
    def test_sums_matching_keys_and_keeps_singletons(self):
        k1, k2 = ('2810', date(2026, 11, 2)), ('2847', date(2026, 11, 2))
        base = dict(answered_calls=1, no_answered=0, busy=0, failed=0, voicemail=0,
                    total_ring_duration=timedelta(seconds=10), total_talk_duration=timedelta(minutes=5))
        out = _combine_remote_monthly_rows({k1: dict(base, name='A'), k2: dict(base, name='Y')},
                                           {k1: dict(base, name='A', answered_calls=2)})
        self.assertEqual(out[k1]['answered_calls'], 3)
        self.assertEqual(out[k1]['total_talk_duration'], timedelta(minutes=10))
        self.assertEqual(out[k2]['total_talk_duration'], timedelta(minutes=5))


class MonthlyUploadViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@example.com', 'pw')
        self.client.force_login(self.user)
        self.url = reverse('upload_remote_monthly')

    def _post(self, inbound, outbound):
        data = {'remote_month': '2026-11'}
        if inbound is not None:
            data['remote_monthly_inbound_file'] = SimpleUploadedFile('in.csv', inbound, content_type='text/csv')
        if outbound is not None:
            data['remote_monthly_outbound_file'] = SimpleUploadedFile('out.csv', outbound, content_type='text/csv')
        return self.client.post(self.url, data, follow=True)

    def test_inbound_and_outbound_talk_time_added(self):
        self._post(INBOUND, OUTBOUND)
        ananthu = RemoteEmployee.objects.get(extension_id='2810')
        rec = RemoteCallRecord.objects.get(employee=ananthu, date=date(2026, 11, 2))
        self.assertEqual(rec.total_talk_duration, timedelta(minutes=95, seconds=30))
        self.assertEqual(rec.total_ring_duration, timedelta(minutes=3))
        self.assertEqual(rec.answered_calls, 14)
        self.assertEqual(rec.no_answered, 3)
        self.assertEqual(rec.busy, 1)
        # Present in only one file → that file's figures alone
        only_in = RemoteCallRecord.objects.get(employee=ananthu, date=date(2026, 11, 3))
        self.assertEqual(only_in.total_talk_duration, timedelta(minutes=5))
        yukta = RemoteCallRecord.objects.get(employee__extension_id='2847', date=date(2026, 11, 2))
        self.assertEqual(yukta.total_talk_duration, timedelta(minutes=10))
        self.assertEqual(RemoteCallRecord.objects.count(), 3)

    def test_two_outbound_files_rejected_without_writing(self):
        resp = self._post(OUTBOUND, OUTBOUND)
        self.assertEqual(RemoteCallRecord.objects.count(), 0)
        self.assertContains(resp, 'has Communication Type &quot;Outbound&quot;')

    def test_swapped_fields_rejected(self):
        self._post(OUTBOUND, INBOUND)
        self.assertEqual(RemoteCallRecord.objects.count(), 0)

    def test_one_file_missing_rejected(self):
        resp = self._post(INBOUND, None)
        self.assertEqual(RemoteCallRecord.objects.count(), 0)
        self.assertContains(resp, 'Please select both files')
