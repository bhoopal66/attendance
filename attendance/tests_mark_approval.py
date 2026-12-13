"""Hand marks need a super admin's approval (bhoopal, 6 Dec 2026)."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import (AttendanceMarkRequest, AttendanceRecord, AuditLog,
                               Employee, RemoteCallRecord, RemoteEmployee, UserProfile)

DAY = datetime.date(2026, 11, 10)  # a Tuesday
from attendance.helpers_for_tests import second_person_approves


class MarkApprovalTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.hr, defaults={'sections_restricted': True, 'allowed_sections': ['employees']})
        self.emp = Employee.objects.create(person_id='1', name='In A', salary=Decimal('3000'),
                                           joining_date=datetime.date(2025, 1, 1))
        self.rem = RemoteEmployee.objects.create(extension_id='9', name='Rem A', salary=Decimal('3000'),
                                                 joining_date=datetime.date(2025, 1, 1))
        # The day's punches are already on file (from the fingerprint upload),
        # so these tests change only the mark. Typed punch changes are held
        # too since 12 Dec 2026: see tests_phase4_source_data.
        AttendanceRecord.objects.create(employee=self.emp, date=DAY, first_in=datetime.time(9, 0),
                                        last_out=datetime.time(18, 0))
        # Likewise the remote day's call figures came from the CSV upload;
        # typed figures are held too since 13 Dec 2026.
        RemoteCallRecord.objects.create(employee=self.rem, date=DAY,
                                        total_talk_duration=datetime.timedelta(minutes=100),
                                        answered_calls=5)

    def _inhouse(self, user, **flags):
        self.client.force_login(user)
        body = dict(employee_id=self.emp.id, date=DAY.isoformat(), first_in='09:00', last_out='18:00')
        body.update(flags)
        return self.client.post('/api/attendance/update/', json.dumps(body), content_type='application/json').json()

    def _remote(self, user, mark, talk_minutes=100, answered_calls=5):
        self.client.force_login(user)
        body = dict(employee_id=self.rem.id, date=DAY.isoformat(), talk_minutes=talk_minutes,
                    answered_calls=answered_calls, manual_status=mark)
        return self.client.post('/api/remote/attendance/update/', json.dumps(body),
                                content_type='application/json').json()

    def _decide(self, req, action, reason=''):
        self.client.force_login(self.boss)
        return self.client.post('/mark-approvals/', {'request_id': req.pk, 'action': action, 'reason': reason})

    def test_hr_inhouse_half_day_waits_then_approval_applies(self):
        r = self._inhouse(self.hr, is_half_day=True)
        self.assertEqual(r['pending_mark']['requested'], 'half_day')
        rec = AttendanceRecord.objects.get(employee=self.emp, date=DAY)
        self.assertFalse(rec.is_half_day)
        self.assertEqual(str(rec.first_in), '09:00:00')  # rest of the edit applied
        req = AttendanceMarkRequest.objects.get()
        self.assertEqual(req.status, 'pending')
        self._decide(req, 'approve')
        rec.refresh_from_db(); req.refresh_from_db()
        self.assertTrue(rec.is_half_day)
        self.assertEqual((req.status, req.decided_by), ('approved', 'boss'))
        self.assertTrue(AuditLog.objects.filter(note__contains='Hand mark approved').exists())

    def test_reject_needs_reason_and_leaves_day_alone(self):
        self._inhouse(self.hr, is_training_day=True)
        req = AttendanceMarkRequest.objects.get()
        r = self._decide(req, 'reject')
        self.assertContains(r, 'Give a reason')
        self._decide(req, 'reject', 'Was in office all day')
        req.refresh_from_db()
        self.assertEqual(req.status, 'rejected')
        self.assertFalse(AttendanceRecord.objects.get(employee=self.emp, date=DAY).is_training_day)

    def test_super_admin_mark_supersedes_pending_and_waits_for_a_second_person(self):
        # Standing rule (bhoopal, 13 Dec 2026): an approver's own mark is held too.
        self._inhouse(self.hr, is_half_day=True)
        r = self._inhouse(self.boss, is_training_day=True)
        self.assertIsNotNone(r['pending_mark'])
        self.assertFalse(AttendanceRecord.objects.get(employee=self.emp, date=DAY).is_training_day)
        self.assertEqual(AttendanceMarkRequest.objects.get(requested_by='hr').status, 'superseded')
        mine = AttendanceMarkRequest.objects.get(status='pending')
        self.assertContains(self._decide(mine, 'approve'), 'cannot approve your own request')
        second_person_approves()
        self.assertTrue(AttendanceRecord.objects.get(employee=self.emp, date=DAY).is_training_day)

    def test_hr_edit_without_mark_change_needs_no_approval(self):
        r = self._inhouse(self.hr)
        self.assertIsNone(r['pending_mark'])
        self.assertFalse(AttendanceMarkRequest.objects.exists())

    def test_remote_absent_waits_then_applies(self):
        r = self._remote(self.hr, 'absent')
        self.assertIsNotNone(r['pending_mark'])
        rec = RemoteCallRecord.objects.get(employee=self.rem, date=DAY)
        self.assertIsNone(rec.manual_status)
        self._decide(AttendanceMarkRequest.objects.get(), 'approve')
        rec.refresh_from_db()
        self.assertEqual(rec.manual_status, 'absent')

    def test_remote_present_waits_then_counts_as_a_worked_day(self):
        # Present became a stored mark on 7 Dec 2026 (a day worked without
        # calls). It pays a day the call figures would deduct, so from anyone
        # who cannot approve it is held exactly like Half Day and Absent.
        rec = RemoteCallRecord.objects.get(employee=self.rem, date=DAY)
        rec.total_talk_duration, rec.answered_calls = None, 0  # the upload showed no calls
        rec.save()
        r = self._remote(self.hr, 'present', talk_minutes=0, answered_calls=0)
        self.assertEqual(r['pending_mark']['requested'], 'present')
        rec = RemoteCallRecord.objects.get(employee=self.rem, date=DAY)
        self.assertIsNone(rec.manual_status)
        self.assertEqual(rec.attendance_status, 'absent')  # no calls, and no mark yet
        self.assertFalse(rec.counts_as_worked)
        req = AttendanceMarkRequest.objects.get()
        self.assertEqual((req.status, req.requested_mark), ('pending', 'present'))
        self.assertEqual(req.get_requested_mark_display(), 'Present')
        req.full_clean()  # 'present' is a mark the request model knows
        self._decide(req, 'approve')
        rec.refresh_from_db(); req.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertEqual((rec.manual_status, rec.attendance_status), ('present', 'present'))
        self.assertTrue(rec.counts_as_worked)
        self.assertEqual(rec.answered_calls, 0)  # the call figures stay as they were

    def test_remote_present_by_super_admin_waits_for_a_second_person(self):
        self._remote(self.boss, 'present', talk_minutes=0, answered_calls=0)
        rec = RemoteCallRecord.objects.get(employee=self.rem, date=DAY)
        self.assertIsNone(rec.manual_status)
        second_person_approves()
        rec.refresh_from_db()
        self.assertEqual((rec.manual_status, rec.attendance_status), ('present', 'present'))

    def test_remote_approval_refused_once_day_became_leave(self):
        from attendance.models import AnnualLeave
        self._remote(self.hr, 'half_day')
        AnnualLeave.objects.create(remote_employee=self.rem, start_date=DAY, end_date=DAY)
        req = AttendanceMarkRequest.objects.get()
        r = self._decide(req, 'approve')
        self.assertContains(r, 'leave day')
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')
        self.assertIsNone(RemoteCallRecord.objects.get(employee=self.rem, date=DAY).manual_status)

    def test_remote_super_admin_mark_waits_for_a_second_person(self):
        self._remote(self.boss, 'half_day')
        self.assertIsNone(RemoteCallRecord.objects.get(employee=self.rem, date=DAY).manual_status)
        second_person_approves()
        self.assertEqual(RemoteCallRecord.objects.get(employee=self.rem, date=DAY).manual_status, 'half_day')

    def test_page_is_super_admin_only_and_banner_shows(self):
        self._inhouse(self.hr, is_half_day=True)
        self.client.force_login(self.hr)
        self.assertEqual(self.client.get('/mark-approvals/').status_code, 403)
        self.client.force_login(self.boss)
        page = self.client.get('/report/')
        self.assertContains(page, '1 item waiting for your check or approval')
        self.assertContains(self.client.get('/mark-approvals/'), 'In A')

    def test_approving_twice_is_refused(self):
        self._inhouse(self.hr, is_half_day=True)
        req = AttendanceMarkRequest.objects.get()
        self._decide(req, 'approve')
        r = self._decide(req, 'approve')
        self.assertContains(r, 'already been decided')
