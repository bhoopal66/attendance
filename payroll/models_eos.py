"""
End-of-service / final settlement — Taamul People Compass (D13–D20, 27 Aug 2026).

Imported into payroll/models.py with one line:
    from .models_eos import *  # noqa

Rules carried from the project's non-negotiables:
  * dual employee FK (employee + remote_employee), exactly one, enforced in clean()
  * snapshots immutable — once a settlement is approved its lines do not change;
    a correction is a new line with a reason
  * no conditional unique index (MySQL) — "one open settlement per person" is
    enforced in clean(), not at the database
  * statutory numbers live in a versioned row with a mandatory legal_reference,
    never in code
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from datetime import timedelta
from django.utils import timezone

from attendance.models import Employee, RemoteEmployee

__all__ = [
    "GratuityRuleVersion", "GratuityRuleTier",
    "FinalSettlement", "FinalSettlementLine", "SettlementPayment",
    "EXIT_TYPES", "SETTLEMENT_STATUSES", "SETTLEMENT_PAYMENT_METHODS", "SETTLEMENT_CLOSE_AFTER_DAYS",
]

JURISDICTION_CHOICES = [
    ("mohre", "MOHRE (company visa)"),
    ("own_visa", "UAE own / spouse visa"),
    ("offshore", "Non-UAE / offshore"),
]

VISA_SPONSOR_CHOICES = [
    ("taamul", "Taamul"), ("ontime", "OnTime"), ("jumbo", "Jumbo"),
    ("own", "Own visa"), ("spouse", "Spouse visa"),
]

EXIT_TYPES = [
    ("resignation", "Resignation"),
    ("termination", "Termination"),
    ("contract_end", "End of contract"),
    ("other", "Other"),
]

SETTLEMENT_STATUSES = [
    ("draft", "Draft"),
    ("approved", "Approved"),
    ("partly_paid", "Partly paid"),
    ("paid", "Paid"),
    ("closed", "Closed"),
    ("reopened", "Re-opened for correction"),
    ("cancelled", "Cancelled"),
]
# D22 (bhoopal, 27 Aug): a fully paid settlement may be closed by HR once six months
# have passed since the LAST payment; closed is immutable until an admin re-opens it.
SETTLEMENT_CLOSE_AFTER_DAYS = 183
_OPEN_STATUSES = ("draft", "approved", "partly_paid")

SETTLEMENT_PAYMENT_METHODS = [
    ("bank", "Bank transfer"), ("wps", "WPS"), ("cash", "Cash"), ("cheque", "Cheque"),
]


# ---------------------------------------------------------------------------
# Gratuity rule (versioned, effective-dated, legal reference mandatory)
# ---------------------------------------------------------------------------

class GratuityRuleVersion(models.Model):
    name = models.CharField(max_length=120)
    legal_reference = models.CharField(
        max_length=255,
        help_text="Mandatory. The article(s) this version implements. A rule with no reference cannot be activated.")
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)
    jurisdictions = models.JSONField(
        default=list, help_text='List of labour_jurisdiction keys this rule governs, e.g. ["mohre","own_visa"]')
    cap_years = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("2"))
    min_service_months = models.PositiveSmallIntegerField(default=12)
    daily_divisor = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("30"))
    year_divisor = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("365"))
    is_active = models.BooleanField(default=False)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-effective_from"]
        verbose_name = "Gratuity rule version"

    def __str__(self):
        return f"{self.name} (from {self.effective_from})"

    def clean(self):
        if self.is_active and not (self.legal_reference or "").strip():
            raise ValidationError({"legal_reference": "A gratuity rule cannot be active without a legal reference."})
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValidationError({"effective_to": "effective_to precedes effective_from."})
        if not isinstance(self.jurisdictions, list) or not self.jurisdictions:
            raise ValidationError({"jurisdictions": "At least one jurisdiction is required."})

    def to_rule(self):
        """Build the pure eos_rules.GratuityRule from this row."""
        from .eos_rules import GratuityRule, Tier
        tiers = tuple(
            Tier(Decimal(t.from_years), Decimal(t.to_years) if t.to_years is not None else None,
                 Decimal(t.days_per_year))
            for t in self.tiers.order_by("from_years"))
        return GratuityRule(
            legal_reference=self.legal_reference, effective_from=self.effective_from, tiers=tiers,
            cap_years=Decimal(self.cap_years), min_service_months=self.min_service_months,
            daily_divisor=Decimal(self.daily_divisor), year_divisor=Decimal(self.year_divisor),
            jurisdictions=tuple(self.jurisdictions))

    @classmethod
    def effective_on(cls, on_date, jurisdiction):
        """The single active version governing this jurisdiction on this date, or None."""
        qs = cls.objects.filter(is_active=True, effective_from__lte=on_date).filter(
            models.Q(effective_to__isnull=True) | models.Q(effective_to__gte=on_date))
        for row in qs.order_by("-effective_from"):
            if jurisdiction in (row.jurisdictions or []):
                return row
        return None


class GratuityRuleTier(models.Model):
    rule = models.ForeignKey(GratuityRuleVersion, on_delete=models.CASCADE, related_name="tiers")
    from_years = models.DecimalField(max_digits=5, decimal_places=2)
    to_years = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
                                   help_text="Exclusive upper bound. Blank = open-ended (last tier).")
    days_per_year = models.DecimalField(max_digits=5, decimal_places=2)

    class Meta:
        ordering = ["from_years"]
        unique_together = ("rule", "from_years")

    def __str__(self):
        hi = "+" if self.to_years is None else f"–{self.to_years}"
        return f"{self.from_years}{hi} yrs: {self.days_per_year} days/yr"


# ---------------------------------------------------------------------------
# Final settlement
# ---------------------------------------------------------------------------

class _DualEmployeeMixin(models.Model):
    employee = models.ForeignKey(Employee, null=True, blank=True, on_delete=models.PROTECT,
                                 related_name="%(class)s_set")
    remote_employee = models.ForeignKey(RemoteEmployee, null=True, blank=True, on_delete=models.PROTECT,
                                        related_name="%(class)s_set")

    class Meta:
        abstract = True

    def clean(self):
        if bool(self.employee_id) == bool(self.remote_employee_id):
            raise ValidationError("Exactly one of employee / remote_employee must be set.")

    @property
    def person(self):
        return self.employee or self.remote_employee

    @property
    def is_remote(self):
        return self.remote_employee_id is not None


class FinalSettlement(_DualEmployeeMixin):
    """One record per exit. The calculation is frozen as of resignation_date (D17)."""
    resignation_date = models.DateField(help_text="D17: this is the settlement date. Everything is computed as of it.")
    exit_type = models.CharField(max_length=20, choices=EXIT_TYPES, default="resignation")
    unpaid_days_excluded = models.PositiveIntegerField(
        default=0, help_text="Art. 51(4): unpaid absence days excluded from the service period.")
    include_unpaid_salary = models.BooleanField(
        default=True,
        help_text="False when the leaving month was already paid through regular payroll (double-pay guard).")

    regime = models.CharField(max_length=20, blank=True)
    regime_reason = models.CharField(max_length=255, blank=True)
    labour_jurisdiction = models.CharField(max_length=20, blank=True)
    visa_sponsor = models.CharField(max_length=20, blank=True)
    rule_version = models.ForeignKey(GratuityRuleVersion, null=True, blank=True, on_delete=models.PROTECT)

    calculation = models.JSONField(default=dict, help_text="Frozen breakdown from eos_rules — the audit copy.")
    currency = models.CharField(max_length=3, default="AED")
    total_earnings = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total_deductions = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    net_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    is_complete = models.BooleanField(default=False, help_text="False while any line is unevaluated.")
    due_by = models.DateField(null=True, blank=True, help_text="Art. 53: 14 days from end of service.")

    status = models.CharField(max_length=20, choices=SETTLEMENT_STATUSES, default="draft")
    prepared_by = models.CharField(max_length=150, blank=True)
    prepared_at = models.DateTimeField(auto_now_add=True)
    approved_by = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.CharField(max_length=150, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.TextField(blank=True)
    # D22 close / re-open trail
    closed_by = models.CharField(max_length=150, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    close_note = models.TextField(blank=True)
    reopened_by = models.CharField(max_length=150, blank=True)
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopen_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-resignation_date", "-id"]
        indexes = [models.Index(fields=["status", "resignation_date"])]

    def __str__(self):
        return f"Settlement #{self.pk} — {self.person} — {self.resignation_date}"

    # ---- lifecycle guards ------------------------------------------------
    def clean(self):
        super().clean()
        if self.pk is None or self.status in _OPEN_STATUSES:
            # one open settlement per person; MySQL has no partial index so this lives here
            qs = FinalSettlement.objects.filter(status__in=_OPEN_STATUSES)
            qs = qs.filter(employee_id=self.employee_id) if self.employee_id else qs.filter(remote_employee_id=self.remote_employee_id)
            if self.pk:
                qs = qs.exclude(pk=self.pk)
            if self.status in _OPEN_STATUSES and qs.exists():
                raise ValidationError("An open settlement already exists for this employee.")
        person = self.person
        if person is not None and person.joining_date and self.resignation_date < person.joining_date:
            raise ValidationError({"resignation_date": "Resignation date precedes joining date."})

    @property
    def is_locked(self):
        return self.status in ("approved", "partly_paid", "paid", "closed", "reopened", "cancelled")

    @property
    def amount_paid(self):
        return sum((p.amount for p in self.payments.all()), Decimal("0"))

    @property
    def outstanding(self):
        return max(Decimal("0"), self.net_amount - self.amount_paid)

    @property
    def days_since_exit(self):
        return (timezone.localdate() - self.resignation_date).days

    # ---- D22 close eligibility -------------------------------------------
    @property
    def last_payment_date(self):
        pays = list(self.payments.all())
        return max((p.payment_date for p in pays), default=None)

    @property
    def close_eligible_from(self):
        """Six months after the last payment; for a nil-net settlement (nothing was ever
        paid) six months after approval. None while anything is still outstanding."""
        if self.status not in ("paid", "reopened") or self.outstanding > 0:
            return None
        anchor = self.last_payment_date or (self.approved_at.date() if self.approved_at else None)
        if anchor is None:
            return None
        return anchor + timedelta(days=SETTLEMENT_CLOSE_AFTER_DAYS)

    @property
    def can_close(self):
        d = self.close_eligible_from
        return d is not None and timezone.localdate() >= d


class FinalSettlementLine(models.Model):
    KINDS = [("auto", "Computed"), ("manual", "Manual")]
    settlement = models.ForeignKey(FinalSettlement, on_delete=models.CASCADE, related_name="lines")
    kind = models.CharField(max_length=10, choices=KINDS, default="auto")
    code = models.CharField(max_length=40)
    label = models.CharField(max_length=150)
    amount = models.DecimalField(max_digits=14, decimal_places=2, help_text="Signed: + earning, − deduction")
    status = models.CharField(max_length=20, default="computed")   # computed / unevaluated / not_applicable / manual
    reason = models.TextField(blank=True)
    entered_by = models.CharField(max_length=150, blank=True)
    entered_at = models.DateTimeField(auto_now_add=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return f"{self.label}: {self.amount}"

    def clean(self):
        if self.kind == "manual":
            if not (self.reason or "").strip():
                raise ValidationError({"reason": "A manual settlement line needs a reason."})
            if not (self.entered_by or "").strip():
                raise ValidationError({"entered_by": "A manual settlement line needs entered_by."})
            if self.amount == 0:
                raise ValidationError({"amount": "A manual settlement line cannot be zero."})
        if self.settlement_id and self.settlement.is_locked and self.pk is None and self.kind != "manual":
            raise ValidationError("Computed lines cannot be added after approval.")
        if self.settlement_id and self.pk is None and self.settlement.status == "closed":
            raise ValidationError("The settlement is closed. An admin must re-open it before corrections.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class SettlementPayment(models.Model):
    """D19: accounted in the month of payment; stamped with days after exit; up to one year."""
    settlement = models.ForeignKey(FinalSettlement, on_delete=models.PROTECT, related_name="payments")
    payment_date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    method = models.CharField(max_length=10, choices=SETTLEMENT_PAYMENT_METHODS, default="bank")
    reference = models.CharField(max_length=120, blank=True, help_text="Bank ref / cheque no. / WPS batch")
    payment_splits = models.JSONField(null=True, blank=True,
                                      help_text="Same shape as PaidSalaryRecord.payment_splits when split across methods.")
    accounting_year = models.PositiveSmallIntegerField()
    accounting_month = models.PositiveSmallIntegerField()
    days_after_exit = models.IntegerField()
    voucher_number = models.CharField(max_length=20, blank=True, unique=True, null=True)
    paid_by = models.CharField(max_length=150)
    paid_at = models.DateTimeField(auto_now_add=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["payment_date", "id"]
        indexes = [models.Index(fields=["accounting_year", "accounting_month"])]

    def __str__(self):
        return f"{self.voucher_number or 'SV-?'} {self.amount} on {self.payment_date}"

    def clean(self):
        if self.amount is None or self.amount <= 0:
            raise ValidationError({"amount": "A settlement payment must be positive."})
        if self.settlement_id:
            s = self.settlement
            if s.status not in ("approved", "partly_paid", "reopened"):
                raise ValidationError("Payments can only be recorded against an approved or re-opened settlement.")
            if self.payment_date < s.resignation_date:
                raise ValidationError({"payment_date": "Payment date precedes the resignation date."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)
