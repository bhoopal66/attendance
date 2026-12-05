"""Paid-snapshot bank counts must line up with the dashboard's bank columns."""
from types import SimpleNamespace

from django.test import SimpleTestCase

from payroll.views import _snapshot_bank_counts


def _bank(pk, name):
    return SimpleNamespace(id=pk, name=name)


class SnapshotBankCountsTests(SimpleTestCase):
    databases = []

    def test_bank_added_after_payment_does_not_shift_counts(self):
        # Paid when six banks were active; AFS (id 7) added later sorts first.
        snap = [
            {'bank_id': 4, 'bank_name': 'MASHREQ', 'count': 3},
            {'bank_id': 1, 'bank_name': 'NBF', 'count': 0},
            {'bank_id': 2, 'bank_name': 'RAK', 'count': 2},
            {'bank_id': 5, 'bank_name': 'RUYA', 'count': 0},
            {'bank_id': 6, 'bank_name': 'UBL', 'count': 0},
            {'bank_id': 3, 'bank_name': 'WIO', 'count': 1},
        ]
        banks = [_bank(7, 'AFS'), _bank(4, 'MASHREQ'), _bank(1, 'NBF'), _bank(2, 'RAK'),
                 _bank(5, 'RUYA'), _bank(6, 'UBL'), _bank(3, 'WIO')]
        self.assertEqual(_snapshot_bank_counts(snap, banks), [0, 3, 0, 2, 0, 0, 1])

    def test_bank_deactivated_since_payment_is_dropped_not_shifted(self):
        snap = [{'bank_id': 1, 'count': 5}, {'bank_id': 2, 'count': 7}]
        self.assertEqual(_snapshot_bank_counts(snap, [_bank(2, 'RAK')]), [7])
