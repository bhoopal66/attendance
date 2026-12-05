"""New-joiner target rule for remote target-based staff (bhoopal, 6 Dec 2026)."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase

from attendance.models import RemoteEmployee
from payroll import services_target_ramp as ramp
from payroll.models import Bank, BankSubmission, CommissionTierSettings


class EvaluateTests(SimpleTestCase):
    def test_month1_prorated_half(self):
        r = ramp.evaluate(1, {'WIO': (2, 1)}, proration=13 / 26)
        self.assertEqual((r.required_approvals, r.required_submissions), (1, 2))
        self.assertTrue(r.achieved)

    def test_month1_full_needs_3_submissions(self):
        r = ramp.evaluate(1, {'WIO': (2, 1)}, proration=1.0)
        self.assertEqual(r.required_submissions, 3)
        self.assertFalse(r.achieved)
        self.assertEqual(r.extra_accounts, 0)

    def test_prorate_never_below_one(self):
        self.assertEqual(ramp.prorate(1, 0.01), 1)
        self.assertEqual(ramp.prorate(3, 0.5), 2)

    def test_month2(self):
        self.assertFalse(ramp.evaluate(2, {'WIO': (5, 1)}).achieved)
        r = ramp.evaluate(2, {'WIO': (5, 3)})
        self.assertTrue(r.achieved)
        self.assertEqual(r.extra_accounts, 1)

    def test_month3_with_nbf(self):
        counts = {'NBF': (1, 1), 'WIO': (3, 3), 'RAK': (1, 1), 'MASHREQ': (2, 2)}
        r = ramp.evaluate(3, counts)
        self.assertTrue(r.achieved)
        self.assertEqual(r.extra_accounts, 2)

    def test_month3_needs_rak(self):
        self.assertFalse(ramp.evaluate(3, {'NBF': (1, 1), 'WIO': (5, 5)}).achieved)

    def test_month3_no_nbf_takes_3_off(self):
        # 6 approvals - 3 = 3, short of 5.
        r = ramp.evaluate(3, {'WIO': (4, 4), 'MASHREQ': (1, 1), 'RAK': (1, 1)})
        self.assertEqual(r.counted_approvals, 3)
        self.assertFalse(r.achieved)
        # 9 approvals - 3 = 6: reached, 1 above target.
        r = ramp.evaluate(3, {'WIO': (6, 6), 'MASHREQ': (1, 1), 'RAK': (2, 2)})
        self.assertTrue(r.achieved)
        self.assertEqual(r.extra_accounts, 1)
        self.assertIn('No NBF', r.notes[0])

    def test_nbf_submitted_but_not_approved_fails(self):
        r = ramp.evaluate(3, {'NBF': (1, 0), 'WIO': (6, 6), 'RAK': (2, 2)})
        self.assertFalse(r.achieved)

    def test_bank_names_case_insensitive(self):
        self.assertTrue(ramp.evaluate(3, {'nbf ': (1, 1), 'Wio': (3, 3), 'Rak': (1, 1)}).achieved)


def _emp(ext, joining, cycle=1, salary='30000'):
    return RemoteEmployee.objects.create(
        extension_id=ext, name=f'Rem {ext}', department='Sales', currency='INR',
        salary=Decimal(salary), salary_cycle_start_day=cycle, joining_date=joining)


class ServiceMonthTests(TestCase):
    def test_calendar_cycle(self):
        e = _emp('1', datetime.date(2027, 1, 15))
        idx, ratio = ramp.service_month_for(e, 2027, 1)
        self.assertEqual(idx, 1)
        self.assertTrue(0 < ratio < 1)
        self.assertEqual(ramp.service_month_for(e, 2027, 2), (2, 1.0))
        self.assertEqual(ramp.service_month_for(e, 2027, 4)[0], 4)

    def test_21st_cycle_joining_after_21st_is_next_month(self):
        e = _emp('2', datetime.date(2027, 1, 25), cycle=21)
        self.assertEqual(ramp.service_month_for(e, 2027, 2)[0], 1)
        self.assertEqual(ramp.service_month_for(e, 2027, 3)[0], 2)

    def test_no_joining_date(self):
        e = _emp('3', None)
        self.assertEqual(ramp.service_month_for(e, 2027, 3), (None, 1.0))


class PayrollRowTests(TestCase):
    def setUp(self):
        CommissionTierSettings.objects.update_or_create(currency='INR', defaults={'threshold': 4, 'overflow_rate': Decimal('3000')})
        self.banks = {n: Bank.objects.create(name=n, per_account_charge=Decimal('0')) for n in
                      ('NBF', 'WIO', 'MASHREQ', 'RAK')}

    def _sub(self, emp, y, m, bank, subs, appr):
        BankSubmission.objects.create(remote_employee=emp, bank=self.banks[bank], year=y, month=m,
                                      submission_count=subs, approved_count=appr)

    def _row(self, emp, y, m):
        from attendance.services_salary_cycle import get_employee_pay_period
        from payroll.views import _get_sales_performance_test_row
        ps, pe, days, hol = get_employee_pay_period(emp, y, m)
        return _get_sales_performance_test_row(emp, ps, pe, days, hol, year=y, month=m)

    def test_month3_target_pays_salary_plus_3000_per_extra(self):
        e = _emp('10', datetime.date(2027, 1, 1))
        for bank, n in (('NBF', 1), ('WIO', 3), ('RAK', 1), ('MASHREQ', 2)):
            self._sub(e, 2027, 3, bank, n, n)
        row = self._row(e, 2027, 3)  # no calls at all
        self.assertTrue(row['target_achieved'])
        self.assertEqual(row['net_payroll_test'], 30000.0)
        self.assertEqual(row['overflow_accounts'], 2)
        self.assertEqual(row['overflow_commission'], 6000.0)
        self.assertEqual(row['target_detail']['service_month'], 3)

    def test_month3_submissions_without_approvals_miss(self):
        e = _emp('11', datetime.date(2027, 1, 1))
        for bank in ('NBF', 'WIO', 'RAK', 'MASHREQ'):
            self._sub(e, 2027, 3, bank, 5, 0)
        row = self._row(e, 2027, 3)
        self.assertFalse(row['target_achieved'])
        self.assertEqual(row['overflow_commission'], 0.0)

    def test_before_start_keeps_flat_rule(self):
        e = _emp('12', datetime.date(2026, 1, 1))
        self._sub(e, 2026, 12, 'WIO', 5, 0)
        row = self._row(e, 2026, 12)
        self.assertTrue(row['target_achieved'])
        self.assertEqual(row['overflow_accounts'], 1)
        self.assertIsNone(row['target_detail'])


class SaveApprovalsTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('boss', 'b@x.com', 'pw'))
        self.bank = Bank.objects.create(name='WIO', per_account_charge=Decimal('0'))
        self.e = _emp('20', datetime.date(2026, 1, 1))

    def _save(self, entry):
        return self.client.post('/payroll/api/submissions/save/', json.dumps({
            'employee_id': self.e.id, 'employee_type': 'remote', 'year': 2027, 'month': 3,
            'submissions': [dict(bank_id=self.bank.id, **entry)]}), content_type='application/json')

    def _rec(self):
        return BankSubmission.objects.filter(remote_employee=self.e).first()

    def test_saves_and_keeps_approvals(self):
        self._save({'count': 4, 'approved': 2})
        self.assertEqual((self._rec().submission_count, self._rec().approved_count), (4, 2))
        self._save({'count': 5})  # older client: no approvals sent
        self.assertEqual((self._rec().submission_count, self._rec().approved_count), (5, 2))

    def test_zero_submissions_keeps_row_with_approvals(self):
        self._save({'count': 0, 'approved': 1})
        self.assertEqual(self._rec().approved_count, 1)
        self._save({'count': 0, 'approved': 0})
        self.assertIsNone(self._rec())

    def test_get_returns_approved(self):
        self._save({'count': 3, 'approved': 1})
        r = self.client.get(f'/payroll/api/submissions/remote/{self.e.id}/?year=2027&month=3').json()
        self.assertEqual([b['approved_count'] for b in r['banks']], [1])
