"""Run every checking agent over recent months (nightly cron).

    python manage.py run_checks                # last 3 months
    python manage.py run_checks --months 6
    python manage.py run_checks --only figures payments
"""
from django.core.management.base import BaseCommand

from attendance import services_checks as checks


class Command(BaseCommand):
    help = 'Run the checking agents and tell the people concerned about what they find.'

    def add_arguments(self, parser):
        parser.add_argument('--months', type=int, default=3)
        parser.add_argument('--only', nargs='*', choices=sorted(checks.AGENTS))

    def handle(self, *args, **opts):
        # Bank rates follow the approved payout rate in force this month
        # (one place per input, 13 Dec 2026), so a rate dated ahead takes over.
        from django.utils import timezone
        from payroll.services_commission import sync_bank_charges
        today = timezone.localdate()
        synced = sync_bank_charges(today.year, today.month)
        if synced:
            self.stdout.write('Bank rates updated from payout rates: ' + ', '.join(b.name for b in synced))
        stats = checks.run(opts['only'] or None, checks.recent_months(count=opts['months']))
        self.stdout.write(f"New {stats['new']}, closed {stats['closed']}, open now {stats['open']}"
                          + (f", failed: {', '.join(stats['failed'])}" if stats['failed'] else ''))
