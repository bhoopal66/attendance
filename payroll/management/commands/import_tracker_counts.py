"""Import one month's bank counts from the Submission Tracker API.

    python manage.py import_tracker_counts --year 2026 --month 11           # dry run
    python manage.py import_tracker_counts --year 2026 --month 11 --apply
"""
from django.core.management.base import BaseCommand, CommandError

from payroll import services_tracker_import as tracker


class Command(BaseCommand):
    help = 'Import bank submission/approval counts from the Submission Tracker (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--year', type=int, required=True)
        parser.add_argument('--month', type=int, required=True)
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **opts):
        try:
            stats = tracker.run_import(opts['year'], opts['month'], 'tracker-import',
                                       dry_run=not opts['apply'])
        except (tracker.TrackerError, tracker.TrackerNotConfigured) as e:
            raise CommandError(str(e))
        verb = 'Changed' if opts['apply'] else 'Would change'
        self.stdout.write(f"{verb} {stats['changed']} of {stats['rows']} rows; "
                          f"{stats['unchanged']} unchanged, {stats['locked']} in closed months.")
        if stats['unmatched_agents']:
            self.stdout.write('Unmatched agents: ' + ', '.join(stats['unmatched_agents']))
        if stats['unmatched_banks']:
            self.stdout.write('Unmatched banks: ' + ', '.join(stats['unmatched_banks']))
