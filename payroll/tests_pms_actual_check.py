"""PMS actuals need a second person's check, and every typed or imported
figure is audited (bhoopal, 14 Dec 2026: every input is checked and
time-stamped)."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from attendance.models import AuditLog, RemoteEmployee, UserProfile
from payroll import services_pms as eng
from payroll.models import PmsActual, PmsCycle, PmsKpi, PmsProfile


class PmsActualCheckTests(TestCase):
    def setUp(self):
        call_command('seed_pms', '--apply', stdout=open('/dev/null', 'w'))
        self.kpi = PmsKpi.objects.filter(role_code='RO', derived_metric='').order_by('seq').first()
        self.cycle = PmsCycle.objects.create(month=datetime.date(2027, 3, 1))
        rem = RemoteEmployee.objects.create(
            extension_id='9', name='Rem 9', department='Sales', currency='INR',
            salary=Decimal('30000'), salary_cycle_start_day=1,
            joining_date=datetime.date(2026, 1, 1))
        self.prof = PmsProfile.objects.create(remote_employee=rem, role_code='RO')
        self.maker = User.objects.create_superuser('maker', 'm@x.test', 'pw')
        self.checker = User.objects.create_superuser('checker', 'c@x.test', 'pw')
        for u in (self.maker, self.checker):
            UserProfile.objects.update_or_create(user=u, defaults={'role': 'hr_admin'})

    def _save(self, user, value):
        self.client.force_login(user)
        return self.client.post(
            reverse('pms_actual_save', args=[self.cycle.pk]),
            data=json.dumps({'profile_id': self.prof.pk, 'kpi_id': self.kpi.pk, 'value': value}),
            content_type='application/json')

    def _check(self, user):
        self.client.force_login(user)
        return self.client.post(reverse('pms_actuals_check', args=[self.cycle.pk]))

    def test_typed_actual_is_audited_and_waits_for_a_check(self):
        self.assertTrue(self._save(self.maker, '5').json()['ok'])
        a = PmsActual.objects.get(cycle=self.cycle)
        self.assertIsNone(a.checked_at)
        log = AuditLog.objects.filter(model_name='pmsactual').latest('id')
        self.assertEqual(log.actor, 'maker')
        self.assertEqual(log.changes['actual_value'], [None, '5'])
        self.assertEqual(eng.waiting_checks(self.cycle)['actuals'], 1)

    def test_nobody_checks_their_own_figure(self):
        self._save(self.maker, '5')
        j = self._check(self.maker).json()
        self.assertEqual((j['checked'], j['left_own']), (0, 1))
        self.assertIsNone(PmsActual.objects.get(cycle=self.cycle).checked_at)
        j = self._check(self.checker).json()
        self.assertEqual(j['checked'], 1)
        self.assertEqual(PmsActual.objects.get(cycle=self.cycle).checked_by, 'checker')

    def test_a_changed_figure_needs_a_new_check(self):
        self._save(self.maker, '5')
        self._check(self.checker)
        self._save(self.maker, '7')
        a = PmsActual.objects.get(cycle=self.cycle)
        self.assertIsNone(a.checked_at)
        log = AuditLog.objects.filter(model_name='pmsactual').latest('id')
        self.assertEqual(log.changes['actual_value'], ['5.00', '7'])

    def test_freeze_waits_for_the_check(self):
        PmsActual.objects.create(cycle=self.cycle, profile=self.prof, kpi=self.kpi,
                                 actual_value=Decimal('5'), entered_by='maker')
        with self.assertRaises(ValidationError):
            eng.freeze(self.cycle, actor='checker')

    def test_only_admin_or_director_checks(self):
        plain = User.objects.create_user('plain', 'p@x.test', 'pw')
        plain.is_superuser = False
        plain.save()
        self._save(self.maker, '5')
        self.client.force_login(plain)
        r = self.client.post(reverse('pms_actuals_check', args=[self.cycle.pk]))
        self.assertIn(r.status_code, (302, 403))
        self.assertIsNone(PmsActual.objects.get(cycle=self.cycle).checked_at)
