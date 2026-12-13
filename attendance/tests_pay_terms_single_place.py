"""One place for each pay input (bhoopal, 13 Dec 2026): fixed/variable,
currency and payroll type are set on the profile's Pay terms card only, and
the leaving date with Deactivate only. The Employees popup and the payroll
employee API refuse a changed value and let an unchanged echo through."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import Employee, RemoteEmployee
from payroll.models import DeductionEntry, ExchangeRate, PayTerms

def _approved_by_second_person(response):
    """Every pay-terms change waits for a second person, an approver's own
    included (bhoopal, 13 Dec 2026). Approve what the save left pending, as
    a different approver, and say whether it applied."""
    from django.contrib.auth.models import User as _U
    from payroll import services_pay_terms as _pt
    from payroll.models import PayTerms as _PT
    if not response.json().get('success'):
        return False
    checker = _U.objects.filter(username='second_checker').first() or \
        _U.objects.create_superuser('second_checker', 'sc@x.com', 'pw')
    applied = False
    for t in _PT.objects.filter(status=_PT.STATUS_PENDING):
        err = _pt.approve(t, checker)
        assert not err, err
        applied = True
    return applied



class SinglePlaceRefusalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.client.force_login(self.user)
        self.e = Employee.objects.create(person_id='71', name='Alpha', department='Sales',
                                         salary=Decimal('5000'), currency='AED',
                                         joining_date=datetime.date(2025, 1, 1))

    def _popup(self, **body):
        data = {'id': self.e.id, 'type': 'inhouse', 'name': 'Alpha'}
        data.update(body)
        return self.client.post('/employees/update/', json.dumps(data), content_type='application/json')

    def test_popup_refuses_changed_pay_terms_fields_and_leaving_date(self):
        for body in ({'currency': 'INR', 'currency_loaded': 'AED'}, {'is_fixed_salary': True},
                     {'payroll_type': 'performance'}, {'leaving_date': '2027-01-31'}):
            r = self._popup(**body)
            self.assertEqual(r.status_code, 400, body)
        self.e.refresh_from_db()
        self.assertEqual((self.e.currency, self.e.is_fixed_salary, self.e.payroll_type, self.e.leaving_date),
                         ('AED', False, 'attendance', None))

    def test_popup_accepts_unchanged_echo(self):
        r = self._popup(phone='0502222222', currency='AED', currency_loaded='AED', is_fixed_salary=False,
                        payroll_type='attendance', leaving_date='')
        self.assertEqual(r.status_code, 200, r.content)
        self.e.refresh_from_db()
        self.assertEqual(self.e.phone, '0502222222')

    def test_payroll_api_refuses_changed_currency(self):
        r = self.client.post(f'/payroll/api/employee/inhouse/{self.e.id}/update/',
                             json.dumps({'currency': 'NPR'}), content_type='application/json')
        self.assertEqual(r.status_code, 400)
        self.e.refresh_from_db()
        self.assertEqual(self.e.currency, 'AED')


class PayTermsSetsCurrencyAndTypeTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.r = RemoteEmployee.objects.create(extension_id='72', name='Agent', department='Sales',
                                               salary=Decimal('900'), currency='AED',
                                               joining_date=datetime.date(2025, 1, 1))

    def _save(self, **body):
        today = datetime.date.today()
        data = dict(emp_type='remote', employee_id=self.r.id, region='outside_uae', pay_type='variable',
                    work_mode='office', regular_salary='30000', effective_year=today.year,
                    effective_month=today.month, reason='Moved to India team')
        data.update(body)
        self.client.force_login(self.boss)
        return self.client.post('/payroll/api/pay-terms/save/', json.dumps(data),
                                content_type='application/json')

    def test_approved_terms_write_currency_and_payroll_type(self):
        today = datetime.date.today()
        ExchangeRate.objects.create(currency='INR', year=today.year, month=today.month, rate=Decimal('25'))
        DeductionEntry.objects.create(remote_employee=self.r, category='advance', total_amount=Decimal('100'),
                                      start_year=today.year, start_month=today.month, split_months=1)
        r = self._save(currency='INR', payroll_type='performance')
        self.assertTrue(_approved_by_second_person(r), r.content)
        self.r.refresh_from_db()
        self.assertEqual((self.r.currency, self.r.payroll_type, self.r.salary),
                         ('INR', 'performance', Decimal('30000.00')))
        t = PayTerms.objects.get()
        self.assertEqual((t.currency, t.payroll_type), ('INR', 'performance'))
        # Outstanding deductions follow the currency, as with every other currency change.
        self.assertEqual(DeductionEntry.all_objects.get().total_amount, Decimal('2500.00'))

    def test_bad_currency_refused(self):
        r = self._save(currency='USD')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(PayTerms.objects.exists())
