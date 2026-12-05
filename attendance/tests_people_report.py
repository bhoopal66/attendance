"""People report: who is counted, how attrition is typed, small-group suppression."""
import datetime as dt

from django.test import SimpleTestCase, TestCase

from attendance.audit import log_audit
from attendance.models import AuditLog, Employee, RemoteEmployee
from attendance.services_people_report import (
    Person, build_report, load_people, to_markdown)

AS_OF = dt.date(2026, 12, 5)


def P(key, joined, left=None, **kw):
    return Person(key=key, kind=kw.pop('kind', 'Office'), joining_date=joined,
                  leaving_date=left, **kw)


class CountingRules(SimpleTestCase):
    def test_dates_not_is_active_decide_headcount(self):
        people = [
            P('a', dt.date(2025, 1, 1)),
            P('b', dt.date(2025, 1, 1), dt.date(2026, 6, 30), is_active=False),
            P('c', None),                                   # undated
            P('d', dt.date(2025, 1, 1), is_active=False),   # inactive, no leaving date
            P('e', dt.date(2027, 1, 1)),                    # not started yet
        ]
        r = build_report(people, AS_OF)
        self.assertEqual(r['headcount']['total'], 1)
        self.assertEqual(r['headcount']['undated'], 1)
        self.assertEqual(r['quality']['inactive_without_leaving_date'], 1)

    def test_attrition_rate_and_exit_types(self):
        people = [P(f'x{i}', dt.date(2024, 1, 1)) for i in range(8)] + [
            P('r', dt.date(2024, 1, 1), dt.date(2026, 3, 1), exit_label='Resigned'),
            P('d', dt.date(2024, 1, 1), dt.date(2026, 4, 1), exit_label='Dismissed under Art. 44'),
            P('n', dt.date(2026, 2, 1), dt.date(2026, 5, 1)),   # early leaver, no reason
            P('old', dt.date(2020, 1, 1), dt.date(2025, 1, 1)), # left before window
        ]
        a = build_report(people, AS_OF)['attrition']
        self.assertEqual(a['leavers'], 3)
        self.assertEqual((a['voluntary'], a['involuntary'], a['type_not_recorded']), (1, 1, 1))
        # 10 at window start, 8 now -> average 9; 3 / 9
        self.assertEqual(a['rate_pct'], 33.3)
        self.assertEqual(a['early_leavers'], 1)
        self.assertEqual(a['joiners'], 1)

    def test_small_groups_are_suppressed(self):
        people = [P(f'm{i}', dt.date(2024, 1, 1), gender='M') for i in range(6)] + \
                 [P(f'f{i}', dt.date(2024, 1, 1), gender='F') for i in range(2)]
        d = build_report(people, AS_OF)['diversity']
        self.assertEqual(d['gender']['Male'], '6')
        self.assertEqual(d['gender']['Female'], '<5')
        self.assertNotIn('f0', to_markdown(build_report(people, AS_OF)))

    def test_span_of_control_and_layers(self):
        people = [P('boss', dt.date(2023, 1, 1)),
                  P('mgr', dt.date(2023, 1, 1), manager_key='boss')] + \
                 [P(f's{i}', dt.date(2024, 1, 1), manager_key='mgr') for i in range(11)] + \
                 [P('orphan', dt.date(2024, 1, 1), manager_key='gone')]
        o = build_report(people, AS_OF)['org']
        self.assertEqual(o['managers'], 2)
        self.assertEqual(o['max_span'], 11)
        self.assertEqual(o['managers_over_10'], 1)
        self.assertEqual(o['managers_with_1'], 1)
        self.assertEqual(o['layers'], 3)
        self.assertEqual(o['manager_not_current'], 1)


class LoadingFromDatabase(TestCase):
    def test_shared_tcr_counted_once_and_exit_reason_read_from_audit(self):
        Employee.objects.create(person_id='1', name='A', tcr_id='TCR1',
                                joining_date=dt.date(2025, 1, 1))
        RemoteEmployee.objects.create(extension_id='9', name='A', tcr_id='TCR1',
                                      joining_date=dt.date(2025, 1, 1))
        gone = Employee.objects.create(person_id='2', name='B', joining_date=dt.date(2025, 1, 1),
                                       leaving_date=dt.date(2026, 10, 1), is_active=False)
        log_audit('hr', AuditLog.ACTION_TRANSITION, gone, note='Deactivated: Resigned - moving home')
        people = load_people()
        self.assertEqual(len(people), 2)
        by_key = {p.key: p for p in people}
        self.assertEqual(by_key[f'inhouse:{gone.pk}'].exit_label, 'Resigned')
        r = build_report(people, AS_OF)
        self.assertEqual(r['headcount']['total'], 1)
        self.assertEqual(r['attrition']['voluntary'], 1)

    def test_command_writes_nothing(self):
        from io import StringIO
        from django.core.management import call_command
        Employee.objects.create(person_id='1', name='A', joining_date=dt.date(2025, 1, 1))
        before = AuditLog.objects.count()
        out = StringIO()
        call_command('people_report', '--as-of', '2026-12-05', stdout=out)
        self.assertIn('# People report, as of 05 Dec 2026', out.getvalue())
        self.assertEqual(AuditLog.objects.count(), before)
