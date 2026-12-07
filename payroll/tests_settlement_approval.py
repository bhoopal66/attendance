"""Settlement workflow: Accounts prepares, HR checks, Admin approves (bhoopal, 7 Dec 2026).

Run: python manage.py test payroll.tests_settlement_approval
"""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import Employee, UserProfile
from payroll import services_eos as S
from payroll import services_settlement_approval as SA
from payroll.models_eos import FinalSettlement, FinalSettlementLine


def user(name, role, super_admin=False):
    """Every console user is a superuser; all but super admins are section-restricted."""
    u = User.objects.create_user(name, password="x", is_superuser=True)
    UserProfile.objects.update_or_create(user=u, defaults={
        "role": role, "sections_restricted": not super_admin,
        "allowed_sections": ["payroll"]})
    return User.objects.get(pk=u.pk)


class SettlementApprovalTests(TestCase):
    def setUp(self):
        emp = Employee.objects.create(tcr_id="T-APR-1", person_id="P-APR-1", name="Leaver",
                                      joining_date=date(2022, 1, 1), labour_jurisdiction="mohre")
        self.fs = FinalSettlement.objects.create(employee=emp, resignation_date=date(2026, 3, 31),
                                                 status="draft", regime="statutory",
                                                 labour_jurisdiction="mohre", prepared_by="prep")
        FinalSettlementLine.objects.create(settlement=self.fs, kind="auto", code="gratuity",
                                           label="Gratuity", amount=D("10000"), status="computed")
        S._recompute_totals(self.fs)
        self.acc = user("acc", "accounts")
        self.hr = user("hr", "hr_admin")
        self.dir = user("dir", "", super_admin=True)      # the Admin step

    def status(self):
        self.fs.refresh_from_db()
        return self.fs.status

    def test_accounts_hr_then_admin(self):
        SA.submit(self.fs, "acc")
        SA.decide(self.fs, self.hr, True)
        self.assertEqual(self.status(), "draft")          # one sign-off is not enough
        SA.decide(self.fs, self.dir, True)
        self.assertEqual(self.status(), "approved")
        self.assertEqual(self.fs.approved_by, "dir")

    def test_admin_cannot_go_before_hr_check(self):
        SA.submit(self.fs, "acc")
        with self.assertRaises(SA.ApprovalError):
            SA.decide(self.fs, self.dir, True)
        self.assertEqual(self.status(), "draft")

    def test_user_without_role_cannot_decide(self):
        SA.submit(self.fs, "acc")
        with self.assertRaises(SA.ApprovalError):
            SA.decide(self.fs, user("clerk", ""), True)

    def test_same_person_cannot_sign_twice(self):
        SA.submit(self.fs, "acc")
        SA.decide(self.fs, self.hr, True)
        UserProfile.objects.filter(user=self.hr).update(sections_restricted=False)  # now also a super admin
        with self.assertRaises(SA.ApprovalError):
            SA.decide(self.fs, User.objects.get(pk=self.hr.pk), True)
        self.assertEqual(self.status(), "draft")

    def test_hr_role_alone_is_not_admin(self):
        SA.submit(self.fs, "acc")
        SA.decide(self.fs, self.hr, True)
        with self.assertRaises(SA.ApprovalError):
            SA.decide(self.fs, user("hr2", "hr_admin"), True)

    def test_preparer_cannot_check_or_approve(self):
        UserProfile.objects.filter(user=self.hr).update(role="hr_admin")
        SA.submit(self.fs, "hr")                            # hr prepared it
        with self.assertRaises(SA.ApprovalError):
            SA.decide(self.fs, self.hr, True)

    def test_only_accounts_or_super_admin_prepares(self):
        self.assertTrue(SA.can_prepare(self.acc))
        self.assertTrue(SA.can_prepare(self.dir))
        self.assertFalse(SA.can_prepare(self.hr))

    def test_reject_needs_reason_and_leaves_draft_resubmittable(self):
        SA.submit(self.fs, "acc")
        with self.assertRaises(SA.ApprovalError):
            SA.decide(self.fs, self.hr, False, "")
        SA.decide(self.fs, self.hr, False, "Leave balance wrong")
        self.assertEqual(self.status(), "draft")
        self.assertIsNone(SA.pending_request(self.fs))
        SA.submit(self.fs, "acc")                          # can be sent again
        self.assertIsNotNone(SA.pending_request(self.fs))

    def test_figures_frozen_while_pending(self):
        SA.submit(self.fs, "acc")
        with self.assertRaises(SA.ApprovalError):
            SA.guard_editable(self.fs)
        SA.withdraw(self.fs, "acc")
        SA.guard_editable(self.fs)                          # editable again

    def test_net_changed_behind_the_chain_is_not_approved(self):
        SA.submit(self.fs, "acc")
        SA.decide(self.fs, self.hr, True)
        S.add_manual_line(self.fs, "Bonus", D("500"), "late addition", "prep")  # bypassing the guard
        with self.assertRaises(SA.ApprovalError):
            SA.decide(self.fs, self.dir, True)
        self.assertEqual(self.status(), "draft")

    def test_cannot_submit_with_missing_amounts(self):
        FinalSettlementLine.objects.create(settlement=self.fs, kind="auto", code="unpaid_salary",
                                           label="Unpaid salary", amount=D("0"), status="unevaluated")
        S._recompute_totals(self.fs)
        with self.assertRaises(SA.ApprovalError):
            SA.submit(self.fs, "acc")

    def test_hr_cannot_send_for_approval_from_the_page(self):
        self.client.force_login(self.hr)
        self.client.post(f"/payroll/settlements/{self.fs.pk}/approve/", HTTP_HOST="localhost")
        self.assertIsNone(SA.pending_request(self.fs))

    def test_approve_view_submits_instead_of_approving(self):
        self.client.force_login(self.acc)
        self.client.post(f"/payroll/settlements/{self.fs.pk}/approve/", HTTP_HOST="localhost")
        self.assertEqual(self.status(), "draft")
        self.client.force_login(self.hr)
        self.assertIsNotNone(SA.pending_request(self.fs))
        self.client.post(f"/payroll/settlements/{self.fs.pk}/approval/decide/", {"decision": "approve"},
                         HTTP_HOST="localhost")
        self.client.force_login(self.dir)
        r = self.client.get(f"/payroll/settlements/{self.fs.pk}/", HTTP_HOST="localhost")
        self.assertContains(r, "Waiting for Admin")
        self.client.post(f"/payroll/settlements/{self.fs.pk}/approval/decide/", {"decision": "approve"},
                         HTTP_HOST="localhost")
        self.assertEqual(self.status(), "approved")
