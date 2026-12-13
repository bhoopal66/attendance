"""Phase 3: master data that moves pay is approved or audited (bhoopal, 12 Dec 2026).

Bank details from anyone but a super admin wait for HR, then the Director.
Pay settings edited in Employee Management or Payroll are audited. A signed-off
month's exchange rate can't change; rate edits are audited.
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import ApprovalRequest, AuditLog, Employee, UserProfile
from payroll.models import Bank, ExchangeRate, PayrollRun


def _user(name, role='', sections=('employees', 'payroll', 'banks')):
    u = User.objects.create_superuser(name, name + '@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': True, 'allowed_sections': list(sections), 'role': role})
    return u


class BankDetailsTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.clerk = _user('clerk')
        self.hr_user = _user('hrlead', role='hr_admin')
        self.director = _user('director', role='exec_director')
        self.emp = Employee.objects.create(
            person_id='7', name='Asha', salary=Decimal('3000'), department='Admin',
            bank_name='ENBD', bank_account_number='AE000111122223333',
            joining_date=datetime.date(2025, 1, 1))
        self.url = '/employees/7/profile/?section=bank'

    def _save(self, user, account):
        self.client.force_login(user)
        return self.client.post(self.url, {'bank_name': 'ENBD', 'bank_account_number': account,
                                           'bank_routing_code': ''}).json()

    def _decide(self, user, req):
        self.client.force_login(user)
        self.client.post('/hr-requests/', {'request_id': req.pk, 'action': 'approve'})

    def test_clerk_change_waits_for_hr_and_director(self):
        r = self._save(self.clerk, 'AE999988887777')
        self.assertTrue(r['ok'] and r['pending_approval'], r)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.bank_account_number, 'AE000111122223333')
        req = ApprovalRequest.objects.get()
        self.assertIn('••••7777', req.summary)
        self._decide(self.hr_user, req)
        self._decide(self.director, req)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.bank_account_number, 'AE999988887777')
        log = AuditLog.objects.filter(note__startswith='Bank details changed (approved').get()
        self.assertEqual(log.changes['bank_account_number'], ['••••3333', '••••7777'])

    def test_super_admin_change_waits_for_a_second_person_and_is_audited(self):
        # Standing rule (bhoopal, 13 Dec 2026): a super admin's own edit waits too.
        from attendance.helpers_for_tests import second_person_approves
        r = self._save(self.boss, 'AE999988887777')
        self.assertTrue(r['ok'], r)
        self.assertTrue(r.get('pending_approval'))
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.bank_account_number, 'AE000111122223333')
        second_person_approves()
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.bank_account_number, 'AE999988887777')
        self.assertTrue(AuditLog.objects.filter(note__startswith='Bank details changed (approved').exists())

    def test_unchanged_bank_opens_nothing(self):
        self._save(self.clerk, 'AE000111122223333')
        self.assertFalse(ApprovalRequest.objects.exists())


class PaySettingsAuditTests(TestCase):
    def setUp(self):
        self.clerk = _user('clerk')
        self.emp = Employee.objects.create(person_id='8', name='Ravi', department='Admin',
                                           payroll_type='attendance', salary=Decimal('3000'))

    def _post(self, url, body):
        self.client.force_login(self.clerk)
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def test_payroll_settings_api_now_refuses_pay_type(self):
        # Spec change, 13 Dec 2026 (bhoopal): payroll type, fixed/variable and
        # currency are set on the Pay terms card only; its approval is audited
        # (payroll.tests_pay_terms). A changed value here is refused.
        r = self._post(f'/payroll/api/employee/inhouse/{self.emp.id}/update/',
                       {'payroll_type': 'performance'})
        self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(AuditLog.objects.filter(note='Payroll settings edited').exists())

    def test_employee_management_edit_is_audited(self):
        r = self._post('/employees/update/', {'id': self.emp.id, 'type': 'inhouse',
                                              'joining_date': '2025-02-01'})
        self.assertTrue(r.json().get('success'), r.content)
        log = AuditLog.objects.get(note__startswith='Employee edited')
        self.assertEqual(log.changes['joining_date'], [None, '2025-02-01'])


class RateTests(TestCase):
    def setUp(self):
        self.clerk = _user('clerk')
        self.client.force_login(self.clerk)

    def _rate(self, month, rate):
        return self.client.post('/payroll/api/exchange-rate/save/', json.dumps(
            {'currency': 'INR', 'year': 2026, 'month': month, 'rate': rate}),
            content_type='application/json')

    def _approve_all(self):
        # Standing rule (bhoopal, 13 Dec 2026): a rate waits for a second person.
        from attendance import services_held_changes as held
        boss = User.objects.get_or_create(username='rate_checker', defaults={
            'is_superuser': True, 'is_staff': True})[0]
        for c in held.pending():
            held.decide(c, boss, True)

    def test_rate_of_approved_month_is_fixed(self):
        self.assertEqual(self._rate(11, '23.5').status_code, 200)
        self._approve_all()
        PayrollRun.objects.create(year=2026, month=11, status=PayrollRun.STATUS_APPROVED)
        self.assertEqual(self._rate(11, '24').status_code, 409)
        self.assertEqual(ExchangeRate.objects.get().rate, Decimal('23.5'))

    def test_rate_changes_are_audited(self):
        self._rate(12, '23.5')
        self._approve_all()
        self._rate(12, '24')
        self._approve_all()
        self.assertEqual(AuditLog.objects.filter(note__startswith='Exchange rate INR 12/2026').count(), 2)

    def test_bank_rate_edit_refused_name_change_allowed(self):
        # Spec change, 13 Dec 2026 (bhoopal): rates per account are set on
        # Business Rules > Payout rates only (payroll.tests_commission_engine
        # covers the copy to the bank). Only the name changes here.
        bank = Bank.objects.create(name='NBF', per_account_charge=Decimal('100'))
        r = self.client.post(f'/payroll/api/banks/{bank.id}/', json.dumps(
            {'action': 'update', 'name': 'NBF', 'per_account_charge': '150'}),
            content_type='application/json')
        self.assertEqual(r.status_code, 400, r.content)
        r = self.client.post(f'/payroll/api/banks/{bank.id}/', json.dumps(
            {'action': 'update', 'name': 'NBF Bank', 'per_account_charge': '100'}),
            content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        self._approve_all()   # standing rule: the rename waits for a second person
        bank.refresh_from_db()
        self.assertEqual((bank.name, bank.per_account_charge), ('NBF Bank', Decimal('100')))
        r = self.client.post('/payroll/api/banks/', json.dumps({'name': 'New', 'per_account_charge': '1'}),
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)
