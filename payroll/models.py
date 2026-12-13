"""
Payroll models for salary adjustments, DSA bank submissions, and deduction tracking.
"""

import re
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from attendance.models import Employee


PAYMENT_METHOD_CHOICES = [
    ('wps', 'WPS'),
    ('bank_transfer', 'Bank Transfer'),
    ('cash', 'Cash'),
    # Not directly selectable — derived automatically when an employee's
    # disbursement is split across more than one of the methods above.
    ('mixed', 'Multiple Methods'),
]

# Deduction categories that the Phase E6 detailed table groups under a single
# "Other" column. Kept here next to the category list itself so the two can
# never drift apart: every category must appear in exactly one displayed column,
# or the itemized columns stop reconciling to the Deductions total.
OTHER_DEDUCTION_CATEGORIES = ['visa_status_change', 'clawback', 'other_deduction']

DEDUCTION_CATEGORY_CHOICES = [
    # Deductions
    ('advance', 'Advance'),
    ('visa_status_change', 'Visa Status Change'),
    ('clawback', 'Clawback'),
    ('leave_deduction', 'Leave Deduction'),
    ('late_deduction', 'Late Deduction'),
    ('other_deduction', 'Other Deduction'),
    # Additions
    ('last_month_balance', 'Previous Month Balance'),
    ('paid_leave', 'Paid Leave'),
    ('other_addition', 'Others'),
]

#: Ordered fallbacks used when the DeductionType table is unavailable.
#: Order matters - it drives column order and the order of summation.
_DEDUCTION_CATS_ORDERED = [
    'advance', 'visa_status_change', 'clawback', 'leave_deduction',
    'late_deduction', 'other_deduction',
]
_ADDITION_CATS_ORDERED = ['last_month_balance', 'paid_leave', 'other_addition']

_DEDUCTION_CATS = {
    'advance', 'visa_status_change', 'clawback', 'leave_deduction',
    'late_deduction', 'other_deduction',
}

#: Categories that are NOT offered on the Add Deduction form. Two different
#: reasons sit in here, and the distinction matters when reading an entry:
#:
#:   leave_deduction / late_deduction - payroll computes these from attendance,
#:       so a hand-typed one deducts the same absence a second time.
#:   visa_status_change - nothing computes it; it is simply not recorded this
#:       way any more. A visa cost is raised on the Loans page (purpose "Visa
#:       Cost"), which gives it a schedule and a Recoverable rather than a
#:       lump entry.
#:
#: This is the fallback mirror of DeductionType.allow_manual_entry=False; the
#: master table is authoritative once seeded, and an operator can re-enable any
#: of them on the Deduction Types page.
NON_MANUAL_CATEGORIES = {'leave_deduction', 'late_deduction', 'visa_status_change'}


# ---------------------------------------------------------------------------
# Phase 2 - Deduction Master lookup helpers
# ---------------------------------------------------------------------------
# The three constants above stay exactly as they are. They are the FALLBACK,
# and they are what every existing `from .models import ...` still gets, so
# nothing breaks if this module is imported before the DeductionType table
# exists (fresh database, or `migrate` mid-flight).
#
# Callers that want the *configurable* list call the functions below instead.
# Each one reads the DeductionType table and falls back to the constant if the
# table is missing or empty. That fallback is what makes this phase safe: with
# an unseeded table, every function returns precisely today's behaviour.
#
# CACHING - read this before changing it.
# `DeductionEntry.entry_type` is evaluated once per entry inside payroll loops,
# so a query per call is not acceptable. The map is cached in-process with a
# short TTL and is invalidated immediately in the worker that saves a type.
# Under multiple gunicorn workers a *sibling* worker can therefore serve a
# stale map for up to _TYPE_CACHE_TTL seconds after a type is added or edited.
# The practical effect is limited to a brand-new custom type briefly rendering
# with the wrong deduction/addition styling; no stored amount is affected, and
# the nine system types never change. Lowering the TTL costs queries; removing
# the cache costs a query per deduction entry per page render.

import time as _time

_TYPE_CACHE_TTL = 30.0
_type_cache = {'at': 0.0, 'rows': None}

# Field order of the cached tuples. Kept as one constant so the several
# unpackings below cannot drift out of step with the query.
_TYPE_FIELDS = ('code', 'name', 'entry_type', 'is_active',
                'allow_manual_entry', 'rolls_up_to_other', 'colour')


def _deduction_type_rows(force=False):
    """All DeductionType rows as plain tuples, cached. Never raises."""
    now = _time.monotonic()
    if not force and _type_cache['rows'] is not None and now - _type_cache['at'] < _TYPE_CACHE_TTL:
        return _type_cache['rows']
    try:
        rows = list(
            DeductionType.objects.order_by('sort_order', 'name')
            .values_list(*_TYPE_FIELDS)
        )
    except Exception:
        # Table not created yet (initial migrate), or the database is
        # unavailable. Callers fall back to the module constants.
        return []
    _type_cache['rows'] = rows
    _type_cache['at'] = now
    return rows


def invalidate_deduction_type_cache():
    """Drop the cached type map in this worker. Called from DeductionType.save()."""
    _type_cache['rows'] = None
    _type_cache['at'] = 0.0


def _fallback_rows():
    """The nine hard-coded categories shaped like DeductionType rows."""
    return [
        (code, label,
         'deduction' if code in _DEDUCTION_CATS else 'addition',
         True,
         code not in NON_MANUAL_CATEGORIES,  # allow_manual_entry
         code in OTHER_DEDUCTION_CATEGORIES,
         '')
        for code, label in DEDUCTION_CATEGORY_CHOICES
    ]


def deduction_category_choices(include_inactive=False):
    """(code, label) for every configured type - the configurable replacement
    for DEDUCTION_CATEGORY_CHOICES. Falls back to the constant when unseeded."""
    rows = _deduction_type_rows() or _fallback_rows()
    return [(c, n) for c, n, _t, active, _m, _r, _col in rows
            if include_inactive or active]


def manual_deduction_choices():
    """Types a user may pick by hand.

    A type with allow_manual_entry off is excluded. That flag is meant for
    attendance-derived types (leave, late) which payroll computes itself, where
    a manual entry deducts the same absence twice - but it ships ON for all
    nine seeded types so that this phase changes nothing, and is the operator's
    to turn off.
    """
    rows = _deduction_type_rows() or _fallback_rows()
    return [(c, n) for c, n, _t, active, manual, _r, _col in rows
            if active and manual]


def deduction_type_groups(manual_only=True):
    """[(group_label, [(code, label), ...]), ...] for grouped <select> menus."""
    rows = _deduction_type_rows() or _fallback_rows()
    ded, add = [], []
    for code, name, etype, active, manual, _r, _col in rows:
        if not active or (manual_only and not manual):
            continue
        (ded if etype == 'deduction' else add).append((code, name))
    out = []
    if ded:
        out.append(('Deductions', ded))
    if add:
        out.append(('Additions', add))
    return out


def deduction_codes():
    """Set of codes that reduce net pay - the configurable _DEDUCTION_CATS."""
    rows = _deduction_type_rows()
    if not rows:
        return set(_DEDUCTION_CATS)
    return {c for c, _n, t, _a, _m, _r, _col in rows if t == 'deduction'}


def valid_deduction_codes():
    """Every acceptable value for DeductionEntry.category, active or not.

    Deliberately includes inactive types: deactivating a type must stop new
    entries being created - which the form does - but must not invalidate the
    historical entries that already carry that code.
    """
    rows = _deduction_type_rows() or _fallback_rows()
    return {c for c, _n, _t, _a, _m, _r, _col in rows}


def other_rollup_codes():
    """Codes the dashboard shows inside the single "Other" deductions column.

    The configurable replacement for OTHER_DEDUCTION_CATEGORIES. Every
    deduction code must appear in exactly one displayed column or the itemized
    columns stop summing to the Deductions total, which is why any type without
    a column of its own is forced into this one - see DeductionType.save().

    Call this ONCE per view and reuse the result; it is consulted per employee.
    """
    rows = _deduction_type_rows()
    if not rows:
        return list(OTHER_DEDUCTION_CATEGORIES)
    return [c for c, _n, t, _a, _m, rollup, _col in rows
            if t == 'deduction' and rollup]


def deduction_column_codes():
    """Ordered deduction codes for the dashboard's per-category aggregation.

    THIS EXISTS BECAUSE A HARD-CODED LIST CRASHED PRODUCTION.
    The dashboard built its per-employee totals as
    `cat = {c: 0.0 for c in _ALL_CATS}` over a fixed nine-item list, then did
    `cat[entry.category] += ...`. The moment a real entry carried a code added
    from the Deduction Types page - which Phase 2 exists to allow - that line
    raised KeyError and the whole payroll month returned 500.

    Two lessons, both encoded here: the aggregation must come from the same
    source as the menu, and the accumulation must never index a dict it does
    not own. Callers use `cat.get(code, 0.0)` and tolerate unknown codes.
    """
    rows = _deduction_type_rows()
    if not rows:
        return list(_DEDUCTION_CATS_ORDERED)
    return [c for c, _n, t, _a, _m, _r, _col in rows if t == 'deduction']


def addition_column_codes():
    """Ordered addition codes. Same reasoning as deduction_column_codes()."""
    rows = _deduction_type_rows()
    if not rows:
        return list(_ADDITION_CATS_ORDERED)
    return [c for c, _n, t, _a, _m, _r, _col in rows if t == 'addition']


def deduction_type_meta():
    """[(code, name, entry_type), ...] for every type, active or not.

    Includes inactive types deliberately: a paid snapshot can carry a category
    whose type was deactivated afterwards, and that amount still needs a label.
    """
    rows = _deduction_type_rows() or _fallback_rows()
    return [(c, n, t) for c, n, t, _a, _m, _r, _col in rows]


def deduction_type_colours():
    """{code: hex colour} for badge styling. Empty when unseeded."""
    return {c: (col or '#64748b')
            for c, _n, _t, _a, _m, _r, col in _deduction_type_rows()}


class PayrollAdjustment(models.Model):
    """
    Monthly adjustments (incentives/reductions) for employee payroll.
    Each adjustment is per-employee, per-month with a reason.
    Supports both in-house (Employee) and remote (RemoteEmployee) employees.
    """
    ADJUSTMENT_TYPES = [
        ('incentive', 'Incentive'),
        ('reduction', 'Reduction'),
    ]

    employee = models.ForeignKey(
        Employee,
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='payroll_adjustments'
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='payroll_adjustments'
    )
    year = models.IntegerField()
    month = models.IntegerField(help_text="1-12")
    adjustment_type = models.CharField(max_length=20, choices=ADJUSTMENT_TYPES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.TextField(help_text="Reason for the adjustment")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['employee', 'year', 'month']),
            models.Index(fields=['remote_employee', 'year', 'month']),
        ]

    def __str__(self):
        emp = self.employee or self.remote_employee
        sign = '+' if self.adjustment_type == 'incentive' else '-'
        return f"{emp.name} {self.year}/{self.month}: {sign}{self.amount}"

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError(
                "An adjustment must be linked to either an in-house employee or a remote employee, not both."
            )
        if not self.employee and not self.remote_employee:
            raise ValidationError("An adjustment must be linked to an employee.")


class Bank(models.Model):
    """
    A bank that DSA agents submit accounts to.
    Each bank has a per-account commission charge in AED (for UAE employees)
    and optionally in INR (for Indian employees) and NPR (for Nepalese employees).
    """
    name = models.CharField(max_length=100, unique=True)
    per_account_charge = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Commission per account submission (AED)"
    )
    inr_per_account_charge = models.DecimalField(
        max_digits=10, decimal_places=2,
        null=True, blank=True,
        help_text="Commission per account submission (INR) — for Indian employees. Leave blank if not applicable."
    )
    npr_per_account_charge = models.DecimalField(
        max_digits=10, decimal_places=2,
        null=True, blank=True,
        help_text="Commission per account submission (NPR) — for Nepalese employees. Leave blank if not applicable."
    )
    # Phase 10 — revenue earned by the company per funded account at this bank
    revenue_per_account = models.DecimalField(
        max_digits=10, decimal_places=2,
        null=True, blank=True,
        help_text="Revenue earned by the company per account submitted to this bank (AED). "
                  "Used for performance & profitability reporting. Leave blank if not tracked.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def charge_for_currency(self, currency):
        """Return the appropriate per-account charge based on employee currency."""
        if currency == 'INR' and self.inr_per_account_charge:
            return self.inr_per_account_charge
        if currency == 'NPR' and self.npr_per_account_charge:
            return self.npr_per_account_charge
        return self.per_account_charge

    def __str__(self):
        inr_part = f" / INR {self.inr_per_account_charge}/account" if self.inr_per_account_charge else ""
        npr_part = f" / NPR {self.npr_per_account_charge}/account" if self.npr_per_account_charge else ""
        return f"{self.name} (AED {self.per_account_charge}/account{inr_part}{npr_part})"


class BankSubmission(models.Model):
    """
    Monthly account submission count for a DSA agent at a specific bank.
    Commission = submission_count × bank.per_account_charge
    """
    employee = models.ForeignKey(
        'attendance.Employee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='bank_submissions'
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='bank_submissions'
    )
    bank = models.ForeignKey(Bank, on_delete=models.CASCADE, related_name='submissions')
    year = models.IntegerField()
    month = models.IntegerField(help_text="1-12")
    submission_count = models.PositiveIntegerField(default=0)
    # Accounts the bank APPROVED this month (bhoopal, 6 Dec 2026). Separate
    # from submissions: the new-joiner target rule
    # (services_target_ramp.py) counts approvals, not submissions, from
    # TARGET_RAMP_START on. An approval can come from an earlier month's
    # submission, so it is never capped at submission_count.
    approved_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['bank__name']
        indexes = [
            models.Index(fields=['employee', 'year', 'month']),
            models.Index(fields=['remote_employee', 'year', 'month']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'bank', 'year', 'month'],
                condition=models.Q(employee__isnull=False),
                name='unique_inhouse_bank_month',
            ),
            models.UniqueConstraint(
                fields=['remote_employee', 'bank', 'year', 'month'],
                condition=models.Q(remote_employee__isnull=False),
                name='unique_remote_bank_month',
            ),
        ]

    @property
    def commission(self):
        return self.submission_count * self.bank.per_account_charge

    def __str__(self):
        emp = self.employee or self.remote_employee
        return f"{emp.name} — {self.bank.name} {self.year}/{self.month}: {self.submission_count} submissions"

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError("A submission must be linked to either an in-house or remote employee, not both.")
        if not self.employee and not self.remote_employee:
            raise ValidationError("A submission must be linked to an employee.")



class BankSubmissionChangeRequest(models.Model):
    """A change to an already-saved bank count, waiting for approval
    (bhoopal, 6 Dec 2026: "any user can upload but if there edit super admin
    or admin to approve").

    A first count for an employee/bank/month is saved at once, whether typed
    in the bank pop-up or uploaded from Excel. Changing a count that is
    already saved, by anyone who may not approve (attendance.views.utils.
    can_approve), is held here and changes nothing until approved. Approval
    writes the requested figures through the same upsert as a direct save.
    """
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_SUPERSEDED = 'superseded'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'), (STATUS_APPROVED, 'Approved'),
        (STATUS_REJECTED, 'Rejected'), (STATUS_SUPERSEDED, 'Superseded'),
    ]
    SOURCE_CHOICES = [('popup', 'Bank pop-up'), ('upload', 'Excel upload')]

    employee = models.ForeignKey('attendance.Employee', on_delete=models.CASCADE, null=True, blank=True,
                                 related_name='bank_change_requests')
    remote_employee = models.ForeignKey('attendance.RemoteEmployee', on_delete=models.CASCADE, null=True,
                                        blank=True, related_name='bank_change_requests')
    bank = models.ForeignKey(Bank, on_delete=models.CASCADE, related_name='change_requests')
    year = models.IntegerField()
    month = models.IntegerField()
    old_submission_count = models.PositiveIntegerField(default=0)
    old_approved_count = models.PositiveIntegerField(default=0)
    new_submission_count = models.PositiveIntegerField(default=0)
    new_approved_count = models.PositiveIntegerField(null=True, blank=True,
                                                     help_text='Blank = keep the stored approvals')
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    requested_by = models.CharField(max_length=150)
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-requested_at']

    def clean(self):
        if bool(self.employee_id) == bool(self.remote_employee_id):
            raise ValidationError('Set exactly one of employee / remote_employee.')

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def is_inhouse(self):
        return self.employee_id is not None

    @property
    def fk_kwargs(self):
        return {'employee': self.employee} if self.is_inhouse else {'remote_employee': self.remote_employee}

    def __str__(self):
        return (f"{self.person.name} {self.bank.name} {self.year}/{self.month}: "
                f"{self.old_submission_count} -> {self.new_submission_count} ({self.status})")

class ConfirmedDeductionManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(status='confirmed')


class DeductionEntry(models.Model):
    """
    Tracks deductions and additions per employee, with optional split over multiple months.
    Categories:
      Deductions — advance, visa_cost, clawback, leave_deduction, late_deduction,
                   closed_account, other_deduction
      Additions  — last_month_balance, paid_leave, gratuity
    If split_months > 1, the total_amount is divided equally across that many consecutive
    months starting from start_year/start_month.
    """
    employee = models.ForeignKey(
        'attendance.Employee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='deduction_entries',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='deduction_entries',
    )
    category = models.CharField(max_length=30, choices=DEDUCTION_CATEGORY_CHOICES)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(
        max_length=3, choices=Employee.CURRENCY_CHOICES, default='AED',
        help_text="Currency total_amount is recorded in. Set from the employee's "
                   "currency at creation; if the employee's currency later changes, "
                   "still-outstanding entries are converted and re-tagged, but entries "
                   "already fully recovered keep the currency they were recovered in.",
    )
    split_months = models.PositiveIntegerField(default=1, help_text="Spread deduction over N months")
    start_year = models.IntegerField()
    start_month = models.IntegerField(help_text="1-12")
    note = models.TextField(blank=True)
    recoverable = models.ForeignKey(
        'attendance.Recoverable',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='deduction_entries',
        help_text='Link this deduction to a Recoverable sub-ledger row (optional). '
                  'Phase 9 will use this to auto-update amount_recovered.',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # Phase 6 (bhoopal, 12 Dec 2026): an entry typed in by hand counts in pay
    # only once HR has checked and confirmed it; the person who entered it
    # can't confirm it. Entries written by the app's own modules (loans, paid
    # holidays, contests, carried balances) are created confirmed.
    STATUS_PENDING = 'pending'
    STATUS_CONFIRMED = 'confirmed'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [(STATUS_PENDING, 'Awaiting HR check'), (STATUS_CONFIRMED, 'Confirmed'),
                      (STATUS_REJECTED, 'Rejected')]
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_CONFIRMED,
                              db_index=True)
    created_by = models.CharField(max_length=150, blank=True)
    confirmed_by = models.CharField(max_length=150, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    rejected_reason = models.CharField(max_length=255, blank=True)

    # `all_objects` first, so it is the default manager (admin, related sets,
    # the confirmation page). `objects` is what every payroll calculation
    # reads, and it sees confirmed entries only.
    all_objects = models.Manager()
    objects = ConfirmedDeductionManager()

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['employee', 'start_year', 'start_month']),
            models.Index(fields=['remote_employee', 'start_year', 'start_month']),
        ]

    @property
    def entry_type(self):
        # Table-backed via deduction_codes(), which falls back to the static
        # _DEDUCTION_CATS set when the master table is empty - so an unseeded
        # database behaves exactly as it did before Phase 2.
        return 'deduction' if self.category in deduction_codes() else 'addition'

    @property
    def installment_amount(self):
        """Per-month amount (total ÷ split_months, rounded to 2dp)."""
        if self.split_months <= 1:
            return self.total_amount
        from decimal import ROUND_HALF_UP
        return (self.total_amount / Decimal(self.split_months)).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )

    def amount_at(self, month_idx):
        """This entry's amount in one month (month_idx = year*12 + month-1).

        Every month takes installment_amount except the last, which takes
        what is left, so the months always add up to total_amount exactly
        (1000 over 3 = 333.33 + 333.33 + 333.34, not 999.99). Zero outside
        the split range.
        """
        start = self.start_year * 12 + (self.start_month - 1)
        n = max(1, self.split_months)
        if not (start <= month_idx < start + n):
            return Decimal('0')
        if n == 1:
            return self.total_amount
        if month_idx == start + n - 1:
            return self.total_amount - self.installment_amount * (n - 1)
        return self.installment_amount

    def amount_in(self, year, month):
        return self.amount_at(year * 12 + (month - 1))

    def end_month_year(self):
        """Returns (year, month) of the last installment month."""
        end_idx = self.start_year * 12 + (self.start_month - 1) + self.split_months - 1
        y, m = divmod(end_idx, 12)
        return y, m + 1

    def is_active_in(self, year, month):
        """True if this entry contributes an installment in the given month."""
        start_idx = self.start_year * 12 + (self.start_month - 1)
        target_idx = year * 12 + (month - 1)
        return start_idx <= target_idx < start_idx + self.split_months

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError("A deduction must be linked to either an in-house or remote employee, not both.")
        if not self.employee and not self.remote_employee:
            raise ValidationError("A deduction must be linked to an employee.")
        if self.split_months < 1:
            raise ValidationError("Split months must be at least 1.")

    def __str__(self):
        emp = self.employee or self.remote_employee
        return f"{emp.name} — {self.get_category_display()} {self.start_year}/{self.start_month}: {self.total_amount}"


class DeductionCarryover(models.Model):
    """
    When an employee's final salary would go negative, the overflow is capped
    at zero and carried into the following month as an additional deduction.
    """
    employee = models.ForeignKey(
        'attendance.Employee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='deduction_carryovers',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='deduction_carryovers',
    )
    from_year = models.IntegerField()
    from_month = models.IntegerField()
    to_year = models.IntegerField()
    to_month = models.IntegerField()
    currency = models.CharField(
        max_length=3, choices=Employee.CURRENCY_CHOICES, default='AED',
        help_text="Currency overflow_amount/applied_amount are recorded in. Set "
                   "from the employee's currency when the carryover is created; "
                   "still-open carryovers are converted and re-tagged if the "
                   "employee's currency later changes, but already-cleared ones "
                   "keep the currency they were recovered in.",
    )
    overflow_amount = models.DecimalField(max_digits=10, decimal_places=2)
    applied_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0'))
    # Why it was carried (bhoopal, 13 Dec 2026): deductions took the month
    # below zero, or a UAE employee was paid the MOHRE salary although they
    # earned less, and the difference is recovered from later months.
    KIND_NEGATIVE = 'negative'
    KIND_MOHRE_FLOOR = 'mohre_floor'
    KIND_CHOICES = [(KIND_NEGATIVE, 'Deductions above pay'),
                    (KIND_MOHRE_FLOOR, 'MOHRE salary paid above earnings')]
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default=KIND_NEGATIVE)
    is_skipped = models.BooleanField(default=False, help_text="Admin waived this month's carried-over deduction; it is excluded from live totals.")
    skipped_at = models.DateTimeField(null=True, blank=True)
    skipped_by = models.CharField(max_length=150, blank=True)
    skip_reason = models.CharField(max_length=255, blank=True)
    # Phase 6: a waiver is requested by one person and confirmed by HR.
    waiver_requested_by = models.CharField(max_length=150, blank=True)
    waiver_requested_at = models.DateTimeField(null=True, blank=True)
    waiver_request_reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'from_year', 'from_month'],
                condition=models.Q(employee__isnull=False),
                name='unique_inhouse_carryover_month',
            ),
            models.UniqueConstraint(
                fields=['remote_employee', 'from_year', 'from_month'],
                condition=models.Q(remote_employee__isnull=False),
                name='unique_remote_carryover_month',
            ),
        ]

    def __str__(self):
        emp = self.employee or self.remote_employee
        return f"{emp.name} overflow {self.from_month}/{self.from_year} → {self.to_month}/{self.to_year}: {self.overflow_amount}"


class PayrollNote(models.Model):
    """
    Phase C — free-text, timestamped note attached to an employee, shown in
    the per-employee Notes & Timeline modal on the payroll dashboard
    alongside the auto-generated deduction/payment/carryover history.

    Manually created only (via the "+ Add Note" box); never edited or
    deleted through the UI — an append-only comment log.
    """
    employee = models.ForeignKey(
        'attendance.Employee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='payroll_notes',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='payroll_notes',
    )
    text = models.TextField()
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['employee', '-created_at'], name='payroll_pay_employe_a1f2c3_idx'),
            models.Index(fields=['remote_employee', '-created_at'], name='payroll_pay_remote__b4d5e6_idx'),
        ]

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError("A note must be linked to either an in-house or remote employee, not both.")
        if not self.employee and not self.remote_employee:
            raise ValidationError("A note must be linked to an employee.")

    def __str__(self):
        emp = self.employee or self.remote_employee
        return f"{emp.name} note @ {self.created_at:%Y-%m-%d %H:%M}"


class ExchangeRate(models.Model):
    """
    Stores the exchange rate on the 10th of each month.
    Rate is expressed as: 1 AED = <rate> units of the foreign currency.
    E.g. for INR: rate=22.50 means 1 AED = 22.50 INR.
    To convert foreign currency to AED: amount / rate.
    """
    currency = models.CharField(max_length=3, help_text="Foreign currency code, e.g. INR")
    year = models.IntegerField()
    month = models.IntegerField(help_text="1-12")
    rate = models.DecimalField(max_digits=12, decimal_places=4, help_text="1 AED = this many units of the foreign currency")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('currency', 'year', 'month')
        ordering = ['-year', '-month']

    def __str__(self):
        return f"1 AED = {self.rate} {self.currency} ({self.month}/{self.year})"


class CommissionTierSettings(models.Model):
    """
    Tiered DSA commission rule for a foreign currency (e.g. INR, NPR).
    The first `threshold` bank-submission accounts (summed across all banks,
    in bank-name order) are paid at each bank's per-account rate for that
    currency; every account beyond the threshold is paid a flat `overflow_rate`
    instead. See Bank.charge_for_currency() for the per-bank rate lookup.
    """
    currency = models.CharField(max_length=3, unique=True, help_text="Foreign currency code, e.g. INR, NPR")
    threshold = models.PositiveIntegerField(
        default=4,
        help_text="Number of accounts (across all banks) paid at each bank's per-account rate before overflow applies"
    )
    overflow_rate = models.DecimalField(
        max_digits=12, decimal_places=2,
        help_text="Flat commission per account once the threshold is exceeded"
    )
    # Per case on variable pay (4 missed targets in a row, bhoopal 13 Dec
    # 2026). Blank: INR 3,000; NPR the same value converted at the month's
    # rates. These three figures are set on Business Rules > Sales targets
    # only, and a change waits for someone other than its maker
    # (services_commission.propose_tier / decide_tier).
    variable_rate = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pending_threshold = models.PositiveIntegerField(null=True, blank=True)
    pending_overflow_rate = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pending_variable_rate = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pending_reason = models.CharField(max_length=255, blank=True)
    pending_by = models.CharField(max_length=150, blank=True)
    pending_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def has_pending(self):
        return bool(self.pending_by)

    class Meta:
        verbose_name = "Commission Tier Setting"
        verbose_name_plural = "Commission Tier Settings"
        ordering = ['currency']

    def __str__(self):
        return f"{self.currency}: first {self.threshold} at bank rate, then {self.overflow_rate}/account"


class GeneratedDocument(models.Model):
    """
    Registry of every payslip and payment voucher generated by the system.
    Each record gets a stable unique ID (PS-XXXXX / PV-XXXXX) that can be
    used to search and re-print any document ever produced.
    """
    DOC_TYPES = [
        ('payslip', 'Payslip'),
        ('advance_voucher', 'Advance Payment Voucher'),
    ]
    doc_type = models.CharField(max_length=20, choices=DOC_TYPES)
    employee = models.ForeignKey(
        'attendance.Employee',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='generated_documents',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='generated_documents',
    )
    year = models.IntegerField()
    month = models.IntegerField(help_text="1–12")
    deduction_entry = models.ForeignKey(
        DeductionEntry,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='generated_vouchers',
        help_text="Populated for advance vouchers only",
    )
    generated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-generated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['doc_type', 'employee', 'year', 'month'],
                condition=models.Q(employee__isnull=False, deduction_entry__isnull=True),
                name='unique_payslip_inhouse',
            ),
            models.UniqueConstraint(
                fields=['doc_type', 'remote_employee', 'year', 'month'],
                condition=models.Q(remote_employee__isnull=False, deduction_entry__isnull=True),
                name='unique_payslip_remote',
            ),
            models.UniqueConstraint(
                fields=['deduction_entry', 'year', 'month'],
                condition=models.Q(deduction_entry__isnull=False),
                name='unique_voucher_entry_month',
            ),
        ]

    @property
    def ref(self):
        """Human-readable reference number, e.g. PS-00042 or PV-00017."""
        prefix = 'PV' if self.doc_type == 'advance_voucher' else 'PS'
        return f'{prefix}-{self.id:05d}'

    def __str__(self):
        emp = self.employee or self.remote_employee
        return f"{self.ref} — {emp.name if emp else '?'} {self.month}/{self.year}"


class FrozenPayrollMonth(models.Model):
    """
    Immutable snapshot of a fully-computed payroll month.
    Once a month is frozen, the dashboard serves from this snapshot instead of
    recalculating — so future changes to employee settings, bank rates, or
    attendance summaries don't alter historical payroll figures.
    """
    year = models.IntegerField()
    month = models.IntegerField(help_text="1-12")
    frozen_at = models.DateTimeField()
    frozen_by = models.CharField(max_length=150, blank=True, help_text="Username of the admin who froze this month")
    snapshot = models.JSONField(help_text="Full serialised payroll context for this month")

    class Meta:
        unique_together = [('year', 'month')]
        ordering = ['-year', '-month']

    def __str__(self):
        return f"Frozen payroll {self.month}/{self.year} (by {self.frozen_by})"


class PaidSalaryRecord(models.Model):
    """
    Per-employee immutable payroll snapshot once payment is confirmed.
    All values (attendance, deductions, commission, final salary) are locked
    at the moment of marking as paid and never recalculated, regardless of
    subsequent changes to attendance, employee settings, bank rates, or deductions.
    """
    employee = models.ForeignKey(
        'attendance.Employee', null=True, blank=True, on_delete=models.PROTECT,
        related_name='paid_salary_records',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee', null=True, blank=True, on_delete=models.PROTECT,
        related_name='paid_salary_records',
    )
    year = models.IntegerField()
    month = models.IntegerField(help_text="1-12")
    final_salary = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=10, default='AED')
    paid_at = models.DateTimeField()
    paid_by = models.CharField(max_length=150, blank=True)
    snapshot = models.JSONField(
        null=True, blank=True,
        help_text="Full payroll snapshot at time of payment: attendance, deductions, commission, bank submissions, final salary",
    )

    # ---- Phase E6: payment execution -------------------------------------
    # These record HOW the locked figure above was actually settled. They never
    # alter final_salary or snapshot — those remain the immutable computed
    # payroll. amount_paid is what left the business; final_salary is what was
    # owed. The two are equal for a full payment and differ for a partial one.
    amount_paid = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text=(
            "Amount actually disbursed. Equals final_salary for a full payment, "
            "less for a partial one. NULL only on rows created before partial "
            "payments existed — those are treated as paid in full."
        ),
    )
    payment_method = models.CharField(
        max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True,
        help_text=(
            "How the disbursement was made. 'bank_transfer' is labelled with the "
            "employee's visa provider at display time. Blank on legacy rows."
        ),
    )
    payment_date = models.DateField(
        null=True, blank=True,
        help_text=(
            "Value date of the disbursement. Distinct from paid_at, which is the "
            "timestamp the record was created in the system."
        ),
    )
    # bhoopal, 12 Dec 2026: an outstanding balance is added to the next open
    # month as a Previous Month Balance addition (services_balance_carry), and
    # recorded here so this month no longer counts it as owed.
    balance_carried = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal('0.00'),
        help_text="Part of the balance moved to a later month's pay as a Previous Month Balance.",
    )
    carried_to = models.CharField(
        max_length=7, blank=True,
        help_text="YYYY-MM of the month the balance was moved to; blank if none.",
    )
    # ---- Payment confirmation (bhoopal, 12 Dec 2026) -----------------------
    # Accounts records the payment; HR checks it against the bank statement
    # or WPS acknowledgement and confirms it. Until then it is "recorded"
    # (blue); confirmed is green; queried (HR found a problem) is red.
    payment_reference = models.CharField(
        max_length=100, blank=True,
        help_text='Bank transfer, WPS batch or cash receipt reference for this payment.')
    confirmed_by = models.CharField(max_length=150, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    query_reason = models.TextField(blank=True, help_text="HR's open query on this payment, if any.")
    queried_by = models.CharField(max_length=150, blank=True)
    queried_at = models.DateTimeField(null=True, blank=True)

    payment_splits = models.JSONField(
        null=True, blank=True,
        help_text=(
            "When the disbursement was split across more than one payment method, "
            "the itemized [{method, amount}, ...] breakdown; amounts sum to "
            "amount_paid. NULL when a single method covered the whole payment — "
            "payment_method/amount_paid alone are authoritative in that case."
        ),
    )

    class Meta:
        ordering = ['-year', '-month']

    def __str__(self):
        emp = self.employee or self.remote_employee
        return f"Paid {self.month}/{self.year} — {emp.name if emp else '?'} ({self.final_salary} {self.currency})"

    @property
    def effective_amount_paid(self):
        """What was actually disbursed, resolving legacy NULLs to a full payment.

        Rows created before Phase E6 carry no amount_paid but were only ever
        created by a full "Mark as Paid", so the full computed salary is the
        honest reading — not zero, which would misreport settled historical
        months as unpaid.
        """
        return self.final_salary if self.amount_paid is None else self.amount_paid

    @property
    def is_partial(self):
        """True when less than the full computed salary was disbursed."""
        return self.effective_amount_paid < self.final_salary

    STATE_RECORDED = 'recorded'
    STATE_CONFIRMED = 'confirmed'
    STATE_QUERIED = 'queried'

    @property
    def payment_state(self):
        """recorded (blue), confirmed (green) or queried (red)."""
        if self.confirmed_at:
            return self.STATE_CONFIRMED
        if self.query_reason:
            return self.STATE_QUERIED
        return self.STATE_RECORDED

    def clear_confirmation(self):
        """A changed payment must be checked again. Returns the fields cleared."""
        self.confirmed_by, self.confirmed_at = '', None
        self.query_reason, self.queried_by, self.queried_at = '', '', None
        return ['confirmed_by', 'confirmed_at', 'query_reason', 'queried_by', 'queried_at']

    @property
    def balance_due(self):
        """Outstanding amount still owed on this month's salary. Never negative —
        an overpayment is not a negative balance, it is a separate matter.
        A balance carried to a later month (balance_carried) is owed there,
        not here, so it is not counted twice."""
        return max(Decimal('0.00'),
                   self.final_salary - self.effective_amount_paid - (self.balance_carried or 0))

    @property
    def carried_label(self):
        """'Dec 2026' when this month's balance was carried, else ''."""
        if not self.carried_to:
            return ''
        import calendar as _cal
        y, m = self.carried_to.split('-')
        return f'{_cal.month_abbr[int(m)]} {y}'


# ============================================================
# Phase 9 — Payroll Lifecycle (PayrollRun status machine)
# ============================================================

class PayrollRun(models.Model):
    """
    One row per calendar month — tracks the lifecycle of that month's payroll
    from initial preparation through to final posting.

    Status machine (bhoopal, 12 Dec 2026):
        draft → review → checked → approved → paid → posted
    Accounts prepares and submits (draft → review), HR checks and confirms it
    to management (review → checked), a super admin approves (checked →
    approved). Accounts then records each payment and HR confirms it; once
    every payment is confirmed the month closes as paid. Nobody signs two of
    the prepare / check / approve steps of one month.

    'locked' is the old stage between approved and paid. It is kept so
    months already in it still read and move on to paid; nothing enters it.

    The existing FrozenPayrollMonth and PaidSalaryRecord tables are NOT replaced
    by this model; they remain the authoritative snapshot stores. PayrollRun is
    the lifecycle control layer that sits above them.

    Existing frozen / paid months are backfilled on first migration so history
    shows the correct stage immediately.
    """

    STATUS_DRAFT    = 'draft'
    STATUS_REVIEW   = 'review'
    STATUS_CHECKED  = 'checked'
    STATUS_APPROVED = 'approved'
    STATUS_LOCKED   = 'locked'
    STATUS_PAID     = 'paid'
    STATUS_POSTED   = 'posted'

    STATUS_CHOICES = [
        (STATUS_DRAFT,    'Draft'),
        (STATUS_REVIEW,   'Awaiting HR check'),
        (STATUS_CHECKED,  'Awaiting approval'),
        (STATUS_APPROVED, 'Approved, ready to pay'),
        (STATUS_LOCKED,   'Locked (old stage)'),
        (STATUS_PAID,     'Paid'),
        (STATUS_POSTED,   'Posted'),
    ]

    # The stages a month goes through now, in order. Used for the stepper.
    FLOW = [STATUS_DRAFT, STATUS_REVIEW, STATUS_CHECKED, STATUS_APPROVED,
            STATUS_PAID, STATUS_POSTED]

    # Legal forward-only transitions
    TRANSITIONS = {
        STATUS_DRAFT:    STATUS_REVIEW,
        STATUS_REVIEW:   STATUS_CHECKED,
        STATUS_CHECKED:  STATUS_APPROVED,
        STATUS_APPROVED: STATUS_PAID,
        STATUS_LOCKED:   STATUS_PAID,
        STATUS_PAID:     STATUS_POSTED,
    }

    # Human label for each forward action button
    TRANSITION_LABELS = {
        STATUS_DRAFT:    'Submit for HR check',
        STATUS_REVIEW:   'Confirm checked for approval',
        STATUS_CHECKED:  'Approve for payment',
        STATUS_APPROVED: 'Close month as paid',
        STATUS_LOCKED:   'Close month as paid',
        STATUS_PAID:     'Post to Finance',
    }

    year  = models.IntegerField()
    month = models.IntegerField(help_text='1–12')
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True,
    )

    # Stage audit trail — populated as each transition fires
    prepared_by  = models.CharField(max_length=150, blank=True)
    prepared_at  = models.DateTimeField(null=True, blank=True)
    # Before 12 Dec 2026 each step stamped the field of the step before it:
    # reviewed_by held the approver, approved_by whoever locked, locked_by
    # whoever marked paid, paid_by whoever posted. Kept for those old rows.
    reviewed_by  = models.CharField(max_length=150, blank=True)
    reviewed_at  = models.DateTimeField(null=True, blank=True)
    checked_by   = models.CharField(max_length=150, blank=True,
                                    help_text='HR user who checked the month and confirmed it for approval.')
    checked_at   = models.DateTimeField(null=True, blank=True)
    approved_by  = models.CharField(max_length=150, blank=True)
    approved_at  = models.DateTimeField(null=True, blank=True)
    locked_by    = models.CharField(max_length=150, blank=True)
    locked_at    = models.DateTimeField(null=True, blank=True)
    paid_at      = models.DateTimeField(null=True, blank=True)
    paid_by      = models.CharField(max_length=150, blank=True)
    posted_by    = models.CharField(max_length=150, blank=True)
    posted_at    = models.DateTimeField(null=True, blank=True)

    # ---- Re-run -----------------------------------------------------------
    # The lifecycle is otherwise forward-only. Re-opening deliberately breaks
    # that, so it counts itself: a month on its third run is a fact worth
    # seeing on the page rather than digging out of a log.
    reopened_count = models.PositiveIntegerField(
        default=0, help_text='How many times this month has been re-opened and re-run.')
    reopened_by = models.CharField(max_length=150, blank=True)
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopen_reason = models.TextField(
        blank=True,
        help_text='Why the month was last re-opened. Required — re-opening discards '
                  'the locked figures, and that needs an explanation attached to it.')

    # Sealed at approval (bhoopal, 12 Dec 2026, phase 2): each person's final
    # salary as approved, keyed 'inhouse:<id>' / 'remote:<id>'. Mark as Paid
    # refuses a figure that no longer matches. Cleared on send back / reopen.
    sealed_figures = models.JSONField(default=dict, blank=True)
    sealed_at = models.DateTimeField(null=True, blank=True)
    sealed_by = models.CharField(max_length=150, blank=True)

    notes = models.TextField(blank=True, help_text='Free-text notes visible to all payroll staff')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('year', 'month')]
        ordering = ['-year', '-month']
        verbose_name = 'Payroll Run'
        verbose_name_plural = 'Payroll Runs'

    def __str__(self):
        month_name = [
            '', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
            'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
        ][self.month]
        return f"Payroll Run {month_name} {self.year} [{self.get_status_display()}]"

    # ── Helpers ──────────────────────────────────────────────────────────────

    @classmethod
    def get_or_create_for_month(cls, year, month):
        """Return the PayrollRun for the given month, creating a Draft if absent."""
        obj, _ = cls.objects.get_or_create(year=year, month=month)
        return obj

    @property
    def next_status(self):
        """The status this run would move to on the next forward transition, or None."""
        return self.TRANSITIONS.get(self.status)

    @property
    def next_action_label(self):
        """Button label for the next forward transition, or None if fully posted."""
        return self.TRANSITION_LABELS.get(self.status)

    @property
    def is_editable(self):
        """Payroll figures may only be changed while the run is in Draft or Review.
        (Not yet enforced by the input screens: that is audit phase 2.)"""
        return self.status in (self.STATUS_DRAFT, self.STATUS_REVIEW)

    @property
    def is_locked_or_beyond(self):
        """True once the month is paid (or in the old Locked stage)."""
        return self.status in (self.STATUS_LOCKED, self.STATUS_PAID, self.STATUS_POSTED)

    @property
    def status_order(self):
        """Numeric position in the lifecycle (0 = draft … 5 = posted)."""
        if self.status == self.STATUS_LOCKED:      # old stage: between approved and paid
            return self.FLOW.index(self.STATUS_APPROVED)
        try:
            return self.FLOW.index(self.status)
        except ValueError:
            return 0

    def advance(self, user_username):
        """
        Move the run one step forward. Stamps the appropriate audit field.
        Returns (True, new_status) on success or (False, error_message) on failure.
        """
        from django.utils import timezone
        nxt = self.next_status
        if nxt is None:
            return False, 'This payroll run is already fully posted.'
        prev = self.status
        self.status = nxt
        now = timezone.now()
        # Stamp the field of the stage just reached.
        if nxt == self.STATUS_REVIEW:
            self.prepared_by, self.prepared_at = user_username, now
        elif nxt == self.STATUS_CHECKED:
            self.checked_by, self.checked_at = user_username, now
        elif nxt == self.STATUS_APPROVED:
            self.approved_by, self.approved_at = user_username, now
        elif nxt == self.STATUS_PAID:
            self.paid_by, self.paid_at = user_username, now
        elif nxt == self.STATUS_POSTED:
            self.posted_by, self.posted_at = user_username, now
        self.save()

        # Phase 13 — audit trail. Never let a logging failure block the
        # transition itself; log_audit() already swallows its own errors.
        try:
            from attendance.audit import log_audit
            from attendance.models import AuditLog
            log_audit(
                actor=user_username,
                action=AuditLog.ACTION_TRANSITION,
                instance=self,
                note=f'{prev} -> {nxt}',
            )
        except Exception:
            pass

        return True, nxt

    def send_back(self, user_username, reason):
        """Return the month to Draft for Accounts to correct, with a reason.

        From 'Awaiting HR check' (HR sends it back) or 'Awaiting approval'
        (Management sends it back). The prepare and check signatures are
        cleared, since the month will be prepared and checked again; the
        audit log keeps who signed before.
        """
        reason = (reason or '').strip()
        if not reason:
            return False, 'Give a reason for sending the month back.'
        if self.status not in (self.STATUS_REVIEW, self.STATUS_CHECKED):
            return False, 'Only a month awaiting HR check or approval can be sent back.'
        prev = self.status
        before = {'prepared_by': self.prepared_by, 'checked_by': self.checked_by}
        self.status = self.STATUS_DRAFT
        self.prepared_by, self.prepared_at = '', None
        self.checked_by, self.checked_at = '', None
        self.save()
        try:
            from attendance.audit import log_audit
            from attendance.models import AuditLog
            log_audit(actor=user_username, action=AuditLog.ACTION_TRANSITION, instance=self,
                      changes={'status': [prev, self.STATUS_DRAFT],
                               'prepared_by': [before['prepared_by'], ''],
                               'checked_by': [before['checked_by'], '']},
                      note=f'{prev} -> draft (sent back): {reason}'[:255])
        except Exception:
            pass
        return True, self.STATUS_DRAFT


class EmployeeTarget(models.Model):
    """
    Phase 10 — Monthly funded-accounts target for a DSA agent.

    One target per employee per month (in-house or remote, dual-FK pattern
    mirroring BankSubmission).  Achievement is derived at read time from
    BankSubmission counts for the same month — no duplicated data.
    """
    employee = models.ForeignKey(
        'attendance.Employee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='monthly_targets',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='monthly_targets',
    )
    year = models.IntegerField()
    month = models.IntegerField(help_text='1–12')
    target_accounts = models.PositiveIntegerField(
        default=0,
        help_text='Number of funded accounts targeted for the month.',
    )
    notes = models.CharField(max_length=255, blank=True)

    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.CharField(max_length=150, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-year', '-month']
        verbose_name = 'Employee Target'
        verbose_name_plural = 'Employee Targets'
        indexes = [
            models.Index(fields=['employee', 'year', 'month'],
                         name='pay__tgt_emp_ym_idx'),
            models.Index(fields=['remote_employee', 'year', 'month'],
                         name='pay__tgt_remp_ym_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'year', 'month'],
                condition=models.Q(employee__isnull=False),
                name='unique_inhouse_target_month',
            ),
            models.UniqueConstraint(
                fields=['remote_employee', 'year', 'month'],
                condition=models.Q(remote_employee__isnull=False),
                name='unique_remote_target_month',
            ),
        ]

    # ── linked person helpers ─────────────────────────────────────────────────
    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def person_label(self):
        p = self.person
        return p.name if p else '?'

    # ── achievement (derived from BankSubmission) ─────────────────────────────
    def achieved_accounts(self):
        """Total funded accounts submitted by this person in the target month."""
        qs = BankSubmission.objects.filter(year=self.year, month=self.month)
        if self.employee_id:
            qs = qs.filter(employee_id=self.employee_id)
        elif self.remote_employee_id:
            qs = qs.filter(remote_employee_id=self.remote_employee_id)
        else:
            return 0
        agg = qs.aggregate(total=models.Sum('submission_count'))
        return agg['total'] or 0

    def achieved_revenue(self):
        """
        Derived revenue (AED) = Σ submission_count × bank.revenue_per_account
        across all banks for the target month.  Banks with no revenue rate
        contribute zero.
        """
        qs = BankSubmission.objects.filter(
            year=self.year, month=self.month,
        ).select_related('bank')
        if self.employee_id:
            qs = qs.filter(employee_id=self.employee_id)
        elif self.remote_employee_id:
            qs = qs.filter(remote_employee_id=self.remote_employee_id)
        else:
            return Decimal('0')
        total = Decimal('0')
        for sub in qs:
            rate = sub.bank.revenue_per_account
            if rate:
                total += sub.submission_count * rate
        return total

    def achievement_pct(self):
        """Achievement percentage (0 if no target set)."""
        if not self.target_accounts:
            return None
        return round(self.achieved_accounts() * 100 / self.target_accounts, 1)

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError(
                'A target must be linked to either an in-house or remote employee, not both.'
            )
        if not self.employee and not self.remote_employee:
            raise ValidationError(
                'A target must be linked to an in-house or remote employee.'
            )
        if self.month < 1 or self.month > 12:
            raise ValidationError('Month must be between 1 and 12.')

    def __str__(self):
        return f'{self.person_label} — {self.year}/{self.month:02d}: {self.target_accounts} accounts'
# ===========================================================================
# Phase 2 - Deduction Master
# ===========================================================================

class DeductionType(models.Model):
    """Configurable master list of deduction and addition types.

    Replaces the hard-coded DEDUCTION_CATEGORY_CHOICES list with rows a user
    can edit, without touching a single stored amount:

    `DeductionEntry.category` is UNCHANGED - same column, same values, same
    max_length. This table is a *registry keyed on those values*, not a foreign
    key. That is deliberate. Converting `category` to an FK would rewrite every
    historical deduction row on a live payroll database in order to gain
    referential integrity the application does not currently need, and would
    make the migration impossible to reverse cleanly. A registry gives the
    configurability the specification asks for at zero risk to history.

    WHAT IS ENFORCED, AND WHAT IS NOT
    ---------------------------------
    Every field on this model changes real behaviour today:

        is_active           - hidden from the entry form; existing entries keep working
        allow_manual_entry  - excluded from the entry form (attendance-derived types)
        allow_split_months  - the entry form refuses split_months > 1
        rolls_up_to_other   - which dashboard column the amount lands in
        requires_note       - the entry form refuses a blank note
        sort_order / colour / name - presentation

    Fields the specification asks for that are NOT here yet - approval
    requirement, document requirement, employee consent, automatic Recoverable
    creation, statutory ceilings and recovery priority - arrive with the phases
    that actually implement them (3, 4, 5 and 6). A checkbox that silently does
    nothing is worse than a missing one: somebody ticks "requires approval",
    believes approval is now required, and it is not.

    `classification`, `description` and `gl_account_code` are documentation
    fields, inert by design. `gl_account_code` is a label held ready for the
    Phase 9 GL export; nothing posts to a ledger today.
    """

    ENTRY_TYPES = [
        ('deduction', 'Deduction'),
        ('addition', 'Addition'),
    ]

    CLASSIFICATIONS = [
        ('statutory', 'Statutory'),
        ('contractual', 'Contractual'),
        ('recovery', 'Recovery / Loan'),
        ('attendance', 'Attendance-derived'),
        ('disciplinary', 'Disciplinary'),
        ('voluntary', 'Voluntary'),
        ('other', 'Other'),
    ]

    code = models.SlugField(
        max_length=30, unique=True,
        help_text='Stable identifier stored on every deduction entry. '
                  'Cannot exceed 30 characters - it must fit '
                  'DeductionEntry.category - and cannot be changed once used.',
    )
    name = models.CharField(max_length=120, help_text='Label shown to users.')
    entry_type = models.CharField(
        max_length=10, choices=ENTRY_TYPES, default='deduction',
        help_text='Whether this reduces or increases net pay. '
                  'Fixed at creation - flipping it would reverse the sign of '
                  'every historical entry already carrying this code.',
    )
    classification = models.CharField(
        max_length=20, choices=CLASSIFICATIONS, default='other',
        help_text='Reporting grouping only. Does not affect calculation.',
    )
    description = models.TextField(blank=True)

    is_active = models.BooleanField(
        default=True,
        help_text='Inactive types disappear from the entry form. Existing '
                  'entries continue to be deducted - deactivating a type is '
                  'not a way to cancel money already scheduled.',
    )
    is_system = models.BooleanField(
        default=False,
        help_text='One of the nine original built-in categories. Payroll '
                  'calculation and dashboard columns refer to these codes '
                  'directly, so they cannot be renamed at code level or '
                  'deleted.',
    )
    allow_manual_entry = models.BooleanField(
        default=True,
        help_text='Off for types payroll derives itself from attendance '
                  '(leave, late). Adding those by hand deducts the same '
                  'absence twice.',
    )
    allow_split_months = models.BooleanField(
        default=True,
        help_text='Whether the amount may be spread over several months.',
    )
    rolls_up_to_other = models.BooleanField(
        default=True,
        help_text='Show this amount in the dashboard "Other" deductions '
                  'column. Only the four types with a dedicated column '
                  '(Late, Leave, Advance, Carryover) may turn this off - '
                  'every other deduction must land in exactly one column or '
                  'the itemized figures stop summing to the total.',
    )
    requires_note = models.BooleanField(
        default=False,
        help_text='Refuse to save an entry of this type without a note.',
    )

    gl_account_code = models.CharField(
        max_length=40, blank=True,
        help_text='General ledger account. Recorded for the future GL export; '
                  'nothing posts to a ledger yet.',
    )
    colour = models.CharField(
        max_length=7, blank=True, default='',
        help_text='Hex colour for the badge, e.g. #eb6834. Blank uses the default grey.',
    )
    sort_order = models.PositiveIntegerField(
        default=100, help_text='Lower numbers appear first in menus.',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.CharField(max_length=150, blank=True)
    updated_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ['sort_order', 'name']
        verbose_name = 'Deduction Type'
        verbose_name_plural = 'Deduction Types'

    # -- guards ------------------------------------------------------------

    #: Deduction codes that own a dedicated dashboard column and therefore must
    #: NOT also roll up into "Other" - they would be counted twice.
    DEDICATED_COLUMN_CODES = ('late_deduction', 'leave_deduction', 'advance')

    def clean(self):
        super().clean()
        if self.code:
            self.code = self.code.strip().lower()
        if len(self.code or '') > 30:
            raise ValidationError({'code': 'Code cannot exceed 30 characters.'})
        if not re.match(r'^[a-z][a-z0-9_]*$', self.code or ''):
            raise ValidationError({
                'code': 'Code must start with a letter and contain only '
                        'lowercase letters, digits and underscores.'
            })
        if self.pk:
            was = type(self).objects.filter(pk=self.pk).values(
                'code', 'entry_type', 'is_system').first()
            if was:
                if was['is_system'] and self.code != was['code']:
                    raise ValidationError({
                        'code': 'The code of a built-in type cannot be changed - '
                                'payroll calculation refers to it by name.'
                    })
                if self.entry_type != was['entry_type'] and self.has_entries():
                    raise ValidationError({
                        'entry_type': 'This type already has entries. Switching '
                                      'between deduction and addition would '
                                      'reverse the sign of money already recorded.'
                    })
        if self.colour and not re.match(r'^#[0-9a-fA-F]{6}$', self.colour):
            raise ValidationError({'colour': 'Colour must be a hex value like #eb6834.'})

    def has_entries(self):
        return DeductionEntry.objects.filter(category=self.code).exists()

    def entry_count(self):
        return DeductionEntry.objects.filter(category=self.code).count()

    def save(self, *args, **kwargs):
        if self.code:
            self.code = self.code.strip().lower()
        # Additions are not shown in the deductions columns at all, so the
        # rollup flag is meaningless for them - normalise it rather than
        # leaving a value that reads as if it did something.
        if self.entry_type != 'deduction':
            self.rolls_up_to_other = False
        elif self.code not in self.DEDICATED_COLUMN_CODES:
            # A deduction with no column of its own MUST roll into "Other",
            # otherwise its amount is in the Deductions total but in none of
            # the itemized columns, and the row silently stops reconciling.
            self.rolls_up_to_other = True
        super().save(*args, **kwargs)
        invalidate_deduction_type_cache()

    def delete(self, *args, **kwargs):
        if self.is_system:
            raise ValidationError('Built-in types cannot be deleted. Deactivate it instead.')
        if self.has_entries():
            raise ValidationError(
                f'{self.name} has {self.entry_count()} entry(s) recorded against it. '
                'Deactivate it instead - deleting would orphan those amounts.'
            )
        result = super().delete(*args, **kwargs)
        invalidate_deduction_type_cache()
        return result

    @property
    def badge_colour(self):
        return self.colour or ('#b91c1c' if self.entry_type == 'deduction' else '#166534')

    def __str__(self):
        return f'{self.name} ({self.code})'
# ===========================================================================
# Phase 3 - Loans & Salary Advances
# ===========================================================================

#: Module level so `Loan.CREATABLE_PURPOSES` can be derived inside the class
#: body: a comprehension there runs in its own scope and cannot see names
#: defined on the class, only module globals.
_LOAN_PURPOSE_CHOICES = [
    ('advance', 'Salary Advance'),
    ('wps', 'WPS'),
    ('visa_cost', 'Visa Cost'),
    ('asset', 'Asset / Equipment'),
    ('training', 'Training Cost'),
    ('air_ticket', 'Air Ticket'),
    ('relocation', 'Relocation Cost'),
    ('other', 'Other'),
]
_LOAN_NON_CREATABLE_PURPOSES = {'advance'}


class Loan(models.Model):
    """An amount advanced to an employee and recovered from later payroll.

    INTEREST-FREE BY DESIGN. There is no rate, no interest column and no
    amortisation: the schedule is principal divided across N months, and the
    instalments sum to the principal exactly. This was a deliberate decision
    (UAE private-sector employee loans are normally interest-free), and adding
    interest later means a new migration rather than un-rotting dormant fields.

    HOW THIS REACHES PAYROLL - read this before changing anything
    ------------------------------------------------------------
    Activating a loan writes one ordinary `DeductionEntry` per instalment
    (`split_months=1`, category `loan_repayment`), each linked back to its
    `LoanInstallment`. Payroll then deducts it through the code path it already
    uses for every other deduction.

    That is the whole integration. **No payroll calculation code is changed by
    this phase** - which matters, because the Phase 0 regression baseline has
    not been captured yet. A loan changes what is deducted only in the same way
    that adding a deduction by hand does: by creating data, not by altering the
    engine.

    RELATIONSHIP TO `Recoverable`
    -----------------------------
    A loan wraps a `Recoverable` rather than replacing it. `Recoverable` stays
    the single sub-ledger answering "what does this person owe us" - the
    employee profile page already reads it. The loan owns the *schedule*; the
    Recoverable carries the running balance, kept in step by
    `payroll.services_loans.sync_recoverable`.
    """

    STATUS_DRAFT = 'draft'
    STATUS_ACTIVE = 'active'
    STATUS_SETTLED = 'settled'
    STATUS_CANCELLED = 'cancelled'
    STATUS_ON_HOLD = 'on_hold'

    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Draft'),
        (STATUS_ACTIVE, 'Active'),
        (STATUS_SETTLED, 'Settled'),
        (STATUS_CANCELLED, 'Cancelled'),
        (STATUS_ON_HOLD, 'On Hold'),
    ]

    #: Mirrors Recoverable.RECOVERABLE_TYPES so the wrapped ledger row can be
    #: created with a matching type without a translation table.
    #:
    #: This is the list of purposes that are VALID, not the list that is
    #: OFFERED - see CREATABLE_PURPOSES below. Nothing is ever removed from
    #: here: `get_purpose_display()` reads it, so dropping a value would leave
    #: existing loans labelled with a raw code.
    PURPOSE_CHOICES = _LOAN_PURPOSE_CHOICES

    #: Purposes offered when raising a NEW loan.
    #:
    #: 'advance' is deliberately absent. A salary advance is recorded as an
    #: 'advance' DeductionEntry on the Deductions tab, which is where it has
    #: its own summary column; routing one through here instead posts it as
    #: `loan_repayment` and buries it in the "Other" column, so the same thing
    #: was recordable two ways and landed in two different places.
    #:
    #: Loans already carrying 'advance' are untouched and keep their label -
    #: this list governs the form, not the data.
    #: Derived, never typed out a second time: the two lists partition
    #: PURPOSE_CHOICES by construction, so a purpose added later cannot be
    #: silently missing from the form.
    NON_CREATABLE_PURPOSES = _LOAN_NON_CREATABLE_PURPOSES
    CREATABLE_PURPOSES = [c for c in _LOAN_PURPOSE_CHOICES
                          if c[0] not in _LOAN_NON_CREATABLE_PURPOSES]

    #: Deduction Master code every loan instalment is posted under. Seeded by
    #: migration 0030. Kept distinct from 'advance' so a loan instalment is
    #: never confused with an ad-hoc advance typed in by hand, and so loans can
    #: be reported on separately.
    DEDUCTION_CODE = 'loan_repayment'

    reference = models.CharField(
        max_length=24, unique=True,
        help_text='Human reference, e.g. LN-2026-0007. Generated on save when blank.',
    )
    employee = models.ForeignKey(
        'attendance.Employee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='loans',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='loans',
    )
    recoverable = models.OneToOneField(
        'attendance.Recoverable', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='loan',
        help_text='The sub-ledger row this loan keeps in step. Created with the loan.',
    )

    purpose = models.CharField(max_length=30, choices=PURPOSE_CHOICES, default='advance')
    description = models.CharField(max_length=255)
    principal = models.DecimalField(
        max_digits=12, decimal_places=2,
        help_text='Total amount advanced. Instalments always sum to exactly this.',
    )
    currency = models.CharField(
        max_length=3, default='AED',
        help_text="Set from the employee's currency when the loan is created.",
    )
    installment_count = models.PositiveIntegerField(
        default=1, help_text='Number of monthly instalments (1 = recovered in full next month).',
    )
    first_deduction_year = models.IntegerField()
    first_deduction_month = models.IntegerField(help_text='1-12')

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True,
        help_text='Draft loans deduct nothing. Activating writes the deduction entries.',
    )
    note = models.TextField(blank=True)

    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    activated_by = models.CharField(max_length=150, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.CharField(max_length=150, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['employee', 'status']),
            models.Index(fields=['remote_employee', 'status']),
        ]

    # -- identity ----------------------------------------------------------

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def employee_type(self):
        return 'inhouse' if self.employee_id else 'remote'

    # -- money -------------------------------------------------------------

    @property
    def total_scheduled(self):
        """Sum of every instalment. Equals `principal` for a saved schedule."""
        return sum((i.due_amount for i in self.installments.all()), Decimal('0.00'))

    @property
    def total_recovered(self):
        return sum((i.amount_recovered for i in self.installments.all()), Decimal('0.00'))

    @property
    def total_waived(self):
        return sum(
            (i.due_amount for i in self.installments.all()
             if i.status == LoanInstallment.STATUS_WAIVED),
            Decimal('0.00'),
        )

    @property
    def outstanding(self):
        """What is still owed: principal less what was recovered or forgiven."""
        return max(Decimal('0.00'),
                   self.principal - self.total_recovered - self.total_waived)

    @property
    def is_closed(self):
        return self.status in (self.STATUS_SETTLED, self.STATUS_CANCELLED)

    # -- validation --------------------------------------------------------

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError(
                'A loan must be linked to either an in-house or remote employee, not both.')
        if not self.employee and not self.remote_employee:
            raise ValidationError('A loan must be linked to an employee.')
        if self.principal is None or self.principal <= 0:
            raise ValidationError({'principal': 'Principal must be greater than zero.'})
        if self.installment_count < 1:
            raise ValidationError({'installment_count': 'There must be at least one instalment.'})
        if not 1 <= (self.first_deduction_month or 0) <= 12:
            raise ValidationError({'first_deduction_month': 'Month must be between 1 and 12.'})
        # A per-instalment amount that rounds to zero means the schedule cannot
        # represent the principal at all - reject it rather than write a
        # schedule of 0.00 rows that silently never recovers anything.
        if self.principal and self.installment_count:
            if (self.principal / self.installment_count) < Decimal('0.01'):
                raise ValidationError({
                    'installment_count':
                        f'{self.installment_count} instalments of '
                        f'{self.principal} would be less than 0.01 each.'
                })

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = self._next_reference()
        super().save(*args, **kwargs)

    def _next_reference(self):
        """LN-<year>-<sequence>, unique. Falls back to the pk-free random suffix
        only if the sequence is somehow taken, so a save never fails on this."""
        year = self.first_deduction_year or 0
        prefix = f'LN-{year}-'
        last = (type(self).objects.filter(reference__startswith=prefix)
                .order_by('-reference').values_list('reference', flat=True).first())
        seq = 1
        if last:
            try:
                seq = int(last.rsplit('-', 1)[1]) + 1
            except (IndexError, ValueError):
                seq = type(self).objects.filter(reference__startswith=prefix).count() + 1
        for attempt in range(seq, seq + 50):
            candidate = f'{prefix}{attempt:04d}'
            if not type(self).objects.filter(reference=candidate).exists():
                return candidate
        return f'{prefix}{seq:04d}-{id(self) % 1000:03d}'

    def __str__(self):
        who = self.person.name if self.person else '?'
        return f'{self.reference} - {who}: {self.currency} {self.principal}'


class LoanInstallment(models.Model):
    """One scheduled monthly repayment of a Loan.

    The schedule is the authoritative record of what is owed when. Amounts are
    generated so they sum to the principal EXACTLY - see
    `payroll.services_loans.build_schedule` for why that needs care.

    `deduction_entry` is the bridge into payroll: when the loan is activated
    each instalment gets its own `DeductionEntry`, and that is what the payroll
    calculation actually sees. If the entry is deleted from the deductions
    screen, this row's link goes null and the instalment reverts to scheduled -
    it is not silently treated as recovered.
    """

    STATUS_SCHEDULED = 'scheduled'
    STATUS_POSTED = 'posted'
    STATUS_RECOVERED = 'recovered'
    STATUS_WAIVED = 'waived'
    STATUS_SKIPPED = 'skipped'

    STATUS_CHOICES = [
        (STATUS_SCHEDULED, 'Scheduled'),
        (STATUS_POSTED, 'Posted to payroll'),
        (STATUS_RECOVERED, 'Recovered'),
        (STATUS_WAIVED, 'Waived'),
        (STATUS_SKIPPED, 'Skipped'),
    ]

    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name='installments')
    sequence = models.PositiveIntegerField(help_text='1-based position in the schedule.')
    year = models.IntegerField()
    month = models.IntegerField(help_text='1-12')
    due_amount = models.DecimalField(max_digits=12, decimal_places=2)
    amount_recovered = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_SCHEDULED, db_index=True)
    deduction_entry = models.ForeignKey(
        'payroll.DeductionEntry', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='loan_installments',
        help_text='The payroll deduction this instalment created, if posted.',
    )
    note = models.CharField(max_length=255, blank=True)
    # Two-step waiver (bhoopal, 13 Dec 2026): Accounts asks, HR confirms.
    waiver_requested_by = models.CharField(max_length=150, blank=True)
    waiver_requested_at = models.DateTimeField(null=True, blank=True)
    waiver_request_reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['loan_id', 'sequence']
        constraints = [
            models.UniqueConstraint(fields=['loan', 'sequence'], name='uniq_loan_sequence'),
            models.UniqueConstraint(fields=['loan', 'year', 'month'], name='uniq_loan_period'),
        ]
        indexes = [models.Index(fields=['year', 'month', 'status'])]

    @property
    def period_index(self):
        return self.year * 12 + (self.month - 1)

    @property
    def outstanding(self):
        if self.status in (self.STATUS_WAIVED, self.STATUS_SKIPPED):
            return Decimal('0.00')
        return max(Decimal('0.00'), self.due_amount - self.amount_recovered)

    def clean(self):
        super().clean()
        if not 1 <= (self.month or 0) <= 12:
            raise ValidationError({'month': 'Month must be between 1 and 12.'})
        if self.due_amount is not None and self.due_amount < 0:
            raise ValidationError({'due_amount': 'An instalment cannot be negative.'})

    def __str__(self):
        return f'{self.loan.reference} #{self.sequence} {self.year}/{self.month:02d}: {self.due_amount}'
# ===========================================================================
# Phase 4 - Deduction rules & limits
# ===========================================================================

class DeductionRule(models.Model):
    """A configurable ceiling on what may be deducted from an employee.

    NOTHING IS ENFORCED UNTIL SOMEBODY ENABLES A RULE.
    No rule is seeded, and `is_active` defaults to False. That is deliberate:
    statutory deduction limits are a legal question, and inventing a percentage
    and shipping it switched on would be worse than having no engine at all -
    the figure would look authoritative, be wrong, and quietly cap real
    salaries. `legal_reference` is required before a rule can be activated, so
    every enforced ceiling can be traced to the instrument it came from.

    WHAT A RULE CAN SEE - read this before trusting a result
    -------------------------------------------------------
    Rules are evaluated against **recorded deduction entries**: `DeductionEntry`
    rows (which includes every loan instalment, since loans post as entries) and
    incoming carryover.

    They do NOT see attendance-derived leave and late deductions. Those are
    computed inside `payroll/views.py` at render time and never stored as
    entries, so this engine cannot read them without invoking the payroll
    calculation - which Phase 1 exists to make possible and has not finished
    doing. A rule that says "no more than X% of basic" therefore means "of the
    recorded deductions", and the check screen says so. Treating it as a total
    payroll cap would overstate the headroom an employee actually has.

    BASIS
    -----
    `basic` and `gross` come from the employee's approved `SalaryStructure` -
    the contractual figures, which is what a statutory limit is normally
    expressed against, and which do not move with attendance.

    Remote employees have no `SalaryStructure`. Their `salary` field is used as
    gross; `basic` is simply unknown for them. A rule on a basis that cannot be
    resolved is reported as **unevaluated**, never as passed. Silently passing a
    rule you could not evaluate is the one failure mode that makes a limits
    engine actively dangerous.
    """

    SCOPE_ALL = 'all'
    SCOPE_TYPE = 'type'
    SCOPE_LOANS = 'loans'
    SCOPE_CHOICES = [
        (SCOPE_ALL, 'All recorded deductions combined'),
        (SCOPE_TYPE, 'One deduction type'),
        (SCOPE_LOANS, 'Loan instalments only'),
    ]

    BASIS_BASIC = 'basic'
    BASIS_GROSS = 'gross'
    BASIS_CHOICES = [
        (BASIS_BASIC, 'Basic salary'),
        (BASIS_GROSS, 'Gross salary'),
    ]

    APPLIES_ALL = 'all'
    APPLIES_INHOUSE = 'inhouse'
    APPLIES_REMOTE = 'remote'
    APPLIES_CHOICES = [
        (APPLIES_ALL, 'All employees'),
        (APPLIES_INHOUSE, 'In-house only'),
        (APPLIES_REMOTE, 'Remote only'),
    ]

    ENFORCE_WARN = 'warn'
    ENFORCE_BLOCK = 'block'
    ENFORCE_CHOICES = [
        (ENFORCE_WARN, 'Warn - allow, but flag it'),
        (ENFORCE_BLOCK, 'Block - refuse the entry'),
    ]

    code = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)

    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES, default=SCOPE_ALL)
    deduction_code = models.CharField(
        max_length=30, blank=True,
        help_text="DeductionType code this rule limits. Only used when scope is "
                  "'One deduction type'.",
    )
    basis = models.CharField(max_length=10, choices=BASIS_CHOICES, default=BASIS_BASIC)
    max_percent = models.DecimalField(
        max_digits=6, decimal_places=3, null=True, blank=True,
        help_text='Ceiling as a percentage of the basis, e.g. 25.000.',
    )
    max_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text='Absolute ceiling. Applied alongside the percentage; whichever '
                  'is lower binds.',
    )
    amount_currency = models.CharField(
        max_length=3, default='AED',
        help_text='Currency of max_amount. The rule is skipped for employees paid '
                  'in another currency rather than converted at an assumed rate.',
    )

    applies_to = models.CharField(max_length=10, choices=APPLIES_CHOICES, default=APPLIES_ALL)
    department = models.CharField(
        max_length=100, blank=True,
        help_text='Limit to one department. Blank means every department.',
    )

    enforcement = models.CharField(
        max_length=10, choices=ENFORCE_CHOICES, default=ENFORCE_WARN,
        help_text="'Warn' records the breach and lets the entry through. "
                  "'Block' refuses it.",
    )
    is_active = models.BooleanField(
        default=False,
        help_text='Off by default. A rule enforces nothing until this is on.',
    )
    legal_reference = models.CharField(
        max_length=255, blank=True,
        help_text='The law, ministerial resolution or company policy this ceiling '
                  'comes from. Required before the rule can be activated.',
    )

    effective_from_year = models.IntegerField()
    effective_from_month = models.IntegerField(help_text='1-12')
    effective_to_year = models.IntegerField(null=True, blank=True)
    effective_to_month = models.IntegerField(null=True, blank=True, help_text='1-12')

    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.CharField(max_length=150, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_active', 'name']
        verbose_name = 'Deduction Rule'
        verbose_name_plural = 'Deduction Rules'

    def is_effective_in(self, year, month):
        idx = year * 12 + (month - 1)
        start = self.effective_from_year * 12 + (self.effective_from_month - 1)
        if idx < start:
            return False
        if self.effective_to_year and self.effective_to_month:
            end = self.effective_to_year * 12 + (self.effective_to_month - 1)
            if idx > end:
                return False
        return True

    @property
    def ceiling_label(self):
        bits = []
        if self.max_percent is not None:
            pct = self.max_percent.normalize()
            bits.append(f'{pct}% of {self.get_basis_display().lower()}')
        if self.max_amount is not None:
            bits.append(f'{self.amount_currency} {self.max_amount}')
        return ' or '.join(bits) if bits else 'no ceiling set'

    def clean(self):
        super().clean()
        if self.code:
            self.code = self.code.strip().lower()
        if self.max_percent is None and self.max_amount is None:
            raise ValidationError('Set a percentage ceiling, an amount ceiling, or both.')
        if self.max_percent is not None and not (0 < self.max_percent <= 100):
            raise ValidationError({'max_percent': 'Percentage must be above 0 and at most 100.'})
        if self.max_amount is not None and self.max_amount <= 0:
            raise ValidationError({'max_amount': 'Amount ceiling must be above zero.'})
        if self.scope == self.SCOPE_TYPE and not self.deduction_code:
            raise ValidationError({'deduction_code': 'Choose which deduction type this rule limits.'})
        if self.scope != self.SCOPE_TYPE:
            self.deduction_code = ''
        if not 1 <= (self.effective_from_month or 0) <= 12:
            raise ValidationError({'effective_from_month': 'Month must be between 1 and 12.'})
        if (self.effective_to_year is None) != (self.effective_to_month is None):
            raise ValidationError({'effective_to_month': 'Give both an end year and an end month, or neither.'})
        if self.effective_to_month is not None and not 1 <= self.effective_to_month <= 12:
            raise ValidationError({'effective_to_month': 'Month must be between 1 and 12.'})
        if self.effective_to_year is not None:
            start = self.effective_from_year * 12 + (self.effective_from_month - 1)
            end = self.effective_to_year * 12 + (self.effective_to_month - 1)
            if end < start:
                raise ValidationError({'effective_to_year': 'The end of the period is before its start.'})
        # The guard that keeps invented law out of production.
        if self.is_active and not (self.legal_reference or '').strip():
            raise ValidationError({
                'legal_reference':
                    'Give the law, resolution or policy this ceiling comes from '
                    'before switching it on. An enforced limit with no source '
                    'cannot be defended to an employee or an auditor.'
            })

    def __str__(self):
        state = 'active' if self.is_active else 'inactive'
        return f'{self.name} ({self.ceiling_label}) - {state}'
# ===========================================================================
# Paid Holidays - monthly declaration
# ===========================================================================

class PaidHolidayDeclaration(models.Model):
    """One month's paid-holiday decision.

    Exists so the payroll run can tell "nobody has looked at this yet" apart
    from "looked at it, no holidays this month". Without a record of the
    second, the pre-run check would flag every quiet month, and a check that
    cries wolf is one people learn to click past.

    Confirming a declaration generates one `PaidHoliday` addition entry per
    eligible employee, exactly as if each had been typed in by hand. The
    entries are ordinary `DeductionEntry` rows, so payroll picks them up
    through the path it already uses and no calculation code changes.

    A declaration with an empty `dates` list is a valid, meaningful answer:
    "no paid holidays this month". It generates nothing and clears the check.
    """

    STATUS_DRAFT = 'draft'
    STATUS_CONFIRMED = 'confirmed'
    STATUS_WITHDRAWN = 'withdrawn'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Draft'),
        (STATUS_CONFIRMED, 'Confirmed'),
        (STATUS_WITHDRAWN, 'Withdrawn'),
    ]

    #: The deduction type awards are posted under. Created from the Deduction
    #: Types page; generation refuses to run if it is missing rather than
    #: inventing a category.
    DEDUCTION_CODE = 'paid_holiday'

    year = models.IntegerField()
    month = models.IntegerField(help_text='1-12')
    dates = models.JSONField(
        default=list, blank=True,
        help_text='ISO dates being paid, e.g. ["2026-01-01"]. An empty list is a '
                  'valid declaration meaning no paid holidays this month.',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES,
                              default=STATUS_DRAFT, db_index=True)
    note = models.TextField(blank=True)

    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_by = models.CharField(max_length=150, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    withdrawn_by = models.CharField(max_length=150, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdrawn_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        unique_together = [('year', 'month')]
        ordering = ['-year', '-month']
        verbose_name = 'Paid Holiday Declaration'
        verbose_name_plural = 'Paid Holiday Declarations'

    @property
    def date_objects(self):
        import datetime
        out = []
        for d in (self.dates or []):
            try:
                out.append(datetime.date.fromisoformat(d))
            except (TypeError, ValueError):
                continue
        return sorted(out)

    @property
    def payable_dates(self):
        """Declared dates excluding Sundays.

        Sundays are already non-working and are never deducted for, so paying
        them would credit a day nobody was going to lose. Excluding them here
        keeps a day paid the same size as a day deducted.
        """
        return [d for d in self.date_objects if d.weekday() != 6]

    @property
    def sunday_dates(self):
        return [d for d in self.date_objects if d.weekday() == 6]

    @property
    def paid_day_count(self):
        return len(self.payable_dates)

    def clean(self):
        super().clean()
        if not 1 <= (self.month or 0) <= 12:
            raise ValidationError({'month': 'Month must be between 1 and 12.'})
        if self.dates is not None and not isinstance(self.dates, list):
            raise ValidationError({'dates': 'Dates must be a list.'})
        import datetime
        for d in (self.dates or []):
            try:
                datetime.date.fromisoformat(d)
            except (TypeError, ValueError):
                raise ValidationError({'dates': f'"{d}" is not a valid date (use YYYY-MM-DD).'})

    def __str__(self):
        return f'Paid holidays {self.year}/{self.month:02d} — {self.paid_day_count} day(s), {self.status}'


class PaidHolidayAward(models.Model):
    """What one employee was granted under a declaration.

    Kept as its own row rather than only writing a `DeductionEntry`, so the
    working shown to the employee - days, daily rate, gross used - survives.
    A bare addition of "AED 300" with no explanation is impossible to answer
    questions about six months later.
    """

    declaration = models.ForeignKey(
        PaidHolidayDeclaration, on_delete=models.CASCADE, related_name='awards')
    employee = models.ForeignKey(
        'attendance.Employee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='paid_holiday_awards')
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='paid_holiday_awards')

    days = models.PositiveIntegerField(default=0)
    gross_used = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text="The employee's gross for the month, as the daily rate was derived from it.")
    period_days = models.PositiveIntegerField(
        default=0, help_text='Days in that employee\'s pay period - the divisor.')
    daily_rate = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default='AED')

    deduction_entry = models.ForeignKey(
        'payroll.DeductionEntry', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='paid_holiday_awards')

    skipped = models.BooleanField(default=False)
    skip_reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['declaration_id', 'id']

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def employee_type(self):
        return 'inhouse' if self.employee_id else 'remote'

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError('An award belongs to one employee, not both.')
        if not self.employee and not self.remote_employee:
            raise ValidationError('An award must be linked to an employee.')

    def __str__(self):
        who = self.person.name if self.person else '?'
        if self.skipped:
            return f'{who}: skipped ({self.skip_reason})'
        return f'{who}: {self.days} day(s) x {self.daily_rate} = {self.currency} {self.amount}'


# ===========================================================================
# Sunday Entitlement — persisted calculation and override
# ===========================================================================

class SundayEntitlementRecord(models.Model):
    """One employee's weekly-off entitlement for one payroll period.

    Stores the individual Sunday dates and the reason each was included or
    excluded — not just the count. A bare "3" cannot be defended six months
    later when somebody asks why it was not 5, and recomputing it then may
    give a different answer because the underlying leave or joining records
    have since been edited.

    OVERRIDE (spec §13)
    -------------------
    `system_calculated_count` is written once and NEVER overwritten.
    An override sets `override_count` alongside it, with a reason and an
    actor. `final_count` reads the override when present and the calculated
    figure otherwise, so callers ask one question and payroll always knows
    both numbers.
    """

    employee = models.ForeignKey(
        'attendance.Employee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='sunday_entitlements')
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='sunday_entitlements')

    year = models.IntegerField()
    month = models.IntegerField(help_text='1-12')
    period_start = models.DateField()
    period_end = models.DateField()

    total_sundays = models.PositiveIntegerField(default=0)
    system_calculated_count = models.PositiveIntegerField(
        default=0, help_text='What the engine calculated. Never overwritten by an override.')
    override_count = models.PositiveIntegerField(
        null=True, blank=True, help_text='HR-approved figure, when it differs from the calculation.')
    basis = models.CharField(max_length=60, blank=True)
    eligibility_start_date = models.DateField(null=True, blank=True)

    #: [{"sunday": "2026-08-02", "status": "Excluded", "reason": "...", "rule": "..."}]
    breakdown = models.JSONField(
        default=list, blank=True,
        help_text='Every Sunday in the period with its verdict and reason, so the '
                  'figure can be reconstructed exactly as it was calculated.')

    calculated_at = models.DateTimeField(auto_now=True)
    override_reason = models.TextField(blank=True)
    override_by = models.CharField(max_length=150, blank=True)
    override_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-year', '-month']
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'year', 'month'],
                condition=models.Q(employee__isnull=False),
                name='uniq_sunday_inhouse_period'),
            models.UniqueConstraint(
                fields=['remote_employee', 'year', 'month'],
                condition=models.Q(remote_employee__isnull=False),
                name='uniq_sunday_remote_period'),
        ]
        indexes = [models.Index(fields=['year', 'month'])]
        verbose_name = 'Sunday Entitlement'
        verbose_name_plural = 'Sunday Entitlements'

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def employee_type(self):
        return 'inhouse' if self.employee_id else 'remote'

    @property
    def final_count(self):
        """The figure payroll should use."""
        return self.system_calculated_count if self.override_count is None else self.override_count

    @property
    def is_overridden(self):
        return self.override_count is not None

    @property
    def excluded_count(self):
        return max(0, self.total_sundays - self.system_calculated_count)

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError('A record belongs to one employee, not both.')
        if not self.employee and not self.remote_employee:
            raise ValidationError('A record must be linked to an employee.')
        if not 1 <= (self.month or 0) <= 12:
            raise ValidationError({'month': 'Month must be between 1 and 12.'})
        if self.override_count is not None:
            if not (self.override_reason or '').strip():
                raise ValidationError({
                    'override_reason':
                        'An override needs a reason. Changing what an employee is paid '
                        'without recording why cannot be defended to them or to an auditor.'})
            if self.override_count > self.total_sundays:
                raise ValidationError({
                    'override_count':
                        f'There are only {self.total_sundays} Sundays in this period.'})

    def __str__(self):
        who = self.person.name if self.person else '?'
        tail = f' (overridden from {self.system_calculated_count})' if self.is_overridden else ''
        return f'{who} {self.year}/{self.month:02d}: {self.final_count}/{self.total_sundays}{tail}'


# ══════════════════════════════════════════════════════════════════════════
# Compliance — commission plans and partner bank assignment
# ══════════════════════════════════════════════════════════════════════════


class CommissionPlan(models.Model):
    """The picklist behind an employee's commission plan code.

    A TABLE, not a hard-coded tuple. The last hard-coded category list in this
    app took the whole January payroll down with a KeyError the first time
    somebody used a value that was not in it. A plan code is exactly the same
    kind of value: business adds one, nobody edits Python.

    This is the bridge to the DSA commission engine. It deliberately holds no
    rates — the engine owns those. Storing them here as well would create a
    second answer to "what does this plan pay".
    """

    code = models.CharField(
        max_length=30, unique=True,
        help_text='Short code stored on the employee, e.g. DSA-STD-2026',
    )
    name = models.CharField(max_length=120, help_text='Human-readable plan name')
    description = models.TextField(blank=True)
    is_active = models.BooleanField(
        default=True,
        help_text='Inactive plans stay on employees already using them but '
                  'cannot be picked for anyone new.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['code']
        verbose_name = 'Commission Plan'
        verbose_name_plural = 'Commission Plans'

    def __str__(self):
        return f'{self.code} — {self.name}'


class EmployeePartnerBank(models.Model):
    """Which partner banks an employee is assigned to.

    A link table rather than a ManyToMany field because the relation carries
    its own facts — which bank is primary, when it was assigned, by whom — and
    because it must follow the dual-employee FK pattern. A single `employee_id`
    would silently exclude every remote employee, and the remote sales team is
    precisely the population this field exists for.

    Drives RO target setting and links to the commission plan.
    """

    employee = models.ForeignKey(
        'attendance.Employee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='partner_banks',
        help_text='In-house employee (leave blank for remote)',
    )
    remote_employee = models.ForeignKey(
        'attendance.RemoteEmployee', on_delete=models.CASCADE,
        null=True, blank=True, related_name='partner_banks',
        help_text='Remote employee (leave blank for in-house)',
    )
    bank = models.ForeignKey(
        Bank, on_delete=models.PROTECT, related_name='assigned_employees',
        help_text='PROTECT, not CASCADE: deleting a bank must not silently '
                  'unassign the people working it.',
    )
    is_primary = models.BooleanField(
        default=False,
        help_text='The bank this employee is chiefly targeted against.',
    )
    assigned_at = models.DateTimeField(auto_now_add=True)
    assigned_by = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        verbose_name = 'Employee Partner Bank'
        verbose_name_plural = 'Employee Partner Banks'
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'bank'],
                condition=models.Q(employee__isnull=False),
                name='uniq_inhouse_partner_bank',
            ),
            models.UniqueConstraint(
                fields=['remote_employee', 'bank'],
                condition=models.Q(remote_employee__isnull=False),
                name='uniq_remote_partner_bank',
            ),
        ]
        indexes = [
            models.Index(fields=['employee'], name='pay_epb_emp_idx'),
            models.Index(fields=['remote_employee'], name='pay_epb_remote_idx'),
        ]

    def __str__(self):
        person = self.employee or self.remote_employee
        return f'{person.name if person else "?"} → {self.bank.name}'

    @property
    def employee_type(self):
        return 'inhouse' if self.employee_id else 'remote'

    @property
    def person(self):
        return self.employee or self.remote_employee

    def clean(self):
        super().clean()
        if self.employee_id and self.remote_employee_id:
            raise ValidationError(
                'A partner bank assignment must belong to either an in-house or '
                'a remote employee, not both.'
            )
        if not self.employee_id and not self.remote_employee_id:
            raise ValidationError(
                'A partner bank assignment must belong to an employee.'
            )
        person = self.person
        if person is not None and (person.department or '') == 'Admin':
            raise ValidationError(
                'Partner banks do not apply to Admin-department staff — they '
                'carry no RO target and no commission plan.'
            )
from .models_eos import *  # noqa  -- final settlement (D13-D20)



# ═══════════════════════════════════════════════════════════════════════════
# PMS — Remote Sales Performance Management (monthly cycle)
#
# Targets -> actuals -> auto-scored weighted scorecards -> forced calibration
# -> published ratings -> consequences. Built INSIDE the HRMS (bhoopal,
# 19 Aug 2026) instead of the standalone React+Supabase stack the original
# brief named, so the ~150 sales staff, teams, auth and payroll stay ONE
# system — the brief's own first principle was a single source of truth, and
# a second app with its own employee list is the opposite of that.
#
# Every scoring parameter lives in these tables, none in code (the brief is
# explicit, and it matches this codebase's registry-not-hardcoded pattern).
# ═══════════════════════════════════════════════════════════════════════════

PMS_ROLE_CHOICES = [
    ('TC', 'Telecaller'),
    ('RO', 'Relationship Officer'),
    ('TL', 'Team Leader'),
]


class PmsTeam(models.Model):
    """A sales team in the PMS sense — leader-owned, cycle-scored.

    Separate from attendance.Team, which is an org-chart label with no leader.
    A PMS team is an accountability unit: its leader enters actuals for it and
    is themselves scored ON it (TL KPI set)."""
    name = models.CharField(max_length=100, unique=True)
    team_leader = models.ForeignKey('payroll.PmsProfile', on_delete=models.SET_NULL,
                                    null=True, blank=True, related_name='leads_teams')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class PmsProfile(models.Model):
    """A person AS SCORED — a role-coded wrapper around an existing employee.

    Deliberately NOT a copy of the person. The dual FK points at the employee
    record the HRMS already holds (in-house or remote — most of this sales
    force is RemoteEmployee), and everything identity-shaped stays there.
    What lives here is only what scoring needs: which KPI set applies (TC/RO/
    TL), which team the numbers roll up to, and who coaches whom."""
    employee = models.ForeignKey('attendance.Employee', on_delete=models.CASCADE,
                                 null=True, blank=True, related_name='pms_profiles')
    remote_employee = models.ForeignKey('attendance.RemoteEmployee', on_delete=models.CASCADE,
                                        null=True, blank=True, related_name='pms_profiles')
    role_code = models.CharField(max_length=2, choices=PMS_ROLE_CHOICES, db_index=True)
    team = models.ForeignKey(PmsTeam, on_delete=models.SET_NULL, null=True,
                             blank=True, related_name='members')
    reports_to = models.ForeignKey('self', on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name='direct_reports')
    portal_user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='pms_profile',
        help_text='Phase C: the login this person signs in with. Set only for '
                  'Team Leaders today — the TL portal scopes every read and '
                  'every write to the team of the profile this link names, so '
                  'the link IS the permission. SET_NULL, because deleting a '
                  'login must never delete a scoring history.')
    active = models.BooleanField(default=True, db_index=True)
    joined_pms_at = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # NO database unique constraint on the person, deliberately. One of the two
    # FKs is always NULL, and MySQL treats NULLs as distinct in a unique index,
    # so a constraint over (employee, remote_employee) would permit exactly the
    # duplicate it claims to prevent — protection that only looks like
    # protection, the same trap documented on EmployeeAssignment. clean() is
    # the enforcement, and every write path must full_clean().
    def __str__(self):
        return f'{self.person} ({self.role_code})'

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def display_name(self):
        return getattr(self.person, 'name', '?')

    def clean(self):
        super().clean()
        if self.employee and self.remote_employee:
            raise ValidationError('A PMS profile wraps one employee, not two.')
        if not self.employee and not self.remote_employee:
            raise ValidationError('A PMS profile must wrap an employee.')
        dup = PmsProfile.objects.filter(employee=self.employee,
                                        remote_employee=self.remote_employee)
        if self.pk:
            dup = dup.exclude(pk=self.pk)
        if dup.exists():
            raise ValidationError('This person already has a PMS profile — one '
                                  'person, one scorecard.')


class PmsKpi(models.Model):
    """One KPI in a role's scorecard, with its weight.

    The brief split kpi_definitions and kpi_weights into two tables; here the
    weight sits on the definition. The split bought nothing but a join — the
    weight is per (role, KPI) and so is this row — and the invariant that
    matters (weights sum to 1.00 per role) is cross-ROW either way, which no
    MySQL constraint can express. `validate_weights()` is the enforcement and
    the freeze runs it before scoring anything."""
    UNIT_CHOICES = [('count', 'Count'), ('aed', 'AED'), ('percent', 'Percent')]
    CATEGORY_CHOICES = [
        ('activity', 'Activity'), ('output', 'Output'), ('revenue', 'Revenue'),
        ('efficiency', 'Efficiency'), ('quality', 'Quality'),
        ('discipline', 'Discipline'), ('people', 'People'), ('compliance', 'Compliance'),
    ]
    role_code = models.CharField(max_length=2, choices=PMS_ROLE_CHOICES, db_index=True)
    seq = models.PositiveSmallIntegerField(help_text='1-7, display order')
    label = models.CharField(max_length=120)
    unit = models.CharField(max_length=10, choices=UNIT_CHOICES, default='count')
    category = models.CharField(max_length=12, choices=CATEGORY_CHOICES)
    weight = models.DecimalField(max_digits=4, decimal_places=2,
                                 help_text='Fraction of the scorecard, e.g. 0.25. '
                                           'Weights for a role must sum to 1.00.')
    derived_metric = models.CharField(
        max_length=30, blank=True, default='',
        choices=[('', '— entered manually —'),
                 ('team_share_ge_80', 'Share of team at >= 0.80 weighted score'),
                 ('one_on_ones_held', 'Coaching 1:1s held this cycle')],
        help_text='A derived KPI is COMPUTED at freeze from this cycle\'s own '
                  'data and cannot be typed in. A hand-entered "share of team '
                  'at 80%" that disagrees with the scores below it is worse '
                  'than no number: it looks reconciled and is not.')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['role_code', 'seq']
        constraints = [
            models.UniqueConstraint(fields=['role_code', 'seq'], name='uniq_kpi_role_seq'),
        ]
        verbose_name = 'PMS KPI'

    def __str__(self):
        return f'{self.role_code}{self.seq} {self.label} ({self.weight})'


class PmsRatingBand(models.Model):
    """Weighted score -> rating. Highest matching min_score wins."""
    min_score = models.DecimalField(max_digits=4, decimal_places=2)
    rating = models.PositiveSmallIntegerField(unique=True)
    descriptor = models.CharField(max_length=60)

    class Meta:
        ordering = ['-min_score']

    def __str__(self):
        return f'>= {self.min_score} -> {self.rating} {self.descriptor}'


class PmsCalibrationTarget(models.Model):
    """The forced curve: what share of people each rating SHOULD hold."""
    rating = models.PositiveSmallIntegerField(unique=True)
    target_pct = models.DecimalField(max_digits=5, decimal_places=2,
                                     help_text='Percent, e.g. 50.00')

    class Meta:
        ordering = ['-rating']

    def __str__(self):
        return f'{self.rating}: {self.target_pct}%'


class PmsSettings(models.Model):
    """Singleton knobs. get() creates the defaults on first touch."""
    achievement_cap = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('1.50'))
    stretch_factor = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('1.10'))
    grace_month = models.BooleanField(
        default=False,
        help_text='True suppresses every consequence except recognition — for '
                  'launch months and Ramadan-style resets. Flip it back off.')

    class Meta:
        verbose_name_plural = 'PMS settings'

    def __str__(self):
        return f'cap {self.achievement_cap} · stretch {self.stretch_factor} · grace {self.grace_month}'

    @classmethod
    def get(cls):
        obj = cls.objects.first()
        return obj if obj else cls.objects.create()


class PmsCycle(models.Model):
    """One month of the machine. Status only ever moves forward."""
    STATUS_FLOW = ['open', 'input', 'frozen', 'calibration', 'published', 'closed']
    STATUS_CHOICES = [(s, s.title()) for s in STATUS_FLOW]

    month = models.DateField(unique=True, help_text='First day of the month.')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='open', db_index=True)
    frozen_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    created_by = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-month']

    def __str__(self):
        return f'{self.month:%b %Y} ({self.status})'

    def advance(self, actor=''):
        """One step forward, never sideways, never back.

        Backward moves would un-freeze entered actuals or un-publish ratings
        people have already seen — both are the kind of quiet rewrite this
        codebase refuses everywhere else."""
        idx = self.STATUS_FLOW.index(self.status)
        if idx >= len(self.STATUS_FLOW) - 1:
            raise ValidationError('Cycle is already closed.')
        self.status = self.STATUS_FLOW[idx + 1]
        if self.status == 'frozen':
            from django.utils import timezone
            self.frozen_at = timezone.now()
        if self.status == 'published':
            from django.utils import timezone
            self.published_at = timezone.now()
        self.save(update_fields=['status', 'frozen_at', 'published_at'])
        return self


class PmsTarget(models.Model):
    cycle = models.ForeignKey(PmsCycle, on_delete=models.CASCADE, related_name='targets')
    profile = models.ForeignKey(PmsProfile, on_delete=models.CASCADE, related_name='targets')
    kpi = models.ForeignKey(PmsKpi, on_delete=models.CASCADE, related_name='targets')
    target_value = models.DecimalField(max_digits=14, decimal_places=2)
    suggested_value = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text='Trailing-3-month average x stretch factor, kept so the '
                  'variance a TL typed over it stays visible.')
    approved_by = models.CharField(max_length=150, blank=True, default='')
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['cycle', 'profile', 'kpi'],
                                               name='uniq_target_cell')]

    def __str__(self):
        return f'{self.profile.display_name} {self.kpi.label}: {self.target_value}'


class PmsActual(models.Model):
    SOURCE_CHOICES = [('manual', 'Manual'), ('import', 'Import'),
                      ('derived', 'Derived by the engine')]
    cycle = models.ForeignKey(PmsCycle, on_delete=models.CASCADE, related_name='actuals')
    profile = models.ForeignKey(PmsProfile, on_delete=models.CASCADE, related_name='actuals')
    kpi = models.ForeignKey(PmsKpi, on_delete=models.CASCADE, related_name='actuals')
    actual_value = models.DecimalField(max_digits=14, decimal_places=2)
    source = models.CharField(max_length=8, choices=SOURCE_CHOICES, default='manual')
    entered_by = models.CharField(max_length=150, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)
    # Second-person check (bhoopal, 14 Dec 2026: every input is checked).
    # Cleared whenever the value changes; freeze waits until every typed or
    # imported actual is checked by someone other than who entered it.
    checked_by = models.CharField(max_length=150, blank=True, default='')
    checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['cycle', 'profile', 'kpi'],
                                               name='uniq_actual_cell')]

    def __str__(self):
        return f'{self.profile.display_name} {self.kpi.label}: {self.actual_value}'


class PmsScore(models.Model):
    """The computed row. Written only by the engine, never by hand.

    kpi_detail holds the per-KPI breakdown as JSON — target, actual, raw and
    capped achievement, weight, contribution — so a scorecard can show its
    working without re-running the engine against data that may have moved."""
    RAG_CHOICES = [('green', 'Green'), ('amber', 'Amber'), ('red', 'Red')]

    cycle = models.ForeignKey(PmsCycle, on_delete=models.CASCADE, related_name='scores')
    profile = models.ForeignKey(PmsProfile, on_delete=models.CASCADE, related_name='scores')
    kpi_detail = models.JSONField(default=list)
    weighted_score = models.DecimalField(max_digits=5, decimal_places=3)
    system_rating = models.PositiveSmallIntegerField()
    final_rating = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text='After calibration and the compliance floor. Blank until '
                  'calibration touches it; publish copies system_rating in '
                  'where nobody moved it.')
    rating_floor_applied = models.BooleanField(
        default=False, help_text='True when an open confirmed compliance flag '
                                 'capped this rating at 2.')
    rank_in_role = models.PositiveIntegerField(null=True, blank=True)
    rag = models.CharField(max_length=5, choices=RAG_CHOICES, blank=True, default='')
    incentive_multiplier = models.DecimalField(
        max_digits=4, decimal_places=2, null=True, blank=True,
        help_text='Display only — payout stays in payroll (the brief is '
                  'explicit, and so is this codebase about money moving in '
                  'exactly one place).')
    incentive_hold = models.BooleanField(default=False)
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['cycle', 'profile'],
                                               name='uniq_score_row')]
        ordering = ['-weighted_score']

    def __str__(self):
        return f'{self.profile.display_name} {self.cycle.month:%b %Y}: {self.weighted_score}'


class PmsComplianceFlag(models.Model):
    """Mis-selling, falsification, bank complaint. An OPEN CONFIRMED flag
    floors the final rating at 2 and holds the incentive — no score outruns
    a live integrity question."""
    TYPE_CHOICES = [('mis_selling', 'Mis-selling'),
                    ('falsification', 'Falsification'),
                    ('bank_complaint', 'Bank complaint')]
    STATUS_CHOICES = [('open', 'Open — under review'),
                      ('confirmed', 'Confirmed'),
                      ('dismissed', 'Dismissed'),
                      ('resolved', 'Resolved')]
    cycle = models.ForeignKey(PmsCycle, on_delete=models.CASCADE, related_name='compliance_flags')
    profile = models.ForeignKey(PmsProfile, on_delete=models.CASCADE, related_name='compliance_flags')
    flag_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='open', db_index=True)
    raised_by = models.CharField(max_length=150, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.profile.display_name}: {self.get_flag_type_display()} ({self.status})'


class PmsConsequenceAction(models.Model):
    """No rating without a consequence — the brief's closing rule.

    Rows are created by the engine on publish (auto triggers) or by hand
    (Director sign-off). `trigger` records WHY it exists, so a PIP can always
    be traced to the two red months that demanded it."""
    TYPE_CHOICES = [('recognition', 'Recognition / fast-track review'),
                    ('coaching', 'Coaching conversation'),
                    ('pip', '30-day PIP'),
                    ('exit_review', 'Exit decision review'),
                    ('incentive_hold', 'Incentive hold')]
    STATUS_CHOICES = [('open', 'Open'), ('in_progress', 'In progress'),
                      ('done', 'Done'), ('failed', 'Failed'), ('waived', 'Waived')]
    profile = models.ForeignKey(PmsProfile, on_delete=models.CASCADE, related_name='consequences')
    cycle = models.ForeignKey(PmsCycle, on_delete=models.SET_NULL, null=True,
                              blank=True, related_name='consequences')
    action_type = models.CharField(max_length=15, choices=TYPE_CHOICES, db_index=True)
    trigger = models.CharField(max_length=200)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='open', db_index=True)
    evidence_notes = models.TextField(blank=True, default='')
    # PIP-only:
    pip_plan = models.TextField(blank=True, default='')
    pip_kpis = models.JSONField(default=list, blank=True,
                                help_text='2-3 KPI ids the PIP names.')
    signed_off_by = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.profile.display_name}: {self.get_action_type_display()} ({self.status})'


class PmsPipCheckpoint(models.Model):
    """Weekly checkpoint inside a 30-day PIP."""
    action = models.ForeignKey(PmsConsequenceAction, on_delete=models.CASCADE,
                               related_name='checkpoints')
    week_no = models.PositiveSmallIntegerField()
    held_at = models.DateField(null=True, blank=True)
    on_track = models.BooleanField(null=True, blank=True)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['week_no']
        constraints = [models.UniqueConstraint(fields=['action', 'week_no'],
                                               name='uniq_pip_week')]


class PmsOneOnOne(models.Model):
    cycle = models.ForeignKey(PmsCycle, on_delete=models.CASCADE, related_name='one_on_ones')
    tl = models.ForeignKey(PmsProfile, on_delete=models.CASCADE, related_name='one_on_ones_held')
    staff = models.ForeignKey(PmsProfile, on_delete=models.CASCADE, related_name='one_on_ones_received')
    held_at = models.DateField()
    coaching_commitments = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-held_at']

    def __str__(self):
        return f'{self.tl.display_name} x {self.staff.display_name} {self.held_at}'


class StepHistory(models.Model):
    """Who did each step to a business-rule record, and when (bhoopal,
    13 Dec 2026: "date and time stamp for every entry or edit"). An
    append-only list of {step, by, at (ISO, UTC), note}; written through
    services_commission.stamp()."""
    history = models.JSONField(default=list, blank=True)

    class Meta:
        abstract = True

    @property
    def steps(self):
        from django.utils.dateparse import parse_datetime
        out = []
        for h in self.history or []:
            out.append({'step': h.get('step', ''), 'by': h.get('by', ''),
                        'at': parse_datetime(h.get('at') or ''), 'note': h.get('note', '')})
        return out


class TargetPlan(StepHistory):
    """The new-joiner target numbers, effective from one payroll month on.

    bhoopal (6 Dec 2026): targets must be resettable monthly or whenever
    needed. A month uses the latest plan whose effective month is on or
    before it; with no plan at all, the defaults in services_target_ramp
    apply. Plans are versions, never edited after a month using them is
    paid: change the target by adding a plan from the next month on.
    """
    effective_year = models.IntegerField()
    effective_month = models.IntegerField(help_text='1-12')
    m1_approvals = models.PositiveIntegerField(default=1)
    m1_submissions = models.PositiveIntegerField(default=3)
    m2_approvals = models.PositiveIntegerField(default=2)
    m2_submissions = models.PositiveIntegerField(default=5)
    steady_nbf = models.PositiveIntegerField(default=1)
    steady_wio_mashreq = models.PositiveIntegerField(default=3)
    steady_rak = models.PositiveIntegerField(default=1)
    no_nbf_penalty = models.PositiveIntegerField(default=3)
    # Month 3+ bank rules, added or deleted on the Sales Targets page
    # (bhoopal, 6 Dec 2026: "it should be flexible, I can add or delete").
    # [{"label": "NBF", "bank_ids": [3], "approvals": 1, "penalty_if_none": 3}, ...]
    # Empty = the fixed steady_* fields above (NBF / WIO or MASHREQ / RAK).
    bank_rules = models.JSONField(default=list, blank=True)
    extra_account_rate = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text="Paid per approval above the target. Blank = the currency's "
                  "commission overflow rate (INR 3,000).")
    note = models.CharField(max_length=255, blank=True)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Business Rules approval (13 Dec 2026): every new or changed plan is a
    # new row that waits for an approver who is not its maker; the approved
    # plan for that month stays in force until then, and is marked
    # superseded when the new one is approved. Only approved plans are used.
    # Plans that existed before are approved.
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_SUPERSEDED = 'superseded'
    status = models.CharField(max_length=10, default=STATUS_APPROVED, choices=[
        (STATUS_PENDING, 'Waiting for approval'), (STATUS_APPROVED, 'Approved'),
        (STATUS_REJECTED, 'Rejected'), (STATUS_SUPERSEDED, 'Replaced')])
    decided_by = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-effective_year', '-effective_month']
        constraints = [models.UniqueConstraint(
            fields=['effective_year', 'effective_month'], condition=models.Q(status='approved'),
            name='unique_target_plan_month')]

    def __str__(self):
        return f'Target plan from {self.effective_month:02d}/{self.effective_year}'


class Contest(StepHistory):
    """An extra incentive, award or contest for a date range (bhoopal, 6 Dec 2026).

    Awards are entered per employee. Posting writes each award as an
    'other_addition' DeductionEntry in the next payroll month after the
    contest ends that the employee hasn't been paid for yet.
    """
    STATUS_DRAFT = 'draft'
    STATUS_POSTED = 'posted'
    STATUS_CHOICES = [(STATUS_DRAFT, 'Draft'), (STATUS_POSTED, 'Posted to payroll')]
    KIND_CHOICES = [('incentive', 'Incentive'), ('award', 'Award'), ('contest', 'Contest')]

    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default='contest')
    description = models.TextField(blank=True)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    posted_by = models.CharField(max_length=150, blank=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    # Calculation rule (bhoopal, 13 Dec 2026): how the award is worked out
    # from the cases in the contest period, at which banks and for which
    # product. "manual" = awards typed per person, as before.
    BASIS_MANUAL = 'manual'
    BASIS_PER_CASE = 'per_case'
    BASIS_LOAN_PERCENT = 'loan_percent'
    BASIS_COMMISSION_PERCENT = 'commission_percent'
    BASIS_FIXED = 'fixed'
    BASIS_CHOICES = [
        (BASIS_MANUAL, 'Typed per person'),
        (BASIS_FIXED, 'Fixed amount to everyone who qualifies'),
        (BASIS_PER_CASE, 'Amount per case'),
        (BASIS_LOAN_PERCENT, '% of loan amount disbursed'),
        (BASIS_COMMISSION_PERCENT, '% of the payout-rate commission on the cases'),
    ]
    rule_basis = models.CharField(max_length=20, choices=BASIS_CHOICES, default=BASIS_MANUAL)
    rule_value = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True,
                                     help_text='Amount (fixed / per case, in AED) or percentage')
    rule_amount_inr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    rule_amount_npr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    min_cases = models.PositiveIntegerField(default=0,
                                            help_text='Cases needed in the period to qualify')
    rule_bank_ids = models.JSONField(default=list, blank=True,
                                     help_text='Banks counted; empty = every bank')
    rule_product = models.CharField(max_length=10, blank=True,
                                    help_text='account / loan; blank = both')
    # Who can win: 'inhouse:<pk>' / 'remote:<pk>' tokens; empty = everyone.
    rule_people = models.JSONField(default=list, blank=True,
                                   help_text='Eligible staff; empty = everyone')
    # Approval before posting: an admin with the Approvals section or a
    # super admin who didn't create it. Contests posted before this existed
    # have none.
    # Last person who changed the awards or the rule; neither they nor the
    # creator may approve it.
    prepared_by = models.CharField(max_length=150, blank=True)
    prepared_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-end_date', '-id']

    def clean(self):
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({'end_date': 'End date is before the start date.'})

    def __str__(self):
        return f'{self.name} ({self.start_date} to {self.end_date})'


class ContestAward(models.Model):
    contest = models.ForeignKey(Contest, on_delete=models.CASCADE, related_name='awards')
    employee = models.ForeignKey('attendance.Employee', on_delete=models.CASCADE,
                                 null=True, blank=True, related_name='contest_awards')
    remote_employee = models.ForeignKey('attendance.RemoteEmployee', on_delete=models.CASCADE,
                                        null=True, blank=True, related_name='contest_awards')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default='AED')
    reason = models.CharField(max_length=255, blank=True)
    deduction_entry = models.ForeignKey(DeductionEntry, on_delete=models.SET_NULL,
                                        null=True, blank=True, related_name='contest_awards')
    payroll_year = models.IntegerField(null=True, blank=True)
    payroll_month = models.IntegerField(null=True, blank=True)
    # Blank on awards made before 13 Dec 2026.
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['id']

    def clean(self):
        if bool(self.employee_id) == bool(self.remote_employee_id):
            raise ValidationError('Set exactly one of employee / remote_employee.')
        if self.amount is not None and self.amount <= 0:
            raise ValidationError({'amount': 'Amount must be more than zero.'})

    @property
    def person(self):
        return self.employee or self.remote_employee


# ── Pay terms (bhoopal, 13 Dec 2026) ─────────────────────────────────────────
class PayTerms(models.Model):
    """How one person is paid, from a given payroll month: inside or outside
    the UAE, fixed or variable salary, and for UAE staff working remotely 50%
    of the regular salary or an agreed amount.

    Effective-dated rows, never edited in place: a change is a new row. A row
    from anyone who can't approve is `pending` until an admin with the
    Approvals section or a super admin (not the person who asked) approves it.
    Approving applies the monthly salary to the employee's profile salary, so
    payroll pays it with no change to the calculation itself.
    """
    REGION_UAE = 'uae'
    REGION_OUTSIDE = 'outside_uae'
    REGION_CHOICES = [(REGION_UAE, 'UAE'), (REGION_OUTSIDE, 'Outside UAE')]
    PAY_FIXED = 'fixed'
    PAY_VARIABLE = 'variable'
    PAY_CHOICES = [(PAY_FIXED, 'Fixed salary'), (PAY_VARIABLE, 'Variable salary')]
    MODE_OFFICE = 'office'
    MODE_REMOTE = 'remote'
    MODE_CHOICES = [(MODE_OFFICE, 'In the office'), (MODE_REMOTE, 'Remote')]
    REMOTE_HALF = 'half'
    REMOTE_AGREED = 'agreed'
    REMOTE_RULE_CHOICES = [(REMOTE_HALF, '50% of regular salary'), (REMOTE_AGREED, 'Agreed amount')]
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_SUPERSEDED = 'superseded'
    STATUS_CHOICES = [(STATUS_PENDING, 'Awaiting approval'), (STATUS_APPROVED, 'Approved'),
                      (STATUS_REJECTED, 'Rejected'), (STATUS_SUPERSEDED, 'Superseded')]

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='pay_terms')
    remote_employee = models.ForeignKey('attendance.RemoteEmployee', on_delete=models.PROTECT,
                                        null=True, blank=True, related_name='pay_terms')
    effective_year = models.IntegerField()
    effective_month = models.IntegerField()
    region = models.CharField(max_length=12, choices=REGION_CHOICES)
    pay_type = models.CharField(max_length=10, choices=PAY_CHOICES)
    work_mode = models.CharField(max_length=10, choices=MODE_CHOICES, default=MODE_OFFICE)
    remote_rule = models.CharField(max_length=10, choices=REMOTE_RULE_CHOICES, blank=True)
    regular_salary = models.DecimalField(max_digits=12, decimal_places=2)
    agreed_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default='AED')
    # Attendance or performance based (no late/absence deductions); set here
    # only (bhoopal, 13 Dec 2026: one place for every pay input). Blank on
    # rows saved before it existed = leave the person's setting as it is.
    PAYROLL_TYPE_CHOICES = [('attendance', 'Attendance based'), ('performance', 'Performance based')]
    payroll_type = models.CharField(max_length=20, choices=PAYROLL_TYPE_CHOICES, blank=True)
    # Paid commission on top of the salary whenever they make a sale
    # (bhoopal, 13 Dec 2026). Off for sales operations coordinators and
    # analysts today; switch on per person when they become eligible.
    commission_eligible = models.BooleanField(default=True)
    # When commission runs and at what rate (bhoopal, 13 Dec 2026): from a
    # start month (blank = when these terms start) to an optional last
    # month, at a percentage of the normal sales commission (100 = same).
    commission_from_year = models.IntegerField(null=True, blank=True)
    commission_from_month = models.IntegerField(null=True, blank=True)
    commission_until_year = models.IntegerField(null=True, blank=True)
    commission_until_month = models.IntegerField(null=True, blank=True)
    commission_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('100'))
    # Which date a case counts on for this person (bhoopal, 13 Dec 2026):
    # its approval date or its funded date. Set here only; blank = approval.
    BASIS_APPROVED = 'approved'
    BASIS_FUNDED = 'funded'
    BASIS_CHOICES = [(BASIS_APPROVED, 'Paid on approval'), (BASIS_FUNDED, 'Paid when funded')]
    commission_basis = models.CharField(max_length=10, choices=BASIS_CHOICES, blank=True)
    # The salary registered with MOHRE (UAE staff only). When a month's pay
    # comes out below it, this is paid and the difference is recovered from
    # later months (payroll.services_mohre_floor).
    mohre_salary = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # Basic salary as per the MOHRE employment contract: what end-of-service
    # gratuity and leave encashment are worked out on (UAE only). Entered
    # here only (bhoopal, 13 Dec 2026: one place per input); older contract
    # figures on the profile's salary revisions still count until a pay-terms
    # figure exists (services_pay_terms.contract_basic).
    contract_basic = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    reason = models.CharField(max_length=255)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING,
                              db_index=True)
    requested_by = models.CharField(max_length=150)
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-effective_year', '-effective_month', '-requested_at']

    def clean(self):
        if bool(self.employee_id) == bool(self.remote_employee_id):
            raise ValidationError('Set exactly one of employee / remote_employee.')
        if not 1 <= int(self.effective_month or 0) <= 12:
            raise ValidationError({'effective_month': 'Month must be 1-12.'})
        if self.regular_salary is None or self.regular_salary < 0:
            raise ValidationError({'regular_salary': 'Give the regular salary.'})
        if self.work_mode == self.MODE_REMOTE and self.region == self.REGION_UAE:
            if self.remote_rule not in (self.REMOTE_HALF, self.REMOTE_AGREED):
                raise ValidationError({'remote_rule': 'Choose 50% or an agreed amount.'})
            if self.remote_rule == self.REMOTE_AGREED and not (self.agreed_amount and self.agreed_amount > 0):
                raise ValidationError({'agreed_amount': 'Give the agreed amount.'})

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def effective_index(self):
        return self.effective_year * 12 + self.effective_month - 1

    @property
    def uae_remote(self):
        return self.region == self.REGION_UAE and self.work_mode == self.MODE_REMOTE

    @property
    def monthly_salary(self):
        """What the profile salary should be under these terms."""
        if self.uae_remote:
            if self.remote_rule == self.REMOTE_AGREED and self.agreed_amount:
                return self.agreed_amount
            return (self.regular_salary / 2).quantize(Decimal('0.01'))
        return self.regular_salary

    def commission_window(self):
        """(first, last) month indexes commission is paid in; last None = open."""
        first = (self.commission_from_year * 12 + self.commission_from_month - 1
                 if self.commission_from_year and self.commission_from_month else self.effective_index)
        last = (self.commission_until_year * 12 + self.commission_until_month - 1
                if self.commission_until_year and self.commission_until_month else None)
        return first, last

    def commission_share(self, year, month):
        """Fraction of the normal sales commission paid for (year, month)."""
        if not self.commission_eligible:
            return 0.0
        first, last = self.commission_window()
        idx = year * 12 + month - 1
        if idx < first or (last is not None and idx > last):
            return 0.0
        return float(self.commission_percent) / 100

    def commission_summary(self):
        if not self.commission_eligible:
            return 'no commission'
        bits = ['commission on sales']
        if self.commission_percent != Decimal('100'):
            bits.append(f'at {self.commission_percent.normalize():f}% of the sales rate')
        first, last = self.commission_window()
        if first != self.effective_index:
            bits.append(f'from {first % 12 + 1:02d}/{first // 12}')
        if last is not None:
            bits.append(f'until {last % 12 + 1:02d}/{last // 12}')
        if self.commission_basis:
            bits.append('(' + self.get_commission_basis_display().lower() + ')')
        return ' '.join(bits)

    def summary(self):
        bits = [self.get_region_display(), self.get_pay_type_display()]
        if self.uae_remote:
            bits.append('remote, ' + (f'agreed {self.agreed_amount}' if self.remote_rule == self.REMOTE_AGREED
                                      else '50% of regular salary'))
        elif self.work_mode == self.MODE_REMOTE:
            bits.append('remote')
        bits.append(f'{self.currency} {self.monthly_salary:,.2f} a month')
        bits.append(self.commission_summary())
        if self.region == self.REGION_UAE and self.mohre_salary:
            bits.append(f'MOHRE salary {self.mohre_salary:,.2f}')
        if self.contract_basic is not None:
            bits.append(f'contract basic {self.contract_basic:,.2f}')
        return ', '.join(bits)


class PayTermsReview(models.Model):
    """Accounts' monthly check, before the payroll run is submitted, that
    every pay-term change for the month is on the profiles (bhoopal, 13 Dec
    2026). Holds the list of changes and whether it was emailed."""
    year = models.IntegerField()
    month = models.IntegerField()
    confirmed_by = models.CharField(max_length=150)
    confirmed_at = models.DateTimeField(auto_now_add=True)
    no_changes = models.BooleanField(default=False)
    note = models.TextField(blank=True)
    changes = models.JSONField(default=list)
    emailed_to = models.CharField(max_length=500, blank=True)
    email_status = models.CharField(max_length=255, blank=True)

    class Meta:
        unique_together = [('year', 'month')]


class PayCorrection(models.Model):
    """A pay change for a month that was already approved, frozen or paid
    (bhoopal, 13 Dec 2026, "late changes become next-month corrections").

    The closed month keeps the figure that was approved; the difference the
    late change makes is posted as an addition or deduction in the person's
    next open month, waiting for HR's check like any hand entry. Mark as Paid
    for the closed month pays the approved figure, i.e. without this amount.
    """
    employee = models.ForeignKey('attendance.Employee', on_delete=models.PROTECT,
                                 null=True, blank=True, related_name='pay_corrections')
    remote_employee = models.ForeignKey('attendance.RemoteEmployee', on_delete=models.PROTECT,
                                        null=True, blank=True, related_name='pay_corrections')
    source_year = models.PositiveSmallIntegerField()
    source_month = models.PositiveSmallIntegerField()
    day = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=255)
    pay_before = models.DecimalField(max_digits=12, decimal_places=2)
    pay_after = models.DecimalField(max_digits=12, decimal_places=2)
    amount = models.DecimalField(max_digits=12, decimal_places=2,
                                 help_text='pay_after - pay_before; positive is owed to the person')
    target_year = models.PositiveSmallIntegerField()
    target_month = models.PositiveSmallIntegerField()
    deduction_entry = models.ForeignKey('payroll.DeductionEntry', on_delete=models.SET_NULL,
                                        null=True, blank=True, related_name='+')
    created_by = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['source_year', 'source_month'])]

    @property
    def person(self):
        return self.employee or self.remote_employee

    def __str__(self):
        return f'{self.person} {self.source_month:02d}/{self.source_year}: {self.amount}'


# ── Commission engine (bhoopal, 13 Dec 2026) ─────────────────────────────────
# Commission is worked out apart from payroll: each approved or funded case
# from the Submission Tracker is priced at its bank's payout rate, the target
# and contest rules are applied, and the result is one statement per person
# per month. Accounts prepares it, HR checks it, Management approves it; only
# an approved statement reaches payroll, in the Commission columns that are
# already there. See services_commission.py.

class RuleApprovalMixin(StepHistory):
    """Maker and approver fields shared by Business Rules rows. A row from
    anyone who can't approve stays pending until an admin with the
    Approvals section or a super admin (not the maker) approves it."""
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    RULE_STATUS_CHOICES = [(STATUS_PENDING, 'Waiting for approval'),
                           (STATUS_APPROVED, 'Approved'),
                           (STATUS_REJECTED, 'Rejected')]
    status = models.CharField(max_length=10, choices=RULE_STATUS_CHOICES, default=STATUS_PENDING)
    reason = models.CharField(max_length=255, blank=True, help_text='Why the rule is set or changed')
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)

    class Meta:
        abstract = True


class PayoutRate(RuleApprovalMixin):
    """What one case at one bank pays the agent, from a payroll month on.

    Account opening pays a fixed amount per case, in the agent's currency.
    A loan pays a percentage of the disbursed amount (AED), converted to
    the agent's currency at that month's exchange rate. `pay_on` is no
    longer read: whether a case counts on approval or funding is set per
    person on Pay terms (commission_basis, 13 Dec 2026).
    Never edited: a new rate is a new row from a later (or the same) month.
    """
    PRODUCT_ACCOUNT = 'account'
    PRODUCT_LOAN = 'loan'
    PRODUCT_CHOICES = [(PRODUCT_ACCOUNT, 'Account opening'), (PRODUCT_LOAN, 'Loan')]
    PAY_ON_APPROVED = 'approved'
    PAY_ON_FUNDED = 'funded'
    PAY_ON_CHOICES = [(PAY_ON_APPROVED, 'When approved'), (PAY_ON_FUNDED, 'When funded')]

    bank = models.ForeignKey(Bank, on_delete=models.PROTECT, related_name='payout_rates')
    product = models.CharField(max_length=10, choices=PRODUCT_CHOICES)
    pay_on = models.CharField(max_length=10, choices=PAY_ON_CHOICES, default=PAY_ON_APPROVED)
    effective_year = models.IntegerField()
    effective_month = models.IntegerField(help_text='1-12')
    amount_aed = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    amount_inr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    amount_npr = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    percent = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True,
                                  help_text='Loans: % of the disbursed amount')

    class Meta:
        ordering = ['bank__name', 'product', '-effective_year', '-effective_month', '-id']
        indexes = [models.Index(fields=['bank', 'product', 'status'])]

    def clean(self):
        if not (1 <= int(self.effective_month or 0) <= 12):
            raise ValidationError({'effective_month': 'Month must be 1 to 12.'})
        if self.product == self.PRODUCT_LOAN:
            if self.percent is None or self.percent <= 0 or self.percent > 100:
                raise ValidationError({'percent': 'A loan rate needs a percentage above 0 and up to 100.'})
        else:
            amounts = [a for a in (self.amount_aed, self.amount_inr, self.amount_npr) if a is not None]
            if not amounts:
                raise ValidationError('An account-opening rate needs an amount in at least one currency.')
            if any(a < 0 for a in amounts):
                raise ValidationError('Amounts cannot be negative.')

    def amount_for(self, currency):
        return {'AED': self.amount_aed, 'INR': self.amount_inr, 'NPR': self.amount_npr}.get(currency)

    def summary(self):
        if self.product == self.PRODUCT_LOAN:
            return f'{self.percent}% of the loan'
        parts = [f'{c} {a}' for c, a in (('AED', self.amount_aed), ('INR', self.amount_inr),
                                         ('NPR', self.amount_npr)) if a is not None]
        return ' / '.join(parts) + ' per account'

    def __str__(self):
        return (f'{self.bank.name} {self.get_product_display()} from '
                f'{self.effective_month:02d}/{self.effective_year}: {self.summary()}')


class CaseUpload(StepHistory):
    """One batch of cases: a file uploaded by hand or one Submission Tracker
    import. Its new cases count, and its changes to cases already counted
    are applied, only once an approver other than the importer accepts it
    (bhoopal, 13 Dec 2026: every import is checked)."""
    STATUS_PENDING = 'pending'
    STATUS_ACCEPTED = 'accepted'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [(STATUS_PENDING, 'Waiting for approval'), (STATUS_ACCEPTED, 'Accepted'),
                      (STATUS_REJECTED, 'Rejected')]
    file_name = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64, blank=True)
    rows = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    problems = models.JSONField(default=list, blank=True)
    source = models.CharField(max_length=10, default='upload')
    # Changes to cases that already count, applied on acceptance:
    # [{'case_ref': ..., 'fields': {...}, 'before': {...}}]
    pending_changes = models.JSONField(default=list, blank=True)
    uploaded_by = models.CharField(max_length=150)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return f'{self.file_name} ({self.rows} cases, {self.get_status_display()})'


class CommissionCase(models.Model):
    """One approved or funded case from the Submission Tracker (or a file)."""
    SOURCE_TRACKER = 'tracker'
    SOURCE_UPLOAD = 'upload'
    SOURCE_CHOICES = [(SOURCE_TRACKER, 'Submission Tracker'), (SOURCE_UPLOAD, 'File upload')]

    case_ref = models.CharField(max_length=80, unique=True,
                                help_text="The tracker's own case id")
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    upload = models.ForeignKey(CaseUpload, on_delete=models.CASCADE, null=True, blank=True,
                               related_name='cases')
    employee = models.ForeignKey('attendance.Employee', on_delete=models.PROTECT,
                                 null=True, blank=True, related_name='commission_cases')
    remote_employee = models.ForeignKey('attendance.RemoteEmployee', on_delete=models.PROTECT,
                                        null=True, blank=True, related_name='commission_cases')
    bank = models.ForeignKey(Bank, on_delete=models.PROTECT, related_name='commission_cases')
    product = models.CharField(max_length=10, choices=PayoutRate.PRODUCT_CHOICES)
    customer = models.CharField(max_length=150, blank=True)
    approved_on = models.DateField(null=True, blank=True)
    funded_on = models.DateField(null=True, blank=True)
    loan_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True,
                                      help_text='Disbursed amount, AED (loans)')
    raw = models.JSONField(default=dict, blank=True)
    imported_by = models.CharField(max_length=150, blank=True)
    imported_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['approved_on', 'funded_on', 'id']
        indexes = [models.Index(fields=['employee', 'approved_on']),
                   models.Index(fields=['remote_employee', 'approved_on'])]

    def clean(self):
        if bool(self.employee_id) == bool(self.remote_employee_id):
            raise ValidationError('Set exactly one of employee / remote_employee.')

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def counts(self):
        """A case counts once its import batch has been accepted."""
        return self.upload is not None and self.upload.status == CaseUpload.STATUS_ACCEPTED

    def __str__(self):
        return f'{self.case_ref} {self.bank.name} {self.get_product_display()}'


class CommissionStatement(StepHistory):
    """One person's commission for one payroll month: Accounts prepares it,
    HR checks it, Management approves it. Payroll uses `commission` only
    once the statement is approved; until then today's calculation stands."""
    STATUS_DRAFT = 'draft'
    STATUS_CHECKED = 'checked'
    STATUS_APPROVED = 'approved'
    STATUS_CHOICES = [(STATUS_DRAFT, 'Prepared, awaiting HR check'),
                      (STATUS_CHECKED, 'Checked, awaiting approval'),
                      (STATUS_APPROVED, 'Approved')]

    employee = models.ForeignKey('attendance.Employee', on_delete=models.PROTECT,
                                 null=True, blank=True, related_name='commission_statements')
    remote_employee = models.ForeignKey('attendance.RemoteEmployee', on_delete=models.PROTECT,
                                        null=True, blank=True, related_name='commission_statements')
    year = models.IntegerField()
    month = models.IntegerField()
    currency = models.CharField(max_length=3, default='AED')
    period_start = models.DateField()
    period_end = models.DateField()
    commission = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cases_counted = models.PositiveIntegerField(default=0)
    cases_paid = models.PositiveIntegerField(default=0)
    target = models.JSONField(null=True, blank=True)
    lines = models.JSONField(default=list, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    prepared_by = models.CharField(max_length=150, blank=True)
    prepared_at = models.DateTimeField(null=True, blank=True)
    checked_by = models.CharField(max_length=150, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-year', '-month', 'id']
        constraints = [
            models.UniqueConstraint(fields=['employee', 'year', 'month'],
                                    condition=models.Q(employee__isnull=False),
                                    name='unique_inhouse_commission_statement'),
            models.UniqueConstraint(fields=['remote_employee', 'year', 'month'],
                                    condition=models.Q(remote_employee__isnull=False),
                                    name='unique_remote_commission_statement'),
        ]

    @property
    def person(self):
        return self.employee or self.remote_employee

    def __str__(self):
        return f'{self.person} {self.month:02d}/{self.year}: {self.currency} {self.commission}'


class BankStatementLine(models.Model):
    """One line of a bank statement checked on the Payment check page
    (bhoopal, 13 Dec 2026). Saved when the statement is matched, with the
    result its reference got, so an auditor can see later how each payment
    was matched. The file itself is still not stored. Never edited."""
    RESULT_CHOICES = [
        ('Matched', 'Matched'),
        ('Amounts differ', 'Amounts differ'),
        ('Only on the statement', 'Only on the statement'),
    ]
    upload = models.ForeignKey('attendance.UploadRecord', on_delete=models.PROTECT, null=True, blank=True,
                               related_name='statement_lines')
    year = models.PositiveIntegerField()
    month = models.PositiveSmallIntegerField()
    line_no = models.PositiveIntegerField(help_text='Order of the line in the statement, from 1')
    reference = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    result = models.CharField(max_length=30, choices=RESULT_CHOICES)
    app_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True,
                                     help_text="The app's bank total for this reference when checked")
    checked_by = models.CharField(max_length=150)
    checked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-checked_at', 'line_no']
        indexes = [models.Index(fields=['year', 'month'], name='payroll_stmtline_ym_idx')]

    def __str__(self):
        return f'{self.month:02d}/{self.year} line {self.line_no}: {self.reference} {self.amount} ({self.result})'
