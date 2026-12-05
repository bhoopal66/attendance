"""Rearrange the categories offered when CREATING a deduction or addition.

DELIBERATELY DOES NOT TOUCH DeductionEntry.
Not one stored amount, category or note changes. Every existing entry keeps
the category it was recorded under, keeps its label everywhere it is displayed,
and keeps being deducted or added exactly as before. This migration edits the
*registry* rows that drive the Add Deduction / Addition menu and nothing else.

Four changes, all requested by the operator:

1. `leave_deduction` and `late_deduction` come off the menu
   (`allow_manual_entry = False`). Payroll already computes both from
   attendance, so a hand-typed entry deducts the same absence twice. Migration
   0029 seeded them ON and said in its own docstring that turning them off was
   the operator's decision rather than the migration's - this is that decision.

2. `paid_holiday` comes off the menu for the same reason: the Paid Holidays
   page writes those awards itself, at the same divisor payroll uses for
   absence, so a hand-typed one is a second award at an unrelated rate.
   `services_paid_holidays` creates its entries directly and checks only
   `is_active`, so it is unaffected by this flag.

3. `last_month_balance` is relabelled "Previous Month Balance". The CODE IS
   UNCHANGED - `last_month_balance` is what every historical entry carries and
   what payroll, the payslip and the snapshots refer to by name. Only the
   display name moves.

4. Every type now requires a note. 21 of the entries on record have no note at
   all and cannot be explained after the fact; this stops that continuing.
   Enforced in `add_deduction` (the form), not in the model, so the automated
   writers - loans, paid holidays - are not affected.

All four are ordinary values on the Deduction Types page. Anything here can be
changed back there without a migration.
"""

from django.db import migrations


#: Types to take off the Add Deduction / Addition menu. Payroll derives all
#: three itself; each is still deducted or added exactly as before.
OFF_MENU = ['leave_deduction', 'late_deduction', 'paid_holiday']

#: (code, old name, new name) - display label only, never the code.
RENAMES = [('last_month_balance', 'Last Month Balance', 'Previous Month Balance')]


def apply_menu(apps, schema_editor):
    DeductionType = apps.get_model('payroll', 'DeductionType')
    db = schema_editor.connection.alias

    DeductionType.objects.using(db).filter(code__in=OFF_MENU).update(
        allow_manual_entry=False)

    for code, _old, new in RENAMES:
        DeductionType.objects.using(db).filter(code=code).update(name=new)

    # Every type, including ones an operator added by hand: a note is now the
    # minimum for any entry somebody types in.
    DeductionType.objects.using(db).update(requires_note=True)


def revert_menu(apps, schema_editor):
    DeductionType = apps.get_model('payroll', 'DeductionType')
    db = schema_editor.connection.alias

    DeductionType.objects.using(db).filter(code__in=OFF_MENU).update(
        allow_manual_entry=True)

    for code, old, _new in RENAMES:
        DeductionType.objects.using(db).filter(code=code).update(name=old)

    DeductionType.objects.using(db).update(requires_note=False)


class Migration(migrations.Migration):

    dependencies = [
        ('payroll', '0041_alter_loan_purpose'),
    ]

    operations = [
        migrations.RunPython(apply_menu, revert_menu),
    ]
