"""Bank count changes need approval (bhoopal, 6 Dec 2026).

12 Dec 2026: a count typed or uploaded by a non-approver waits for an
approver, a first count included; an approver's own entry applies at once.
Changing a saved count waits for an approver (a super admin, or an admin given the
Approvals section), who cannot approve their own request.
"""
import io
import json
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AttendanceMarkRequest, Employee, RemoteEmployee, UserProfile
from payroll import services_submission_approval as subs
from payroll.models import Bank, BankSubmission, BankSubmissionChangeRequest as Req

Y, M = 2026, 11


class _Base(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.hr, defaults={'sections_restricted': True, 'allowed_sections': ['payroll']})
        self.admin = User.objects.create_superuser('adm', 'a@x.com', 'pw')
        UserProfile.objects.update_or_create(
            user=self.admin, defaults={'sections_restricted': True,
                                       'allowed_sections': ['payroll', 'approvals']})
        self.bank = Bank.objects.create(name='NBF', per_account_charge=Decimal('100'))
        self.rem = RemoteEmployee.objects.create(extension_id='9', name='Agent One', tcr_id='TCR9',
                                                 department='Sales', currency='INR')

    def _popup(self, user, count, approved=None):
        self.client.force_login(user)
        sub = {'bank_id': self.bank.id, 'count': count}
        if approved is not None:
            sub['approved'] = approved
        return self.client.post('/payroll/api/submissions/save/', json.dumps({
            'employee_id': self.rem.id, 'employee_type': 'remote', 'year': Y, 'month': M,
            'submissions': [sub]}), content_type='application/json').json()

    def _stored(self):
        bs = BankSubmission.objects.filter(remote_employee=self.rem, bank=self.bank, year=Y, month=M).first()
        return (bs.submission_count, bs.approved_count) if bs else None


class SubmissionApprovalTests(_Base):
    def test_first_count_by_hr_waits(self):
        res = self._popup(self.hr, 3, 1)
        self.assertEqual(res['held'], 1)
        self.assertIsNone(self._stored())
        req = Req.objects.get(status='pending')
        self.assertEqual((req.old_submission_count, req.new_submission_count), (0, 3))

    def test_first_count_by_approver_saves_at_once(self):
        res = self._popup(self.boss, 3, 1)
        self.assertEqual(res['held'], 0)
        self.assertEqual(self._stored(), (3, 1))

    def test_hr_change_waits_and_admin_approves(self):
        self._popup(self.boss, 3, 1)
        res = self._popup(self.hr, 5, 2)
        self.assertEqual(res['held'], 1)
        self.assertEqual(self._stored(), (3, 1))
        req = Req.objects.get(status='pending')
        self.assertEqual((req.old_submission_count, req.new_submission_count), (3, 5))
        self.client.force_login(self.admin)  # admin with the Approvals section
        self.client.post('/mark-approvals/', {'kind': 'bank', 'request_id': req.id, 'action': 'approve'})
        self.assertEqual(self._stored(), (5, 2))

    def test_approver_change_applies_and_supersedes(self):
        self._popup(self.boss, 3)
        self._popup(self.hr, 4)
        self._popup(self.boss, 6)
        self.assertEqual(self._stored()[0], 6)
        self.assertEqual(Req.objects.get().status, 'superseded')

    def test_unchanged_is_not_a_request(self):
        self._popup(self.boss, 3, 1)
        self.assertEqual(self._popup(self.hr, 3, 1)['held'], 0)
        self.assertFalse(Req.objects.exists())

    def test_reject_keeps_saved_count(self):
        self._popup(self.boss, 3)
        self._popup(self.hr, 0)
        req = Req.objects.get()
        subs.reject(req, 'boss', 'wrong file')
        self.assertEqual(self._stored()[0], 3)

    def test_cannot_approve_own_request(self):
        self.admin_profile = UserProfile.objects.get(user=self.admin)
        self._popup(self.admin, 3)          # first count, applies
        # Make the admin a requester by removing the grant, then restore it.
        self.admin_profile.allowed_sections = ['payroll']
        self.admin_profile.save()
        self._popup(self.admin, 4)
        self.admin_profile.allowed_sections = ['payroll', 'approvals']
        self.admin_profile.save()
        req = Req.objects.get(status='pending')
        page = self.client.post('/mark-approvals/', {'kind': 'bank', 'request_id': req.id, 'action': 'approve'})
        self.assertContains(page, 'cannot approve your own request')
        self.assertEqual(self._stored()[0], 3)

    def test_upload_by_hr_holds_new_and_changed(self):
        self._popup(self.boss, 2)
        other = RemoteEmployee.objects.create(extension_id='10', name='Agent Two', department='Sales')
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Id', 'Agent', 'NBF Ach'])
        ws.append(['TCR9', 'Agent One', 7])
        ws.append(['', 'Agent Two', 4])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = 'counts.xlsx'
        self.client.force_login(self.hr)
        res = self.client.post('/payroll/api/upload-submissions/', {'file': buf, 'year': Y, 'month': M}).json()
        self.assertEqual(res['stats']['saved'], 0)
        self.assertEqual(res['stats']['held_for_approval'], 2)
        self.assertEqual(self._stored()[0], 2)
        self.assertFalse(BankSubmission.objects.filter(remote_employee=other).exists())

    def test_admin_with_approvals_section_sees_page_and_hr_does_not(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get('/mark-approvals/').status_code, 200)
        self.client.force_login(self.hr)
        self.assertEqual(self.client.get('/mark-approvals/').status_code, 403)


class PaidMonthLockTests(_Base):
    """A month already paid for the employee, frozen or approved keeps its
    bank counts: no direct change, no new request, and a pending request
    can't be approved once the month is paid."""

    def _pay(self):
        from django.utils import timezone
        from payroll.models import PaidSalaryRecord
        PaidSalaryRecord.objects.create(remote_employee=self.rem, year=Y, month=M,
                                        final_salary=Decimal('1000'), currency='INR',
                                        paid_at=timezone.now(), snapshot={})

    def test_paid_month_refuses_direct_change(self):
        self._popup(self.boss, 3, 1)
        self._pay()
        res = self._popup(self.boss, 6, 2)
        self.assertEqual(res['locked'], 1)
        self.assertEqual(self._stored(), (3, 1))
        self.assertFalse(Req.objects.exists())

    def test_frozen_month_refuses_change_request(self):
        from django.utils import timezone
        from payroll.models import FrozenPayrollMonth
        self._popup(self.boss, 3, 1)
        FrozenPayrollMonth.objects.create(year=Y, month=M, snapshot={}, frozen_at=timezone.now())
        res = self._popup(self.hr, 6, 2)
        self.assertEqual((res['held'], res['locked']), (0, 1))
        self.assertFalse(Req.objects.exists())

    def test_approved_payroll_run_refuses_direct_change(self):
        from payroll.models import PayrollRun
        self._popup(self.boss, 3, 1)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)
        res = self._popup(self.boss, 6, 2)
        self.assertEqual(res['locked'], 1)
        self.assertEqual(self._stored(), (3, 1))

    def test_upload_into_a_paid_month_becomes_a_correction(self):
        # Changed 13 Dec 2026 (bhoopal): an uploaded file for a closed month
        # is saved and its pay difference goes to the next open month, like
        # every other late change; typed counts above are still refused.
        self._popup(self.boss, 3, 1)
        self._pay()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Id', 'Agent', 'NBF Ach'])
        ws.append(['TCR9', 'Agent One', 7])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = 'counts.xlsx'
        self.client.force_login(self.boss)
        stats = self.client.post('/payroll/api/upload-submissions/',
                                 {'file': buf, 'year': Y, 'month': M}).json()['stats']
        self.assertEqual((stats['locked'], stats['saved'], stats['held_for_approval'], stats['corrected']),
                         (0, 1, 0, 1))
        self.assertEqual(self._stored()[0], 7)

    def test_pending_request_cannot_be_approved_after_payment(self):
        self._popup(self.boss, 3, 1)
        self._popup(self.hr, 5, 2)
        req = Req.objects.get(status='pending')
        self._pay()
        with self.assertRaises(ValueError):
            subs.approve(req, 'adm')
        self.assertEqual(self._stored(), (3, 1))
