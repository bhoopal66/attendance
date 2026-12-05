"""Remove pay-cycle override rows nobody asked for, and resync the legacy field.

WHAT WENT WRONG (Sept 2026)
----------------------------
The Employee Management edit popup rendered the pay cycle from the legacy
`salary_cycle_start_day` field and resubmitted it on every save. Meanwhile
what actually governs an employee comes from the merged timeline in
`attendance.services_salary_cycle`. Two things moved the timeline without
moving the field — adding a group default, and deleting a personal override
— so for some employees the popup displayed a day that no longer resolved.
Saving such an employee for an unrelated reason (a salary, a department)
then looked to the server like a deliberate cycle change, and wrote a dated
override effective *that day*, credited to whoever pressed Save, with no
note. For an Admin employee on a 21st→20th cycle that turned September into
a 41-day pay period.

The popup and the service are both fixed. This command cleans up the rows
the bug already wrote.

WHICH ROWS IT TOUCHES
----------------------
A row is treated as phantom only when all of these hold:

  1. no note (a hand-written change nearly always carries one);
  2. `effective_date` equals the date the row was created — the popup always
     dated these "today", whereas a deliberate change is normally dated to a
     period boundary, often backdated;
  3. it is that employee's most recent row, so removing it rewrites no
     history that a later entry already superseded;
  4. removing it CHANGES that employee's pay periods, and the day it changes
     them back to comes from their group or company default. That is the
     signature: the row contradicts the cycle the group says they are on,
     which is exactly what a stale displayed value does.

Rows failing (4) because they change nothing are reported as inert and left
alone by default (`--include-inert` removes them too): they state what was
already true, so they cost nothing, and they may well be deliberate.

Months already in a `PaidSalaryRecord` or `FrozenPayrollMonth` are never
touched — a locked month is what was actually paid.

Finally, with `--apply`, every active employee's legacy field is resynced to
what the timeline resolves, which is what stops the bug recurring for people
whose field has already drifted.

    python manage.py fix_phantom_pay_cycle_rows                   # dry run
    python manage.py fix_phantom_pay_cycle_rows --since 2026-09-01
    python manage.py fix_phantom_pay_cycle_rows --apply
"""
import datetime
import json

from django.core.management.base import BaseCommand
from django.db import transaction

MONTHS_AHEAD = 3


class Command(BaseCommand):
    help = ('Remove pay-cycle override rows written as a side effect of unrelated employee '
            'saves, and resync the legacy salary_cycle_start_day field. Dry-run by default.')

    def add_arguments(self, parser):
        parser.add_argument('--since', default='2026-09-01',
                            help='Only consider rows effective on or after this date (YYYY-MM-DD).')
        parser.add_argument('--apply', action='store_true',
                            help='Actually delete the rows and resync fields (default: dry run).')
        parser.add_argument('--include-inert', action='store_true',
                            help='Also delete phantom-shaped rows that change no pay period.')
        parser.add_argument('--backup', default='',
                            help='Write every considered row to this JSON file before deleting.')

    # ------------------------------------------------------------------ helpers

    def _row_report(self, row):
        """Classify one row: (person, kind, changes_periods, before, after, locked)."""
        from attendance.models import RemoteEmployee
        from attendance.services_salary_cycle import get_employee_pay_period
        from payroll.models import FrozenPayrollMonth, PaidSalaryRecord

        person = row.person
        kind = 'remote' if isinstance(person, RemoteEmployee) else 'inhouse'
        months = []
        ref = row.effective_date
        for i in range(MONTHS_AHEAD):
            y, m = ref.year, ref.month + i
            while m > 12:
                y, m = y + 1, m - 12
            months.append((y, m))

        person_filter = {'remote_employee': person} if kind == 'remote' else {'employee': person}
        locked = [
            (y, m) for (y, m) in months
            if PaidSalaryRecord.objects.filter(year=y, month=m, **person_filter).exists()
            or FrozenPayrollMonth.objects.filter(year=y, month=m).exists()
        ]

        after = {(y, m): get_employee_pay_period(person, y, m)[:3] for (y, m) in months}

        # What the periods would be without this row — computed by deleting it
        # inside a transaction that is always rolled back.
        before = {}
        try:
            with transaction.atomic():
                row_pk = row.pk
                type(row).objects.filter(pk=row_pk).delete()
                person.refresh_from_db()
                for (y, m) in months:
                    before[(y, m)] = get_employee_pay_period(person, y, m)[:3]
                raise _Rollback()
        except _Rollback:
            pass
        person.refresh_from_db()

        changes = any(before[k][:2] != after[k][:2] for k in months)
        return person, kind, changes, before, after, locked, months

    # --------------------------------------------------------------------- main

    def handle(self, *args, **options):
        from attendance.audit import log_audit
        from attendance.models import AuditLog, SalaryCycleHistory
        from attendance.services_salary_cycle import resync_legacy_cycle_fields

        since = datetime.date.fromisoformat(options['since'])
        apply_changes = options['apply']

        rows = list(SalaryCycleHistory.objects.filter(effective_date__gte=since)
                    .order_by('effective_date', 'id'))
        self.stdout.write(self.style.MIGRATE_HEADING(
            f'\n{len(rows)} pay-cycle override row(s) effective on/after {since}\n'))

        latest_pk_by_person = {}
        for row in rows:
            person = row.person
            key = (type(person).__name__, person.pk)
            if key not in latest_pk_by_person:
                newest = (SalaryCycleHistory.objects
                          .filter(**({'remote_employee': person} if key[0] == 'RemoteEmployee'
                                     else {'employee': person}))
                          .order_by('-effective_date', '-id').first())
                latest_pk_by_person[key] = newest.pk if newest else None

        phantom, inert, kept, dump = [], [], [], []
        for row in rows:
            person, kind, changes, before, after, locked, months = self._row_report(row)
            key = (type(person).__name__, person.pk)
            is_latest = latest_pk_by_person[key] == row.pk
            no_note = not (row.note or '').strip()
            dated_today = row.created_at.date() == row.effective_date

            dump.append({
                'id': row.pk, 'kind': kind, 'person_pk': person.pk, 'person_name': person.name,
                'cycle_start_day': row.cycle_start_day,
                'effective_date': row.effective_date.isoformat(), 'note': row.note,
                'created_by': row.created_by, 'created_at': row.created_at.isoformat(),
            })

            reasons = []
            if not no_note:
                reasons.append('has a note')
            if not dated_today:
                reasons.append('not dated on its creation date')
            if not is_latest:
                reasons.append('not the latest row for this employee')
            if locked:
                reasons.append('locked month(s): ' + ', '.join(f'{y}-{m:02d}' for y, m in locked))

            self.stdout.write(
                f'  id={row.pk} {person.name} ({kind}) day={row.cycle_start_day} '
                f'eff={row.effective_date} by={row.created_by or "?"}')
            for (y, m) in months:
                bs, be, bd = before[(y, m)]
                as_, ae, ad = after[(y, m)]
                flag = '' if (bs, be) == (as_, ae) else '   <-- would change back'
                self.stdout.write(f'      {y}-{m:02d}  now {as_}->{ae} ({ad}d)   '
                                  f'without row {bs}->{be} ({bd}d){flag}')

            if reasons:
                kept.append((row, person, '; '.join(reasons)))
                self.stdout.write(self.style.WARNING('      KEEP — ' + '; '.join(reasons)))
            elif changes:
                phantom.append((row, person))
                self.stdout.write(self.style.ERROR('      PHANTOM — contradicts the resolved cycle; '
                                                   'delete restores it'))
            else:
                inert.append((row, person))
                self.stdout.write('      INERT — changes no pay period'
                                  + (' (will delete: --include-inert)' if options['include_inert'] else ''))
            self.stdout.write('')

        targets = phantom + (inert if options['include_inert'] else [])

        self.stdout.write(self.style.MIGRATE_HEADING(
            f'{len(phantom)} phantom, {len(inert)} inert, {len(kept)} kept; '
            f'{len(targets)} row(s) selected for deletion'))

        if options['backup'] and dump:
            with open(options['backup'], 'w') as fh:
                json.dump(dump, fh, indent=2)
            self.stdout.write(f'backup of all {len(dump)} considered row(s) -> {options["backup"]}')

        if not apply_changes:
            self.stdout.write(self.style.WARNING(
                '\nDRY RUN — nothing written. Re-run with --apply to delete the selected rows '
                'and resync legacy fields.'))
            return

        with transaction.atomic():
            for row, person in targets:
                log_audit(
                    actor='cleanup:phantom-pay-cycle-rows', action=AuditLog.ACTION_DELETE, instance=row,
                    note=('removed pay-cycle override day=%s effective %s — written as a side effect of '
                          'an unrelated employee save (the edit popup resubmitted a stale displayed '
                          'value), not a requested cycle change'
                          % (row.cycle_start_day, row.effective_date)))
                row.delete()
                self.stdout.write(self.style.SUCCESS(f'  deleted id={row.pk} {person.name} '
                                                     f'eff={row.effective_date}'))

            changed = resync_legacy_cycle_fields()

        self.stdout.write(self.style.SUCCESS(
            f'\nDone: {len(targets)} row(s) deleted, legacy cycle field resynced on {changed} employee(s).'))


class _Rollback(Exception):
    """Internal: forces rollback of the what-if transaction."""
