"""Accounts records a payment, HR confirms it (bhoopal, 12 Dec 2026).

A payment can be recorded only once the month is approved for payment. It
shows as recorded (blue) until HR, someone other than the recorder, matches
it to the bank statement and confirms it (green) or queries it (red).
"""
import datetime
import json

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, Employee, UserProfile
from payroll.models import PaidSalaryRecord, PayrollRun


def _user(name, role):
    u = User.objects.create_superuser(name, name + '@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': True, 'allowed_sections': ['payroll'], 'role': role})
    return u


class PaymentConfirmationTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.acc = _user('acc', 'accounts')
        self.hr = _user('hr', 'hr_admin')
        self.e = Employee.objects.create(
            person_id='1', name='Asha', department='Admin', salary=6000, currency='AED',
            payroll_type='performance', salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)
        self.run = PayrollRun.objects.create(year=2026, month=11, status=PayrollRun.STATUS_APPROVED)

    def _post(self, user, url, body):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def _pay(self, user=None, **extra):
        emp = {'id': self.e.id, 'type': 'inhouse'}
        emp.update(extra.pop('emp', {}))
        return self._post(user or self.acc, '/payroll/api/mark-paid/', dict(
            {'year': 2026, 'month': 11, 'payment_method': 'wps', 'payment_reference': 'SIF-1',
             'employees': [emp]}, **extra))

    def _confirm(self, user):
        return self._post(user, '/payroll/api/confirm-payment/', {
            'year': 2026, 'month': 11, 'employees': [{'id': self.e.id, 'type': 'inhouse'}]})

    def _rec(self):
        return PaidSalaryRecord.objects.get(employee=self.e, year=2026, month=11)

    def test_no_payment_before_approval(self):
        for status in (PayrollRun.STATUS_DRAFT, PayrollRun.STATUS_REVIEW, PayrollRun.STATUS_CHECKED):
            PayrollRun.objects.filter(pk=self.run.pk).update(status=status)
            r = self._pay()
            self.assertEqual(r.status_code, 403, status)
            self.assertIn('approved for payment', r.json()['error'])
        self.assertFalse(PaidSalaryRecord.objects.exists())

    def test_only_accounts_records(self):
        self.assertEqual(self._pay(self.hr).status_code, 403)
        self.assertFalse(PaidSalaryRecord.objects.exists())

    def test_recorded_then_confirmed_by_someone_else(self):
        r = self._pay(payment_reference='WPS-NOV-01')
        self.assertEqual(r.status_code, 200, r.content)
        rec = self._rec()
        self.assertEqual((rec.payment_state, rec.payment_reference), ('recorded', 'WPS-NOV-01'))
        self.assertTrue(AuditLog.objects.filter(model_name='paidsalaryrecord',
                                                note__contains='awaiting HR').exists())
        # The recorder can't confirm their own payment, even as a super admin.
        r = self._pay(self.boss)
        r = self._confirm(self.boss)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._rec().payment_state, 'recorded')
        r = self._confirm(self.hr)
        self.assertTrue(r.json()['success'], r.content)
        rec = self._rec()
        self.assertEqual((rec.payment_state, rec.confirmed_by), ('confirmed', 'hr'))

    def test_confirmed_payment_cannot_be_rerecorded_or_removed_by_accounts(self):
        self._pay()
        self._confirm(self.hr)
        r = self._pay()
        self.assertEqual(r.status_code, 400)
        self.assertIn('already confirmed', r.json()['error'])
        r = self._post(self.acc, '/payroll/api/unmark-paid/', {
            'year': 2026, 'month': 11, 'reason': 'x', 'employees': [{'id': self.e.id, 'type': 'inhouse'}]})
        self.assertEqual(r.status_code, 409)
        r = self._post(self.boss, '/payroll/api/unmark-paid/', {
            'year': 2026, 'month': 11, 'reason': 'Bank returned it', 'employees': [{'id': self.e.id, 'type': 'inhouse'}]})
        self.assertEqual(r.status_code, 200, r.content)

    def test_query_then_correction_clears_it(self):
        self._pay()
        url = '/payroll/api/query-payment/'
        body = {'year': 2026, 'month': 11, 'employee': {'id': self.e.id, 'type': 'inhouse'}}
        self.assertEqual(self._post(self.hr, url, body).status_code, 400)       # no reason
        r = self._post(self.hr, url, dict(body, reason='Bank shows 5,000 not 6,000'))
        self.assertTrue(r.json()['success'], r.content)
        self.assertEqual(self._rec().payment_state, 'queried')
        self._pay()                                                             # Accounts re-records
        rec = self._rec()
        self.assertEqual((rec.payment_state, rec.query_reason), ('recorded', ''))

    def test_further_payment_needs_confirming_again(self):
        self._pay(emp={'amount': '4000'})
        PaidSalaryRecord.objects.filter(pk=self._rec().pk).update(balance_carried=0, carried_to='')
        self._confirm(self.hr)
        self.assertEqual(self._rec().payment_state, 'confirmed')
        r = self._post(self.acc, '/payroll/api/add-payment/', {
            'year': 2026, 'month': 11, 'employee_type': 'inhouse', 'employee_id': self.e.id,
            'splits': [{'method': 'cash', 'amount': '2000'}], 'payment_reference': 'R-77'})
        self.assertTrue(r.json()['success'], r.content)
        self.assertEqual(self._rec().payment_state, 'recorded')
