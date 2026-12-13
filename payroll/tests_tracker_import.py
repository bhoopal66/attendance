"""Submission Tracker import (phase 4, 12 Dec 2026). HTTP is mocked."""
import datetime
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings

from attendance.models import AuditLog, RemoteEmployee, UploadRecord, UserProfile
from payroll.models import Bank, BankSubmission, BankSubmissionChangeRequest, PayrollRun
from payroll import services_tracker_import as tracker

Y, M = 2026, 11
BODY = json.dumps([
    {'tcr_id': 'TCR9', 'bank': 'NBF', 'submitted': 7, 'approved': 2},
    {'tcr_id': 'TCR9', 'bank': 'RAKBANK', 'submitted': 3},
    {'tcr_id': 'NOPE', 'bank': 'NBF', 'submitted': 1},
    {'tcr_id': 'TCR9', 'bank': 'Unknown Bank', 'submitted': 1},
]).encode()

CONF = dict(SUBMISSION_TRACKER_URL='https://tracker.test/', SUBMISSION_TRACKER_API_KEY='k',
            SUBMISSION_TRACKER_COUNTS_PATH='api/bank-counts')


class _Resp:
    def __init__(self, body): self.body = body
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): return False


@override_settings(**CONF)
class TrackerImportTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(user=self.hr, defaults={'sections_restricted': True,
                                                                     'allowed_sections': ['payroll']})
        self.rem = RemoteEmployee.objects.create(extension_id='9', name='Agent One', tcr_id='TCR9',
                                                 salary=Decimal('3000'), joining_date=datetime.date(2025, 1, 1))
        self.nbf = Bank.objects.create(name='NBF', per_account_charge=Decimal('100'))
        self.rak = Bank.objects.create(name='RAK Bank', per_account_charge=Decimal('100'))

    def _post(self, user):
        self.client.force_login(user)
        with mock.patch('urllib.request.urlopen', return_value=_Resp(BODY)) as op:
            r = self.client.post('/payroll/api/tracker-import/', json.dumps({'year': Y, 'month': M}),
                                 content_type='application/json')
        return r, op

    def test_approver_import_applies_counts_with_audit_and_register(self):
        r, op = self._post(self.boss)
        self.assertEqual(r.status_code, 200)
        req = op.call_args[0][0]
        self.assertEqual(req.full_url, 'https://tracker.test/api/bank-counts?year=2026&month=11')
        self.assertEqual(req.get_header('Authorization'), 'Bearer k')
        st = r.json()['stats']
        self.assertEqual((st['changed'], st['unmatched_agents'], st['unmatched_banks']),
                         (2, ['NOPE'], ['Unknown Bank']))
        nbf = BankSubmission.objects.get(bank=self.nbf, remote_employee=self.rem, year=Y, month=M)
        self.assertEqual((nbf.submission_count, nbf.approved_count), (7, 2))
        self.assertEqual(BankSubmission.objects.get(bank=self.rak, remote_employee=self.rem).submission_count, 3)
        self.assertEqual(AuditLog.objects.filter(note__contains='imported from the Submission Tracker').count(), 2)
        reg = UploadRecord.objects.get()
        self.assertEqual((reg.kind, reg.rows_saved, reg.uploaded_by, reg.period), ('tracker', 2, 'boss', '2026-11'))
        self.assertFalse(BankSubmissionChangeRequest.objects.exists())

    def test_non_approver_cannot_import(self):
        r, op = self._post(self.hr)
        self.assertEqual(r.status_code, 403)
        op.assert_not_called()
        self.assertFalse(BankSubmission.objects.exists())

    def test_closed_month_is_left_alone(self):
        PayrollRun.objects.create(year=Y, month=M, status='approved')
        r, _ = self._post(self.boss)
        self.assertEqual(r.json()['stats']['locked'], 2)
        self.assertFalse(BankSubmission.objects.exists())

    @override_settings(SUBMISSION_TRACKER_URL='', SUBMISSION_TRACKER_API_KEY='')
    def test_not_configured_says_what_is_missing(self):
        self.client.force_login(self.boss)
        r = self.client.post('/payroll/api/tracker-import/', json.dumps({'year': Y, 'month': M}),
                             content_type='application/json')
        self.assertEqual(r.status_code, 503)
        self.assertIn('SUBMISSION_TRACKER_API_KEY', r.json()['error'])
        self.assertEqual(UploadRecord.objects.get().status, 'failed')

    def test_command_dry_run_writes_nothing(self):
        with mock.patch('urllib.request.urlopen', return_value=_Resp(BODY)):
            call_command('import_tracker_counts', '--year', str(Y), '--month', str(M), stdout=open('/dev/null', 'w'))
        self.assertFalse(BankSubmission.objects.exists())
        self.assertFalse(UploadRecord.objects.exists())
        with mock.patch('urllib.request.urlopen', return_value=_Resp(BODY)):
            call_command('import_tracker_counts', '--year', str(Y), '--month', str(M), '--apply',
                         stdout=open('/dev/null', 'w'))
        self.assertEqual(BankSubmission.objects.count(), 2)

    def test_bad_response_is_an_error(self):
        with mock.patch('urllib.request.urlopen', return_value=_Resp(b'<html>login</html>')):
            with self.assertRaises(CommandError):
                call_command('import_tracker_counts', '--year', str(Y), '--month', str(M), '--apply')
