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

    def test_tier_and_variable_rates_set_in_one_place_with_a_checker(self):
        from payroll import services_target_watch as watch
        self.assertEqual(watch.variable_rate('INR', Y, M), Decimal('3000'))
        sc.propose_tier(self.accounts, 'INR', 5, Decimal('2500'), Decimal('2800'), 'New payout letter')
        t = CommissionTierSettings.objects.get(currency='INR')
        self.assertEqual((t.threshold, t.overflow_rate), (4, Decimal('3000')))   # unchanged until approved
        with self.assertRaises(sc.CommissionError):
            sc.decide_tier(self.accounts, 'INR', True)
        sc.decide_tier(self.approver, 'INR', True)
        t.refresh_from_db()
        self.assertEqual((t.threshold, t.overflow_rate, t.variable_rate, t.has_pending),
                         (5, Decimal('2500'), Decimal('2800'), False))
        self.assertEqual(watch.variable_rate('INR', Y, M), Decimal('2800'))
        # NPR with no rate of its own follows the INR one at the month's rates.
        ExchangeRate.objects.create(currency='NPR', year=Y, month=M, rate=Decimal('36'))
        self.assertEqual(watch.variable_rate('NPR', Y, M), Decimal('4480.00'))
        # The old Banks page editor refuses.
        self.client.force_login(self.boss)
        r = self.client.post('/payroll/api/commission-tier/save/', json.dumps(
            {'currency': 'INR', 'threshold': 1, 'overflow_rate': 1}), content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_approved_counts_follow_accepted_cases(self):
        from payroll import services_submission_approval as sa
        p = self.remote('Hana')
        BankSubmission.objects.create(remote_employee=p, bank=self.alpha, year=Y, month=M,
                                      submission_count=5, approved_count=1)
        self.cases([('H1', 'Hana', 'Alpha', 'account', f'{Y}-{M:02d}-04', '', ''),
                    ('H2', 'Hana', 'Alpha', 'account', f'{Y}-{M:02d}-05', '', ''),
                    ('H3', 'Hana', 'Bravo', 'account', f'{Y}-{M:02d}-06', '', ''),
                    ('H4', 'Hana', 'Charlie', 'loan', f'{Y}-{M:02d}-06', '', '1000')])
        got = {b.bank.name: (b.submission_count, b.approved_count)
               for b in BankSubmission.objects.filter(remote_employee=p, year=Y, month=M)}
        self.assertEqual(got, {'Alpha': (5, 2), 'Bravo': (0, 1)})   # submissions untouched, loans not counted
        # Typing a different approved count no longer changes it.
        out = sa.save_or_request(self.boss, self.alpha, Y, M, {'remote_employee': p}, 5, 9, 'popup')
        self.assertEqual(out, sa.FROM_CASES)
        self.assertEqual(BankSubmission.objects.get(remote_employee=p, bank=self.alpha).approved_count, 2)

    def test_bank_charges_follow_the_approved_account_rate(self):
        # Business Rules > Payout rates is the only place for a bank rate
        # (13 Dec 2026); the legacy charges payroll reads are copied from it.
        self.assertEqual(sc.sync_bank_charges(2026, 12), [])          # rates start in Jan 2027
        changed = sc.sync_bank_charges(2027, 1)
        self.assertEqual(sorted(b.name for b in changed), ['Alpha', 'Bravo'])
        self.alpha.refresh_from_db()
        self.assertEqual((self.alpha.per_account_charge, self.alpha.inr_per_account_charge),
                         (Decimal('500.00'), Decimal('10000.00')))
        self.assertEqual(self.alpha.charge_for_currency('INR'), Decimal('10000.00'))
        from attendance.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(note__startswith='Bank rates copied').exists())
        self.assertEqual(sc.sync_bank_charges(2027, 1), [])           # nothing left to copy

    def test_loan_paid_when_funded_waits_for_funding(self):
        # Paid on funding is set per person on Pay terms (13 Dec 2026), not on the rate.
        self.rate(self.charlie, 'loan', percent='2', ym=(2027, 2))
        p = self.remote('Fay')
        PayTerms.objects.create(remote_employee=p, effective_year=2027, effective_month=1, region='outside_uae',
                                pay_type='variable', regular_salary=Decimal('0'), status='approved',
                                requested_by='x', commission_basis='funded')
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
        r = self.client.post('/payroll/business-rules/', {
            'tab': 'targets', 'action': 'add_target', 'effective': '2027-03', 'm1_approvals': 2, 'm1_submissions': 2, 'm2_approvals': 9,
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


class InlineFormTests(Base):
    """Every rule is entered on the Business Rules page itself (bhoopal,
    13 Dec 2026: "how input will be added, like a form")."""
    URL = '/payroll/business-rules/'

    def test_add_bank_needs_accounts_and_no_duplicate(self):
        self.client.force_login(self.hr)
        r = self.client.post(self.URL, {'tab': 'rates', 'action': 'add_bank', 'bank_name': 'Delta'})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Bank.objects.filter(name='Delta').exists())
        self.client.force_login(self.accounts)
        r = self.client.post(self.URL, {'tab': 'rates', 'action': 'add_bank', 'bank_name': 'Delta'})
        self.assertEqual(r.status_code, 302)
        # Standing rule (13 Dec 2026): the new bank waits for a second person.
        self.assertFalse(Bank.objects.filter(name='Delta').exists())
        from attendance import services_held_changes as held
        checker = User.objects.create_superuser('bank_checker', 'bc@x.com', 'pw')
        held.decide(held.pending().get(), checker, True)
        self.assertEqual(Bank.objects.get(name='Delta').per_account_charge, Decimal('0'))
        r = self.client.post(self.URL, {'tab': 'rates', 'action': 'add_bank', 'bank_name': 'delta'})
        self.assertContains(r, 'already exists')
        self.assertTrue(AuditLog.objects.filter(note__contains='Bank added').exists())

    def test_target_proposed_on_the_page_waits_for_approval(self):
        self.client.force_login(self.accounts)
        r = self.client.post(self.URL, {
            'tab': 'targets', 'action': 'add_target', 'effective': '2027-06',
            'm1_approvals': '1', 'm1_submissions': '3', 'm2_approvals': '2', 'm2_submissions': '5',
            'rule_0_label': 'Alpha', 'rule_0_approvals': '2', 'rule_0_penalty': '0',
            'rule_0_banks': [str(self.alpha.id)], 'note': 'new year targets'})
        self.assertEqual(r.status_code, 302)
        plan = TargetPlan.objects.get(effective_year=2027, effective_month=6)
        self.assertEqual(plan.status, TargetPlan.STATUS_PENDING)
        self.assertEqual(plan.bank_rules[0]['bank_ids'], [self.alpha.id])

    def test_contest_created_with_rule_and_eligible_staff_then_signed(self):
        from payroll.models import DeductionEntry
        ann, ben = self.remote('Ann'), self.remote('Ben')
        self.cases([('K1', 'Ann', 'Alpha', 'account', '2027-03-02', '', ''),
                    ('K2', 'Ben', 'Alpha', 'account', '2027-03-03', '', '')])
        self.client.force_login(self.hr)
        r = self.client.post(self.URL, {'tab': 'contests', 'action': 'add_contest', 'name': 'Sprint',
                                        'kind': 'contest', 'start_date': '2027-03-01', 'end_date': '2027-03-31',
                                        'basis': 'per_case', 'value': '100'})
        self.assertFalse(Contest.objects.exists())  # HR doesn't make rules
        self.client.force_login(self.accounts)
        r = self.client.post(self.URL, {'tab': 'contests', 'action': 'add_contest', 'name': 'Sprint',
                                        'kind': 'contest', 'start_date': '2027-03-01', 'end_date': '2027-03-31',
                                        'basis': 'per_case', 'value': '100', 'min_cases': '1',
                                        'banks': [str(self.alpha.id)], 'product': 'account',
                                        'people': ['remote:%d' % ann.pk, 'remote:999999']})
        self.assertEqual(r.status_code, 302)
        c = Contest.objects.get(name='Sprint')
        self.assertEqual(c.rule_people, ['remote:%d' % ann.pk])  # unknown person dropped
        self.assertIn('only Ann', sc.contest_rule_text(c))
        self.client.post(self.URL, {'tab': 'contests', 'action': 'contest_calculate', 'id': c.pk})
        self.assertEqual([(a.person.name, a.amount) for a in c.awards.all()], [('Ann', Decimal('100.00'))])
        # The maker can't approve; another approver can; the approver can't post.
        self.client.post(self.URL, {'tab': 'contests', 'action': 'contest_approve', 'id': c.pk})
        c.refresh_from_db()
        self.assertEqual(c.approved_by, '')
        self.client.force_login(self.approver)
        self.client.post(self.URL, {'tab': 'contests', 'action': 'contest_approve', 'id': c.pk})
        c.refresh_from_db()
        self.assertEqual(c.approved_by, 'appr')
        self.client.force_login(self.accounts)
        self.client.post(self.URL, {'tab': 'contests', 'action': 'contest_post', 'id': c.pk})
        c.refresh_from_db()
        self.assertEqual(c.status, 'posted')
        self.assertEqual(DeductionEntry.objects.get().category, 'other_addition')

    def test_forms_render_and_sample_file(self):
        self.client.force_login(self.accounts)
        for tab, marker in (('rates', 'Add a bank'), ('targets', 'Propose a target'),
                            ('contests', 'Add a contest, award or incentive'), ('cases', 'Cases come from the Submission Tracker')):
            self.assertContains(self.client.get(f'{self.URL}?tab={tab}'), marker)


class StampTests(Base):
    """bhoopal (13 Dec 2026): a date and time stamp on every entry and edit."""

    def steps(self, obj):
        obj.refresh_from_db()
        for h in obj.steps:
            self.assertIsNotNone(h['at'])
        return [(h['step'], h['by']) for h in obj.steps]

    def test_rate_target_upload_statement_and_contest_trails(self):
        rate = PayoutRate.objects.filter(bank=self.alpha).first()
        self.assertEqual(self.steps(rate), [('Proposed', 'acc'), ('Approved', 'appr')])

        p = TargetPlan.objects.create(effective_year=2027, effective_month=6, m1_approvals=1,
                                      m1_submissions=3, m2_approvals=2, m2_submissions=5,
                                      created_by='acc', status=TargetPlan.STATUS_PENDING)
        sc.decide_target_plan(p, self.approver, False, 'too high')
        self.assertEqual(self.steps(p), [('Rejected', 'appr')])

        ann = self.remote('Ann')
        up = self.cases([('K1', 'Ann', 'Alpha', 'account', '2027-03-02', '', '')])
        self.assertEqual(self.steps(up), [('Uploaded', 'acc'), ('Accepted', 'appr')])

        sc.prepare_month(Y, M, self.accounts)
        st = CommissionStatement.objects.get(year=Y, month=M, remote_employee=ann)
        sc.check(st, self.hr)
        sc.send_back(st, self.boss, 'recheck')
        sc.prepare_month(Y, M, self.accounts)
        sc.check(st, self.hr)
        sc.approve(st, self.boss)
        self.assertEqual(self.steps(st), [('Calculated', 'acc'), ('HR checked', 'hr'), ('Sent back', 'boss'),
                                          ('Recalculated', 'acc'), ('HR checked', 'hr'),
                                          ('Approved (sealed for payroll)', 'boss')])
        self.assertEqual(st.history[2]['note'], 'recheck')

        c = sc.create_contest(self.accounts, name='Sprint', kind='contest', description='',
                              start_date=datetime.date(2027, 3, 1), end_date=datetime.date(2027, 3, 31),
                              basis='per_case', value=Decimal('100'))
        sc.calculate_contest(c, self.accounts)
        sc.approve_contest(c, self.approver)
        from payroll import services_contests
        services_contests.post_to_payroll(c, 'acc')
        self.assertEqual(self.steps(c), [('Created', 'acc'), ('Rule set', 'acc'), ('Calculated', 'acc'),
                                         ('Approved', 'appr'), ('Posted to payroll', 'acc')])
        award = c.awards.get()
        self.assertEqual(award.created_by, 'acc')
        self.assertIsNotNone(award.created_at)

    def test_trail_shows_on_the_page_in_dubai_time(self):
        from django.utils import timezone
        rate = PayoutRate.objects.filter(bank=self.alpha).first()
        when = timezone.localtime(timezone.now()).strftime('%d %b %Y')
        self.client.force_login(self.accounts)
        r = self.client.get('/payroll/business-rules/?tab=rates')
        self.assertContains(r, 'Who and when')
        self.assertContains(r, when)
        self.assertContains(r, 'Dubai time')


class CaseListTests(Base):
    """bhoopal (13 Dec 2026): cases from the tracker only; each person paid
    on approval or on funding as set on their profile; a case list filtered
    by RO and bank, and an RO x bank summary."""
    URL = '/payroll/business-rules/'

    def setUp(self):
        super().setUp()
        self.ann, self.ben = self.remote('Ann'), self.remote('Ben')
        # Ann: account approved in Mar, funded in Apr; Ben: two accounts in Mar.
        self.cases([('C1', 'Ann', 'Alpha', 'account', '2027-03-10', '2027-04-05', ''),
                    ('C2', 'Ben', 'Alpha', 'account', '2027-03-11', '', ''),
                    ('C3', 'Ben', 'Bravo', 'account', '2027-03-12', '', '')])

    def terms(self, person, basis):
        return PayTerms.objects.create(remote_employee=person, effective_year=2027, effective_month=1,
                                       region='outside_uae', pay_type='variable', regular_salary=Decimal('0'),
                                       status='approved', requested_by='x', commission_basis=basis)

    def test_person_paid_on_funding_counts_the_funded_month(self):
        self.assertEqual(sc.compute(self.ann, 2027, 3)['commission'], Decimal('500.00'))
        self.terms(self.ann, 'funded')
        self.assertEqual(sc.compute(self.ann, 2027, 3)['commission'], Decimal('0'))
        self.assertEqual(sc.compute(self.ann, 2027, 4)['commission'], Decimal('500.00'))

    def test_list_summary_and_filters(self):
        rows = sc.month_cases(2027, 3)
        self.assertEqual([(r['ro'], r['case'].case_ref) for r in rows],
                         [('Ann', 'C1'), ('Ben', 'C2'), ('Ben', 'C3')])
        s = sc.ro_bank_summary(rows)
        self.assertEqual(s['acc_banks'], ['Alpha', 'Bravo'])
        self.assertEqual(s['loan_banks'], [])
        self.assertEqual([(r['ro'], r['cells'], r['total']) for r in s['rows']],
                         [('Ann', [1, 0], 1), ('Ben', [1, 1], 2)])
        self.assertEqual((s['col_totals'], s['total']), ([2, 1], 3))
        self.terms(self.ann, 'funded')
        self.assertEqual([r['case'].case_ref for r in sc.month_cases(2027, 3)], ['C2', 'C3'])
        self.assertEqual([(r['case'].case_ref, r['basis']) for r in sc.month_cases(2027, 4)], [('C1', 'Funded')])
        self.client.force_login(self.accounts)
        r = self.client.get(f'{self.URL}?tab=cases&year=2027&month=3&bank={self.bravo.id}')
        self.assertEqual([x['case'].case_ref for x in r.context['case_rows']], ['C3'])
        r = self.client.get(f'{self.URL}?tab=cases&year=2027&month=3&ro=remote:{self.ben.pk}')
        self.assertEqual(r.context['summary']['total'], 2)

    def test_summary_groups_by_team_leader_with_subtotals(self):
        tina = self.inhouse('Tina')
        self.ann.reporting_manager = tina
        self.ann.save()
        self.ben.reporting_manager = tina
        self.ben.save()
        self.remote('Carl')
        self.cases([('C4', 'Tina', 'Bravo', 'loan', '2027-03-15', '', '50000'),
                    ('C5', 'Carl', 'Alpha', 'account', '2027-03-16', '', '')])
        s = sc.ro_bank_summary(sc.month_cases(2027, 3))
        self.assertEqual((s['acc_banks'], s['loan_banks']), (['Alpha', 'Bravo'], ['Bravo']))
        self.assertEqual([g['leader'] for g in s['groups']], ['Tina', 'No team leader'])
        tina_g = s['groups'][0]
        self.assertEqual([(m['ro'], m['is_leader'], m['cells']) for m in tina_g['members']],
                         [('Tina', True, [0, 0, 1]), ('Ann', False, [1, 0, 0]), ('Ben', False, [1, 1, 0])])
        self.assertEqual((tina_g['subtotal'], tina_g['subtotal_total']), ([2, 1, 1], 4))
        self.assertEqual((s['col_totals'], s['total']), ([3, 1, 1], 5))
        self.client.force_login(self.accounts)
        r = self.client.get(f'{self.URL}?tab=cases&year=2027&month=3')
        self.assertContains(r, 'Account opening')
        self.assertContains(r, 'Subtotal: Tina')
        self.assertContains(r, 'Grand total')

    def test_file_upload_only_until_the_tracker_is_connected(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        self.client.force_login(self.accounts)
        f = SimpleUploadedFile('c.csv', _csv([('C9', 'Ann', 'Alpha', 'account', '2027-03-20', '', '')]))
        with override_settings(SUBMISSION_TRACKER_URL='https://t.example/', SUBMISSION_TRACKER_API_KEY='k'):
            r = self.client.post(self.URL, {'tab': 'cases', 'action': 'upload_cases', 'file': f})
            self.assertContains(r, 'file upload is switched off')
            self.assertNotContains(self.client.get(f'{self.URL}?tab=cases'), 'Upload a file')
        self.assertContains(self.client.get(f'{self.URL}?tab=cases'), 'Upload a file')
        f.seek(0)
        r = self.client.post(self.URL, {'tab': 'cases', 'action': 'upload_cases', 'file': f})
        self.assertEqual(r.status_code, 302)
