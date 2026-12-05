"""Fill blank org department and country of work from what is already known.

Dry run by default; --apply writes. Only blank fields are filled, so a value a
person has set is never overwritten.

  org_department   <- the payroll department (Sales -> Sales, Admin -> Admin)
  country_of_work  <- currency (AED -> AE, INR -> IN, NPR -> NP)

Both are first guesses for HR to correct on the Employees page (bulk update).
Nothing here changes pay: neither field is read by payroll.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from attendance.models import Department, Employee, RemoteEmployee

COUNTRY_BY_CURRENCY = {'AED': 'AE', 'INR': 'IN', 'NPR': 'NP'}


class Command(BaseCommand):
    help = 'Fill blank org_department and country_of_work (dry run unless --apply)'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes')

    def handle(self, *args, **opts):
        depts = {d.name: d for d in Department.objects.all()}
        plan = []
        for model, kind in ((Employee, 'inhouse'), (RemoteEmployee, 'remote')):
            for emp in model.objects.all().order_by('name'):
                changes = {}
                if emp.org_department_id is None and emp.department in depts:
                    changes['org_department'] = depts[emp.department]
                if not emp.country_of_work and emp.currency in COUNTRY_BY_CURRENCY:
                    changes['country_of_work'] = COUNTRY_BY_CURRENCY[emp.currency]
                if changes:
                    plan.append((emp, kind, changes))

        for emp, kind, changes in plan:
            shown = ', '.join(f'{k}={getattr(v, "name", v)}' for k, v in changes.items())
            self.stdout.write(f'{kind:8} {emp.name:40} {shown}')
        self.stdout.write(f'\n{len(plan)} employee(s) to fill.')

        if not opts['apply']:
            self.stdout.write('Dry run: nothing written. Re-run with --apply.')
            return
        with transaction.atomic():
            for emp, _, changes in plan:
                for k, v in changes.items():
                    setattr(emp, k, v)
                emp.save(update_fields=list(changes))
        self.stdout.write(self.style.SUCCESS(f'Updated {len(plan)} employee(s).'))
