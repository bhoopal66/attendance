"""Phase 2: approval seals the month (bhoopal, 12 Dec 2026).

Approving a month stores each person's final salary. Mark as Paid then pays
exactly that or refuses; nothing new can be added to or deleted from a
signed-off month; an approved month can't be unfrozen; and someone who was
paid can't be deleted (their payments move with a merge).
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from attendance.models import AuditLog, Employee, UserProfile
from payroll.models import (DeductionCarryover, DeductionEntry, FrozenPayrollMonth,
                            PaidSalaryRecord, PayrollRun)

Y, M = 2026, 11


def _user(name, role):
    u = User.objects.create_superuser(name, name + '@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': True, 'allowed_sections': ['payroll'], 'role': role})
    return u


class _Base(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.acc = _user('acc', 'accounts')
        self.hr = _user('hr', 'hr_admin')
        self.e = Employee.objects.create(
            person_id='1', name='Asha', department='Admin', salary=6000, currency='AED',
            payroll_type='performance', salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)

    def _post(self, user, url, body):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def _approve(self):
        run = PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_CHECKED,
                                        prepared_by='acc', checked_by='hr')
        self.client.force_login(self.boss)
        r = self.client.post(f'/payroll/run/{Y}/{M}/', {
            'action': 'advance', 'override_reason': 'test month'})
        self.assertEqual(r.status_code, 200, r.content)
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRun.STATUS_APPROVED)
        return run

    def _pay(self):
        return self._post(self.acc, '/payroll/api/mark-paid/', {
            'year': Y, 'month': M, 'payment_method': 'wps', 'payment_reference': 'SIF-1',
            'employees': [{'id': self.e.id, 'type': 'inhouse'}]})


class SealTests(_Base):
    def test_approval_seals_and_payment_matches(self):
        run = self._approve()
        self.assertEqual(run.sealed_figures.get(f'inhouse:{self.e.id}'), 6000.0)
        self.assertEqual(run.sealed_by, 'boss')
        self.assertTrue(AuditLog.objects.filter(note__startswith='Figures sealed').exists())
        r = self._pay()
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(PaidSalaryRecord.objects.get().final_salary, Decimal('6000'))

    def test_changed_figure_after_approval_is_refused(self):
        self._approve()
        Employee.objects.filter(pk=self.e.pk).update(salary=9000)
        r = self._pay()
        self.assertEqual(r.status_code, 400)
        self.assertIn('6,000.00 was approved', r.json()['error'])
        self.assertFalse(PaidSalaryRecord.objects.exists())

    def test_person_not_in_seal_is_refused(self):
        run = self._approve()
        PayrollRun.objects.filter(pk=run.pk).update(sealed_figures={})
        r = self._pay()
        self.assertEqual(r.status_code, 400)
        self.assertIn('not in the figures approved', r.json()['error'])

    def test_reopen_clears_seal(self):
        from payroll.services_payroll_rerun import reopen_run
        self._approve()
        reopen_run(Y, M, 'boss', 'wrong attendance')
        run = PayrollRun.objects.get(year=Y, month=M)
        self.assertEqual((run.sealed_figures, run.sealed_at), ({}, None))


class ClosedMonthInputTests(_Base):
    def setUp(self):
        super().setUp()
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED)

    def test_no_deduction_into_approved_month(self):
        r = self._post(self.acc, '/payroll/api/deductions/add/', {
            'emp_type': 'inhouse', 'employee_id': self.e.id, 'category': 'other_deduction',
            'total_amount': '100', 'split_months': 2, 'start_year': 2026, 'start_month': 10,
            'note': 'x'})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertFalse(DeductionEntry.objects.exists())

    def test_no_delete_of_entry_in_approved_month(self):
        d = DeductionEntry.objects.create(employee=self.e, category='other_deduction',
                                          total_amount=Decimal('100'), currency='AED',
                                          split_months=1, start_year=Y, start_month=M)
        self.client.force_login(self.acc)
        r = self.client.post(f'/payroll/api/deductions/delete/{d.id}/')
        self.assertEqual(r.status_code, 409, r.content)
        self.assertTrue(DeductionEntry.objects.filter(pk=d.pk).exists())

    def test_deduction_in_open_month_is_deleted_with_audit(self):
        d = DeductionEntry.objects.create(employee=self.e, category='other_deduction',
                                          total_amount=Decimal('100'), currency='AED',
                                          split_months=1, start_year=2027, start_month=1)
        self.client.force_login(self.acc)
        r = self.client.post(f'/payroll/api/deductions/delete/{d.id}/')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(AuditLog.objects.filter(note='Deduction/addition deleted').exists())

    def test_waiver_needs_reason_and_open_month(self):
        co = DeductionCarryover.objects.create(
            employee=self.e, from_year=2026, from_month=12, to_year=2027, to_month=1,
            overflow_amount=Decimal('50'))
        self.assertEqual(self._post(self.acc, f'/payroll/api/carryover/{co.id}/toggle-skip/',
                                    {'skip': True, 'reason': ''}).status_code, 400)
        r = self._post(self.acc, f'/payroll/api/carryover/{co.id}/toggle-skip/',
                       {'skip': True, 'reason': 'agreed by management'})
        self.assertTrue(r.json()['success'], r.content)
        # Since phase 6 a waiver is requested first and HR confirms it.
        self.assertTrue(AuditLog.objects.filter(note__startswith='Waiver of carried balance requested').exists())
        closed = DeductionCarryover.objects.create(
            employee=self.e, from_year=2026, from_month=10, to_year=Y, to_month=M,
            overflow_amount=Decimal('50'))
        r = self._post(self.acc, f'/payroll/api/carryover/{closed.id}/toggle-skip/',
                       {'skip': True, 'reason': 'x'})
        self.assertEqual(r.status_code, 409)

    def test_approved_month_cannot_be_unfrozen(self):
        FrozenPayrollMonth.objects.create(year=Y, month=M, snapshot={}, frozen_at=timezone.now())
        r = self._post(self.boss, '/payroll/api/unfreeze/',
                       {'year': Y, 'month': M, 'password': 'pw', 'reason': 'x'})
        self.assertEqual(r.status_code, 409)
        self.assertTrue(FrozenPayrollMonth.objects.exists())

    def test_unfreeze_open_month_needs_reason_and_is_audited(self):
        FrozenPayrollMonth.objects.create(year=2027, month=1, snapshot={}, frozen_at=timezone.now())
        body = {'year': 2027, 'month': 1, 'password': 'pw'}
        self.assertEqual(self._post(self.boss, '/payroll/api/unfreeze/', body).status_code, 400)
        r = self._post(self.boss, '/payroll/api/unfreeze/', dict(body, reason='rates fixed'))
        self.assertTrue(r.json()['success'], r.content)
        self.assertTrue(AuditLog.objects.filter(note__contains='unfrozen: rates fixed').exists())


class PaidRecordProtectionTests(_Base):
    def _paid(self, emp, month=M):
        return PaidSalaryRecord.objects.create(employee=emp, year=Y, month=month,
                                               final_salary=Decimal('6000'), currency='AED',
                                               paid_at=timezone.now(), snapshot={})

    def test_paid_employee_cannot_be_deleted(self):
        self._paid(self.e)
        r = self._post(self.boss, '/employees/delete/',
                       {'id': self.e.id, 'type': 'inhouse', 'password': 'pw'})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertTrue(Employee.objects.filter(pk=self.e.pk).exists())
        with self.assertRaises(ProtectedError):
            self.e.delete()

    def test_merge_moves_payments_and_refuses_a_clash(self):
        other = Employee.objects.create(person_id='2', name='Asha K', department='Admin',
                                        salary=6000, is_active=True)
        self._paid(other, month=10)
        r = self._post(self.boss, '/employees/merge/',
                       {'keep_id': self.e.id, 'drop_id': other.id, 'type': 'inhouse'})
        self.assertTrue(r.json().get('pending_approval'), r.content)
        # A merge waits for a second approver (bhoopal, 14 Dec 2026).
        from attendance import services_record_requests as rr
        from attendance.models import RecordChangeRequest
        second = User.objects.create_superuser('boss2', 'b2@x.com', 'pw')
        req = rr.approve(RecordChangeRequest.objects.get(pk=r.json()['request_id']), second)
        self.assertEqual(req.status, 'applied', req.result)
        self.assertEqual(PaidSalaryRecord.objects.get().employee_id, self.e.id)

        third = Employee.objects.create(person_id='3', name='Asha J', department='Admin',
                                        salary=6000, is_active=True)
        self._paid(third, month=10)
        r = self._post(self.boss, '/employees/merge/',
                       {'keep_id': self.e.id, 'drop_id': third.id, 'type': 'inhouse'})
        self.assertEqual(r.status_code, 409)
        self.assertTrue(Employee.objects.filter(pk=third.pk).exists())
