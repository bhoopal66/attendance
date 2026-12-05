"""A short WPS payment is money owed TO the employee — never an advance.

THE FAILURE THESE GUARD
------------------------
Marking a month paid by WPS for less than its final salary used to book the
gap as an 'advance' DeductionEntry in the following month. The gap is usually
an incentive or addition on top of the WPS-registered salary, i.e. money the
business still owes — so the employee lost it twice: unpaid in month N, then
deducted in month N+1. Abdul Rahman's AED 625 August 2026 incentive became a
625 deduction in September this way; Roshni's 275 did the same for October.

`_sync_wps_shortfall_advance` now only removes such legacy advances. These
tests fail if anything in it starts creating or editing a DeductionEntry again.

No database: the two querysets are patched, so this suite runs even while the
payroll migration graph cannot build a test database (see CLAUDE.md > Testing).
"""
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase


def _run(existing=(), recovery_month_paid=False, method='wps',
         final='4125.00', paid='3500.00'):
    from payroll import views
    emp = SimpleNamespace(name='Test Employee', currency='AED')
    with mock.patch.object(views, 'DeductionEntry') as de, \
            mock.patch.object(views, 'PaidSalaryRecord') as psr, \
            mock.patch.object(views, 'PayrollNote') as note:
        de.objects.filter.return_value = list(existing)
        psr.objects.filter.return_value.exists.return_value = recovery_month_paid
        views._sync_wps_shortfall_advance(
            emp, 'inhouse', 2026, 8, Decimal(final), Decimal(paid),
            method, 'hr',
        )
        return de, note


def _legacy_advance():
    return mock.Mock(pk=382, start_year=2026, start_month=9)


class WpsShortfallNeverDeducts(SimpleTestCase):
    databases = []

    def test_wps_shortfall_creates_no_deduction(self):
        de, note = _run()
        de.objects.create.assert_not_called()
        note.objects.create.assert_not_called()

    def test_wps_shortfall_does_not_edit_anything_into_an_advance(self):
        adv = _legacy_advance()
        _run(existing=[adv], recovery_month_paid=True)
        adv.save.assert_not_called()

    def test_legacy_advance_removed_when_month_resaved(self):
        adv = _legacy_advance()
        _run(existing=[adv])
        adv.delete.assert_called_once()

    def test_legacy_advance_removed_even_if_still_short(self):
        # The old code *kept* the advance while the payment stayed short.
        adv = _legacy_advance()
        _run(existing=[adv], final='4125.00', paid='3500.00')
        adv.delete.assert_called_once()

    def test_legacy_advance_kept_once_deducted_in_a_paid_month(self):
        # Already inside a locked PaidSalaryRecord snapshot: removing it would
        # make the ledger disagree with what was paid. Needs a human.
        adv = _legacy_advance()
        _run(existing=[adv], recovery_month_paid=True)
        adv.delete.assert_not_called()

    def test_non_wps_short_payment_also_creates_nothing(self):
        de, _ = _run(method='cash')
        de.objects.create.assert_not_called()
