"""Move balances still owed on part-paid months into the next open month.

New part payments are carried automatically when they are marked paid
(services_balance_carry). This catches records made before that existed.
Dry-run by default; --apply to write.
"""
from django.core.management.base import BaseCommand

from payroll import services_balance_carry
from payroll.models import PaidSalaryRecord


class Command(BaseCommand):
    help = 'Carry outstanding part-paid balances into the next open payroll month (dry-run by default).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the entries.')

    def handle(self, *args, **opts):
        n = 0
        for rec in (PaidSalaryRecord.objects.filter(carried_to='')
                    .select_related('employee', 'remote_employee').order_by('year', 'month')):
            if rec.balance_due <= 0:
                continue
            person = rec.employee or rec.remote_employee
            line = f'{rec.year}-{rec.month:02d} {person.name if person else "?"}: {rec.balance_due} {rec.currency}'
            if not opts['apply']:
                self.stdout.write('would carry ' + line)
                n += 1
                continue
            try:
                services_balance_carry.sync(rec, 'carry_open_balances')
            except services_balance_carry.CarryLocked as exc:
                self.stdout.write(f'skipped {line}: {exc}')
                continue
            rec.refresh_from_db()
            if rec.carried_to:
                self.stdout.write(f'carried {line} -> {rec.carried_label}')
                n += 1
            else:
                self.stdout.write(f'kept {line} (no open month; final settlement)')
        self.stdout.write(f'{"Carried" if opts["apply"] else "Would carry"}: {n}')
