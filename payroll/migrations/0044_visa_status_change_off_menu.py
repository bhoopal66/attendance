"""Take `visa_status_change` off the Add Deduction / Addition menu.

DELIBERATELY DOES NOT TOUCH DeductionEntry, exactly as 0042 did not.
The 7 entries already recorded under `visa_status_change` keep their category,
their amount, their label and their place in every payroll month, past and
future. Only the registry row changes.

DIFFERENT REASON FROM 0042 - worth knowing when reading an entry.
The three types 0042 removed are all written by something else: payroll derives
leave and late from attendance, the Paid Holidays page writes paid_holiday.
Nothing writes `visa_status_change`. Taking it off the menu means a visa cost
is no longer recorded as a lump deduction at all - it is raised on the Loans
page under purpose "Visa Cost", which gives it a repayment schedule and a
`Recoverable` row instead. That is the operator's decision; this migration only
carries it out.

Reversible, and reversible from the UI too: `allow_manual_entry` is a checkbox
on the Deduction Types page.
"""

from django.db import migrations


CODE = 'visa_status_change'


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
        ('payroll', '0043_deduction_category_label'),
    ]

    operations = [
        migrations.RunPython(off_menu, on_menu),
    ]
