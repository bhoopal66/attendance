"""
Management command to recalculate monthly summaries for all employees.

Usage:
    python manage.py recalculate_summaries 2026 3
    python manage.py recalculate_summaries 2026 3 --employee-id 42
"""

import datetime
import calendar
import logging

from django.core.management.base import BaseCommand

from attendance.models import (
    Employee, Holiday, RemoteCallRecord, RemoteEmployee, RemoteMonthlySummary,
)
from attendance import services_summary

logger = logging.getLogger('attendance')


class Command(BaseCommand):
    help = 'Recalculate monthly summaries for employees'

    def add_arguments(self, parser):
        parser.add_argument('year', type=int, help='Year to recalculate')
        parser.add_argument('month', type=int, help='Month to recalculate (1-12)')
        parser.add_argument(
            '--employee-id', type=int,
            help='Recalculate for a specific employee ID only'
        )
        parser.add_argument(
            '--remote', action='store_true',
            help='Recalculate remote employee summaries instead'
        )

    def handle(self, *args, **options):
        year = options['year']
        month = options['month']
        employee_id = options.get('employee_id')
        is_remote = options.get('remote', False)

        if not (1 <= month <= 12):
            self.stderr.write(self.style.ERROR('Month must be between 1 and 12'))
            return

        _, days_in_month = calendar.monthrange(year, month)
        month_start = datetime.date(year, month, 1)
        month_end = datetime.date(year, month, days_in_month)

        holiday_dates = set(
            Holiday.objects.filter(
                date__gte=month_start, date__lte=month_end
            ).values_list('date', flat=True)
        )

        if is_remote:
            self._recalculate_remote(year, month, days_in_month, holiday_dates, employee_id)
        else:
            self._recalculate_inhouse(
                year, month, days_in_month, month_start, month_end,
                holiday_dates, employee_id
            )

    def _recalculate_inhouse(self, year, month, days_in_month, month_start, month_end,
                             holiday_dates, employee_id):
        # The calculation itself lives in attendance/services_summary.py so that
        # this command, the attendance-edit API and the invalidation signals can
        # never drift apart again (they were three copies before).
        employees = Employee.objects.filter(is_active=True)
        if employee_id:
            employees = employees.filter(id=employee_id)

        updated = 0
        for emp in employees:
            services_summary.store(emp, year, month, holiday_dates=holiday_dates)
            updated += 1

        self.stdout.write(self.style.SUCCESS(
            f'Recalculated summaries for {updated} in-house employees ({year}/{month})'
        ))

    def _recalculate_remote(self, year, month, days_in_month, holiday_dates, employee_id):
        employees = RemoteEmployee.objects.filter(is_active=True)
        if employee_id:
            employees = employees.filter(id=employee_id)

        updated = 0

        for emp in employees:
            records = RemoteCallRecord.objects.from_joining().filter(
                employee=emp, date__year=year, date__month=month
            )

            present = half = absent = 0
            total_talk_seconds = 0

            for record in records:
                if record.date.weekday() == 6:
                    continue
                if record.attendance_status == 'present':
                    present += 1
                elif record.attendance_status == 'half_day':
                    half += 1
                else:
                    absent += 1

                if record.total_talk_duration:
                    total_talk_seconds += record.total_talk_duration.total_seconds()

            RemoteMonthlySummary.objects.update_or_create(
                employee=emp, year=year, month=month,
                defaults={
                    'present_days': present,
                    'half_days': half,
                    'absent_days': absent,
                    'total_talk_time': datetime.timedelta(seconds=total_talk_seconds),
                }
            )
            updated += 1

        self.stdout.write(self.style.SUCCESS(
            f'Recalculated summaries for {updated} remote employees ({year}/{month})'
        ))
