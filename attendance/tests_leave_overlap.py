"""Item 5 of "Build 1 to 9": one leave per day across all three leave routes."""
import datetime

from django.contrib.auth.models import User
from django.test import TestCase

from attendance import services_leave_approval as leaves
from attendance import services_mark_approval as marks
from attendance.models import (AnnualLeave, AnnualLeaveRequest, AttendanceMarkRequest,
                               AttendanceRecord, Employee, LeaveRequest)
from attendance.services_leave_overlap import clash

DAY = datetime.date(2026, 11, 10)


class LeaveOverlapTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.e = Employee.objects.create(person_id='1', name='Asha', department='Admin',
                                         salary=6000, joining_date=datetime.date(2025, 1, 1))

    def _annual(self, a=DAY, b=DAY + datetime.timedelta(days=2)):
        return AnnualLeave.objects.create(employee=self.e, start_date=a, end_date=b,
                                          is_paid=True, salary_percentage=100)

    def test_clash_sees_all_three_routes(self):
        self.assertIsNone(clash(self.e, True, DAY, DAY))
        AttendanceRecord.objects.create(employee=self.e, date=DAY, is_paid_leave=True)
        self.assertIn('Paid Leave mark', clash(self.e, True, DAY, DAY))
        AttendanceRecord.objects.all().delete()
        LeaveRequest.objects.create(employee=self.e, leave_type='casual', start_date=DAY,
                                    end_date=DAY, reason='x', status='approved', requested_days=1)
        self.assertIn('approved', clash(self.e, True, DAY, DAY))
        LeaveRequest.objects.all().delete()
        self._annual()
        self.assertIn('annual leave', clash(self.e, True, DAY, DAY))

    def test_paid_leave_mark_refused_on_annual_leave_day(self):
        self._annual()
        req = marks.request_mark(self.e, True, DAY, AttendanceMarkRequest.MARK_NONE,
                                 AttendanceMarkRequest.MARK_PAID_LEAVE, 'hr')
        with self.assertRaisesMessage(ValueError, 'one leave only'):
            marks.approve(req, 'boss')
        self.assertFalse(AttendanceRecord.objects.filter(is_paid_leave=True).exists())
        self.client.force_login(self.boss)
        import json
        r = self.client.post('/api/attendance/update/', json.dumps({
            'employee_id': self.e.id, 'date': str(DAY), 'is_paid_leave': True}),
            content_type='application/json')
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn('one leave only', r.json()['error'])

    def test_annual_leave_refused_over_a_paid_leave_mark(self):
        AttendanceRecord.objects.create(employee=self.e, date=DAY, is_paid_leave=True)
        req = leaves.request_leave({'employee': self.e}, DAY, DAY, True, 100, 'x', '', 'hr')
        with self.assertRaisesMessage(ValueError, 'Paid Leave mark'):
            leaves.approve(req, 'boss')
        self.assertFalse(AnnualLeave.objects.exists())
        self.assertEqual(AnnualLeaveRequest.objects.get().status, AnnualLeaveRequest.STATUS_PENDING)

    def test_portal_leave_approval_refused_on_annual_leave(self):
        self._annual()
        lr = LeaveRequest.objects.create(employee=self.e, leave_type='casual', start_date=DAY,
                                         end_date=DAY, reason='x', requested_days=1)
        self.client.force_login(self.boss)
        r = self.client.post(f'/leave/{lr.id}/approve/', {})
        self.assertFalse(r.json()['success'])
        lr.refresh_from_db()
        self.assertEqual(lr.status, 'pending')
