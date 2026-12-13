"""Contract basic salary has one home, the Pay terms card (bhoopal, 13 Dec
2026). Gratuity and leave encashment read it from there; a figure on an older
salary revision still counts until pay terms carry one; the profile Salary
card shows it but refuses to change it."""
import datetime
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import Employee, SalaryStructure
from payroll import services_eos_adapters as A
from payroll.models import PayTerms

TODAY = datetime.date.today()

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



class ContractBasicTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.e = Employee.objects.create(person_id='81', name='Basma', salary=Decimal('4000'),
                                         currency='AED', joining_date=datetime.date(2024, 1, 1))
        SalaryStructure.objects.create(employee=self.e, effective_from=datetime.date(2024, 1, 1),
                                       basic=Decimal('2000'), housing=Decimal('1500'),
                                       transport=Decimal('500'), contract_salary=Decimal('1800'),
                                       currency='AED', status='approved', created_by='x')

    def _terms(self, **body):
        data = dict(emp_type='inhouse', employee_id=self.e.id, region='uae', pay_type='fixed',
                    work_mode='office', regular_salary='4000', effective_year=TODAY.year,
                    effective_month=TODAY.month, reason='Contract renewed')
        data.update(body)
        self.client.force_login(self.boss)
        return self.client.post('/payroll/api/pay-terms/save/', json.dumps(data),
                                content_type='application/json')

    def test_older_revision_figure_counts_until_pay_terms_carry_one(self):
        self.assertEqual(A.basic_wage(self.e, TODAY), Decimal('1800'))
        r = self._terms(contract_basic='2100')
        self.assertTrue(_approved_by_second_person(r), r.content)
        self.assertEqual(A.basic_wage(self.e, TODAY), Decimal('2100'))
        self.assertEqual(PayTerms.objects.get().contract_basic, Decimal('2100'))

    def test_outside_uae_terms_record_no_contract_basic(self):
        self._terms(region='outside_uae', contract_basic='2100')
        self.assertIsNone(PayTerms.objects.get().contract_basic)

    def test_salary_card_refuses_a_changed_contract_basic_and_keeps_it(self):
        self.client.force_login(self.boss)
        url = f'/employees/{self.e.person_id}/profile/?section=salary'
        split = {'basic': '2200', 'housing': '1300', 'transport': '500', 'phone': '0',
                 'other_allowance': '0', 'currency': 'AED', 'effective_from': str(TODAY),
                 'revision_reason': 'New split'}
        r = self.client.post(url, dict(split, contract_salary='2500')).json()
        self.assertFalse(r['ok'])
        self.assertIn('Pay terms card', r['error'])
        r = self.client.post(url, split).json()
        self.assertTrue(r['ok'], r)
        # Standing rule (13 Dec 2026): the split waits for a second person.
        from attendance.helpers_for_tests import second_person_approves
        second_person_approves()
        new = SalaryStructure.objects.filter(status='approved').get()
        self.assertEqual((new.basic, new.contract_salary), (Decimal('2200'), Decimal('1800')))
