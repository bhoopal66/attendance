"""
Shared writer for `SalaryStructure` rows created OUTSIDE the Employee 360°
Profile's own "Revise Salary" form.

WHY THIS EXISTS
----------------
Until now, `SalaryStructure` (current salary + revision history, which the
profile's Salary card and "original salary / when was it revised" both read)
was written from exactly one place: employee_profile.py's `_save_salary`,
fired only when someone used the profile's "Revise Salary" form. But
`Employee.salary` can also be edited directly from Employee Management (the
legacy grid — see ALLOWED_UPDATE_FIELDS in views/employee_management.py) and
from the one-time `backfill_salary_structure` command, and neither of those
wrote a SalaryStructure or EmploymentHistory row at all. Anyone whose salary
was only ever touched from Employee Management therefore had no "original
salary", no "current salary", and no "when was it revised" anywhere on the
profile — the Salary card just said "No salary structure set yet" despite
Employee.salary being populated.

This is the one place both of those callers go through. Unlike the profile
form, neither caller knows a real basic/housing/transport/phone breakdown —
only a single gross figure — so the whole amount is booked as `basic` and the
revision reason says so explicitly, rather than splitting it by some assumed
ratio a reader might mistake for the real component breakdown.

Deliberately NOT used by `_save_salary` — that form collects a real
component breakdown from a human and should keep writing it directly.
"""

from datetime import date
from decimal import Decimal

from .audit import diff_fields, log_audit


def sync_salary_from_field_edit(emp, actor, reason='Updated via Employee Management',
                                 effective_from=None):
    """Create a new approved SalaryStructure if emp.salary/currency actually
    changed from the current approved revision (or from nothing, if there is
    no revision yet).

    No-ops — returns None — when there is nothing new to record, so calling
    this after every Employee Management save never manufactures a phantom
    revision when salary itself wasn't touched.
    """
    from .models import AuditLog, EmploymentHistory, SalaryStructure

    if not emp.salary:
        return None

    current = emp.salary_structures.filter(status='approved').order_by(
        '-effective_from', '-created_at').first()
    new_gross = Decimal(emp.salary)
    new_currency = emp.currency or 'AED'

    if current is not None and current.gross == new_gross and current.currency == new_currency:
        return None

    prev_display = f'{current.currency} {current.gross}' if current is not None else None

    emp.salary_structures.filter(status='approved').update(status='superseded')
    new_structure = SalaryStructure.objects.create(
        employee=emp,
        effective_from=effective_from or date.today(),
        basic=new_gross, housing=0, transport=0, phone=0, other_allowance=0,
        # The whole point of this flag: say in a field, not just in prose,
        # that `basic` here is the gross with nowhere else to go. Without it
        # Art. 29 leave encashment and every percentage-of-basic ceiling read
        # this row as a stated basic wage and compute on the full gross. See
        # SalaryStructure.components_estimated.
        components_estimated=True,
        currency=new_currency,
        revision_reason=(f'{reason} — booked entirely as basic; component '
                          f'breakdown is not captured by this screen.'),
        status='approved',
        created_by=actor,
    )

    try:
        log_audit(
            actor=actor, action=AuditLog.ACTION_CREATE, instance=new_structure,
            changes=diff_fields({'salary': prev_display},
                                 {'salary': f'{new_currency} {new_gross}'}),
            note=f'Salary revision for {emp.name} ({emp.person_id}) — {reason}',
        )
    except Exception:
        pass

    EmploymentHistory.objects.create(
        employee=emp, change_type='salary', effective_date=date.today(),
        previous_value=prev_display, new_value=f'{new_currency} {new_gross}',
        reason=reason, changed_by=actor,
    )
    return new_structure
