"""Two-step loan instalment waiver (bhoopal, 13 Dec 2026): Accounts asks with
a reason, HR (not the person who asked) confirms, and only then is the
instalment forgiven."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, Employee, UserProfile
from payroll.models import DeductionEntry, Loan, LoanInstallment


def _user(name, role, superadmin=False):
    u = User.objects.create_superuser(name, f'{name}@x.com', 'pw')
    if not superadmin:
        UserProfile.objects.update_or_create(user=u, defaults={
            'sections_restricted': True, 'allowed_sections': ['payroll'], 'role': role})
    return u


class LoanWaiverTwoStepTests(TestCase):
    def setUp(self):
        self.boss = _user('boss', '', superadmin=True)
        self.acc = _user('acc', 'accounts')
        self.hr = _user('hr', 'hr_admin')
        self.e = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('5000'),
                                         joining_date=datetime.date(2025, 1, 1))
        loan = Loan.objects.create(employee=self.e, description='Advance', principal=Decimal('1200'),
                                   installment_count=3, first_deduction_year=2027,
                                   first_deduction_month=1, created_by='acc')
        self.client.force_login(self.hr)
        r = self.client.post('/payroll/api/loans/activate/', json.dumps({'id': loan.id}),
                             content_type='application/json')
        self.assertTrue(r.json()['success'], r.content)
        self.loan = Loan.objects.get(pk=loan.pk)
        self.inst = self.loan.installments.order_by('sequence').first()

    def _waive(self, user, action=None, reason=''):
        self.client.force_login(user)
        body = {'id': self.loan.id, 'installment_id': self.inst.id, 'reason': reason}
        if action:
            body['action'] = action
        return self.client.post('/payroll/api/loans/waive/', json.dumps(body),
                                content_type='application/json')

    def test_request_changes_nothing_until_hr_confirms(self):
        r = self._waive(self.acc, reason='hardship')
        self.assertTrue(r.json()['success'], r.content)
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.status, LoanInstallment.STATUS_POSTED)
        self.assertEqual(self.inst.waiver_requested_by, 'acc')
        self.assertEqual(DeductionEntry.objects.filter(start_year=2027, start_month=1).count(), 1)
        r = self._waive(self.hr, 'confirm')
        self.assertTrue(r.json()['success'], r.content)
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.status, LoanInstallment.STATUS_WAIVED)
        self.assertIn('asked by acc', self.inst.note)
        self.assertFalse(DeductionEntry.objects.filter(start_year=2027, start_month=1).exists())
        self.assertTrue(AuditLog.objects.filter(note__contains='requested, awaiting HR').exists())

    def test_hr_alone_cannot_waive_in_one_step(self):
        r = self._waive(self.hr, 'request', reason='x')
        self.assertEqual(r.status_code, 403)
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.status, LoanInstallment.STATUS_POSTED)

    def test_the_asker_cannot_confirm(self):
        self._waive(self.boss, reason='hardship')   # super admin asks as Accounts
        r = self._waive(self.boss, 'confirm')
        self.assertEqual(r.status_code, 403)
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.status, LoanInstallment.STATUS_POSTED)

    def test_reason_required_and_reject_keeps_the_instalment(self):
        r = self._waive(self.acc, reason='  ')
        self.assertEqual(r.status_code, 400)
        self._waive(self.acc, reason='hardship')
        r = self._waive(self.hr, 'reject', reason='')
        self.assertEqual(r.status_code, 400)
        r = self._waive(self.hr, 'reject', reason='not agreed')
        self.assertTrue(r.json()['success'], r.content)
        self.inst.refresh_from_db()
        self.assertEqual((self.inst.status, self.inst.waiver_requested_by),
                         (LoanInstallment.STATUS_POSTED, ''))

    def test_hr_check_page_confirms_and_run_is_blocked_meanwhile(self):
        from payroll.views_payroll_run import _build_exception_report
        self._waive(self.acc, reason='hardship')
        report = _build_exception_report(2027, 1)
        blockers = report['blockers'] if isinstance(report, dict) else report[0]
        self.assertTrue(any('Loan instalment waivers' in b['check'] for b in blockers))
        self.client.force_login(self.hr)
        page = self.client.get('/payroll/deductions/awaiting/')
        self.assertContains(page, 'Waivers of a loan instalment (1)')
        self.client.post('/payroll/deductions/awaiting/',
                         {'kind': 'installment', 'id': self.inst.id, 'action': 'confirm'})
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.status, LoanInstallment.STATUS_WAIVED)
