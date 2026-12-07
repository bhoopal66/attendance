"""
Re-derive the stored RemoteCallRecord.attendance_status from the call figures
and HR marks, for every remote employee.

The stored status is what the attendance calendar, the employee portal and the
XLSX downloads show; payroll rescores the figures itself. They drifted apart
because CSV re-uploads (update_or_create) saved new call figures without the
recomputed status — fixed in RemoteCallRecord.save(); this command repairs the
rows written before that fix.

Days inside a pay period that is already paid (PaidSalaryRecord) or frozen
(FrozenPayrollMonth) are left alone: those months are settled, and their
calendars keep what they showed when they were paid.

Usage:
    python manage.py fix_remote_attendance          # dry-run (show what would change)
    python manage.py fix_remote_attendance --apply   # save, then rebuild affected monthly summaries
"""
from collections import Counter, defaultdict

from django.core.management import call_command
from django.core.management.base import BaseCommand

from attendance.models import RemoteCallRecord, RemoteEmployee
from attendance.services_salary_cycle import get_employee_pay_period
from payroll.models import FrozenPayrollMonth, PaidSalaryRecord


def settled_periods():
    """{remote_employee_id: [(start, end), ...]} for every paid or frozen pay period."""
    frozen = set(FrozenPayrollMonth.objects.values_list('year', 'month'))
    months = defaultdict(set)
    for emp_id, y, m in PaidSalaryRecord.objects.filter(
            remote_employee__isnull=False).values_list('remote_employee_id', 'year', 'month'):
        months[emp_id].add((y, m))
    periods = defaultdict(list)
    for emp in RemoteEmployee.objects.all():
        for y, m in months[emp.id] | frozen:
            start, end = get_employee_pay_period(emp, y, m)[:2]
            periods[emp.id].append((start, end))
    return periods


class Command(BaseCommand):
    help = 'Re-derive stored remote attendance statuses (skips paid/frozen pay periods)'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Actually save changes (default is dry-run)')

    def handle(self, *args, **options):
        apply = options['apply']
        periods = settled_periods()
        changed, skipped_settled = 0, 0
        months = Counter()

        for record in RemoteCallRecord.objects.select_related('employee').order_by('date', 'employee__name').iterator():
            new_status = record.calculate_attendance_status()
            if record.attendance_status == new_status:
                continue
            if any(s <= record.date <= e for s, e in periods.get(record.employee_id, ())):
                skipped_settled += 1
                continue
            changed += 1
            months[(record.date.year, record.date.month)] += 1
            self.stdout.write(
                f'  {record.employee.name} {record.date}: {record.attendance_status} -> {new_status}')
            if apply:
                record.attendance_status = new_status
                record.save(update_fields=['attendance_status'])

        self.stdout.write(f'Per month: {dict(sorted(months.items()))}')
        self.stdout.write(f'Left alone (inside a paid/frozen pay period): {skipped_settled}')
        if apply:
            for year, month in sorted(months):
                call_command('recalculate_summaries', year, month, remote=True, verbosity=0)
            self.stdout.write(self.style.SUCCESS(
                f'Updated {changed} records; rebuilt remote summaries for {sorted(months)}'))
        else:
            self.stdout.write(f'\n{changed} records would change. Run with --apply to save.')
