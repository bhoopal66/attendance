"""A salary revision that books the whole gross as basic must never answer "basic".

THE FAILURE THESE GUARD
------------------------
`sync_salary_from_field_edit` writes a SalaryStructure whose `basic` is the
entire gross, because the screen that triggered it (the Employee Management
grid) knows only one number. For a long time the only record of that was a
sentence in `revision_reason`, which no code can read — so Art. 29 leave
encashment computed its floor on a gross wearing a basic's name, roughly 2.5x
the real figure, on a number that can become a termination payout. Across 8
leavers on this system that came to about AED 10,900 of overstated floor.

`SalaryStructure.components_estimated` makes the state machine-readable and
`known_basic` is the access path that respects it. These tests pin both, plus
the two consumers where a false basic turns into money, plus the writer that
must set the flag in the first place — because a future writer that forgets it
reintroduces the whole thing silently.

No database: every test builds unsaved model instances or patches the one
lookup, so this suite runs even while the payroll migration graph cannot build
a test database (see CLAUDE.md > Testing).
"""
import datetime
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase


def _structure(basic, housing=0, transport=0, phone=0, other=0, estimated=False):
    """An unsaved SalaryStructure — enough for property and consumer logic."""
    from attendance.models import SalaryStructure
    return SalaryStructure(
        basic=Decimal(str(basic)), housing=Decimal(str(housing)),
        transport=Decimal(str(transport)), phone=Decimal(str(phone)),
        other_allowance=Decimal(str(other)), currency='AED',
        effective_from=datetime.date(2026, 1, 1), status='approved',
        components_estimated=estimated,
    )


class KnownBasicTests(SimpleTestCase):
    databases = []

    def test_real_split_reports_its_basic(self):
        st = _structure(1200, housing=900, other=900)
        self.assertEqual(st.gross, Decimal('3000'))
        self.assertEqual(st.known_basic, Decimal('1200'))

    def test_estimated_split_reports_basic_as_unknown(self):
        st = _structure(3000, estimated=True)
        self.assertEqual(st.gross, Decimal('3000'))
        self.assertIsNone(st.known_basic)

    def test_gross_is_unaffected_by_the_flag(self):
        """The gross is always trustworthy — it is what the employee is paid.
        Only the split is in doubt, so nothing should start hiding the total."""
        self.assertEqual(_structure(3000, estimated=True).gross,
                         _structure(3000, estimated=False).gross)

    def test_a_genuine_all_basic_package_is_not_treated_as_unknown(self):
        """basic == gross is NOT the test. A package really can be all basic,
        and a human who entered it that way has made a statement; only the
        stored flag may override it."""
        st = _structure(3000, estimated=False)
        self.assertEqual(st.basic, st.gross)
        self.assertEqual(st.known_basic, Decimal('3000'))


class LeaveEncashmentTests(SimpleTestCase):
    databases = []

    def _wage_components(self, structure):
        from payroll import services_leave_earnings
        emp = mock.Mock(salary=Decimal('3000'))
        with mock.patch('payroll.views.get_effective_salary_structure', return_value=structure):
            return services_leave_earnings.wage_components(emp, datetime.date(2026, 9, 30))

    def test_real_split_yields_a_basic(self):
        full, basic, source = self._wage_components(_structure(1200, housing=900, other=900))
        self.assertEqual(full, Decimal('3000.00'))
        self.assertEqual(basic, Decimal('1200.00'))
        self.assertEqual(source, 'salary structure')

    def test_estimated_split_yields_no_basic_but_keeps_the_full_wage(self):
        full, basic, source = self._wage_components(_structure(3000, estimated=True))
        self.assertEqual(full, Decimal('3000.00'), 'the gross is still known')
        self.assertIsNone(basic, 'basic must be unknown, never the gross')
        self.assertIn('gross only', source)

    def test_estimated_split_never_reports_basic_as_zero(self):
        """Zero would read as "their basic is nothing", which is a claim, and
        would make the statutory floor 0 — silently removing a legal minimum
        instead of declining to compute it."""
        _full, basic, _src = self._wage_components(_structure(3000, estimated=True))
        self.assertIsNot(basic, Decimal('0'))
        self.assertIsNone(basic)


class DeductionCeilingTests(SimpleTestCase):
    databases = []

    def _basis(self, structure, basis):
        from payroll import services_deduction_rules as m
        fn = getattr(m, '_basis_amount', None) or getattr(m, 'basis_amount')
        with mock.patch('payroll.services.get_effective_salary_structure', return_value=structure):
            return fn(mock.Mock(salary=Decimal('3000')), 'inhouse', basis,
                      datetime.date(2026, 9, 30))

    def test_percent_of_basic_is_unevaluated_on_an_estimated_split(self):
        from payroll.models import DeductionRule
        amount, reason = self._basis(_structure(3000, estimated=True), DeductionRule.BASIS_BASIC)
        self.assertIsNone(amount, 'a %-of-basic ceiling must not silently become %-of-gross')
        self.assertIn('basic', (reason or '').lower())

    def test_percent_of_basic_works_on_a_real_split(self):
        from payroll.models import DeductionRule
        amount, reason = self._basis(_structure(1200, housing=900, other=900),
                                     DeductionRule.BASIS_BASIC)
        self.assertEqual(amount, Decimal('1200'))
        self.assertIsNone(reason)

    def test_percent_of_gross_still_evaluates_on_an_estimated_split(self):
        """The gross is sound, so a gross-based ceiling must keep working —
        declining to evaluate that one would be over-correction."""
        from payroll.models import DeductionRule
        amount, reason = self._basis(_structure(3000, estimated=True), DeductionRule.BASIS_GROSS)
        self.assertEqual(amount, Decimal('3000'))
        self.assertIsNone(reason)


class WriterTests(SimpleTestCase):
    databases = []

    def test_field_edit_writer_marks_the_split_as_estimated(self):
        """The half of the fix that stops recurrence: the one writer that books
        gross-as-basic must say so at write time. If a future edit drops this
        kwarg, every consumer silently goes back to trusting the gross."""
        from attendance import services_salary_structure as m

        emp = mock.Mock(salary=Decimal('3000'), currency='AED', name='Test',
                        person_id='1')
        emp.salary_structures.filter.return_value.order_by.return_value.first.return_value = None

        created = {}
        fake_structure = mock.Mock()

        def _create(**kwargs):
            created.update(kwargs)
            return fake_structure

        with mock.patch('attendance.models.SalaryStructure.objects.create', side_effect=_create), \
             mock.patch('attendance.models.EmploymentHistory.objects.create'), \
             mock.patch.object(m, 'log_audit'):
            m.sync_salary_from_field_edit(emp, 'tester')

        self.assertTrue(created, 'no SalaryStructure was created')
        self.assertIs(created.get('components_estimated'), True,
                      'sync_salary_from_field_edit must flag the split as estimated')
        self.assertEqual(created.get('basic'), Decimal('3000'),
                         'it still books the gross as basic — that part is by design')
