"""One-time backfill: seed a SalaryStructure for every in-house employee who
has an `Employee.salary` on file but no SalaryStructure row at all.

    manage.py backfill_salary_structure            # report only
    manage.py backfill_salary_structure --apply

WHY
---
SalaryStructure only gets written by the profile's "Revise Salary" form (and,
as of this batch of fixes, by Employee Management edits too — see
attendance/services_salary_structure.py). Every employee who predates the
Salary Structure feature, or whose salary has only ever been set by bulk
import / Django admin, has none — so the profile's Salary card reads "No
salary structure set yet" and "original salary" / "when was it revised" are
unanswerable, even though the employee plainly has a salary on record.

This seeds ONE approved row per such employee, dated at their joining date
(or today if the joining date is unknown), with the entire figure booked as
`basic` — the true component breakdown was never recorded and this command
will not invent one.

Idempotent — only touches employees with zero existing SalaryStructure rows
(approved or superseded), so running it twice changes nothing the second
time.
"""
import datetime

from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = 'Seed a SalaryStructure row for employees with a salary but no revision history.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **opts):
        from attendance.models import Employee
        from attendance.services_salary_structure import sync_salary_from_field_edit

        w = self.stdout.write
        apply_it = opts['apply']

        candidates = list(
            Employee.objects.filter(salary__gt=0, salary_structures__isnull=True)
            .order_by('name')
        )

        w('')
        w(f'{"NAME":<26}{"TCR":<14}{"SALARY":>14}  {"JOINED"}')
        w('-' * 70)
        for emp in candidates:
            w(f'{(emp.name or "")[:25]:<26}{(emp.tcr_id or ""):<14}'
              f'{(emp.currency or "AED"):>4} {emp.salary:>8.2f}  {emp.joining_date or "unknown"}')

        w('')
        w(f'  {"employees to seed":<30}{len(candidates):>4}')

        if not apply_it:
            w('')
            w(self.style.WARNING('DRY RUN — nothing was written.'))
            return

        seeded = 0
        with transaction.atomic():
            for emp in candidates:
                result = sync_salary_from_field_edit(
                    emp, actor='backfill',
                    reason='Backfilled from legacy Employee.salary field',
                    effective_from=emp.joining_date or datetime.date.today(),
                )
                if result is not None:
                    seeded += 1

        w('')
        w(self.style.SUCCESS(f'SEEDED {seeded} SalaryStructure row(s).'))
