"""Phase 6 (bhoopal, 12 Dec 2026): hand-entered additions, advances,
deductions, waivers and loans count only after HR checks and confirms them."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, Employee, UserProfile
from payroll.models import DeductionCarryover, DeductionEntry, Loan, PayrollRun


def _user(name, role, superadmin=False):
    u = User.objects.create_superuser(name, f'{name}@x.com', 'pw')
    if not superadmin:
        UserProfile.objects.update_or_create(user=u, defaults={
            'sections_restricted': True, 'allowed_sections': ['payroll'], 'role': role})
    return u


class HrCheckTests(TestCase):
    def setUp(self):
        self.boss = _user('boss', '', superadmin=True)
        self.acc = _user('acc', 'accounts')
        self.hr = _user('hr', 'hr_admin')
        self.e = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('5000'),
                                         joining_date=datetime.date(2025, 1, 1))

    def _post(self, user, url, body):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def _add(self, user, amount='500', month=1):
        return self._post(user, '/payroll/api/deductions/add/', {
            'emp_type': 'inhouse', 'employee_id': self.e.id, 'category': 'advance',
            'total_amount': amount, 'start_year': 2027, 'start_month': month, 'note': 'cash advance'})

    def _decide(self, user, entry, action, reason=''):
        self.client.force_login(user)
        return self.client.post('/payroll/deductions/awaiting/',
                                {'id': entry.pk, 'action': action, 'reason': reason})

    def test_entry_waits_for_hr_then_counts(self):
        r = self._add(self.acc)
        self.assertTrue(r.json()['pending'])
        entry = DeductionEntry.all_objects.get()
        self.assertEqual((entry.status, entry.created_by), ('pending', 'acc'))
        self.assertFalse(DeductionEntry.objects.exists())  # payroll doesn't see it
        page = self._decide(self.hr, entry, 'confirm')
        self.assertContains(page, 'now counts in pay')
        self.assertEqual(DeductionEntry.objects.get().confirmed_by, 'hr')
        self.assertTrue(AuditLog.objects.filter(note__startswith='Checked and confirmed by HR').exists())

    def test_only_accounts_enter(self):
        self.assertEqual(self._add(self.hr).status_code, 403)
        self.assertFalse(DeductionEntry.all_objects.exists())

    def test_maker_cannot_confirm_own_entry(self):
        self._add(self.boss)
        entry = DeductionEntry.all_objects.get()
        page = self._decide(self.boss, entry, 'confirm')
        self.assertContains(page, 'someone else must confirm')
        self.assertFalse(DeductionEntry.objects.exists())

    def test_reject_needs_reason_and_never_counts(self):
        self._add(self.acc)
        entry = DeductionEntry.all_objects.get()
        self.assertContains(self._decide(self.hr, entry, 'reject'), 'Give a reason')
        self._decide(self.hr, entry, 'reject', 'No receipt')
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.rejected_reason), ('rejected', 'No receipt'))
        self.assertFalse(DeductionEntry.objects.exists())

    def test_confirm_refused_in_closed_month(self):
        self._add(self.acc)
        PayrollRun.objects.create(year=2027, month=1, status='approved')
        entry = DeductionEntry.all_objects.get()
        self._decide(self.hr, entry, 'confirm')
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'pending')

    def test_waiver_requested_then_confirmed_by_hr(self):
        co = DeductionCarryover.objects.create(employee=self.e, from_year=2026, from_month=12,
                                               to_year=2027, to_month=1, overflow_amount=Decimal('50'))
        url = f'/payroll/api/carryover/{co.id}/toggle-skip/'
        r = self._post(self.acc, url, {'skip': True, 'reason': 'agreed'})
        self.assertTrue(r.json()['pending'])
        co.refresh_from_db()
        self.assertFalse(co.is_skipped)
        r = self._post(self.hr, url, {'skip': True})
        self.assertTrue(r.json()['is_skipped'], r.content)
        co.refresh_from_db()
        self.assertEqual((co.is_skipped, co.skipped_by), (True, 'hr'))

    def test_loan_activated_by_hr_not_the_raiser(self):
        loan = Loan.objects.create(employee=self.e, description='Advance', principal=Decimal('1200'),
                                   installment_count=3, first_deduction_year=2027, first_deduction_month=1,
                                   created_by='acc')
        r = self._post(self.acc, '/payroll/api/loans/activate/', {'id': loan.id})
        self.assertEqual(r.status_code, 403)
        r = self._post(self.hr, '/payroll/api/loans/activate/', {'id': loan.id})
        self.assertTrue(r.json()['success'], r.content)
        loan.refresh_from_db()
        self.assertEqual(loan.status, 'active')
        # The loan's own instalments are confirmed: HR's activation was the check.
        self.assertEqual(DeductionEntry.objects.count(), 3)
