"""The step bar on the settlement page (views_eos.settlement_workflow).

No database: the function reads only the settlement's own fields, so plain
objects stand in for it. Pins the blockers that make Approve refuse, so the
bar never tells someone to press a button that will say no."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS

from django.test import SimpleTestCase

from payroll.views_eos import settlement_workflow


def fs(status, **kw):
    base = dict(status=status, currency="AED", outstanding=Decimal("0"), regime="statutory",
                regime_reason="", can_close=False, close_eligible_from=None)
    base.update(kw)
    return NS(**base)


def states(w):
    return [s["state"] for s in w["steps"]]


class SettlementWorkflowTests(SimpleTestCase):
    def test_draft_ready_to_approve(self):
        w = settlement_workflow(fs("draft"), [])
        self.assertEqual(states(w), ["current", "todo", "todo", "todo"])
        self.assertIn("Send for approval", w["next"])
        self.assertFalse(w["blocked"])

    def test_draft_with_missing_amounts_is_blocked_and_names_them(self):
        w = settlement_workflow(fs("draft"), [NS(code="gratuity", label="Gratuity")])
        self.assertTrue(w["blocked"])
        self.assertIn("Gratuity", w["next"])

    def test_draft_without_jurisdiction_is_blocked(self):
        w = settlement_workflow(fs("draft", regime="unevaluated",
                                   regime_reason="labour jurisdiction not recorded"), [])
        self.assertTrue(w["blocked"])
        self.assertIn("labour jurisdiction", w["next"])

    def test_partly_paid_asks_for_the_outstanding_amount(self):
        w = settlement_workflow(fs("partly_paid", outstanding=Decimal("1250.5")), [])
        self.assertEqual(states(w), ["done", "current", "todo", "todo"])
        self.assertIn("AED 1,250.50", w["next"])

    def test_paid_waits_for_close_date(self):
        w = settlement_workflow(fs("paid", close_eligible_from=date(2027, 6, 1)), [])
        self.assertEqual(states(w), ["done", "done", "current", "todo"])
        self.assertIn("01 Jun 2027", w["next"])

    def test_paid_and_eligible_tells_hr_to_close(self):
        f = fs("paid", can_close=True, close_eligible_from=date(2026, 1, 1))
        self.assertIn("Close settlement", settlement_workflow(f, [], user_is_hr=True)["next"])
        self.assertIn("HR can close", settlement_workflow(f, [], user_is_hr=False)["next"])

    def test_closed_marks_every_step_done(self):
        self.assertEqual(states(settlement_workflow(fs("closed"), [])), ["done"] * 4)

    def test_cancelled_marks_no_step(self):
        w = settlement_workflow(fs("cancelled"), [])
        self.assertTrue(w["cancelled"])
        self.assertEqual(states(w), ["todo"] * 4)
