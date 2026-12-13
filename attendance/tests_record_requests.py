"""Merging, linking and unlinking employee records wait for a second
approver and are audited (bhoopal, 14 Dec 2026)."""
import json

from django.contrib.auth.models import User
from django.test import TestCase

from attendance import services_record_requests as rr
from attendance.models import AuditLog, Employee, RecordChangeRequest, RemoteEmployee


class RecordRequestTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_superuser('alpha', 'a@x.test', 'pw')
        self.b = User.objects.create_superuser('beta', 'b@x.test', 'pw')
        self.inh = Employee.objects.create(person_id='11', name='Ravi', department='Sales')
        self.rem = RemoteEmployee.objects.create(extension_id='501', name='Ravi R', department='Sales')

    def _post(self, user, url, body):
        self.client.force_login(user)
        return self.client.post(url, data=json.dumps(body), content_type='application/json')

    def _link(self, user):
        return self._post(user, '/employees/link/',
                          {'inhouse_id': self.inh.id, 'remote_id': self.rem.id, 'tcr_id': 'TCR9'})

    def test_link_is_held_until_another_approver_applies_it(self):
        r = self._link(self.a).json()
        self.assertTrue(r['pending_approval'])
        self.rem.refresh_from_db()
        self.assertIsNone(self.rem.tcr_id)
        req = RecordChangeRequest.objects.get(pk=r['request_id'])
        with self.assertRaises(ValueError):
            rr.approve(req, self.a)                       # not their own
        rr.approve(req, self.b)
        self.rem.refresh_from_db()
        self.inh.refresh_from_db()
        self.assertEqual((self.rem.tcr_id, self.inh.tcr_id), ('TCR9', 'TCR9'))
        self.assertTrue(AuditLog.objects.filter(model_name='recordchangerequest',
                                                actor='beta').exists())

    def test_bad_request_is_refused_at_once(self):
        r = self._post(self.a, '/employees/link/',
                       {'inhouse_id': self.inh.id, 'remote_id': self.rem.id})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(RecordChangeRequest.objects.exists())

    def test_approval_rechecks_and_fails_visibly(self):
        req = RecordChangeRequest.objects.get(pk=self._link(self.a).json()['request_id'])
        Employee.objects.create(person_id='12', name='Other', tcr_id='TCR9')
        rr.approve(req, self.b)
        req.refresh_from_db()
        self.assertEqual(req.status, 'failed')
        self.assertIn('TCR9', req.result)
        self.rem.refresh_from_db()
        self.assertIsNone(self.rem.tcr_id)

    def test_merge_waits_and_unlink_waits(self):
        drop = Employee.objects.create(person_id='13', name='Ravi dup', department='Sales')
        r = self._post(self.a, '/employees/merge/',
                       {'keep_id': self.inh.id, 'drop_id': drop.id, 'type': 'inhouse'}).json()
        self.assertTrue(Employee.objects.filter(pk=drop.pk).exists())
        rr.approve(RecordChangeRequest.objects.get(pk=r['request_id']), self.b)
        self.assertFalse(Employee.objects.filter(pk=drop.pk).exists())

        self.rem.tcr_id = self.inh.tcr_id = 'TCR7'
        self.rem.save(); self.inh.save()
        r = self._post(self.a, '/employees/unlink/', {'remote_id': self.rem.id}).json()
        self.rem.refresh_from_db()
        self.assertEqual(self.rem.tcr_id, 'TCR7')
        rr.approve(RecordChangeRequest.objects.get(pk=r['request_id']), self.b)
        self.rem.refresh_from_db()
        self.assertIsNone(self.rem.tcr_id)

    def test_reject_needs_a_reason_and_page_lists_requests(self):
        req = RecordChangeRequest.objects.get(pk=self._link(self.a).json()['request_id'])
        with self.assertRaises(ValueError):
            rr.reject(req, self.b, '')
        self.client.force_login(self.b)
        page = self.client.get('/employees/record-requests/')
        self.assertContains(page, 'TCR9')
        self.client.post('/employees/record-requests/',
                         {'request_id': req.pk, 'action': 'reject', 'reason': 'wrong person'})
        req.refresh_from_db()
        self.assertEqual(req.status, 'rejected')
