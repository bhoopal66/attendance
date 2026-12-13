"""Phase 7 (12 Dec 2026): access controls."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from attendance.models import AttendanceMarkRequest, AuditLog, Employee, UserProfile
from payroll.models import DeductionEntry, PaidSalaryRecord, PayrollRun


def _user(name, role='', superadmin=False, it=False, sections=('payroll',)):
    u = User.objects.create_superuser(name, f'{name}@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': not superadmin, 'allowed_sections': list(sections),
        'role': role, 'is_it_admin': it})
    return u


class AccessTests(TestCase):
    def setUp(self):
        self.boss = _user('boss', superadmin=True, it=True)
        self.it = _user('it', it=True, sections=('employees',))
        self.hr = _user('hr', 'hr_admin', sections=('payroll', 'approvals'))
        self.acc = _user('acc', 'accounts')
        self.e = Employee.objects.create(person_id='1', name='Alpha', tcr_id='TCR1', salary=Decimal('5000'),
                                         joining_date=datetime.date(2025, 1, 1))

    def _post(self, user, url, body):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(body), content_type='application/json')

    # ── user management ──
    def test_it_admin_cannot_grant_a_role_or_payroll(self):
        r = self._post(self.it, f'/user-management/{self.acc.pk}/update/', {'role': 'hr_admin'})
        self.assertEqual(r.status_code, 403)
        r = self._post(self.it, f'/user-management/{self.acc.pk}/update/',
                       {'sections_restricted': True, 'allowed_sections': ['payroll', 'approvals']})
        self.assertEqual(r.status_code, 403)
        r = self._post(self.it, '/user-management/create/', {
            'username': 'new1', 'password': 'Zx9!long-password', 'is_superuser': True,
            'sections_restricted': False})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(User.objects.filter(username='new1').exists())

    def test_it_admin_can_do_ordinary_account_work(self):
        r = self._post(self.it, '/user-management/create/', {
            'username': 'new2', 'password': 'Zx9!long-password', 'is_superuser': True,
            'sections_restricted': True, 'allowed_sections': ['upload']})
        self.assertTrue(r.json()['success'], r.content)
        self.assertTrue(AuditLog.objects.filter(note='User access created: new2').exists())

    def test_nobody_changes_own_access_and_changes_are_audited(self):
        r = self._post(self.boss, f'/user-management/{self.boss.pk}/update/', {'role': 'accounts'})
        self.assertEqual(r.status_code, 403)
        r = self._post(self.boss, f'/user-management/{self.hr.pk}/update/', {'linked_employee': 'TCR1'})
        self.assertTrue(r.json()['success'], r.content)
        self.hr.profile.refresh_from_db()
        self.assertEqual(self.hr.profile.employee_id, self.e.pk)
        self.assertTrue(AuditLog.objects.filter(note='User access changed: hr').exists())

    # ── own pay items ──
    def test_hr_cannot_confirm_own_advance(self):
        UserProfile.objects.filter(user=self.hr).update(employee=self.e)
        entry = DeductionEntry.all_objects.create(employee=self.e, category='advance', total_amount=100,
                                                  start_year=2027, start_month=1, status='pending',
                                                  created_by='acc')
        self.client.force_login(self.hr)
        page = self.client.post('/payroll/deductions/awaiting/', {'id': entry.pk, 'action': 'confirm'})
        self.assertContains(page, 'your own pay item')
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'pending')

    def test_hr_cannot_confirm_own_payment(self):
        UserProfile.objects.filter(user=self.hr).update(employee=self.e)
        PayrollRun.objects.create(year=2026, month=11, status='approved')
        PaidSalaryRecord.objects.create(employee=self.e, year=2026, month=11, final_salary=Decimal('5000'),
                                        paid_at=timezone.now(), paid_by='acc', snapshot={},
                                        amount_paid=Decimal('5000'), payment_method='cash')
        r = self._post(self.hr, '/payroll/api/confirm-payment/',
                       {'year': 2026, 'month': 11, 'employees': [{'id': self.e.id, 'type': 'inhouse'}]})
        self.assertFalse(PaidSalaryRecord.objects.get().confirmed_at)

    def test_approver_cannot_approve_own_attendance(self):
        UserProfile.objects.filter(user=self.hr).update(employee=self.e)
        req = AttendanceMarkRequest.objects.create(employee=self.e, date=datetime.date(2026, 11, 10),
                                                   previous_mark='none', requested_mark='half_day',
                                                   requested_by='acc')
        self.client.force_login(self.hr)
        page = self.client.post('/mark-approvals/', {'request_id': req.pk, 'action': 'approve'})
        self.assertContains(page, 'your own pay item')
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')

    # ── Django admin ──
    def test_django_admin_is_read_only_on_pay_data_for_it_admin(self):
        self.it.is_staff = True; self.it.save()
        self.client.force_login(self.it)
        self.assertEqual(self.client.get(f'/admin/attendance/employee/{self.e.pk}/change/').status_code, 200)
        r = self.client.post(f'/admin/attendance/employee/{self.e.pk}/change/', {'name': 'X', 'salary': '9'})
        self.assertIn(r.status_code, (403, 200))
        self.e.refresh_from_db()
        self.assertEqual(self.e.salary, Decimal('5000'))
        self.assertEqual(self.client.get('/admin/payroll/banksubmission/add/').status_code, 403)
        self.client.force_login(self.boss)  # a super admin keeps full rights
        self.assertEqual(self.client.get('/admin/payroll/banksubmission/add/').status_code, 200)

    # ── exception centre ──
    def test_pending_entry_blocks_the_month(self):
        DeductionEntry.all_objects.create(employee=self.e, category='advance', total_amount=100,
                                          start_year=2026, start_month=11, status='pending', created_by='acc')
        from payroll.views_payroll_run import _build_exception_report
        rep = _build_exception_report(2026, 11)
        self.assertIn('Additions/deductions awaiting HR check', [b['check'] for b in rep['blockers']])
