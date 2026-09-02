"""
Reconcile `DeductionCarryover` rows against the payroll months they came from.

WHY THIS EXISTS
---------------
`payroll/views.py` maintains carryovers as a side effect of rendering the
dashboard, but only for employees not yet marked paid that month:

    if not is_frozen and key not in _paid_emp_keys:
        ...create or delete the carryover...

That guard covers the delete branch as well as the create branch, so the moment
a month is marked paid its carryover stops being maintained. A row booked from
figures that were later revised — as happened when this system's data was
migrated and re-stated from January onwards — freezes in place, and nothing in
the application will ever clean it up.

WHAT IT DOES
------------
For every carryover whose from-month has a `PaidSalaryRecord`, the locked
snapshot is the authority: it is what payroll actually computed and paid.

  * snapshot `carryover_out` matches      -> leave alone.
  * snapshot says 0 and the destination
    month never charged it                -> STALE. Deleted (with --apply),
                                             after writing the full row to
                                             AuditLog, which becomes the only
                                             remaining record of it.
  * snapshot disagrees but the amount WAS
    charged in the destination month      -> reported, never touched. Two
                                             locked records contradict each
                                             other and real money moved on one
                                             of them; that is a decision for a
                                             human, not a cleanup.

Carryovers on months that are NOT paid are deliberately left alone: the
dashboard still maintains those on every view, and deleting one that is still
warranted would silently under-charge the following month. They re-derive
themselves once the stale row upstream of them is gone and their month is
next viewed.

Dry-run by default, like the other backfills in this repo. Use --apply to
write, and re-run freely — it is idempotent.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from attendance.audit import log_audit
from attendance.models import AuditLog

from payroll.models import DeductionCarryover, PaidSalaryRecord


class Command(BaseCommand):
    help = 'Reconcile DeductionCarryover rows against the locked payroll snapshot of their from-month.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write the changes. Without it, nothing is modified.')
        parser.add_argument('--actor', default='reconcile_carryovers',
                            help='Actor recorded on the AuditLog rows.')

    def handle(self, *args, **options):
        apply_changes = options['apply']
        actor = options['actor']

        snapshots = {}
        for rec in PaidSalaryRecord.objects.all():
            key = (('inhouse', rec.employee_id) if rec.employee_id
                   else ('remote', rec.remote_employee_id))
            snapshots[(key, rec.year, rec.month)] = rec.snapshot or {}

        agrees, stale, disputed, unpaid = [], [], [], []
        for co in (DeductionCarryover.objects
                   .select_related('employee', 'remote_employee')
                   .order_by('from_year', 'from_month')):
            key = (('inhouse', co.employee_id) if co.employee_id
                   else ('remote', co.remote_employee_id))
            person = co.employee or co.remote_employee
            amount = float(co.overflow_amount)
            snap = snapshots.get((key, co.from_year, co.from_month))
            if snap is None:
                unpaid.append((co, person, amount, None))
                continue
            locked = snap.get('carryover_out')
            if locked is not None and abs(float(locked) - amount) < 0.01:
                agrees.append((co, person, amount, float(locked)))
                continue
            # The snapshot and the row disagree. Whether it matters depends
            # entirely on whether the destination month actually charged it.
            dest = snapshots.get((key, co.to_year, co.to_month))
            charged = (dest is not None
                       and abs(float(dest.get('carryover_in') or 0) - amount) < 0.01)
            bucket = disputed if charged else stale
            bucket.append((co, person, amount, None if locked is None else float(locked)))

        self._report('Reconciles with its snapshot — left alone', agrees)
        self._report('On a month payroll has not run — left to the dashboard', unpaid)
        self._report('CONTRADICTS its snapshot but WAS charged — needs a human', disputed,
                     detail=True)
        self._report('STALE: snapshot says nothing was carried, and it was never charged',
                     stale, detail=True)

        total = round(sum(a for _co, _p, a, _l in stale), 2)
        if not stale:
            self.stdout.write(self.style.SUCCESS('\nNothing to reconcile.'))
            return

        if not apply_changes:
            self.stdout.write(self.style.WARNING(
                f'\nDRY RUN — would delete {len(stale)} row(s) totalling {total:,.2f}. '
                'Re-run with --apply to write.'))
            return

        with transaction.atomic():
            for co, person, amount, locked in stale:
                # Audited BEFORE the delete: once the row is gone this entry is
                # the only surviving record that it ever existed.
                log_audit(
                    actor, AuditLog.ACTION_DELETE, co,
                    changes={
                        'overflow_amount': [f'{amount:.2f}', None],
                        'from_period': [f'{co.from_year}-{co.from_month:02d}', None],
                        'to_period': [f'{co.to_year}-{co.to_month:02d}', None],
                        'is_skipped': [co.is_skipped, None],
                        'applied_amount': [str(co.applied_amount), None],
                    },
                    note=(f'Stale carryover removed: {person} '
                          f'{co.from_year}-{co.from_month:02d} carried {amount:.2f}, but that '
                          f'month\'s locked payroll snapshot records carryover_out='
                          f'{0.0 if locked is None else locked:.2f} and '
                          f'{co.to_year}-{co.to_month:02d} never charged it.')[:255],
                )
                co.delete()

        self.stdout.write(self.style.SUCCESS(
            f'\nDeleted {len(stale)} stale carryover row(s), {total:,.2f} total. '
            'Each is recorded in AuditLog.'))

    def _report(self, title, rows, detail=False):
        total = round(sum(a for _co, _p, a, _l in rows), 2)
        self.stdout.write(f'\n{title}: {len(rows)} row(s), {total:,.2f}')
        if not detail:
            return
        for co, person, amount, locked in rows:
            locked_txt = 'no snapshot figure' if locked is None else f'snapshot says {locked:,.2f}'
            self.stdout.write(
                f'    {str(person)[:24]:24s} {co.from_year}-{co.from_month:02d} '
                f'-> {co.to_year}-{co.to_month:02d}  {amount:10,.2f}   ({locked_txt})')
