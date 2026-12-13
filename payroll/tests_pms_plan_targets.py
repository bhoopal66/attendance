"""Item 8 of "Build 1 to 9": PMS targets for remote sales come from the Target plan."""
import datetime
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase

from attendance.models import RemoteEmployee
from payroll import services_pms as eng
from payroll.models import PmsActual, PmsCycle, PmsKpi, PmsProfile


def _rem(ext, joining):
    return RemoteEmployee.objects.create(
        extension_id=ext, name=f'Rem {ext}', department='Sales', currency='INR',
        salary=Decimal('30000'), salary_cycle_start_day=1, joining_date=joining)


class PlanTargetTests(TestCase):
    def setUp(self):
        call_command('seed_pms', '--apply', stdout=open('/dev/null', 'w'))
        self.appr = PmsKpi.objects.get(role_code='RO', seq=2)
        self.files = PmsKpi.objects.get(role_code='RO', seq=1)
        self.cycle = PmsCycle.objects.create(month=datetime.date(2027, 3, 1))

    def _prof(self, rem):
        return PmsProfile.objects.create(remote_employee=rem, role_code='RO')

    def test_months_of_service_follow_the_plan(self):
        m2 = self._prof(_rem('1', datetime.date(2027, 2, 1)))     # March = month 2
        m3 = self._prof(_rem('2', datetime.date(2026, 6, 1)))     # month 3+
        t = eng.suggest_targets(self.cycle)
        self.assertEqual(t[(m2.pk, self.appr.pk)], Decimal('2.00'))
        self.assertEqual(t[(m2.pk, self.files.pk)], Decimal('5.00'))
        self.assertEqual(t[(m3.pk, self.appr.pk)], Decimal('5.00'))   # 1 NBF + 3 WIO/Mashreq + 1 RAK
        self.assertNotIn((m3.pk, self.files.pk), t)

    def test_plan_wins_over_trailing_actuals(self):
        p = self._prof(_rem('3', datetime.date(2026, 6, 1)))
        prev = PmsCycle.objects.create(month=datetime.date(2027, 2, 1))
        PmsActual.objects.create(cycle=prev, profile=p, kpi=self.appr, actual_value=Decimal('20'))
        self.assertEqual(eng.suggest_targets(self.cycle)[(p.pk, self.appr.pk)], Decimal('5.00'))

    def test_before_the_plan_starts_nothing_is_set(self):
        self._prof(_rem('4', datetime.date(2026, 6, 1)))
        old = PmsCycle.objects.create(month=datetime.date(2026, 11, 1))
        self.assertEqual(eng.plan_targets(old), {})
