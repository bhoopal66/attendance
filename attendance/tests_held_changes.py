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
