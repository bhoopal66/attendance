"""Settings changes wait for a second person (bhoopal's standing rule, 13 Dec 2026)."""
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, HeldChange, UserProfile
from payroll.models import ExchangeRate


def _admin(name, sections=('payroll',)):
    u = User.objects.create_superuser(name, name + '@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': True, 'allowed_sections': list(sections)})
    return u


class ExchangeRateHeldTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.boss2 = User.objects.create_superuser('boss2', 'b2@x.com', 'pw')
        self.clerk = _admin('clerk')

    def _rate(self, user, rate, month=12):
        self.client.force_login(user)
        return self.client.post('/payroll/api/exchange-rate/save/', json.dumps(
            {'currency': 'INR', 'year': 2026, 'month': month, 'rate': rate}),
            content_type='application/json').json()

    def _decide(self, user, change, action='approve', note=''):
        self.client.force_login(user)
        return self.client.post('/held-changes/', {'id': change.pk, 'action': action, 'note': note})

    def test_rate_waits_for_a_second_person_even_from_a_super_admin(self):
        r = self._rate(self.boss, '23.5')
        self.assertTrue(r['held'], r)
        self.assertFalse(ExchangeRate.objects.exists())
        change = HeldChange.objects.get()
        self._decide(self.boss, change)                     # own request: refused
        self.assertFalse(ExchangeRate.objects.exists())
        self._decide(self.clerk, change)                    # no Approvals section: refused
        self.assertFalse(ExchangeRate.objects.exists())
        self._decide(self.boss2, change)
        self.assertEqual(ExchangeRate.objects.get().rate, Decimal('23.5'))
        change.refresh_from_db()
        self.assertEqual(change.status, HeldChange.STATUS_APPROVED)
        self.assertEqual([h['step'] for h in change.history], ['requested', 'approved'])
        self.assertEqual(change.decided_by, 'boss2')
        self.assertTrue(AuditLog.objects.filter(note__startswith='Held for a second person').exists())
        self.assertTrue(AuditLog.objects.filter(note__startswith='Held change approved').exists())

    def test_same_rate_is_an_echo_and_newer_request_supersedes(self):
        self._rate(self.clerk, '23.5')
        self._rate(self.clerk, '24')
        self.assertEqual(HeldChange.objects.filter(status='pending').count(), 1)
        self.assertEqual(HeldChange.objects.filter(status='superseded').count(), 1)
        self._decide(self.boss, HeldChange.objects.get(status='pending'))
        r = self._rate(self.clerk, '24')
        self.assertTrue(r.get('unchanged'), r)
        self.assertEqual(HeldChange.objects.filter(status='pending').count(), 0)

    def test_reject_needs_a_reason_and_changes_nothing(self):
        self._rate(self.clerk, '23.5')
        change = HeldChange.objects.get()
        self._decide(self.boss, change, 'reject')
        change.refresh_from_db()
        self.assertEqual(change.status, 'pending')
        self._decide(self.boss, change, 'reject', 'Wrong figure')
        change.refresh_from_db()
        self.assertEqual(change.status, 'rejected')
        self.assertFalse(ExchangeRate.objects.exists())

    def test_month_closed_after_asking_fails_safely(self):
        from payroll.models import PayrollRun
        ExchangeRate.objects.create(currency='INR', year=2026, month=12, rate=Decimal('22'))
        self._rate(self.clerk, '23.5')
        PayrollRun.objects.create(year=2026, month=12, status=PayrollRun.STATUS_APPROVED)
        self._decide(self.boss, HeldChange.objects.get())
        self.assertEqual(ExchangeRate.objects.get().rate, Decimal('22'))
        self.assertEqual(HeldChange.objects.get().status, HeldChange.STATUS_FAILED)

    def test_inbox_lists_it_for_another_approver_only(self):
        from attendance import services_inbox
        self._rate(self.boss, '23.5')
        keys = lambda u: [g['key'] for g in services_inbox.groups_for(u)]
        self.assertNotIn('held_changes', keys(self.boss))
        self.assertIn('held_changes', keys(self.boss2))
        self.client.force_login(self.boss2)
        self.assertContains(self.client.get('/held-changes/'), '1 AED = 23.5 INR')


class PayCycleDefaultsHeldTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.boss2 = User.objects.create_superuser('boss2', 'b2@x.com', 'pw')

    def _post(self, user, url, body=None):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(body or {}), content_type='application/json').json()

    def _approve(self):
        from attendance import services_held_changes as held
        for c in held.pending():
            held.decide(c, self.boss2, True)

    def test_group_cycle_waits_then_applies_and_removal_waits_too(self):
        from attendance.models import SalaryCycleGroupDefault as G
        r = self._post(self.boss, '/payroll/api/pay-cycle-groups/admin_remote/add/',
                       {'cycle_start_day': 1, 'effective_date': '2026-12-01', 'note': 'Remote on calendar month'})
        self.assertTrue(r['held'], r)
        self.assertFalse(G.objects.exists())
        self._approve()
        row = G.objects.get()
        self.assertEqual((row.group, row.cycle_start_day), ('admin_remote', 1))
        self.assertIn('asked by boss', row.note)
        r = self._post(self.boss, f'/payroll/api/pay-cycle-groups/admin_remote/{row.pk}/delete/')
        self.assertTrue(r['held'], r)
        self.assertTrue(G.objects.exists())
        self._approve()
        self.assertFalse(G.objects.exists())

    def test_company_default_waits_and_bad_input_is_refused_up_front(self):
        from attendance.models import SalaryCycleDefault as D
        r = self._post(self.boss, '/payroll/api/salary-cycle-default/add/',
                       {'cycle_start_day': 40, 'effective_date': '2026-12-21'})
        self.assertFalse(r['success'])
        self.assertFalse(HeldChange.objects.exists())
        self._post(self.boss, '/payroll/api/salary-cycle-default/add/',
                   {'cycle_start_day': 21, 'effective_date': '2026-12-21'})
        self.assertFalse(D.objects.exists())
        self._approve()
        self.assertEqual(D.objects.get().cycle_start_day, 21)


class ReportTargetHeldTests(TestCase):
    def test_typed_target_waits_then_applies_with_audit(self):
        import datetime
        from attendance.models import Employee
        from payroll.models import EmployeeTarget
        from attendance import services_held_changes as held
        boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        boss2 = User.objects.create_superuser('boss2', 'b2@x.com', 'pw')
        e = Employee.objects.create(person_id='5', name='Ravi', department='Sales', salary=Decimal('3000'),
                                    joining_date=datetime.date(2025, 1, 1))
        self.client.force_login(boss)
        r = self.client.post('/payroll/performance/2026/12/', {
            'action': 'save_target', 'kind': 'inhouse', 'person_id': e.pk, 'target_accounts': 6}).json()
        self.assertTrue(r['held'], r)
        self.assertFalse(EmployeeTarget.objects.exists())
        held.decide(held.pending().get(), boss2, True)
        t = EmployeeTarget.objects.get()
        self.assertEqual((t.target_accounts, t.created_by, t.updated_by), (6, 'boss', 'boss2'))
        self.assertTrue(AuditLog.objects.filter(note__startswith='Team Performance target 12/2026').exists())
        r = self.client.post('/payroll/performance/2026/12/', {
            'action': 'save_target', 'kind': 'inhouse', 'person_id': e.pk, 'target_accounts': 6}).json()
        self.assertFalse(r.get('held'), r)
        self.assertFalse(held.pending().exists())


class BankHeldTests(TestCase):
    def test_rename_and_deactivate_wait_for_a_second_person(self):
        from attendance import services_held_changes as held
        from payroll.models import Bank
        boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        boss2 = User.objects.create_superuser('boss2', 'b2@x.com', 'pw')
        bank = Bank.objects.create(name='NBF', per_account_charge=Decimal('0'))
        self.client.force_login(boss)
        r = self.client.post(f'/payroll/api/banks/{bank.id}/', json.dumps({'action': 'toggle'}),
                             content_type='application/json').json()
        self.assertTrue(r['held'], r)
        bank.refresh_from_db()
        self.assertTrue(bank.is_active)
        held.decide(held.pending().get(), boss2, True)
        bank.refresh_from_db()
        self.assertFalse(bank.is_active)
        self.assertTrue(AuditLog.objects.filter(note__startswith='Bank edited (asked by boss)').exists())


class DeactivateHeldTests(TestCase):
    def test_deactivate_waits_and_a_super_admin_cannot_approve_their_own(self):
        import datetime
        from attendance.models import Employee
        from attendance import services_held_changes as held
        from django.core.exceptions import ValidationError
        boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        e = Employee.objects.create(person_id='9', name='Mina', joining_date=datetime.date(2025, 1, 1))
        self.client.force_login(boss)
        r = self.client.post('/employees/deactivate/', json.dumps(
            {'id': e.pk, 'type': 'inhouse', 'last_working_day': '2026-12-31', 'reason': 'resigned'}),
            content_type='application/json').json()
        self.assertTrue(r['held'], r)
        e.refresh_from_db()
        self.assertTrue(e.is_active)
        with self.assertRaises(ValidationError):
            held.decide(held.pending().get(), boss, True)
        e.refresh_from_db()
        self.assertTrue(e.is_active)
