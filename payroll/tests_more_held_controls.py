"""bhoopal's standing rule (13 Dec 2026) for payroll set-up: deduction types
and limits wait for a second person; paid holidays are declared by one person
and confirmed by another."""
import json

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase

from attendance import services_held_changes as held
from attendance.models import AuditLog, HeldChange, UserProfile
from payroll.models import DeductionRule, DeductionType, PaidHolidayDeclaration


def _boss(name):
    u = User.objects.create_superuser(name, f'{name}@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={'sections_restricted': False})
    return u


class PayrollSetupHeldTests(TestCase):
    def setUp(self):
        self.a, self.b = _boss('asker'), _boss('checker')

    def _post(self, user, url, body):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def test_new_deduction_type_waits_then_applies(self):
        r = self._post(self.a, '/payroll/api/deduction-types/save/',
                       {'code': 'gym_fee', 'name': 'Gym fee', 'entry_type': 'deduction'})
        self.assertTrue(r.json().get('held'), r.content)
        self.assertFalse(DeductionType.objects.filter(code='gym_fee').exists())
        change = HeldChange.objects.get(kind='deduction_type')
        with self.assertRaises(ValidationError):
            held.decide(change, self.a, True)
        held.decide(change, self.b, True)
        self.assertTrue(DeductionType.objects.filter(code='gym_fee', name='Gym fee').exists())
        self.assertTrue(AuditLog.objects.filter(actor='checker', note='Deduction type created').exists())

    def test_refused_change_is_not_held(self):
        r = self._post(self.a, '/payroll/api/deduction-types/save/', {'code': '', 'name': ''})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(HeldChange.objects.exists())

    def test_rule_toggle_waits(self):
        rule = DeductionRule.objects.create(code='cap', name='Cap', max_amount=500, is_active=False,
                                            effective_from_year=2026, effective_from_month=1,
                                            legal_reference='Company policy 1')
        r = self._post(self.a, '/payroll/api/rules/toggle/', {'id': rule.pk})
        self.assertTrue(r.json().get('held'), r.content)
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)
        held.decide(HeldChange.objects.get(kind='deduction_rule'), self.b, True)
        rule.refresh_from_db()
        self.assertTrue(rule.is_active)

    def test_paid_holiday_declared_by_one_confirmed_by_another(self):
        r = self._post(self.a, '/payroll/api/paid-holidays/confirm/',
                       {'year': 2027, 'month': 1, 'dates': [], 'note': 'none'})
        self.assertTrue(r.json().get('held'), r.content)
        self.assertFalse(PaidHolidayDeclaration.objects.filter(status='confirmed').exists())
        change = HeldChange.objects.get(kind='paid_holiday')
        with self.assertRaises(ValidationError):
            held.decide(change, self.a, True)
        held.decide(change, self.b, True)
        d = PaidHolidayDeclaration.objects.get()
        self.assertEqual((d.status, d.created_by, d.confirmed_by), ('confirmed', 'asker', 'checker'))
