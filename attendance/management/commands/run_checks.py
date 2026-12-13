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
        stats = checks.run(opts['only'] or None, checks.recent_months(count=opts['months']))
        self.stdout.write(f"New {stats['new']}, closed {stats['closed']}, open now {stats['open']}"
                          + (f", failed: {', '.join(stats['failed'])}" if stats['failed'] else ''))
