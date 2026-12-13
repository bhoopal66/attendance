"""HR changes go through approvals (bhoopal, 12 Dec 2026; HRMS workflow, Flow 4).

Since 13 Dec 2026 the salary figure itself is set on the Pay terms card only;
the profile Salary card splits that figure into basic, housing and allowances,
and the split goes through the same approvals. So these tests post a split of
the salary on file (4,000), and a different total is refused.

Salary and job edits on the profile by anyone but a super admin become
requests (HR, then Director) and take effect only when the last step approves.
A super admin's own edit applies at once.
"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance import services_hr_requests as hr
from attendance.models import (ApprovalRequest, EmployeeAssignment, Employee,
                               EmploymentHistory, RemoteEmployee, SalaryStructure,
                               UserProfile)

SALARY = {'basic': '2000', 'housing': '1500', 'transport': '500', 'phone': '0',
          'other_allowance': '0', 'currency': 'AED', 'effective_from': '2026-12-01',
          'revision_reason': 'Appraisal'}


def _user(name, role='', restricted=True, sections=('employees',)):
    u = User.objects.create_superuser(name, name + '@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={
        'sections_restricted': restricted, 'allowed_sections': list(sections), 'role': role})
    return u


class HrRequestTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.clerk = _user('clerk')
        self.hr_user = _user('hrlead', role='hr_admin')
        self.director = _user('director', role='exec_director')
        self.emp = Employee.objects.create(
            person_id='7', name='Asha', salary=Decimal('4000'), currency='AED',
            designation='Agent', department='Sales', joining_date=datetime.date(2025, 1, 1))
        self.url = '/employees/%s/profile/' % self.emp.person_id

    def _post(self, user, section, data):
        self.client.force_login(user)
        return self.client.post(self.url + '?section=' + section, data).json()

    def _decide(self, user, req, action, reason=''):
        self.client.force_login(user)
        return self.client.post('/hr-requests/', {'request_id': req.pk, 'action': action,
                                                  'reason': reason})

    def test_clerk_salary_waits_then_two_approvals_apply_it(self):
        r = self._post(self.clerk, 'salary', SALARY)
        self.assertTrue(r['ok'], r)
        self.assertTrue(r['pending_approval'])
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.salary, Decimal('4000'))
        self.assertFalse(SalaryStructure.objects.exists())

        req = ApprovalRequest.objects.get()
        self.assertEqual(req.submitted_by, 'clerk')
        self.assertEqual([s.role_required for s in req.steps.order_by('sequence')],
                         ['hr_admin', 'exec_director'])

        self._decide(self.hr_user, req, 'approve')
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.salary, Decimal('4000'))      # Director still to sign
        self._decide(self.director, req, 'approve')

        req.refresh_from_db(); self.emp.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertIsNotNone(req.applied_at, req.apply_error)
        # Payroll pays from Employee.salary: the approved figure must land there.
        self.assertEqual(self.emp.salary, Decimal('4000'))
        row = SalaryStructure.objects.get()
        self.assertEqual((row.basic, row.housing, row.status), (Decimal('2000'), Decimal('1500'), 'approved'))
        self.assertEqual(row.effective_from, datetime.date(2026, 12, 1))
        self.assertTrue(EmploymentHistory.objects.filter(employee=self.emp, change_type='salary').exists())

    def test_super_admin_salary_split_waits_for_a_second_person(self):
        # Standing rule (bhoopal, 13 Dec 2026): a super admin's own edit waits too.
        r = self._post(self.boss, 'salary', SALARY)
        self.assertTrue(r['ok'], r)
        self.assertTrue(r['pending_approval'])
        req = ApprovalRequest.objects.get()
        self.assertFalse(hr.can_decide(self.boss, req))       # not their own
        self.assertFalse(SalaryStructure.objects.exists())
        self._decide(self.hr_user, req, 'approve')
        self._decide(self.director, req, 'approve')
        self.assertTrue(SalaryStructure.objects.filter(status='approved').exists())

    def test_rejection_needs_reason_and_changes_nothing(self):
        self._post(self.clerk, 'salary', SALARY)
        req = ApprovalRequest.objects.get()
        resp = self._decide(self.hr_user, req, 'reject')
        self.assertContains(resp, 'A rejection needs a reason')
        self._decide(self.hr_user, req, 'reject', 'Not in budget')
        req.refresh_from_db(); self.emp.refresh_from_db()
        self.assertEqual(req.status, 'rejected')
        self.assertEqual(self.emp.salary, Decimal('4000'))
        self.assertFalse(SalaryStructure.objects.exists())

    def test_who_may_decide(self):
        self._post(self.hr_user, 'salary', SALARY)        # HR sends it themselves
        req = ApprovalRequest.objects.get()
        self.assertFalse(hr.can_decide(self.hr_user, req))   # not their own
        self.assertFalse(hr.can_decide(self.director, req))  # not their step yet
        self.assertFalse(hr.can_decide(self.clerk, req))     # no role
        self.assertTrue(hr.can_decide(self.boss, req))       # super admin stands in
        self.assertEqual(hr.waiting_for(self.boss), [req])
        resp = self._decide(self.director, req, 'approve')
        self.assertContains(resp, 'You cannot decide this request')

    def test_employment_job_fields_and_dates_wait(self):
        mgr = Employee.objects.create(person_id='8', name='Mona', joining_date=datetime.date(2024, 1, 1))
        r = self._post(self.clerk, 'employment', {
            'employment_status': 'on_notice', 'designation': 'Team Leader',
            'department': 'Admin', 'team': '', 'location': '', 'reporting_manager': str(mgr.pk),
            'joining_date': '2025-01-01', 'notice_date': '2026-12-05', 'relieving_date': '',
            'effective_from': '2026-12-10', 'history_reason': 'Promoted'})
        self.assertTrue(r['ok'], r)
        self.assertTrue(r['pending_approval'])
        self.emp.refresh_from_db()
        # Dates wait for a second person too since 13 Dec 2026 (Held changes).
        self.assertIsNone(self.emp.notice_date)
        from attendance import services_held_changes as held
        held.decide(held.pending().get(), self.boss, True)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.notice_date, datetime.date(2026, 12, 5))
        self.assertEqual((self.emp.designation, self.emp.department, self.emp.employment_status),
                         ('Agent', 'Sales', 'active'))
        self.assertIsNone(self.emp.reporting_manager_id)
        self.assertEqual(ApprovalRequest.objects.count(), 2)

        for req in ApprovalRequest.objects.all():
            self._decide(self.hr_user, req, 'approve')
            self._decide(self.director, req, 'approve')
            req.refresh_from_db()
            self.assertIsNotNone(req.applied_at, req.apply_error)

        self.emp.refresh_from_db()
        self.assertEqual((self.emp.designation, self.emp.department, self.emp.employment_status),
                         ('Team Leader', 'Admin', 'on_notice'))
        self.assertEqual(self.emp.reporting_manager_id, mgr.pk)
        a = EmployeeAssignment.objects.get(employee=self.emp, is_current=True)
        self.assertEqual((a.designation, a.effective_from), ('Team Leader', datetime.date(2026, 12, 10)))
        self.assertTrue(EmploymentHistory.objects.filter(
            employee=self.emp, change_type='designation', new_value='Team Leader').exists())

    def test_employment_without_held_change_needs_no_request(self):
        r = self._post(self.clerk, 'employment', {
            'employment_status': 'active', 'designation': 'Agent', 'department': 'Sales',
            'team': '', 'location': '', 'reporting_manager': '', 'joining_date': '2025-01-01',
            'notice_date': '', 'relieving_date': ''})
        self.assertTrue(r['ok'], r)
        self.assertNotIn('pending_approval', r)
        self.assertFalse(ApprovalRequest.objects.exists())

    def test_remote_salary_request_applies(self):
        rem = RemoteEmployee.objects.create(extension_id='55', name='Ravi', salary=Decimal('4000'),
                                            currency='INR', joining_date=datetime.date(2025, 1, 1))
        self.client.force_login(self.clerk)
        r = self.client.post('/employees/remote/55/profile/?section=salary',
                             dict(SALARY, currency='INR')).json()
        self.assertTrue(r['ok'], r)
        req = ApprovalRequest.objects.get()
        self._decide(self.boss, req, 'approve')
        self._decide(self.director, req, 'approve')
        rem.refresh_from_db(); req.refresh_from_db()
        self.assertIsNotNone(req.applied_at, req.apply_error)
        self.assertEqual((rem.salary, rem.currency), (Decimal('4000'), 'INR'))

    def test_a_different_total_is_refused(self):
        for user in (self.clerk, self.boss):
            r = self._post(user, 'salary', dict(SALARY, basic='3000'))
            self.assertFalse(r['ok'])
            self.assertIn('Pay terms card', r['error'])
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.salary, Decimal('4000'))
        self.assertFalse(ApprovalRequest.objects.exists())
        self.assertFalse(SalaryStructure.objects.exists())

    def test_withdraw_by_sender(self):
        self._post(self.clerk, 'salary', SALARY)
        req = ApprovalRequest.objects.get()
        self._decide(self.clerk, req, 'cancel')
        req.refresh_from_db()
        self.assertEqual(req.status, 'cancelled')

    def test_page_and_badge(self):
        self._post(self.clerk, 'salary', SALARY)
        self.client.force_login(self.hr_user)
        page = self.client.get('/hr-requests/')
        self.assertContains(page, 'Waiting for you (1)')
        self.assertContains(page, 'Salary split 4,000.00 AED: basic 2,000.00, housing 1,500.00')
        self.assertContains(page, 'href="/hr-requests/"')
        prof = self.client.get(self.url)
        self.assertContains(prof, 'Waiting for approval')
        self.assertContains(prof, 'waiting for your check or approval')

    def test_existing_chain_is_left_alone(self):
        from attendance.models import ApprovalChain, ApprovalChainStep
        chain = ApprovalChain.objects.create(request_type='salary_revision')
        ApprovalChainStep.objects.create(chain=chain, sequence=1, role_required='hr_admin')
        self._post(self.clerk, 'salary', SALARY)
        req = ApprovalRequest.objects.get()
        self.assertEqual([s.role_required for s in req.steps.all()], ['hr_admin'])
