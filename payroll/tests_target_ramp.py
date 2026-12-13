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

    def test_real_bank_names_map_to_rule_banks(self):
        # Partner banks are named e.g. RAKBANK, WIO Bank, Mashreq Neo.
        counts = {'NBF': (1, 1), 'WIO Bank': (2, 2), 'Mashreq Neo': (1, 1), 'RAKBANK': (1, 1)}
        self.assertTrue(ramp.evaluate(3, counts).achieved)
        self.assertEqual(ramp.bank_key('National Bank of Fujairah'), 'nbf')
        self.assertEqual(ramp.bank_key('RAK Bank'), 'rak')
        self.assertEqual(ramp.bank_key('RUYA'), 'ruya')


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
        r = self.client.post('/payroll/api/submissions/save/', json.dumps({
            'employee_id': self.e.id, 'employee_type': 'remote', 'year': 2027, 'month': 3,
            'submissions': [dict(bank_id=self.bank.id, **entry)]}), content_type='application/json')
        # Standing rule (13 Dec 2026): a typed count waits for a second person.
        from attendance.helpers_for_tests import second_person_approves
        second_person_approves()
        return r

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


class TargetPlanTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('boss2', 'b2@x.com', 'pw'))
        mk = lambda n: Bank.objects.create(name=n, per_account_charge=Decimal('0'))
        self.nbf, self.wio, self.mash, self.rak, self.ruya = (
            mk('NBF'), mk('WIO Bank'), mk('Mashreq'), mk('RAKBANK'), mk('RUYA'))

    def _default_rules(self):
        return {'rule_0_label': 'NBF', 'rule_0_banks': [self.nbf.id], 'rule_0_approvals': 1, 'rule_0_penalty': 3,
                'rule_1_label': 'WIO or MASHREQ', 'rule_1_banks': [self.wio.id, self.mash.id],
                'rule_1_approvals': 3, 'rule_1_penalty': 0,
                'rule_2_label': 'RAK', 'rule_2_banks': [self.rak.id], 'rule_2_approvals': 1, 'rule_2_penalty': 0}

    def _post(self, effective, rules=None, **over):
        data = dict(effective=effective, m1_approvals=1, m1_submissions=3, m2_approvals=2,
                    m2_submissions=5, extra_account_rate='', note='')
        data.update(self._default_rules() if rules is None else rules)
        data.update(over)
        data.update(tab='targets', action='add_target')
        # Targets are entered on Business Rules > Sales targets only (13 Dec 2026).
        r = self.client.post('/payroll/business-rules/', data)
        # Maker-checker (bhoopal, 13 Dec 2026): a saved target applies only
        # once a second approver accepts it on the Business Rules page.
        from payroll.models import TargetPlan
        from payroll.services_commission import decide_target_plan
        checker = User.objects.filter(username='checker2').first() or \
            User.objects.create_superuser('checker2', 'c2@x.com', 'pw')
        for plan in TargetPlan.objects.filter(status='pending'):
            decide_target_plan(plan, checker, True)
        return r

    def test_page_prefills_default_rules_with_banks_ticked(self):
        r = self.client.get('/payroll/business-rules/?tab=targets')
        self.assertContains(r, f'name="rule_2_banks" value="{self.rak.id}" checked')
        self.assertContains(r, f'name="rule_1_banks" value="{self.wio.id}" checked')
        self.assertContains(r, 'Add bank group')

    def test_rules_can_be_changed_added_and_deleted(self):
        # RAK rule deleted, RUYA rule added with 2 approvals.
        rules = self._default_rules()
        for k in [k for k in rules if k.startswith('rule_2_')]:
            del rules[k]
        rules.update({'rule_5_label': 'RUYA', 'rule_5_banks': [self.ruya.id],
                      'rule_5_approvals': 2, 'rule_5_penalty': 0})
        self.assertEqual(self._post('2027-04', rules=rules).status_code, 302)
        plan = ramp.plan_for(2027, 4)
        self.assertEqual([g['label'] for g in ramp.steady_groups(plan)], ['NBF', 'WIO or MASHREQ', 'RUYA'])
        ok = {'NBF': (1, 1), 'WIO Bank': (3, 3), 'RUYA': (2, 2)}
        self.assertTrue(ramp.evaluate(3, ok, plan=plan).achieved)
        self.assertFalse(ramp.evaluate(3, {'NBF': (1, 1), 'WIO Bank': (3, 3), 'RAKBANK': (2, 2)},
                                       plan=plan).achieved)
        # A renamed bank still counts: rules hold bank ids.
        self.ruya.name = 'Ruya Islamic'
        self.ruya.save()
        plan = ramp.plan_for(2027, 4)
        self.assertTrue(ramp.evaluate(3, {'NBF': (1, 1), 'WIO Bank': (3, 3), 'Ruya Islamic': (2, 2)},
                                      plan=plan).achieved)

    def test_penalty_on_custom_rule(self):
        rules = {'rule_0_label': 'RUYA', 'rule_0_banks': [self.ruya.id], 'rule_0_approvals': 1,
                 'rule_0_penalty': 2,
                 'rule_1_label': 'WIO', 'rule_1_banks': [self.wio.id], 'rule_1_approvals': 2}
        self._post('2027-05', rules=rules)
        plan = ramp.plan_for(2027, 5)
        r = ramp.evaluate(3, {'WIO Bank': (5, 5)}, plan=plan)
        self.assertEqual(r.counted_approvals, 3)
        self.assertTrue(r.achieved)
        self.assertFalse(ramp.evaluate(3, {'WIO Bank': (4, 4)}, plan=plan).achieved)

    def test_all_rules_deleted_refused(self):
        r = self._post('2027-06', rules={})
        self.assertContains(r, 'at least one bank rule')
        self.assertIs(ramp.plan_for(2027, 6), ramp.DEFAULTS)

    def test_plan_applies_from_its_month_only(self):
        self.assertEqual(self._post('2027-03', m2_approvals=4).status_code, 302)
        self.assertIs(ramp.plan_for(2027, 2), ramp.DEFAULTS)
        self.assertEqual(ramp.plan_for(2027, 3).m2_approvals, 4)
        self.assertEqual(ramp.plan_for(2028, 1).m2_approvals, 4)
        self.assertFalse(ramp.evaluate(2, {'WIO': (5, 3)}, plan=ramp.plan_for(2027, 3)).achieved)

    def test_plan_can_start_rule_early(self):
        self.assertFalse(ramp.applies(2026, 12))
        self._post('2026-12')
        self.assertTrue(ramp.applies(2026, 12))

    def test_plan_refused_for_paid_or_approved_month(self):
        from payroll.models import PayrollRun
        PayrollRun.objects.create(year=2027, month=2, status='approved')
        r = self._post('2027-02', m2_approvals=4)
        self.assertContains(r, 'already paid, frozen or approved')
        self.assertIs(ramp.plan_for(2027, 2), ramp.DEFAULTS)

    def test_page_renders_and_rejects_bad_input(self):
        self.assertRedirects(self.client.get('/payroll/targets/'), '/payroll/business-rules/?tab=targets',
                             fetch_redirect_response=False)
        self.assertContains(self.client.get('/payroll/business-rules/?tab=targets'), 'Propose a target')
        r = self._post('nope')
        self.assertContains(r, 'Check the fields')


class ContestTests(TestCase):
    def setUp(self):
        from attendance.models import Employee
        from payroll.models import Contest, DeductionEntry, PaidSalaryRecord
        self.Contest, self.DeductionEntry, self.Paid = Contest, DeductionEntry, PaidSalaryRecord
        self.client.force_login(User.objects.create_superuser('boss3', 'b3@x.com', 'pw'))
        self.rem = _emp('30', datetime.date(2026, 1, 1))  # INR, calendar cycle
        self.inh = Employee.objects.create(person_id='77', name='Inhouse A', salary=Decimal('5000'),
                                           salary_cycle_start_day=1, joining_date=datetime.date(2026, 1, 1))

    def _create(self):
        r = self.client.post('/payroll/business-rules/', {'tab': 'contests', 'action': 'add_contest',
                             'name': 'Jan sprint', 'kind': 'contest',
                             'start_date': '2027-01-01', 'end_date': '2027-01-31'})
        self.assertEqual(r.status_code, 302)
        return self.Contest.objects.get()

    def _approve(self, contest):
        # Maker-checker (bhoopal, 13 Dec 2026): awards are approved by a
        # second person before Accounts posts them.
        from payroll.services_commission import approve_contest
        checker = User.objects.filter(username='checker3').first() or \
            User.objects.create_superuser('checker3', 'c3@x.com', 'pw')
        contest.refresh_from_db()
        if not contest.approved_by and contest.status == 'draft' and contest.awards.exists():
            approve_contest(contest, checker)

    def test_end_before_start_refused(self):
        r = self.client.post('/payroll/business-rules/', {'tab': 'contests', 'action': 'add_contest',
                             'name': 'x', 'kind': 'award',
                             'start_date': '2027-02-01', 'end_date': '2027-01-01'})
        self.assertContains(r, 'a to date on or after it')

    def test_post_adds_other_addition_in_next_unpaid_month(self):
        c = self._create()
        url = f'/payroll/contests/{c.pk}/'
        self.client.post(url, {'action': 'add', 'person': f'remote:{self.rem.pk}', 'amount': '5000', 'reason': '1st'})
        self.client.post(url, {'action': 'add', 'person': f'inhouse:{self.inh.pk}', 'amount': '250'})
        # In-house employee already paid for February: their award goes to March.
        self.Paid.objects.create(employee=self.inh, year=2027, month=2, final_salary=Decimal('1'), snapshot={}, paid_at=datetime.datetime(2027, 3, 1, tzinfo=datetime.timezone.utc))
        self._approve(c)
        self.client.post(url, {'action': 'post'})
        c.refresh_from_db()
        self.assertEqual(c.status, 'posted')
        rem_e = self.DeductionEntry.objects.get(remote_employee=self.rem)
        self.assertEqual((rem_e.category, rem_e.total_amount, rem_e.currency), ('other_addition', Decimal('5000'), 'INR'))
        self.assertEqual((rem_e.start_year, rem_e.start_month), (2027, 2))
        self.assertIn('Jan sprint', rem_e.note)
        inh_e = self.DeductionEntry.objects.get(employee=self.inh)
        self.assertEqual((inh_e.start_year, inh_e.start_month), (2027, 3))

    def test_posted_contest_is_locked_and_posting_twice_adds_nothing(self):
        c = self._create()
        url = f'/payroll/contests/{c.pk}/'
        self.client.post(url, {'action': 'add', 'person': f'remote:{self.rem.pk}', 'amount': '100'})
        self._approve(c)
        self.client.post(url, {'action': 'post'})
        r = self.client.post(url, {'action': 'add', 'person': f'remote:{self.rem.pk}', 'amount': '100'})
        self.assertContains(r, 'already posted')
        self._approve(c)
        self.client.post(url, {'action': 'post'})
        self.assertEqual(self.DeductionEntry.objects.count(), 1)

    def test_skips_approved_run_and_explains_leaver(self):
        from payroll.models import PayrollRun
        PayrollRun.objects.create(year=2027, month=2, status='locked')
        c = self._create()
        url = f'/payroll/contests/{c.pk}/'
        self.client.post(url, {'action': 'add', 'person': f'remote:{self.rem.pk}', 'amount': '100'})
        self._approve(c)
        self.client.post(url, {'action': 'post'})
        e = self.DeductionEntry.objects.get(remote_employee=self.rem)
        self.assertEqual((e.start_year, e.start_month), (2027, 3))

        c2 = self.Contest.objects.create(name='Feb', kind='award', start_date=datetime.date(2027, 2, 1),
                                         end_date=datetime.date(2027, 2, 28))
        self.inh.leaving_date = datetime.date(2027, 1, 15)
        self.inh.save()
        url2 = f'/payroll/contests/{c2.pk}/'
        self.client.post(url2, {'action': 'add', 'person': f'inhouse:{self.inh.pk}', 'amount': '50'})
        self._approve(c2)
        r = self.client.post(url2, {'action': 'post'})
        self.assertContains(r, 'final settlement')
        c2.refresh_from_db()
        self.assertEqual(c2.status, 'draft')

    def test_zero_amount_refused(self):
        c = self._create()
        r = self.client.post(f'/payroll/contests/{c.pk}/', {'action': 'add', 'person': f'remote:{self.rem.pk}', 'amount': '0'})
        self.assertContains(r, 'more than zero')


class TargetWatchTests(TestCase):
    """bhoopal, 13 Dec 2026: 3 misses in a row -> warning in the 4th month,
    a 4th miss -> termination review in the 5th; a met month resets."""

    def setUp(self):
        self.banks = {n: Bank.objects.create(name=n, per_account_charge=Decimal('0')) for n in
                      ('NBF', 'WIO', 'MASHREQ', 'RAK')}

    def _meet(self, emp, y, m):
        for bank, n in (('NBF', 1), ('WIO', 3), ('RAK', 1)):
            BankSubmission.objects.create(remote_employee=emp, bank=self.banks[bank], year=y, month=m,
                                          submission_count=n, approved_count=n)

    def test_warning_then_termination(self):
        from payroll import services_target_watch as watch
        e = _emp('40', datetime.date(2026, 9, 1))
        # Jan-Apr 2027 all missed (no approvals); Dec 2026 is before the target rule.
        self.assertEqual(watch.standing(e, 2027, 1)['misses'], 0)
        self.assertEqual(watch.standing(e, 2027, 3)['status'], '')
        st = watch.standing(e, 2027, 4)
        self.assertEqual((st['misses'], st['status']), (3, watch.STATUS_WARNING))
        self.assertEqual(st['months'], [(2027, 1), (2027, 2), (2027, 3)])
        self.assertEqual(watch.standing(e, 2027, 5)['status'], watch.STATUS_TERMINATION)
        rows = watch.watch_list(2027, 5)
        self.assertEqual([r['employee'] for r in rows], [e])

    def test_met_month_resets(self):
        from payroll import services_target_watch as watch
        e = _emp('41', datetime.date(2026, 9, 1))
        self._meet(e, 2027, 2)
        self.assertEqual(watch.standing(e, 2027, 5)['misses'], 2)   # Mar, Apr
        self.assertEqual(watch.standing(e, 2027, 5)['status'], '')
        self._meet(e, 2027, 4)
        self.assertEqual(watch.standing(e, 2027, 5)['misses'], 0)

    def test_aed_staff_never_flagged(self):
        from payroll import services_target_watch as watch
        e = _emp('42', datetime.date(2026, 9, 1))
        e.currency = 'AED'
        e.save()
        self.assertEqual(watch.standing(e, 2027, 6)['misses'], 0)
        self.assertEqual(watch.watch_list(2027, 6), [])

    def test_shown_on_business_rules_and_payroll_run(self):
        from payroll.views_payroll_run import _build_exception_report
        e = _emp('43', datetime.date(2026, 9, 1))
        report = _build_exception_report(2027, 5)
        flagged = [w for w in report['warnings'] if w['check'] == 'Sales targets missed months in a row']
        self.assertEqual(len(flagged), 1)
        self.assertIn('Variable pay + termination review', flagged[0]['items'][0])
        admin = User.objects.create_superuser('watchadmin', 'w@example.com', 'x')
        self.client.force_login(admin)
        r = self.client.get('/payroll/business-rules/?tab=targets&year=2027&month=4')
        self.assertContains(r, 'Target watch')
        self.assertContains(r, e.name)
        self.assertContains(r, 'Warning due')


class VariablePayTests(TestCase):
    """bhoopal, 13 Dec 2026: from the 5th month (4 misses in a row) no salary,
    no attendance pay, INR 3,000 per approved case; a met month resets."""

    def setUp(self):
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

    def test_fifth_month_pays_3000_per_approved_case_and_no_salary(self):
        e = _emp('50', datetime.date(2026, 9, 1))
        self._sub(e, 2027, 5, 'WIO', 4, 2)   # misses the target, 2 approved
        row = self._row(e, 2027, 5)
        self.assertEqual(row['net_payroll_test'], 0.0)
        self.assertEqual(row['overflow_commission'], 6000.0)
        self.assertEqual(row['variable_basis']['cases'], 2)
        # Warning month (April) is still attendance pay, not variable.
        self.assertIsNone(self._row(e, 2027, 4)['variable_basis'])

    def test_met_target_in_variable_month_returns_salary_next_month(self):
        e = _emp('51', datetime.date(2026, 9, 1))
        for bank, n in (('NBF', 1), ('WIO', 3), ('RAK', 1)):
            self._sub(e, 2027, 5, bank, n, n)
        row5 = self._row(e, 2027, 5)
        self.assertEqual(row5['overflow_commission'], 15000.0)   # 5 approved x 3,000, no salary
        self.assertEqual(row5['net_payroll_test'], 0.0)
        self.assertIsNone(self._row(e, 2027, 6)['variable_basis'])

    def test_npr_uses_exchange_rates(self):
        from payroll.models import ExchangeRate
        from payroll import services_target_watch as watch
        ExchangeRate.objects.create(currency='INR', year=2027, month=5, rate=Decimal('25'))
        ExchangeRate.objects.create(currency='NPR', year=2027, month=5, rate=Decimal('40'))
        self.assertEqual(watch.variable_rate('NPR', 2027, 5), Decimal('4800.00'))
        self.assertIsNone(watch.variable_rate('NPR', 2027, 6))

    def test_commission_engine_prices_every_case_flat(self):
        from payroll import services_commission as sc
        e = _emp('52', datetime.date(2026, 9, 1))
        self.assertEqual(sc.commission_kind(e, 2027, 5), 'variable')
        self.assertEqual(sc.commission_kind(e, 2027, 4), 'target')


class TeamPerformanceReadsTargetPlanTests(TestCase):
    """Targets have one home (bhoopal, 13 Dec 2026): for remote target staff
    the Team Performance report shows the Target plan's requirement, and a
    per-person target can't be typed for them there."""

    def test_report_uses_plan_and_refuses_typed_target(self):
        from payroll.models import Bank, BankSubmission, EmployeeTarget
        from payroll.services_performance import month_performance
        e = _emp('91', datetime.date(2026, 1, 1))
        nbf = Bank.objects.create(name='NBF', per_account_charge=Decimal('1'))
        BankSubmission.objects.create(remote_employee=e, bank=nbf, year=2027, month=3,
                                      submission_count=4, approved_count=2)
        row = [r for r in month_performance(2027, 3)['rows'] if r['person_id'] == e.pk][0]
        self.assertTrue(row['from_plan'])
        self.assertEqual(row['target'], ramp.result_for(e, 2027, 3).required_approvals)
        self.client.force_login(User.objects.create_superuser('boss9', 'b9@x.com', 'pw'))
        r = self.client.post('/payroll/performance/2027/3/', {
            'action': 'save_target', 'kind': 'remote', 'person_id': e.pk, 'target_accounts': 9})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(EmployeeTarget.objects.exists())
