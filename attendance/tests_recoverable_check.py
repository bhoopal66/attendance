"""A recoverable typed on the profile counts only after HR, not the person
who typed it, checks it (bhoopal, 14 Dec 2026)."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, Employee, Recoverable, UserProfile
from payroll import services_eos_adapters as A


def _user(name, role):
    u = User.objects.create_superuser(name, name + '@x.test', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': True, 'allowed_sections': ['employees', 'payroll'], 'role': role})
    return u


class RecoverableCheckTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(person_id='21', name='Meera', department='Admin',
                                           salary=Decimal('5000'))
        self.hr = _user('hr', 'hr_admin')
        self.hr2 = _user('hr2', 'hr_admin')
        self.url = f'/employees/{self.emp.person_id}/profile/'

    def _add(self, user):
        self.client.force_login(user)
        return self.client.post(self.url + '?section=recoverable', {
            'recoverable_type': 'visa_cost', 'description': 'Visa', 'total_amount': '1200',
            'currency': 'AED', 'recovery_start_year': '2027', 'recovery_start_month': '1'})

    def _decide(self, user, rec, decision, reason=''):
        self.client.force_login(user)
        return self.client.post(self.url + '?section=recoverable_check', {
            'recoverable_id': rec.pk, 'decision': decision, 'reason': reason}).json()

    def test_typed_recoverable_waits_and_is_not_in_settlement(self):
        self.assertTrue(self._add(self.hr).json()['ok'])
        rec = Recoverable.objects.get()
        self.assertEqual(rec.status, 'pending')
        self.assertEqual(A.recoverable_outstanding(self.emp) or Decimal('0'), Decimal('0'))

    def test_maker_cannot_check_own_and_another_hr_confirms(self):
        self._add(self.hr)
        rec = Recoverable.objects.get()
        self.assertFalse(self._decide(self.hr, rec, 'confirm')['ok'])
        self.assertTrue(self._decide(self.hr2, rec, 'confirm')['ok'])
        rec.refresh_from_db()
        self.assertEqual((rec.status, rec.checked_by), ('active', 'hr2'))
        self.assertEqual(A.recoverable_outstanding(self.emp), Decimal('1200'))
        self.assertTrue(AuditLog.objects.filter(model_name='recoverable', actor='hr2').exists())

    def test_reject_needs_reason(self):
        self._add(self.hr)
        rec = Recoverable.objects.get()
        self.assertFalse(self._decide(self.hr2, rec, 'reject')['ok'])
        self.assertTrue(self._decide(self.hr2, rec, 'reject', 'duplicate')['ok'])
        rec.refresh_from_db()
        self.assertEqual(rec.status, 'rejected')
