"""Fixed-salary remote attendance: unanswered dials alone are not a day worked.

Umme Kulsum, 27-28 Oct 2026: 0 answered, 0 talk, 2-3 unanswered dials — the
calendar and payroll showed Present. The rule is one connected call (answered,
or any talk time); every fixed-salary scoring site reads has_connected_call.
"""
import datetime
from types import SimpleNamespace

from django.test import SimpleTestCase

from attendance.models import RemoteCallRecord
from attendance.views.utils import remote_half_leave_worked


def _rec(fixed=True, **kw):
    r = RemoteCallRecord(date=datetime.date(2026, 10, 27), **kw)
    r.__dict__['_emp'] = SimpleNamespace(is_fixed_salary=fixed)
    return r


class FixedSalaryConnectedCallTests(SimpleTestCase):
    def setUp(self):
        # calculate_attendance_status reads self.employee; avoid the FK descriptor.
        self._orig = RemoteCallRecord.employee
        RemoteCallRecord.employee = property(lambda s: s.__dict__['_emp'])

    def tearDown(self):
        RemoteCallRecord.employee = self._orig

    def test_unanswered_busy_failed_only_is_absent(self):
        r = _rec(answered_calls=0, no_answered=2, busy=1, failed=1, total_talk_duration=None)
        self.assertFalse(r.has_connected_call)
        self.assertEqual(r.calculate_attendance_status(), 'absent')

    def test_zero_talk_duration_is_absent(self):
        r = _rec(answered_calls=0, no_answered=3, total_talk_duration=datetime.timedelta(0))
        self.assertEqual(r.calculate_attendance_status(), 'absent')

    def test_one_answered_call_is_present(self):
        r = _rec(answered_calls=1, total_talk_duration=None)
        self.assertEqual(r.calculate_attendance_status(), 'present')

    def test_talk_time_is_present(self):
        r = _rec(answered_calls=0, total_talk_duration=datetime.timedelta(seconds=40))
        self.assertEqual(r.calculate_attendance_status(), 'present')

    def test_half_day_leave_worked_uses_same_rule(self):
        emp = SimpleNamespace(is_fixed_salary=True)
        d = datetime.date(2026, 10, 27)
        self.assertFalse(remote_half_leave_worked(emp, _rec(answered_calls=0, no_answered=2), d, []))
        self.assertTrue(remote_half_leave_worked(emp, _rec(answered_calls=1), d, []))
