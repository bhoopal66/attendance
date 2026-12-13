"""Pay terms, the monthly check and the 7th-of-month cutoff (bhoopal, 13 Dec 2026)."""
import datetime
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings

from attendance.models import Employee, UserProfile
from payroll.models import DeductionEntry, PayrollRun, PayTerms, PayTermsReview

TODAY = datetime.date(2027, 1, 15)


def _user(name, role='', superadmin=False, sections=('payroll', 'employees')):
    u = User.objects.create_superuser(name, f'{name}@x.com', 'pw')
    if not superadmin:
        UserProfile.objects.update_or_create(user=u, defaults={
            'sections_restricted': True, 'allowed_sections': list(sections), 'role': role})
    return u


def _approved_by_second_person(response):
    """Every pay-terms change waits for a second person, an approver's own
    included (bhoopal, 13 Dec 2026). Approve what the save left pending, as
    a different approver, and say whether it applied."""
    from django.contrib.auth.models import User as _U
    from payroll import services_pay_terms as _pt
    from payroll.models import PayTerms as _PT
    if not response.json().get('success'):
        return False
    checker = _U.objects.filter(username='second_checker').first() or \
        _U.objects.create_superuser('second_checker', 'sc@x.com', 'pw')
    applied = False
    for t in _PT.objects.filter(status=_PT.STATUS_PENDING):
        err = _pt.approve(t, checker)
        assert not err, err
        applied = True
    return applied


@mock.patch('django.utils.timezone.localdate', lambda *a, **k: TODAY)
@override_settings(EMAIL_HOST='smtp.test', PAYROLL_CHANGES_EMAIL_TO='a@example.com, b@example.com',
                   EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PayTermsTests(TestCase):
    def setUp(self):
        self.boss = _user('boss', superadmin=True)
        self.boss2 = _user('boss2', superadmin=True)
        self.acc = _user('acc', 'accounts')
        self.hr = _user('hr', 'hr_admin')
        self.e = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('8000'),
                                         joining_date=datetime.date(2025, 1, 1))

    def _save(self, user, **body):
        data = dict(emp_type='inhouse', employee_id=self.e.id, region='uae', pay_type='fixed',
                    work_mode='remote', remote_rule='half', regular_salary='8000',
                    effective_year=2027, effective_month=1, reason='Working from home')
        data.update(body)
        self.client.force_login(user)
        return self.client.post('/payroll/api/pay-terms/save/', json.dumps(data),
                                content_type='application/json')

    def _decide(self, user, terms, action, reason=''):
        self.client.force_login(user)
        return self.client.post('/payroll/pay-terms/', {'action': action, 'id': terms.pk,
                                                        'reason': reason, 'year': 2027, 'month': 1})

    def test_uae_remote_change_waits_then_pays_half(self):
        r = self._save(self.hr)
        self.assertFalse(r.json()['applied'], r.content)
        self.e.refresh_from_db()
        self.assertEqual(self.e.salary, Decimal('8000'))
        t = PayTerms.objects.get()
        self.assertEqual((t.status, t.monthly_salary), ('pending', Decimal('4000.00')))
        self._decide(self.boss, t, 'approve')
        self.e.refresh_from_db()
        t.refresh_from_db()
        self.assertEqual((t.status, self.e.salary), ('approved', Decimal('4000.00')))
        self.assertTrue(self.e.salary_structures.filter(status='approved', basic=Decimal('4000')).exists())

    def test_agreed_amount_applies_once_a_second_person_approves(self):
        r = self._save(self.boss, remote_rule='agreed', agreed_amount='5500')
        self.assertTrue(_approved_by_second_person(r), r.content)
        self.e.refresh_from_db()
        self.assertEqual(self.e.salary, Decimal('5500.00'))
        r = self._save(self.boss, remote_rule='agreed', agreed_amount='')
        self.assertEqual(r.status_code, 400)

    def test_asker_cannot_approve_own_and_reject_needs_reason(self):
        self._save(self.boss, work_mode='office')   # applies at once
        self.client.force_login(self.hr)
        self._save(self.hr, region='outside_uae', work_mode='office')
        t = PayTerms.objects.get(status='pending')
        self._decide(self.hr, t, 'approve')
        t.refresh_from_db()
        self.assertEqual(t.status, 'pending')     # HR can't approve
        self._decide(self.boss, t, 'reject')
        t.refresh_from_db()
        self.assertEqual(t.status, 'pending')     # a reason is required
        self._decide(self.boss, t, 'reject', 'Not agreed')
        t.refresh_from_db()
        self.assertEqual(t.status, 'rejected')

    def test_submit_needs_the_monthly_check_and_check_is_emailed(self):
        run = PayrollRun.get_or_create_for_month(2027, 1)
        self.client.force_login(self.acc)
        r = self.client.post('/payroll/run/2027/1/', {'action': 'advance'})
        self.assertFalse(r.json()['ok'])
        self.assertIn('pay terms', r.json()['error'])
        self._save(self.hr)                          # a pending change blocks the check
        self.client.force_login(self.acc)
        page = self.client.post('/payroll/pay-terms/', {'action': 'confirm_month', 'year': 2027, 'month': 1})
        self.assertContains(page, 'still wait for approval')
        self._decide(self.boss, PayTerms.objects.get(), 'approve')
        self.client.force_login(self.hr)             # only Accounts confirms
        self.client.post('/payroll/pay-terms/', {'action': 'confirm_month', 'year': 2027, 'month': 1})
        self.assertFalse(PayTermsReview.objects.exists())
        self.client.force_login(self.acc)
        self.client.post('/payroll/pay-terms/', {'action': 'confirm_month', 'year': 2027, 'month': 1})
        review = PayTermsReview.objects.get()
        self.assertEqual(len(review.changes), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['a@example.com', 'b@example.com'])
        self.assertIn('Alpha', mail.outbox[0].body)
        self.assertIn('Emailed to', review.email_status)
        r = self.client.post('/payroll/run/2027/1/', {'action': 'advance'})
        self.assertTrue(r.json()['ok'], r.content)
        run.refresh_from_db()
        self.assertEqual(run.status, 'review')

    @override_settings(EMAIL_HOST='')
    def test_no_mail_settings_is_recorded_not_hidden(self):
        self.client.force_login(self.acc)
        self.client.post('/payroll/pay-terms/', {'action': 'confirm_month', 'year': 2027, 'month': 1})
        self.assertIn('no mail settings', PayTermsReview.objects.get().email_status)
        self.assertEqual(len(mail.outbox), 0)

    def test_pending_change_blocks_run_approval(self):
        from payroll.views_payroll_run import _build_exception_report
        self._save(self.hr)
        report = _build_exception_report(2027, 1)
        self.assertTrue(any('Pay-term changes' in b['check'] for b in report['blockers']))


class CutoffTests(TestCase):
    def setUp(self):
        self.boss = _user('boss', superadmin=True)
        self.acc = _user('acc', 'accounts')
        self.hr = _user('hr', 'hr_admin')
        self.e = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('5000'),
                                         joining_date=datetime.date(2025, 1, 1))

    def _add(self):
        self.client.force_login(self.acc)
        return self.client.post('/payroll/api/deductions/add/', json.dumps({
            'emp_type': 'inhouse', 'employee_id': self.e.id, 'category': 'advance',
            'total_amount': '300', 'start_year': 2027, 'start_month': 1, 'note': 'cash'}),
            content_type='application/json')

    def test_after_the_7th_accounts_and_hr_need_an_admin(self):
        from payroll import services_pay_terms as pt
        self.assertEqual(pt.cutoff_date(2027, 1), datetime.date(2027, 2, 7))
        with mock.patch('django.utils.timezone.localdate', lambda *a, **k: datetime.date(2027, 2, 7)):
            self.assertTrue(self._add().json()['success'])           # on the 7th: still open
        entry = DeductionEntry.all_objects.get()
        with mock.patch('django.utils.timezone.localdate', lambda *a, **k: datetime.date(2027, 2, 8)):
            self.assertEqual(self._add().status_code, 403)            # after: Accounts refused
            self.client.force_login(self.hr)
            self.client.post('/payroll/deductions/awaiting/', {'id': entry.pk, 'action': 'confirm'})
            entry.refresh_from_db()
            self.assertEqual(entry.status, 'pending')                 # HR can't confirm now
            self.client.force_login(self.boss)
            self.client.post('/payroll/deductions/awaiting/', {'id': entry.pk, 'action': 'confirm'})
            entry.refresh_from_db()
            self.assertEqual(entry.status, 'confirmed')               # an admin can


class PayTermsPagesTests(TestCase):
    def test_profile_card_and_page_render(self):
        boss = _user('boss', superadmin=True)
        e = Employee.objects.create(person_id='7', name='Gamma', salary=Decimal('5000'),
                                    joining_date=datetime.date(2025, 1, 1))
        self.client.force_login(boss)
        page = self.client.get(f'/employees/{e.person_id}/profile/')
        self.assertContains(page, 'Pay terms')
        self.assertContains(page, 'No pay terms recorded yet')
        page = self.client.get('/payroll/pay-terms/')
        self.assertContains(page, 'Monthly check')
        self.assertContains(page, 'Gamma')   # listed as missing pay terms


@mock.patch('django.utils.timezone.localdate', lambda *a, **k: TODAY)
class PayTermsSetCycleTests(TestCase):
    """Item 3 of "Build 1 to 9": pay terms set the pay cycle."""
    def setUp(self):
        self.boss = _user('boss', superadmin=True)
        self.e = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('8000'),
                                         salary_cycle_start_day=1,
                                         joining_date=datetime.date(2025, 1, 1))

    def _save(self, region, month=2):
        self.client.force_login(self.boss)
        return self.client.post('/payroll/api/pay-terms/save/', json.dumps(dict(
            emp_type='inhouse', employee_id=self.e.id, region=region, pay_type='fixed',
            work_mode='office', regular_salary='8000', effective_year=2027,
            effective_month=month, reason='New contract')), content_type='application/json')

    def test_uae_terms_move_a_calendar_month_person_to_the_21st(self):
        from attendance.services_salary_cycle import get_employee_pay_period
        self.assertTrue(_approved_by_second_person(self._save('uae')))
        jan = get_employee_pay_period(self.e, 2027, 1)
        feb = get_employee_pay_period(self.e, 2027, 2)
        mar = get_employee_pay_period(self.e, 2027, 3)
        self.assertEqual(jan[1], datetime.date(2027, 1, 31))       # January unchanged
        self.assertEqual(feb[0], datetime.date(2027, 2, 1))        # no gap, no overlap
        self.assertEqual(feb[1], datetime.date(2027, 2, 20))       # transition month
        self.assertEqual(mar[:2], (datetime.date(2027, 2, 21), datetime.date(2027, 3, 20)))
        from attendance.models import SalaryCycleHistory
        row = SalaryCycleHistory.objects.get(employee=self.e)
        self.assertEqual((row.cycle_start_day, row.effective_date), (21, datetime.date(2027, 2, 1)))

    def test_outside_uae_terms_keep_day_one_and_write_nothing(self):
        from attendance.models import SalaryCycleHistory
        self.assertTrue(_approved_by_second_person(self._save('outside_uae')))
        self.assertFalse(SalaryCycleHistory.objects.exists())


@mock.patch('django.utils.timezone.localdate', lambda *a, **k: TODAY)
class SalaryKindTests(TestCase):
    """Fixed or variable on Pay terms decides how a Sales person is paid
    (bhoopal, 13 Dec 2026): fixed = salary minus deductions plus incentives
    (Sales Fixed); variable = small package plus commission, commission only,
    or an intern's small salary (Sales Performance). Admin staff keep fixed
    pay whatever is chosen."""

    def setUp(self):
        from attendance.models import RemoteEmployee
        self.boss = _user('boss', superadmin=True)
        self.s = Employee.objects.create(person_id='5', name='Seller', department='Sales',
                                         salary=Decimal('3000'), is_fixed_salary=True,
                                         joining_date=datetime.date(2025, 1, 1))
        self.a = Employee.objects.create(person_id='6', name='Clerk', department='Admin',
                                         salary=Decimal('4000'), joining_date=datetime.date(2025, 1, 1))
        self.r = RemoteEmployee.objects.create(extension_id='7', name='Agent', department='Sales',
                                               salary=Decimal('0'), is_fixed_salary=False,
                                               currency='INR', joining_date=datetime.date(2025, 1, 1))

    def _save(self, emp_type, pk, pay_type, salary):
        self.client.force_login(self.boss)
        r = self.client.post('/payroll/api/pay-terms/save/', json.dumps(dict(
            emp_type=emp_type, employee_id=pk, region='outside_uae' if emp_type == 'remote' else 'uae',
            pay_type=pay_type, work_mode='office', regular_salary=salary,
            effective_year=2027, effective_month=1, reason='Pay plan')), content_type='application/json')
        self.assertTrue(_approved_by_second_person(r), r.content)

    def test_variable_moves_sales_to_performance_pay(self):
        from payroll.services_payroll_engine import SECTION_SALES_PERF, classify_employee_section
        self._save('inhouse', self.s.id, 'variable', '1500')
        self.s.refresh_from_db()
        self.assertFalse(self.s.is_fixed_salary)
        self.assertEqual(classify_employee_section(self.s), SECTION_SALES_PERF)
        from attendance.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(changes__has_key='is_fixed_salary').exists())

    def test_fixed_moves_sales_to_fixed_pay(self):
        from payroll.services_payroll_engine import SECTION_SALES_FIXED_REMOTE, classify_employee_section
        self._save('remote', self.r.id, 'fixed', '40000')
        self.r.refresh_from_db()
        self.assertTrue(self.r.is_fixed_salary)
        self.assertEqual(classify_employee_section(self.r), SECTION_SALES_FIXED_REMOTE)

    def test_commission_only_variable_allows_zero_salary(self):
        self._save('remote', self.r.id, 'variable', '0')
        self.r.refresh_from_db()
        self.assertEqual((self.r.is_fixed_salary, self.r.salary), (False, Decimal('0')))

    def test_admin_stays_on_fixed_pay(self):
        self._save('inhouse', self.a.id, 'variable', '4000')
        self.a.refresh_from_db()
        self.assertFalse(self.a.is_fixed_salary)    # untouched: Admin pay ignores it
        self._save('inhouse', self.a.id, 'fixed', '4000')
        self.a.refresh_from_db()
        self.assertFalse(self.a.is_fixed_salary)    # no late-penalty exemption for Admin
