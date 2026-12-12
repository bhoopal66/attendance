"""Unmark Paid: needs a reason, keeps a full copy in the audit log, refused on a locked run."""
import json

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from attendance.models import AuditLog, Employee
from payroll.models import PaidSalaryRecord, PayrollRun


class UnmarkPaid(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('hr', 'h@x.com', 'pw'))
        self.emp = Employee.objects.create(person_id='U1', name='Paid Person')
        self.rec = PaidSalaryRecord.objects.create(
            employee=self.emp, year=2026, month=9, final_salary='3000.00',
            paid_at=timezone.now(), paid_by='hr', snapshot={'net': 3000})

    def _post(self, **extra):
        body = {'year': 2026, 'month': 9, 'employees': [{'id': self.emp.id, 'type': 'inhouse'}]}
        body.update(extra)
        return self.client.post('/payroll/api/unmark-paid/', json.dumps(body),
                                content_type='application/json')

    def test_reason_is_required(self):
        r = self._post()
        self.assertEqual(r.status_code, 400)
        self.assertTrue(PaidSalaryRecord.objects.filter(pk=self.rec.pk).exists())

    def test_removal_leaves_full_copy_in_audit_log(self):
        r = self._post(reason='Paid to wrong account')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(PaidSalaryRecord.objects.filter(pk=self.rec.pk).exists())
        log = AuditLog.objects.get(model_name='paidsalaryrecord', object_id=str(self.rec.pk))
        self.assertEqual(log.action, AuditLog.ACTION_DELETE)
        self.assertEqual(log.actor, 'hr')
        self.assertIn('Paid to wrong account', log.note)
        self.assertEqual(log.changes['final_salary'][0], '3000.00')
        self.assertEqual(log.changes['snapshot'][0], {'net': 3000})

    def test_refused_when_run_is_paid(self):
        # Since 12 Dec 2026 'locked' is an old stage before paid; a month
        # closed as paid is the one that refuses.
        PayrollRun.objects.create(year=2026, month=9, status=PayrollRun.STATUS_PAID)
        r = self._post(reason='x')
        self.assertEqual(r.status_code, 409)
        self.assertTrue(PaidSalaryRecord.objects.filter(pk=self.rec.pk).exists())
        self.assertFalse(AuditLog.objects.filter(model_name='paidsalaryrecord').exists())

    def test_allowed_when_run_is_draft(self):
        PayrollRun.objects.create(year=2026, month=9, status=PayrollRun.STATUS_DRAFT)
        self.assertEqual(self._post(reason='x').status_code, 200)
