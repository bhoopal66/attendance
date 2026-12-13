"""Checking agents (bhoopal, 13 Dec 2026): every change is re-checked, and a
problem is sent to the person who made it or the person who checked it."""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings

from attendance import services_checks as checks
from attendance.models import AttendanceRecord, CheckFinding, Employee, UserProfile
from payroll.models import (Bank, BankSubmission, DeductionEntry, PaidSalaryRecord, PayrollRun,
                            PayTerms)

Y, M = 2026, 11
MONTHS = [(Y, M)]


class CheckTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'boss@x.com', 'pw')
        self.acc = User.objects.create_superuser('acc', 'acc@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'hr@x.com', 'pw')
        for u, role in ((self.acc, 'accounts'), (self.hr, 'hr_admin')):
            UserProfile.objects.update_or_create(user=u, defaults={
                'sections_restricted': True, 'allowed_sections': ['payroll'], 'role': role})
        self.e = Employee.objects.create(
            person_id='1', name='Asha', department='Admin', salary=6000, currency='AED',
            payroll_type='performance', salary_cycle_start_day=1,
            joining_date=datetime.date(2025, 1, 1), is_active=True)

    def _entry(self, amount='500', **kw):
        values = dict(employee=self.e, category='advance', total_amount=Decimal(amount),
                      split_months=1, start_year=Y, start_month=M, currency='AED',
                      created_by='acc', status='confirmed', confirmed_by='hr')
        values.update(kw)
        return DeductionEntry.all_objects.create(**values)

    def test_duplicate_entry_goes_to_the_checker_and_closes_when_fixed(self):
        self._entry()
        dup = self._entry()
        checks.run(['entries'], MONTHS)
        f = CheckFinding.objects.get(check_code='entries')
        self.assertEqual((f.notify_user, f.tell, f.maker), ('hr', 'checker', 'acc'))
        self.assertIn('2 identical advance entries', f.summary)
        # Found again, not twice.
        checks.run(['entries'], MONTHS)
        self.assertEqual(CheckFinding.objects.count(), 1)
        DeductionEntry.all_objects.filter(pk=dup.pk).delete()
        checks.run(['entries'], MONTHS)
        f.refresh_from_db()
        self.assertEqual(f.status, CheckFinding.STATUS_RESOLVED)

    def test_unconfirmed_duplicate_goes_to_the_maker(self):
        self._entry(status='pending', confirmed_by='')
        self._entry(status='pending', confirmed_by='')
        checks.run(['entries'], MONTHS)
        self.assertEqual(CheckFinding.objects.get().notify_user, 'acc')

    def test_entry_bigger_than_salary_is_a_warning_to_the_maker(self):
        self._entry('7000')
        checks.run(['entries'], MONTHS)
        f = CheckFinding.objects.get()
        self.assertEqual((f.severity, f.notify_user), ('warning', 'acc'))

    def test_punch_out_before_punch_in(self):
        AttendanceRecord.objects.create(employee=self.e, date=datetime.date(Y, M, 3),
                                        first_in=datetime.time(18, 0), last_out=datetime.time(9, 0))
        checks.run(['attendance'], MONTHS)
        self.assertIn('punch-out 09:00 is before the punch-in 18:00',
                      CheckFinding.objects.get().summary)

    def test_more_approvals_than_submissions(self):
        BankSubmission.objects.create(employee=self.e, bank=Bank.objects.create(name='NBF', per_account_charge=0),
                                      year=Y, month=M, submission_count=1, approved_count=3)
        checks.run(['bank_counts'], MONTHS)
        self.assertIn('3 approvals but only 1 submissions', CheckFinding.objects.get().summary)

    def test_profile_salary_differs_from_approved_pay_terms(self):
        PayTerms.objects.create(employee=self.e, effective_year=Y, effective_month=M,
                                region='uae', pay_type='fixed', regular_salary=Decimal('6000'),
                                status='approved', requested_by='acc', decided_by='boss')
        Employee.objects.filter(pk=self.e.pk).update(salary=6500, salary_cycle_start_day=21)
        checks.run(['pay_terms'], MONTHS)
        f = CheckFinding.objects.get(key__startswith='pay_terms:salary')
        self.assertEqual((f.notify_user, f.tell), ('boss', 'checker'))

    def test_approved_figure_that_moved_goes_to_the_approver(self):
        from payroll.services_run_workflow import compute_seal
        figures, _ = compute_seal(Y, M)
        PayrollRun.objects.create(year=Y, month=M, status=PayrollRun.STATUS_APPROVED,
                                  sealed_figures=figures, sealed_at=datetime.datetime.now(datetime.timezone.utc),
                                  prepared_by='acc', approved_by='boss')
        checks.run(['figures'], MONTHS)
        self.assertFalse(CheckFinding.objects.exists())
        Employee.objects.filter(pk=self.e.pk).update(salary=9000)
        checks.run(['figures'], MONTHS)
        f = CheckFinding.objects.get()
        self.assertEqual((f.notify_user, f.maker), ('boss', 'acc'))
        self.assertIn('approved at 6,000.00 but now calculates to 9,000.00', f.summary)

    def test_payment_confirmed_by_its_recorder(self):
        PaidSalaryRecord.objects.create(
            employee=self.e, year=Y, month=M, final_salary=Decimal('6000'), snapshot={},
            paid_at=datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc),
            payment_method='cash', paid_by='acc', confirmed_by='acc',
            confirmed_at=datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc))
        checks.run(['payments'], MONTHS)
        f = CheckFinding.objects.get(key__endswith=':sameuser')
        self.assertEqual((f.notify_user, f.tell), ('acc', 'checker'))

    def test_a_broken_agent_does_not_stop_the_others(self):
        self._entry('7000')
        with self.settings():
            orig = checks.AGENTS['attendance']
            checks.AGENTS['attendance'] = lambda *a, **k: 1 / 0
            try:
                stats = checks.run(['attendance', 'entries'], MONTHS)
            finally:
                checks.AGENTS['attendance'] = orig
        self.assertEqual(stats['failed'], ['attendance'])
        self.assertTrue(CheckFinding.objects.filter(check_code='entries').exists())

    @override_settings(EMAIL_HOST='smtp.test', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_the_person_is_emailed_once(self):
        self._entry('7000')
        with self.captureOnCommitCallbacks(execute=True):
            checks.run(['entries'], MONTHS)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['acc@x.com'])
        with self.captureOnCommitCallbacks(execute=True):
            checks.run(['entries'], MONTHS)
        self.assertEqual(len(mail.outbox), 1)

    def test_change_triggers_a_check_for_that_month(self):
        with self.captureOnCommitCallbacks(execute=True):
            self._entry('7000')
        self.assertTrue(CheckFinding.objects.filter(check_code='entries').exists())

    def test_page_inbox_and_dismiss(self):
        self._entry('7000')
        checks.run(['entries'], MONTHS)
        self.client.force_login(self.acc)
        self.assertContains(self.client.get('/checks/'), 'more than the whole salary')
        self.assertContains(self.client.get('/inbox/'), 'Problems the checking agents found')
        f = CheckFinding.objects.get()
        self.client.post('/checks/', {'action': 'dismiss', 'id': f.pk, 'reason': 'ok'})
        f.refresh_from_db()
        self.assertEqual(f.status, 'open')                       # only a super admin dismisses
        self.client.force_login(self.boss)
        self.client.post('/checks/', {'action': 'dismiss', 'id': f.pk, 'reason': 'Agreed one-off'})
        f.refresh_from_db()
        self.assertEqual(f.status, 'dismissed')
        checks.run(['entries'], MONTHS)
        f.refresh_from_db()
        self.assertEqual(f.status, 'dismissed')                  # stays dismissed

    def test_nightly_command(self):
        from io import StringIO
        from django.core.management import call_command
        self._entry('7000')
        out = StringIO()
        call_command('run_checks', '--months', '1', '--only', 'entries', stdout=out)
        self.assertIn('open now', out.getvalue())
