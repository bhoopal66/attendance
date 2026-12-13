"""Plain profile edits leave a dated audit entry; identity numbers are
masked in it (bhoopal, 14 Dec 2026)."""
from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import AuditLog, Employee


class ProfileEditAuditTests(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(person_id='31', name='Noor', department='Admin')
        self.u = User.objects.create_superuser('hr', 'h@x.test', 'pw')
        self.client.force_login(self.u)
        self.url = f'/employees/{self.emp.person_id}/profile/'

    def test_identity_edit_is_audited_and_masked(self):
        r = self.client.post(self.url + '?section=identity',
                             {'national_id': '784-1990-1234567-1', 'passport_number': 'P9876543'})
        self.assertTrue(r.json()['ok'])
        log = AuditLog.objects.filter(model_name='employee', actor='hr').latest('id')
        self.assertEqual(log.changes['national_id'], [None, '****67-1'])
        self.assertEqual(log.changes['passport_number'], [None, '****6543'])
        self.assertNotIn('1234567', str(log.changes))

    def test_contact_edit_is_audited_and_no_change_writes_nothing(self):
        self.client.post(self.url + '?section=contact', {'phone': '0501234567'})
        log = AuditLog.objects.filter(model_name='employee').latest('id')
        self.assertEqual(log.changes['phone'], [None, '0501234567'])
        n = AuditLog.objects.count()
        self.client.post(self.url + '?section=contact', {'phone': '0501234567'})
        self.assertEqual(AuditLog.objects.count(), n)

    def test_document_is_audited(self):
        self.client.post(self.url + '?section=document',
                         {'document_type': 'passport', 'expiry_date': '2030-01-01'})
        self.assertTrue(AuditLog.objects.filter(model_name='employeedocument', actor='hr').exists())
