"""Commission engine and Business Rules (bhoopal, 13 Dec 2026).

Pricing of every commission type, and the internal controls: Accounts
proposes or calculates, a second person approves, nobody signs two steps,
closed months don't move, and payroll uses only approved statements.
"""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, Employee, RemoteEmployee, UserProfile
from payroll import services_commission as sc
from payroll.models import (Bank, BankSubmission, CaseUpload, CommissionCase, CommissionStatement,
                            CommissionTierSettings, Contest, ExchangeRate, PayoutRate, PayrollRun,
                            PayTerms, TargetPlan)

Y, M = 2027, 3


def _user(name, role='', superadmin=False, sections=('payroll',)):
    u = User.objects.create_superuser(name, f'{name}@x.com', 'pw')
    if not superadmin:
        UserProfile.objects.update_or_create(user=u, defaults={
            'sections_restricted': True, 'allowed_sections': list(sections), 'role': role})
    return u


def _csv(rows):
    head = 'case_id,agent,bank,product,approved_on,funded_on,loan_amount\n'
    return (head + ''.join(','.join(str(x) for x in r) + '\n' for r in rows)).encode()


class Base(TestCase):
    def setUp(self):
        self.accounts = _user('acc', role='accounts')
        self.hr = _user('hr', role='hr_admin')
        self.approver = _user('appr', sections=('payroll', 'approvals'))
        self.boss = _user('boss', superadmin=True)
        self.boss2 = _user('boss2', superadmin=True)
        self.alpha = Bank.objects.create(name='Alpha', per_account_charge=Decimal('500'))
        self.bravo = Bank.objects.create(name='Bravo', per_account_charge=Decimal('300'))
        self.charlie = Bank.objects.create(name='Charlie', per_account_charge=Decimal('0'))
        CommissionTierSettings.objects.update_or_create(currency='INR', defaults={'threshold': 4, 'overflow_rate': Decimal('3000')})
        ExchangeRate.objects.create(currency='INR', year=Y, month=M, rate=Decimal('22.5'))
        self.rate(self.alpha, 'account', aed='500', inr='10000')
        self.rate(self.bravo, 'account', aed='300', inr='6000')
        self.rate(self.charlie, 'loan', percent='1')

    def rate(self, bank, product, aed=None, inr=None, percent=None, pay_on='approved', ym=(2027, 1)):
        r = sc.add_rate(self.accounts, bank=bank, product=product, pay_on=pay_on, year=ym[0], month=ym[1],
                        amounts={'AED': aed and Decimal(aed), 'INR': inr and Decimal(inr)},
                        percent=percent and Decimal(percent), reason='payout letter')
        sc.decide_rate(r, self.approver, True)
        return r

    def cases(self, rows):
        upload, stats = sc.upload_cases(self.accounts, 'cases.csv', _csv(rows))
        sc.decide_upload(upload, self.approver, True)
        return upload

    def remote(self, name, currency='AED', salary=None, **kw):
        return RemoteEmployee.objects.create(
            extension_id=name, name=name, department='Sales', currency=currency,
            salary=salary and Decimal(salary), salary_cycle_start_day=1,
            joining_date=datetime.date(2026, 1, 1), **kw)

    def inhouse(self, name, department='Sales', **kw):
        return Employee.objects.create(person_id=name, name=name, department=department,
                                       salary=Decimal('5000'), salary_cycle_start_day=1,
                                       joining_date=datetime.date(2026, 1, 1), **kw)

    def run_statement(self, person):
        sc.prepare_month(Y, M, self.accounts)
        st = CommissionStatement.objects.get(year=Y, month=M, **sc._fk(person))
        sc.check(st, self.hr)
        sc.approve(st, self.boss)
        st.refresh_from_db()
        return st


class PricingTests(Base):
    def test_aed_commission_only_every_case_at_bank_rate_and_loan_percent(self):
        p = self.remote('Asha')
        self.cases([('C1', 'Asha', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('C2', 'Asha', 'Bravo', 'account', '2027-03-05', '', ''),
                    ('C3', 'Asha', 'Charlie', 'loan', '2027-03-06', '2027-03-08', '150000')])
        d = sc.compute(p, Y, M)
        self.assertEqual(d['kind'], 'commission')
        self.assertEqual(d['commission'], Decimal('2300.00'))  # 500 + 300 + 1% of 150,000

    def test_inr_tier_bank_a_to_z_then_overflow(self):
        p = self.remote('Ravi', currency='INR')
        # Dates out of bank order on purpose: the tier counts bank A to Z.
        self.cases([('R1', 'Ravi', 'Bravo', 'account', '2027-03-01', '', ''),
                    ('R2', 'Ravi', 'Bravo', 'account', '2027-03-02', '', ''),
                    ('R3', 'Ravi', 'Alpha', 'account', '2027-03-20', '', ''),
                    ('R4', 'Ravi', 'Alpha', 'account', '2027-03-21', '', ''),
                    ('R5', 'Ravi', 'Bravo', 'account', '2027-03-03', '', ''),
                    ('R6', 'Ravi', 'Charlie', 'loan', '2027-03-04', '2027-03-04', '100000')])
        d = sc.compute(p, Y, M)
        # Alpha 2 x 10,000 + Bravo 2 x 6,000 at bank rate; 1 more account at
        # 3,000 overflow; the loan stays 1% of 100,000 AED x 22.5, outside the tier.
        self.assertEqual(d['commission'], Decimal('57500.00'))
        self.assertEqual([l['case'] for l in d['lines'][:4]], ['R3', 'R4', 'R1', 'R2'])

    def test_loan_paid_when_funded_waits_for_funding(self):
        self.rate(self.charlie, 'loan', percent='2', pay_on='funded', ym=(2027, 2))
        p = self.remote('Fay')
        self.cases([('L1', 'Fay', 'Charlie', 'loan', '2027-03-10', '', ''),
                    ('L2', 'Fay', 'Charlie', 'loan', '2027-02-20', '2027-03-15', '50000')])
        d = sc.compute(p, Y, M)
        self.assertEqual([l['case'] for l in d['lines']], ['L2'])
        self.assertEqual(d['commission'], Decimal('1000.00'))

    def test_inr_loan_converted_at_month_rate(self):
        p = self.remote('Nila', currency='INR')
        self.cases([('N1', 'Nila', 'Charlie', 'loan', '2027-03-04', '2027-03-04', '100000')])
        self.assertEqual(sc.compute(p, Y, M)['commission'], Decimal('22500.00'))  # 1,000 AED x 22.5

    def test_no_rate_is_reported_not_paid(self):
        delta = Bank.objects.create(name='Delta', per_account_charge=Decimal('1'))
        p = self.remote('Omar')
        self.cases([('D1', 'Omar', 'Delta', 'account', '2027-03-04', '', '')])
        d = sc.compute(p, Y, M)
        self.assertEqual(d['commission'], Decimal('0.00'))
        self.assertIn('No approved payout rate', ' '.join(d['warnings']))

    def _target_plan(self, approvals=2):
        TargetPlan.objects.create(effective_year=2027, effective_month=1, m1_approvals=1, m1_submissions=1,
                                  m2_approvals=1, m2_submissions=1, bank_rules=[
                                      {'label': 'Alpha', 'bank_ids': [self.alpha.id], 'approvals': approvals,
                                       'penalty_if_none': 0}], status='approved')

    def test_target_met_pays_cases_above_target_at_bank_rate(self):
        self._target_plan(2)
        p = self.remote('Tara', currency='INR', salary='30000')
        BankSubmission.objects.create(remote_employee=p, bank=self.alpha, year=Y, month=M,
                                      submission_count=3, approved_count=3)
        BankSubmission.objects.create(remote_employee=p, bank=self.bravo, year=Y, month=M,
                                      submission_count=1, approved_count=1)
        self.cases([('T1', 'Tara', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('T2', 'Tara', 'Alpha', 'account', '2027-03-03', '', ''),
                    ('T3', 'Tara', 'Alpha', 'account', '2027-03-04', '', ''),
                    ('T4', 'Tara', 'Bravo', 'account', '2027-03-05', '', '')])
        d = sc.compute(p, Y, M)
        self.assertEqual(d['kind'], 'target')
        # 4 approvals, target 2: the last 2 in A-Z order (Alpha T3, Bravo T4) at bank rate.
        self.assertEqual(d['commission'], Decimal('16000.00'))
        self.assertEqual([l['case'] for l in d['lines'] if l['paid']], ['T3', 'T4'])

    def test_target_missed_pays_nothing(self):
        self._target_plan(5)
        p = self.remote('Uma', currency='INR', salary='30000')
        BankSubmission.objects.create(remote_employee=p, bank=self.alpha, year=Y, month=M,
                                      submission_count=1, approved_count=1)
        self.cases([('U1', 'Uma', 'Alpha', 'account', '2027-03-02', '', '')])
        d = sc.compute(p, Y, M)
        self.assertEqual(d['commission'], Decimal('0.00'))
        self.assertEqual(d['lines'][0]['why'], 'Target not met')

    def test_salaried_aed_attendance_staff_get_none_as_today(self):
        p = self.remote('Vik', currency='AED', salary='4000')
        self.cases([('V1', 'Vik', 'Alpha', 'account', '2027-03-02', '', '')])
        d = sc.compute(p, Y, M)
        self.assertEqual((d['kind'], d['commission']), ('salaried', Decimal('0.00')))

    def test_fixed_salary_and_admin_follow_pay_terms_share(self):
        fixed = self.inhouse('Fixed One', is_fixed_salary=True)
        admin = self.inhouse('Admin One', department='Admin')
        coord = self.inhouse('Coord', is_fixed_salary=True, designation='Sales Coordinator')
        PayTerms.objects.create(employee=fixed, effective_year=2027, effective_month=1, region='uae',
                                pay_type='fixed', regular_salary=Decimal('5000'), reason='x',
                                status='approved', requested_by='x', commission_percent=Decimal('50'))
        self.cases([('F1', 'Fixed One', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('A1', 'Admin One', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('K1', 'Coord', 'Alpha', 'account', '2027-03-02', '', '')])
        self.assertEqual(sc.compute(fixed, Y, M)['commission'], Decimal('250.00'))
        self.assertEqual(sc.compute(admin, Y, M)['commission'], Decimal('500.00'))
        d = sc.compute(coord, Y, M)
        self.assertEqual(d['commission'], Decimal('0.00'))
        self.assertIn('Not eligible', ' '.join(d['warnings']))

    def test_commission_start_and_stop_months(self):
        fixed = self.inhouse('Start Stop', is_fixed_salary=True)
        PayTerms.objects.create(employee=fixed, effective_year=2027, effective_month=1, region='uae',
                                pay_type='fixed', regular_salary=Decimal('5000'), reason='x',
                                status='approved', requested_by='x',
                                commission_from_year=2027, commission_from_month=4)
        self.cases([('S1', 'Start Stop', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('S2', 'Start Stop', 'Alpha', 'account', '2027-04-02', '', '')])
        self.assertEqual(sc.compute(fixed, 2027, 3)['commission'], Decimal('0.00'))
        self.assertEqual(sc.compute(fixed, 2027, 4)['commission'], Decimal('500.00'))


class ControlTests(Base):
    def test_rate_needs_accounts_and_a_second_person(self):
        with self.assertRaises(sc.CommissionError):
            sc.add_rate(self.hr, bank=self.alpha, product='account', pay_on='approved', year=2027, month=3,
                        amounts={'AED': Decimal('900')}, reason='x')
        r = sc.add_rate(self.accounts, bank=self.alpha, product='account', pay_on='approved', year=2027,
                        month=3, amounts={'AED': Decimal('900')}, reason='new letter')
        self.assertEqual(r.status, 'pending')
        self.assertEqual(sc.rate_for(self.alpha.id, 'account', 2027, 3).amount_aed, Decimal('500'))
        # Even a super admin's own proposal waits.
        r2 = sc.add_rate(self.boss, bank=self.bravo, product='account', pay_on='approved', year=2027,
                         month=3, amounts={'AED': Decimal('1')}, reason='x')
        self.assertEqual(r2.status, 'pending')
        with self.assertRaises(sc.CommissionError):
            sc.decide_rate(r2, self.boss, True)
        with self.assertRaises(sc.CommissionError):
            sc.decide_rate(r, self.hr, True)  # not an approver
        sc.decide_rate(r, self.approver, True)
        self.assertEqual(sc.rate_for(self.alpha.id, 'account', 2027, 3).amount_aed, Decimal('900'))
        self.assertEqual(sc.rate_for(self.alpha.id, 'account', 2027, 2).amount_aed, Decimal('500'))
        self.assertTrue(AuditLog.objects.filter(note__contains='Payout rate requested').exists())

    def test_rate_refused_for_a_closed_month(self):
        PayrollRun.objects.create(year=2027, month=3, status='approved')
        with self.assertRaises(sc.CommissionError):
            sc.add_rate(self.accounts, bank=self.alpha, product='account', pay_on='approved', year=2027,
                        month=3, amounts={'AED': Decimal('900')}, reason='x')

    def test_imports_wait_for_a_second_person_and_changes_are_staged(self):
        p = self.remote('Iris')
        upload, _ = sc.upload_cases(self.accounts, 'a.csv', _csv([('I1', 'Iris', 'Alpha', 'account',
                                                                   '2027-03-02', '', '')]))
        self.assertFalse(CommissionCase.objects.get(case_ref='I1').counts)
        self.assertEqual(sc.compute(p, Y, M)['cases_counted'], 0)
        with self.assertRaises(sc.CommissionError):
            sc.decide_upload(upload, self.accounts, True)
        with self.assertRaises(sc.CommissionError):
            sc.upload_cases(self.hr, 'b.csv', _csv([('I9', 'Iris', 'Alpha', 'account', '2027-03-02', '', '')]))
        sc.decide_upload(upload, self.approver, True)
        self.assertEqual(sc.compute(p, Y, M)['commission'], Decimal('500.00'))
        # A change to a counted case keeps the old values until accepted.
        up2, stats = sc.upload_cases(self.accounts, 'c.csv', _csv([('I1', 'Iris', 'Bravo', 'account',
                                                                    '2027-03-02', '', '')]))
        self.assertEqual(stats['updated'], 1)
        self.assertEqual(sc.compute(p, Y, M)['commission'], Decimal('500.00'))
        sc.decide_upload(up2, self.approver, False, 'wrong bank')
        self.assertEqual(CommissionCase.objects.get(case_ref='I1').bank, self.alpha)
        up3, _ = sc.upload_cases(self.accounts, 'd.csv', _csv([('I1', 'Iris', 'Bravo', 'account',
                                                                '2027-03-02', '', '')]))
        sc.decide_upload(up3, self.approver, True)
        self.assertEqual(sc.compute(p, Y, M)['commission'], Decimal('300.00'))

    def test_tracker_import_is_held_like_a_file(self):
        self.remote('Tia', tcr_id='TCR9')
        body = json.dumps([{'case_id': 'X1', 'tcr_id': 'TCR9', 'bank': 'Alpha', 'product': 'account',
                            'approved_on': '2027-03-02'}]).encode()
        upload, stats = sc.import_from_tracker(Y, M, self.accounts, body=body)
        self.assertEqual((upload.source, upload.status, stats['created']), ('tracker', 'pending', 1))
        self.assertFalse(CommissionCase.objects.get(case_ref='X1').counts)

    def test_statement_three_signatures_by_three_people(self):
        p = self.remote('Sam')
        self.cases([('S1', 'Sam', 'Alpha', 'account', '2027-03-02', '', '')])
        with self.assertRaises(sc.CommissionError):
            sc.prepare_month(Y, M, self.hr)
        sc.prepare_month(Y, M, self.accounts)
        st = CommissionStatement.objects.get(remote_employee=p, year=Y, month=M)
        self.assertEqual(st.commission, Decimal('500.00'))
        self.assertIsNone(sc.approved_commission(Y, M, remote_employee=p))
        with self.assertRaises(sc.CommissionError):
            sc.approve(st, self.boss)  # not checked yet
        with self.assertRaises(sc.CommissionError):
            sc.check(st, self.accounts)  # not HR
        sc.check(st, self.boss)
        with self.assertRaises(sc.CommissionError):
            sc.approve(st, self.boss)  # signed the check
        sc.approve(st, self.boss2)
        self.assertEqual(sc.approved_commission(Y, M, remote_employee=p), 500.0)
        # Recalculating leaves an approved statement alone.
        self.cases([('S2', 'Sam', 'Alpha', 'account', '2027-03-03', '', '')])
        self.assertEqual(sc.prepare_month(Y, M, self.accounts)['kept'], 1)
        st.refresh_from_db()
        self.assertEqual(st.commission, Decimal('500.00'))

    def test_closed_month_statement_cannot_be_signed_or_sent_back(self):
        p = self.remote('Cly')
        self.cases([('Q1', 'Cly', 'Alpha', 'account', '2027-03-02', '', '')])
        sc.prepare_month(Y, M, self.accounts)
        st = CommissionStatement.objects.get(remote_employee=p)
        sc.check(st, self.hr)
        PayrollRun.objects.update_or_create(year=Y, month=M, defaults={'status': 'approved'})
        with self.assertRaises(sc.CommissionError):
            sc.approve(st, self.boss)
        with self.assertRaises(sc.CommissionError):
            sc.send_back(st, self.hr, 'redo')

    def test_payroll_uses_the_approved_statement_only(self):
        from payroll.services_payroll_engine import calculate_employee_payroll
        p = self.remote('Pay')
        BankSubmission.objects.create(remote_employee=p, bank=self.alpha, year=Y, month=M,
                                      submission_count=1, approved_count=1)
        self.cases([('P1', 'Pay', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('P2', 'Pay', 'Charlie', 'loan', '2027-03-02', '2027-03-02', '200000')])
        before = calculate_employee_payroll(p, 'remote', Y, M)
        self.assertEqual(before['commission'], 500.0)  # today's count-based figure
        sc.prepare_month(Y, M, self.accounts)
        self.assertEqual(calculate_employee_payroll(p, 'remote', Y, M)['commission'], 500.0)
        self.run_statement(p)
        row = calculate_employee_payroll(p, 'remote', Y, M)
        self.assertEqual(row['commission'], 2500.0)
        self.assertEqual(row['net_payroll'], 2500.0)

    def test_payroll_run_blocked_while_statements_wait(self):
        from payroll.views_payroll_run import _build_exception_report
        p = self.remote('Blk')
        self.cases([('B1', 'Blk', 'Alpha', 'account', '2027-03-02', '', '')])
        sc.prepare_month(Y, M, self.accounts)
        checks = [b['check'] for b in _build_exception_report(Y, M)['blockers']]
        self.assertIn('Commission statements not approved', checks)

    def test_target_plan_waits_and_replaces_only_when_approved(self):
        from payroll import services_target_ramp as ramp
        old = TargetPlan.objects.create(effective_year=2027, effective_month=3, m1_approvals=1,
                                        m1_submissions=1, m2_approvals=1, m2_submissions=1, status='approved')
        self.client.force_login(self.accounts)
        r = self.client.post('/payroll/targets/', {
            'effective': '2027-03', 'm1_approvals': 2, 'm1_submissions': 2, 'm2_approvals': 9,
            'm2_submissions': 9, 'rule_0_label': 'A', 'rule_0_banks': [self.alpha.id],
            'rule_0_approvals': 1, 'rule_0_penalty': 0})
        self.assertEqual(r.status_code, 302)
        new = TargetPlan.objects.get(status='pending')
        self.assertEqual(ramp.plan_for(2027, 3).pk, old.pk)
        with self.assertRaises(sc.CommissionError):
            sc.decide_target_plan(new, self.accounts, True)
        sc.decide_target_plan(new, self.approver, True)
        self.assertEqual(ramp.plan_for(2027, 3).pk, new.pk)
        old.refresh_from_db()
        self.assertEqual(old.status, 'superseded')


class ContestRuleTests(Base):
    def setUp(self):
        super().setUp()
        self.a = self.remote('Ann')
        self.b = self.remote('Ben', currency='INR')
        self.cases([('K1', 'Ann', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('K2', 'Ann', 'Bravo', 'account', '2027-03-03', '', ''),
                    ('K3', 'Ann', 'Charlie', 'loan', '2027-03-03', '2027-03-04', '100000'),
                    ('K4', 'Ben', 'Alpha', 'account', '2027-03-05', '', ''),
                    ('K5', 'Ben', 'Alpha', 'account', '2027-04-05', '', '')])  # outside the contest
        self.c = Contest.objects.create(name='March push', kind='contest', created_by='acc',
                                        start_date=datetime.date(2027, 3, 1), end_date=datetime.date(2027, 3, 31))

    def awards(self, **rule):
        sc.save_contest_rule(self.c, self.accounts, **rule)
        sc.calculate_contest(self.c, self.accounts)
        return {(a.person.name, a.currency): a.amount for a in self.c.awards.all()}

    def test_fixed_amount_with_min_cases_and_inr_amount(self):
        got = self.awards(basis='fixed', value=Decimal('1000'), amount_inr=Decimal('20000'), min_cases=1)
        self.assertEqual(got, {('Ann', 'AED'): Decimal('1000.00'), ('Ben', 'INR'): Decimal('20000.00')})
        got = self.awards(basis='fixed', value=Decimal('1000'), min_cases=2)
        self.assertEqual(got, {('Ann', 'AED'): Decimal('1000.00')})

    def test_per_case_for_chosen_banks_converted_for_inr(self):
        got = self.awards(basis='per_case', value=Decimal('100'), bank_ids=[self.alpha.id])
        self.assertEqual(got, {('Ann', 'AED'): Decimal('100.00'), ('Ben', 'INR'): Decimal('2250.00')})

    def test_loan_percent_and_commission_percent(self):
        got = self.awards(basis='loan_percent', value=Decimal('0.5'), product='loan')
        self.assertEqual(got, {('Ann', 'AED'): Decimal('500.00')})
        got = self.awards(basis='commission_percent', value=Decimal('10'))
        # Ann: 10% of (500 + 300 + 1,000); Ben: 10% of INR 10,000.
        self.assertEqual(got, {('Ann', 'AED'): Decimal('180.00'), ('Ben', 'INR'): Decimal('1000.00')})

    def test_approval_and_posting_controls(self):
        self.awards(basis='fixed', value=Decimal('1000'))
        with self.assertRaises(sc.CommissionError):
            sc.approve_contest(self.c, self.accounts)  # changed it
        self.assertIn('not been approved', sc.post_refusal(self.c, self.accounts))
        sc.approve_contest(self.c, self.boss)
        self.assertIsNone(sc.post_refusal(self.c, self.accounts))
        self.assertIn('approved this contest', sc.post_refusal(self.c, self.boss))
        # Changing the awards needs approving again.
        sc.contest_changed(self.c, self.accounts)
        self.assertIn('not been approved', sc.post_refusal(self.c, self.accounts))

    def test_post_through_the_page_lands_under_additions(self):
        from payroll.models import DeductionEntry
        self.awards(basis='fixed', value=Decimal('1000'))
        url = f'/payroll/contests/{self.c.pk}/'
        self.client.force_login(self.accounts)
        r = self.client.post(url, {'action': 'post'})
        self.assertContains(r, 'not been approved')
        sc.approve_contest(self.c, self.approver)
        self.client.post(url, {'action': 'post'})
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, 'posted')
        self.assertEqual(set(DeductionEntry.objects.values_list('category', flat=True)), {'other_addition'})


class PageTests(Base):
    def test_every_tab_renders(self):
        self.client.force_login(self.boss)
        for tab in ('rates', 'targets', 'contests', 'cases', 'statements', 'controls'):
            r = self.client.get(f'/payroll/business-rules/?tab={tab}&year={Y}&month={M}')
            self.assertEqual(r.status_code, 200, tab)
        self.assertContains(self.client.get('/payroll/business-rules/?tab=controls'), 'Who does what')

    def test_page_flow_propose_approve_rate(self):
        self.client.force_login(self.accounts)
        r = self.client.post('/payroll/business-rules/', {
            'tab': 'rates', 'action': 'add_rate', 'bank': self.bravo.id, 'product': 'account',
            'pay_on': 'approved', 'effective': '2027-05', 'amount_aed': '450', 'reason': 'letter'})
        self.assertEqual(r.status_code, 302)
        rate = PayoutRate.objects.get(status='pending')
        self.client.force_login(self.approver)
        self.client.post('/payroll/business-rules/', {'tab': 'rates', 'action': 'approve_rate', 'id': rate.pk})
        rate.refresh_from_db()
        self.assertEqual(rate.status, 'approved')
