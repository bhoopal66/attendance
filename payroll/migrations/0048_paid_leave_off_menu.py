"""Take `paid_leave` off the Add Deduction / Addition menu (bhoopal, 6 Dec 2026).

A paid leave day is given in one of two approved ways: a Paid Leave mark on
the attendance calendar (approved by a super admin) or annual leave on the
Annual Leave page (also approved). A hand-typed "Paid Leave" addition on the
Deductions tab was a third way to pay the same day, with no approval.

DOES NOT TOUCH DeductionEntry, as 0042/0044 did not: entries already recorded
as `paid_leave` keep their category, amount and place in every payroll month.
Only the registry row changes. Reversible here and from the Deduction Types
page (`allow_manual_entry` is a checkbox there).
"""

from django.db import migrations


CODE = 'paid_leave'


def off_menu(apps, schema_editor):
    DeductionType = apps.get_model('payroll', 'DeductionType')
    DeductionType.objects.using(schema_editor.connection.alias).filter(
        code=CODE).update(allow_manual_entry=False)


def on_menu(apps, schema_editor):
    DeductionType = apps.get_model('payroll', 'DeductionType')
    DeductionType.objects.using(schema_editor.connection.alias).filter(
        code=CODE).update(allow_manual_entry=True)


class Migration(migrations.Migration):

    dependencies = [
        ('payroll', '0047_target_plan_bank_rules'),
    ]

    operations = [
        migrations.RunPython(off_menu, on_menu),
    ]
