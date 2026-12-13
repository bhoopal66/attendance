"""bhoopal's standing rule (13 Dec 2026): every input and every edit to an
input needs a second person and a dated audit entry. Pins it for special
shift periods, employer cost, and leave / on-duty decisions."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase

from attendance import services_held_changes as held
from attendance.models import (AuditLog, EarlyLeaveRequest, Employee, EmployerCostSetup, HeldChange,
                               LeaveRequest, SpecialShiftPeriod, UserProfile)


def _boss(name):
    u = User.objects.create_superuser(name, f'{name}@x.com', 'pw')
    UserProfile.objects.update_or_create(user=u, defaults={'sections_restricted': False})
    return u


SHIFT = {'name': 'Ramadan 2027', 'start_date': '2027-02-08', 'end_date': '2027-03-09',
         'shift_start': '09:00', 'shift_end': '15:00', 'remote_weekday_half_day_mins': '30',
         'remote_weekday_present_mins': '60'}


class ShiftPeriodHeldTests(TestCase):
    def setUp(self):
        self.a, self.b = _boss('asker'), _boss('checker')

    def _post(self, user, url, body):
        self.client.force_login(user)
        return self.client.post(url, json.dumps(body), content_type='application/json')

    def test_add_waits_and_second_person_applies(self):
        r = self._post(self.a, '/special-shifts/add/', SHIFT)
        self.assertTrue(r.json().get('held'), r.content)
        self.assertFalse(SpecialShiftPeriod.objects.exists())
        change = HeldChange.objects.get()
        with self.assertRaises(ValidationError):
            held.decide(change, self.a, True)          # not the asker
        held.decide(change, self.b, True)
        p = SpecialShiftPeriod.objects.get()
        self.assertEqual(p.remote_weekday_present_mins, 60)
        self.assertTrue(AuditLog.objects.filter(actor='checker',
                                                note='Special shift period added: Ramadan 2027').exists())

    def test_bad_period_is_refused_at_once_and_delete_waits(self):
        r = self._post(self.a, '/special-shifts/add/', {**SHIFT, 'end_date': '2027-01-01'})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(HeldChange.objects.exists())
        p = SpecialShiftPeriod.objects.create(name='Old', start_date=datetime.date(2027, 1, 1),
                                              end_date=datetime.date(2027, 1, 5),
                                              shift_start=datetime.time(9), shift_end=datetime.time(15))
        r = self._post(self.a, f'/special-shifts/{p.pk}/delete/', {})
        self.assertTrue(r.json()['held'])
        self.assertTrue(SpecialShiftPeriod.objects.filter(pk=p.pk).exists())
        held.decide(HeldChange.objects.get(), self.b, True)
        self.assertFalse(SpecialShiftPeriod.objects.filter(pk=p.pk).exists())


class EmployerCostHeldTests(TestCase):
    def test_cost_revision_waits_for_second_person(self):
        a, b = _boss('asker'), _boss('checker')
        e = Employee.objects.create(person_id='9', name='Cost Person', salary=Decimal('5000'),
                                    joining_date=datetime.date(2025, 1, 1))
        self.client.force_login(a)
        r = self.client.post(f'/employees/{e.person_id}/profile/?section=cost',
                             {'effective_from': '2027-01-01', 'medical_insurance_monthly': '250'})
        self.assertTrue(r.json()['pending_approval'], r.content)
        self.assertFalse(EmployerCostSetup.objects.exists())
        held.decide(HeldChange.objects.get(kind='employer_cost'), b, True)
        cost = EmployerCostSetup.objects.get()
        self.assertEqual(cost.medical_insurance_monthly, Decimal('250'))
        self.assertEqual(cost.created_by, 'asker')


class LeaveDecisionTests(TestCase):
    def setUp(self):
        self.boss = _boss('boss')
        self.e = Employee.objects.create(person_id='7', name='Leaver', salary=Decimal('5000'),
                                         joining_date=datetime.date(2025, 1, 1))
        self.day = datetime.date(2027, 1, 12)

    def test_leave_decisions_are_audited_and_own_leave_refused(self):
        lr = LeaveRequest.objects.create(employee=self.e, leave_type='casual', start_date=self.day,
                                         end_date=self.day, reason='x', requested_days=1)
        UserProfile.objects.filter(user=self.boss).update(employee=self.e)
        self.client.force_login(self.boss)
        r = self.client.post(f'/leave/{lr.id}/approve/', {})
        self.assertEqual(r.status_code, 403)
        UserProfile.objects.filter(user=self.boss).update(employee=None)
        r = self.client.post(f'/leave/{lr.id}/approve/', {})
        self.assertTrue(r.json()['success'], r.content)
        log = AuditLog.objects.get(model_name='leaverequest', actor='boss')
        self.assertTrue(log.note.startswith('Leave approved: Leaver'))
        self.assertEqual(log.changes['status'], ['pending', 'approved'])

    def test_on_duty_decline_is_audited(self):
        req = EarlyLeaveRequest.objects.create(employee=self.e, request_date=self.day,
                                               leaving_time=datetime.time(14), destination='Bank',
                                               customer_name='C', reason='visit')
        self.client.force_login(self.boss)
        r = self.client.post(f'/request/{req.id}/decline/', {'admin_notes': 'no'})
        self.assertTrue(r.json()['success'], r.content)
        self.assertTrue(AuditLog.objects.filter(actor='boss',
                                                note__startswith='On-duty request declined').exists())


class LoginAuditTests(TestCase):
    def test_login_details_and_delete_are_audited(self):
        boss = _boss('boss')
        UserProfile.objects.filter(user=boss).update(is_it_admin=True)
        other = User.objects.create_user('clerk', password='Zx9!long-password')
        self.client.force_login(boss)
        r = self.client.post(f'/user-management/{other.pk}/update/', json.dumps({'email': 'c@x.com'}),
                             content_type='application/json')
        self.assertTrue(r.json()['success'], r.content)
        self.assertTrue(AuditLog.objects.filter(note='Login details changed: clerk').exists())
        r = self.client.post(f'/user-management/{other.pk}/delete/')
        self.assertTrue(r.json()['success'], r.content)
        self.assertTrue(AuditLog.objects.filter(note='Login deleted: clerk').exists())
