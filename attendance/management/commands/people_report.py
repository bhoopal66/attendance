"""Headcount, attrition, diversity and org-health report (read-only).

  python manage.py people_report                       # Markdown to stdout, as of today, 12 months
  python manage.py people_report --as-of 2026-11-30 --months 6
  python manage.py people_report --out /tmp/people.md  # write to a file

Writes nothing to the database. Output is aggregates only, with groups under
5 people shown as "<5".
"""
import datetime

from django.core.management.base import BaseCommand, CommandError

from attendance.services_people_report import build_report, load_people, to_markdown


class Command(BaseCommand):
    help = 'People report: headcount, attrition, diversity, org health (read-only)'

    def add_arguments(self, parser):
        parser.add_argument('--as-of', help='Report date, YYYY-MM-DD (default today)')
        parser.add_argument('--months', type=int, default=12, help='Attrition window in months')
        parser.add_argument('--out', help='Write the Markdown to this file')

    def handle(self, *args, **opts):
        try:
            as_of = (datetime.date.fromisoformat(opts['as_of'])
                     if opts['as_of'] else datetime.date.today())
        except ValueError:
            raise CommandError('--as-of must be YYYY-MM-DD')
        if opts['months'] < 1:
            raise CommandError('--months must be at least 1')
        md = to_markdown(build_report(load_people(), as_of, opts['months']))
        if opts['out']:
            with open(opts['out'], 'w', encoding='utf-8') as fh:
                fh.write(md)
            self.stdout.write(f'Wrote {opts["out"]}')
        else:
            self.stdout.write(md)
