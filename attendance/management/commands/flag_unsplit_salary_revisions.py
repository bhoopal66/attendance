"""Set `SalaryStructure.components_estimated` on revisions written before the flag existed.

WHY THIS IS NEEDED
-------------------
`sync_salary_from_field_edit` books the whole gross as `basic` when the screen
that set the salary knows only one figure (the Employee Management grid, and
the original `backfill_salary_structure` run). From 30 Sep 2026 those rows
carry `components_estimated=True`, so leave encashment and
percentage-of-basic ceilings report basic pay as *unknown* instead of
computing on a gross wearing a basic's name. Every row written before that
carries the same lie with no flag on it.

HOW A ROW IS IDENTIFIED
------------------------
Not by shape. "Housing and transport are zero" is also exactly what a genuine
all-basic package looks like, so inferring from the numbers would stamp doubt
on revisions a human actually entered. A row is flagged only when its own
provenance says it was machine-written:

  * `revision_reason` contains the sentence `sync_salary_from_field_edit`
    writes ("booked entirely as basic"), or
  * `created_by` is one of the known automated writers
    (`system_backfill`, `system (data-fix)`), or
  * `revision_reason` starts with "Updated via Employee Management" — the
    default reason that writer passes.

AND, in every case, the row must actually be flat (housing, transport, phone
and other_allowance all zero, basic > 0). A row from an automated writer that
somehow carries a real split is left alone and reported, because the flag is a
statement about the components and those components are not flat.

Rows already restated by a human are untouched: `--apply` never clears the
flag, only sets it, so re-running is safe.

    python manage.py flag_unsplit_salary_revisions            # dry run
    python manage.py flag_unsplit_salary_revisions --apply
    python manage.py flag_unsplit_salary_revisions --show-needs-breakdown
"""
from django.core.management.base import BaseCommand
from django.db.models import Q

AUTOMATED_WRITERS = ['system_backfill', 'system (data-fix)']
REASON_MARKERS = ['booked entirely as basic', 'Updated via Employee Management']


class Command(BaseCommand):
    help = ('Flag salary revisions whose components are an artefact of an automated '
            'writer (whole gross booked as basic). Dry-run by default.')

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write the flag (default: report only).')
        parser.add_argument('--show-needs-breakdown', action='store_true',
                            help='Also list the employees whose CURRENT revision would be '
                                 'flagged, i.e. who need a real split entered.')

    def handle(self, *args, **options):
        from attendance.models import SalaryStructure

        flat = Q(housing=0, transport=0, phone=0, other_allowance=0) & Q(basic__gt=0)
        provenance = Q(created_by__in=AUTOMATED_WRITERS)
        for marker in REASON_MARKERS:
            provenance |= Q(revision_reason__icontains=marker)

        candidates = SalaryStructure.objects.filter(flat & provenance, components_estimated=False)
        # Automated provenance but a real split — deliberately NOT flagged.
        odd = SalaryStructure.objects.filter(provenance, components_estimated=False).exclude(flat)

        self.stdout.write(self.style.MIGRATE_HEADING(
            f'\n{candidates.count()} revision(s) to flag as "gross only"\n'))

        by_writer = {}
        for s in candidates.select_related('employee', 'remote_employee').order_by('created_at'):
            person = s.person
            by_writer.setdefault(s.created_by or '(unknown)', []).append(s)
            self.stdout.write(
                f'  id={s.pk} {person.name if person else "?"} '
                f'({"remote" if s.remote_employee_id else "in-house"}) '
                f'{s.currency} {s.basic} from {s.effective_from} [{s.status}] by {s.created_by}')

        if by_writer:
            self.stdout.write('\n  by writer: ' + ', '.join(
                f'{k}={len(v)}' for k, v in sorted(by_writer.items())))

        if odd.exists():
            self.stdout.write(self.style.WARNING(
                f'\n{odd.count()} row(s) from an automated writer carry a real component '
                f'split and are left alone (the flag describes the components, not the writer):'))
            for s in odd.select_related('employee', 'remote_employee')[:20]:
                person = s.person
                self.stdout.write(f'  id={s.pk} {person.name if person else "?"} '
                                  f'basic={s.basic} housing={s.housing} transport={s.transport}')

        if options['show_needs_breakdown']:
            self.stdout.write(self.style.MIGRATE_HEADING(
                '\nEmployees whose CURRENT approved revision has no real split '
                '(these need a breakdown entered on the profile Salary card)\n'))
            current = candidates.filter(status='approved').select_related('employee', 'remote_employee')
            for s in current.order_by('effective_from'):
                person = s.person
                self.stdout.write(f'  {person.name if person else "?":28} '
                                  f'{s.currency} {s.basic:>10} (from {s.effective_from})')
            self.stdout.write(f'\n  {current.count()} employee(s)')

        if not options['apply']:
            self.stdout.write(self.style.WARNING(
                '\nDRY RUN — nothing written. Re-run with --apply to set the flag.'))
            return

        n = candidates.update(components_estimated=True)
        self.stdout.write(self.style.SUCCESS(f'\nFlagged {n} revision(s) as "gross only".'))
        self.stdout.write(
            'Leave encashment and percentage-of-basic ceilings now report basic pay as '
            'unknown for these, instead of using the gross. Enter real splits on the '
            'profile Salary card to resolve them.')
