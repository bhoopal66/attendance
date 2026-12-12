"""Phase 4 (bhoopal, 12 Dec 2026): attendance that moves pay comes from the
fingerprint upload; a typed change to punch times or a WFH flip by anyone who
can't approve waits for an approver, and remote call figures typed by hand are
audited."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import (AttendanceMarkRequest, AttendanceRecord, AuditLog,
                               Employee, RemoteEmployee, UserProfile)

DAY = datetime.date(2026, 11, 10)  # a Tuesday


class TypedAttendanceHeldTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.hr, defaults={'sections_restricted': True, 'allowed_sections': ['employees']})
        self.emp = Employee.objects.create(person_id='1', name='In A', salary=Decimal('3000'),
                                           joining_date=datetime.date(2025, 1, 1))
        self.rem = RemoteEmployee.objects.create(extension_id='9', name='Rem A', salary=Decimal('3000'),
                                                 joining_date=datetime.date(2025, 1, 1))
        self.rec = AttendanceRecord.objects.create(
            employee=self.emp, date=DAY, first_in=datetime.time(13, 5), last_out=datetime.time(18, 0))

    def _post(self, user, **body):
        self.client.force_login(user)
        data = dict(employee_id=self.emp.id, date=DAY.isoformat())
        data.update(body)
        return self.client.post('/api/attendance/update/', json.dumps(data),
                                content_type='application/json').json()

    def test_typed_punch_by_hr_is_held_then_applied_on_approval(self):
        r = self._post(self.hr, first_in='09:00', last_out='18:00')
        self.assertIsNotNone(r['pending_mark'])
        self.rec.refresh_from_db()
        self.assertEqual(self.rec.first_in, datetime.time(13, 5))  # unchanged until approved
        req = AttendanceMarkRequest.objects.get()
        self.assertTrue(req.punch_change)
        self.assertEqual((req.requested_first_in, req.previous_first_in),
                         (datetime.time(9, 0), datetime.time(13, 5)))
        self.client.force_login(self.boss)
        page = self.client.get('/mark-approvals/')
        self.assertContains(page, 'Punch times')
        self.client.post('/mark-approvals/', {'request_id': req.pk, 'action': 'approve'})
        self.rec.refresh_from_db()
        self.assertEqual(self.rec.first_in, datetime.time(9, 0))
        self.assertEqual(self.rec.work_duration, datetime.timedelta(hours=9))

    def test_typed_punch_on_a_day_with_no_record_creates_nothing_yet(self):
        self.rec.delete()
        r = self._post(self.hr, first_in='09:00', last_out='18:00')
        self.assertIsNotNone(r['pending_mark'])
        self.assertFalse(AttendanceRecord.objects.filter(employee=self.emp, date=DAY).exists())

    def test_wfh_flip_by_hr_is_held(self):
        r = self._post(self.hr, first_in='13:05', last_out='18:00', is_work_from_home=True)
        self.assertEqual(r['pending_mark']['requested'], 'wfh')
        self.rec.refresh_from_db()
        self.assertFalse(self.rec.is_work_from_home)
        req = AttendanceMarkRequest.objects.get()
        self.assertFalse(req.punch_change)
        self.client.force_login(self.boss)
        self.client.post('/mark-approvals/', {'request_id': req.pk, 'action': 'approve'})
        self.rec.refresh_from_db()
        self.assertTrue(self.rec.is_work_from_home)
        self.assertEqual(self.rec.first_in, datetime.time(13, 5))

    def test_super_admin_typed_punch_applies_and_is_audited(self):
        r = self._post(self.boss, first_in='09:00', last_out='18:00')
        self.assertIsNone(r['pending_mark'])
        self.rec.refresh_from_db()
        self.assertEqual(self.rec.first_in, datetime.time(9, 0))
        self.assertTrue(AuditLog.objects.filter(note__contains='Attendance edited directly').exists())

    def test_unchanged_save_by_hr_needs_nothing(self):
        r = self._post(self.hr, first_in='13:05', last_out='18:00')
        self.assertIsNone(r['pending_mark'])
        self.assertFalse(AttendanceMarkRequest.objects.exists())

    def test_remote_typed_call_figures_are_audited(self):
        self.client.force_login(self.hr)
        body = dict(employee_id=self.rem.id, date=DAY.isoformat(), talk_minutes=95, answered_calls=7)
        self.client.post('/api/remote/attendance/update/', json.dumps(body), content_type='application/json')
        body['talk_minutes'] = 120
        self.client.post('/api/remote/attendance/update/', json.dumps(body), content_type='application/json')
        logs = AuditLog.objects.filter(note__contains='Remote call figures typed by hand')
        self.assertEqual(logs.count(), 2)
        self.assertEqual(logs.order_by('-id').first().changes['talk_minutes'], [95, 120])
