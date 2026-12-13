"""Paid leave counts only with a super admin's approval (bhoopal, 6 Dec 2026).

- A calendar Paid Leave mark by HR waits for approval; a super admin's applies at once.
- Annual leave entered by HR on the Annual Leave page waits for approval and
  creates no AnnualLeave row until approved; only a super admin may delete one.
- The Deductions tab no longer offers a hand-typed "Paid Leave" addition.
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance import services_leave_approval as leaves
from attendance import services_mark_approval as marks
from attendance.models import (
    AnnualLeave, AnnualLeaveRequest, AttendanceMarkRequest, AttendanceRecord, Employee, UserProfile,
)

DAY = datetime.date(2026, 11, 10)  # a Tuesday
from attendance.helpers_for_tests import second_person_approves


class PaidLeaveApprovalTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.hr, defaults={'sections_restricted': True,
                                    'allowed_sections': ['employees', 'annual_leave']})
        self.emp = Employee.objects.create(person_id='1', name='In A', salary=Decimal('3000'),
                                           joining_date=datetime.date(2025, 1, 1))

    # -- calendar Paid Leave mark ------------------------------------------
    def _mark(self, user, **flags):
        self.client.force_login(user)
        body = dict(employee_id=self.emp.id, date=DAY.isoformat(), first_in=None, last_out=None)
        body.update(flags)
        return self.client.post('/api/attendance/update/', json.dumps(body),
                                content_type='application/json').json()

    def test_hr_paid_leave_mark_waits(self):
        res = self._mark(self.hr, is_paid_leave=True)
        self.assertTrue(res['pending_mark'])
        # Since 12 Dec 2026 a held change on a day with no record creates none
        # until it is approved (nothing changes before approval).
        self.assertFalse(AttendanceRecord.objects.filter(employee=self.emp, date=DAY).exists())
        req = AttendanceMarkRequest.objects.get(status='pending')
        self.assertEqual(req.requested_mark, 'paid_leave')
        marks.approve(req, 'boss')
        rec = AttendanceRecord.objects.get(employee=self.emp, date=DAY)
        self.assertTrue(rec.is_paid_leave)

    def test_super_admin_paid_leave_mark_waits_for_a_second_person(self):
        # Standing rule (bhoopal, 13 Dec 2026): an approver's own mark is held too.
        from attendance.helpers_for_tests import second_person_approves
        res = self._mark(self.boss, is_paid_leave=True)
        self.assertTrue(res['pending_mark'])
        self.assertFalse(AttendanceRecord.objects.filter(employee=self.emp, date=DAY).exists())
        second_person_approves()
        self.assertTrue(AttendanceRecord.objects.get(employee=self.emp, date=DAY).is_paid_leave)

    def test_hr_removing_paid_leave_also_waits(self):
        AttendanceRecord.objects.create(employee=self.emp, date=DAY, is_paid_leave=True)
        self._mark(self.hr, is_paid_leave=False)
        self.assertTrue(AttendanceRecord.objects.get(employee=self.emp, date=DAY).is_paid_leave)
        self.assertEqual(AttendanceMarkRequest.objects.get(status='pending').requested_mark, 'none')

    # -- Annual Leave page ---------------------------------------------------
    def _add_leave(self, user, start='2026-11-02', end='2026-11-05'):
        self.client.force_login(user)
        return self.client.post('/annual-leave/add/', {
            'employee_type': 'inhouse', 'employee_id': self.emp.id, 'start_date': start,
            'end_date': end, 'is_paid': 'true', 'salary_percentage': '50', 'reason': 'trip',
        })

    def test_hr_annual_leave_waits_for_approval(self):
        res = self._add_leave(self.hr)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['pending'])
        self.assertFalse(AnnualLeave.objects.exists())
        req = AnnualLeaveRequest.objects.get(status='pending')
        leaves.approve(req, 'boss')
        al = AnnualLeave.objects.get(employee=self.emp)
        self.assertEqual((al.start_date, al.end_date), (datetime.date(2026, 11, 2), datetime.date(2026, 11, 5)))
        self.assertEqual(al.salary_percentage, Decimal('50'))

    def test_rejected_annual_leave_creates_nothing(self):
        self._add_leave(self.hr)
        req = AnnualLeaveRequest.objects.get()
        with self.assertRaises(ValueError):
            leaves.reject(req, 'boss', '')
        leaves.reject(req, 'boss', 'Not agreed')
        self.assertFalse(AnnualLeave.objects.exists())

    def test_super_admin_annual_leave_waits_for_a_second_person(self):
        # Standing rule (bhoopal, 13 Dec 2026): an approver's own entry waits too.
        res = self._add_leave(self.boss)
        self.assertTrue(res.json()['pending'])
        self.assertFalse(AnnualLeave.objects.exists())
        req = AnnualLeaveRequest.objects.get(status='pending')
        self.client.force_login(self.boss)
        page = self.client.post('/mark-approvals/', {'kind': 'leave', 'request_id': req.id, 'action': 'approve'})
        self.assertContains(page, 'cannot approve your own request')
        second_person_approves()
        self.assertTrue(AnnualLeave.objects.filter(employee=self.emp).exists())

    def test_approval_refuses_overlap(self):
        self._add_leave(self.boss)
        second_person_approves()
        # Since 13 Dec 2026 an overlapping entry is refused when it is typed,
        # and again at approval for a request raised before the other leave.
        r = self._add_leave(self.hr, start='2026-11-04', end='2026-11-06')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(AnnualLeaveRequest.objects.filter(requested_by='hr').exists())
        al = AnnualLeave.objects.get()
        req = leaves.request_leave({'employee': al.employee}, al.start_date, al.end_date,
                                   True, 100, 'x', '', 'hr')
        with self.assertRaises(ValueError):
            leaves.approve(req, 'boss')

    def test_only_super_admin_asks_to_delete_and_a_second_person_approves(self):
        self._add_leave(self.boss)
        second_person_approves()
        al = AnnualLeave.objects.get()
        self.client.force_login(self.hr)
        self.assertEqual(self.client.post(f'/annual-leave/{al.id}/delete/').status_code, 403)
        self.client.force_login(self.boss)
        r = self.client.post(f'/annual-leave/{al.id}/delete/')
        self.assertTrue(r.json()['held'])
        self.assertTrue(AnnualLeave.objects.exists())
        second_person_approves()
        self.assertFalse(AnnualLeave.objects.exists())
        from attendance.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(note__startswith='Annual leave deleted (asked by boss').exists())

    def test_approvals_page_lists_and_approves_leave(self):
        self._add_leave(self.hr)
        req = AnnualLeaveRequest.objects.get()
        self.client.force_login(self.boss)
        page = self.client.get('/mark-approvals/')
        self.assertContains(page, 'Annual leave waiting (1)')
        self.client.post('/mark-approvals/', {'kind': 'leave', 'request_id': req.id, 'action': 'approve'})
        self.assertTrue(AnnualLeave.objects.filter(employee=self.emp).exists())

    # -- Deductions tab ------------------------------------------------------
    def test_paid_leave_addition_not_offered(self):
        from payroll.models import DeductionType
        self.assertFalse(DeductionType.objects.get(code='paid_leave').allow_manual_entry)
