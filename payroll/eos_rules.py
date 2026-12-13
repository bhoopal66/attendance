"""
End-of-service (gratuity) and final-settlement arithmetic — Taamul People Compass.

Pure module. No Django imports, no database. Every function takes plain values
and returns plain values, so it is testable in isolation and the Django layer
(services_eos.py) is only wiring: it fetches the inputs, calls this, stores the
result.

Legal basis (D13/D14/D15, bhoopal 27 Aug 2026):
  Federal Decree-Law No. 33 of 2021, Art. 51 — gratuity on last BASIC wage;
    21 days per year for the first five years, 30 days per year thereafter;
    pro-rata for fractions once one year is complete; unpaid absence days are
    not counted in the period of service; total capped at two years' wage.
  Art. 29 — unused annual leave encashed at basic wage (D15).
  Art. 53 — dues payable within 14 days of the end of service.
  Cabinet Resolution No. 1 of 2022 — daily wage = monthly basic / 30.

Regime is decided by labour jurisdiction only (D13): every UAE visa holder,
company- or own/spouse-sponsored, gets the statutory formula. Sponsor is
recorded for the settlement narrative, never consulted for the number (D14).

Three outcomes, never two: a computation that cannot be made returns
``unevaluated`` with a reason. Zero is never used to mean "unknown".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

# ----------------------------------------------------------------------------
# Regime
# ----------------------------------------------------------------------------

STATUTORY = "statutory"
NOT_APPLICABLE = "not_applicable"
UNEVALUATED = "unevaluated"

# Values of BaseEmployee.labour_jurisdiction (attendance 0055). If the stored
# choice keys differ, map them in services_eos — this module only knows these.
JURISDICTION_MOHRE = "mohre"
JURISDICTION_OWN_VISA = "own_visa"          # own / spouse sponsored UAE visa
JURISDICTION_OFFSHORE = "offshore"          # non-UAE / remote

VISA_SPONSORS = ("taamul", "ontime", "jumbo", "own", "spouse")
COMPANY_SPONSORS = ("taamul", "ontime", "jumbo")

_STATUTORY_JURISDICTIONS = {JURISDICTION_MOHRE, JURISDICTION_OWN_VISA}


@dataclass(frozen=True)
class RegimeDecision:
    regime: str
    reason: str
    sponsor_is_company: Optional[bool] = None


def eos_regime(labour_jurisdiction: Optional[str],
               visa_sponsor: Optional[str] = None) -> RegimeDecision:
    """D13: jurisdiction alone decides. Sponsor is annotated, not consulted."""
    j = (labour_jurisdiction or "").strip().lower()
    s = (visa_sponsor or "").strip().lower() or None
    sponsor_company = (s in COMPANY_SPONSORS) if s else None

    if not j:
        return RegimeDecision(UNEVALUATED, "labour jurisdiction not recorded", sponsor_company)
    if j in _STATUTORY_JURISDICTIONS:
        return RegimeDecision(STATUTORY, "UAE labour law, Art. 51", sponsor_company)
    if j == JURISDICTION_OFFSHORE:
        return RegimeDecision(NOT_APPLICABLE, "non-UAE employment; no UAE end-of-service benefit", sponsor_company)
    return RegimeDecision(UNEVALUATED, f"unknown labour jurisdiction '{labour_jurisdiction}'", sponsor_company)


# ----------------------------------------------------------------------------
# Rule version
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Tier:
    from_years: Decimal          # inclusive
    to_years: Optional[Decimal]  # exclusive; None = open-ended
    days_per_year: Decimal


@dataclass(frozen=True)
class GratuityRule:
    legal_reference: str
    effective_from: date
    tiers: tuple
    cap_years: Decimal = Decimal("2")          # total ≤ cap_years × 12 × basic
    min_service_months: int = 12               # nothing below this
    daily_divisor: Decimal = Decimal("30")     # basic / 30 = daily wage
    year_divisor: Decimal = Decimal("365")     # service days / 365 = years
    jurisdictions: tuple = (JURISDICTION_MOHRE, JURISDICTION_OWN_VISA)

    def __post_init__(self):
        if not self.legal_reference.strip():
            raise ValueError("a gratuity rule with no legal_reference cannot exist")
        if not self.tiers:
            raise ValueError("a gratuity rule needs at least one tier")
        # tiers must be contiguous from 0 and end open
        expected = Decimal(0)
        for t in self.tiers:
            if t.from_years != expected:
                raise ValueError(f"tier gap: expected from_years={expected}, got {t.from_years}")
            expected = t.to_years
        if expected is not None:
            raise ValueError("last tier must be open-ended (to_years=None)")


def statutory_rule_2021() -> GratuityRule:
    """The seed row. Art. 51(2)(a)/(b), Art. 51(5) cap, Art. 51(3) pro-rata."""
    return GratuityRule(
        legal_reference="Federal Decree-Law No. 33 of 2021, Art. 51; Cabinet Resolution No. 1 of 2022",
        effective_from=date(2022, 2, 2),
        tiers=(
            Tier(Decimal(0), Decimal(5), Decimal(21)),
            Tier(Decimal(5), None, Decimal(30)),
        ),
    )


# ----------------------------------------------------------------------------
# Service period
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class ServicePeriod:
    joining_date: date
    last_working_date: date
    calendar_days: int          # inclusive of both ends
    unpaid_days: int            # Art. 51(4) / Art. 33(2): excluded
    counted_days: int
    years: Decimal              # counted_days / year_divisor, 6 dp


def service_period(joining_date: Optional[date],
                   last_working_date: Optional[date],
                   unpaid_days: int = 0,
                   year_divisor: Decimal = Decimal("365")) -> ServicePeriod:
    if joining_date is None:
        raise ValueError("joining_date not recorded")
    if last_working_date is None:
        raise ValueError("last_working_date not recorded")
    if last_working_date < joining_date:
        raise ValueError("last_working_date precedes joining_date")
    if unpaid_days < 0:
        raise ValueError("unpaid_days cannot be negative")
    calendar_days = (last_working_date - joining_date).days + 1
    counted = max(0, calendar_days - unpaid_days)
    years = (Decimal(counted) / year_divisor).quantize(Decimal("0.000001"))
    return ServicePeriod(joining_date, last_working_date, calendar_days,
                         unpaid_days, counted, years)


# ----------------------------------------------------------------------------
# Gratuity
# ----------------------------------------------------------------------------

_CENT = Decimal("0.01")


def _money(x: Decimal) -> Decimal:
    return x.quantize(_CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class TierLine:
    from_years: Decimal
    to_years: Optional[Decimal]
    years_in_tier: Decimal
    days_per_year: Decimal
    days: Decimal
    amount: Decimal


@dataclass(frozen=True)
class GratuityResult:
    status: str                       # 'eligible' | 'ineligible' | 'unevaluated'
    reason: str
    basic_monthly: Optional[Decimal]
    daily_wage: Optional[Decimal]
    service_years: Optional[Decimal]
    tiers: tuple = ()
    gross_days: Decimal = Decimal(0)
    uncapped: Decimal = Decimal(0)
    cap: Optional[Decimal] = None
    cap_applied: bool = False
    amount: Decimal = Decimal(0)


def gratuity(basic_monthly: Optional[Decimal],
             period: Optional[ServicePeriod],
             rule: GratuityRule) -> GratuityResult:
    """Art. 51. Basic wage only; tiers by years of counted service; capped."""
    if basic_monthly is None:
        return GratuityResult("unevaluated", "no approved basic wage on file", None, None,
                              period.years if period else None)
    if basic_monthly <= 0:
        return GratuityResult("unevaluated", "basic wage is zero or negative", basic_monthly, None,
                              period.years if period else None)
    if period is None:
        return GratuityResult("unevaluated", "service period could not be determined",
                              basic_monthly, None, None)

    daily = basic_monthly / rule.daily_divisor
    years = period.years
    min_years = Decimal(rule.min_service_months) / Decimal(12)
    if years < min_years:
        return GratuityResult("ineligible",
                              f"{period.counted_days} counted days of service; "
                              f"Art. 51 requires {rule.min_service_months} months",
                              basic_monthly, _money(daily), years)

    lines = []
    total_days = Decimal(0)
    for t in rule.tiers:
        upper = t.to_years if t.to_years is not None else years
        in_tier = max(Decimal(0), min(years, upper) - t.from_years)
        if in_tier <= 0:
            continue
        days = in_tier * t.days_per_year
        amt = daily * days
        lines.append(TierLine(t.from_years, t.to_years, in_tier, t.days_per_year,
                              days.quantize(Decimal("0.0001")), _money(amt)))
        total_days += days

    uncapped = daily * total_days
    cap = basic_monthly * Decimal(12) * rule.cap_years
    capped = uncapped > cap
    amount = cap if capped else uncapped
    return GratuityResult("eligible", "Art. 51(2)", basic_monthly, _money(daily), years,
                          tuple(lines), total_days.quantize(Decimal("0.0001")),
                          _money(uncapped), _money(cap), capped, _money(amount))


# ----------------------------------------------------------------------------
# Leave encashment (D15: basic wage, Art. 29)
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class EncashmentResult:
    status: str
    reason: str
    balance_days: Optional[Decimal]
    daily_wage: Optional[Decimal]
    amount: Decimal = Decimal(0)


def leave_encashment(basic_monthly: Optional[Decimal],
                     balance_days: Optional[Decimal],
                     daily_divisor: Decimal = Decimal("30")) -> EncashmentResult:
    if basic_monthly is None or basic_monthly <= 0:
        return EncashmentResult("unevaluated", "no approved basic wage on file", balance_days, None)
    if balance_days is None:
        return EncashmentResult("unevaluated", "leave balance not available (ledger not reconciled?)",
                                None, _money(basic_monthly / daily_divisor))
    daily = basic_monthly / daily_divisor
    days = max(Decimal(0), balance_days)     # a negative balance is a recovery, handled elsewhere
    return EncashmentResult("computed", "Art. 29, basic wage", balance_days, _money(daily),
                            _money(daily * days))


# ----------------------------------------------------------------------------
# Final settlement assembly
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class SettlementLine:
    code: str
    label: str
    amount: Decimal                  # signed: earnings +, deductions −
    status: str = "computed"
    reason: str = ""


@dataclass
class SettlementInputs:
    regime: RegimeDecision
    basic_monthly: Optional[Decimal]
    period: Optional[ServicePeriod]
    rule: GratuityRule
    unpaid_salary: Optional[Decimal] = None     # pro-rata to last working day (D11), from payroll engine
    leave_balance_days: Optional[Decimal] = None
    notice_pay: Decimal = Decimal(0)            # + pay in lieu owed to employee, − shortfall recovered
    air_ticket: Decimal = Decimal(0)            # Art. 13 repatriation, if applicable
    other_earnings: Decimal = Decimal(0)
    loan_outstanding: Decimal = Decimal(0)      # sum of unpaid LoanInstallment
    recoverable_outstanding: Decimal = Decimal(0)
    carryover_incoming: Decimal = Decimal(0)    # DeductionCarryover not yet applied
    entries_outstanding: Optional[Decimal] = Decimal(0)   # advances etc. not linked to a recoverable; None = unevaluated
    other_deductions: Decimal = Decimal(0)
    end_of_service_date: Optional[date] = None


@dataclass(frozen=True)
class Settlement:
    regime: RegimeDecision
    gratuity: Optional[GratuityResult]
    encashment: Optional[EncashmentResult]
    lines: tuple
    total_earnings: Decimal
    total_deductions: Decimal
    net: Decimal
    complete: bool                  # False if any line is unevaluated
    unevaluated: tuple              # (code, reason) pairs
    due_by: Optional[date]          # Art. 53: 14 days from end of service


def final_settlement(inp: SettlementInputs) -> Settlement:
    from datetime import timedelta
    lines = []
    unevaluated = []

    def add(code, label, amount, status="computed", reason=""):
        lines.append(SettlementLine(code, label, _money(amount), status, reason))
        if status == "unevaluated":
            unevaluated.append((code, reason))

    if inp.regime.regime == NOT_APPLICABLE:
        g = None
        e = None
        add("gratuity", "End-of-service gratuity", Decimal(0), "not_applicable", inp.regime.reason)
    elif inp.regime.regime == UNEVALUATED:
        g = None
        e = None
        add("gratuity", "End-of-service gratuity", Decimal(0), "unevaluated", inp.regime.reason)
    else:
        g = gratuity(inp.basic_monthly, inp.period, inp.rule)
        add("gratuity", "End-of-service gratuity", g.amount,
            "unevaluated" if g.status == "unevaluated" else "computed", g.reason)
        e = leave_encashment(inp.basic_monthly, inp.leave_balance_days, inp.rule.daily_divisor)
        add("leave_encashment", "Unused annual leave (Art. 29)", e.amount, e.status, e.reason)

    if inp.unpaid_salary is None:
        add("unpaid_salary", "Salary to last working day", Decimal(0), "unevaluated",
            "pro-rata salary not supplied by payroll engine")
    else:
        add("unpaid_salary", "Salary to last working day", inp.unpaid_salary)

    if inp.notice_pay:
        add("notice", "Notice period (pay in lieu / shortfall)", inp.notice_pay)
    if inp.air_ticket:
        add("air_ticket", "Repatriation ticket (Art. 13)", inp.air_ticket)
    if inp.other_earnings:
        add("other_earnings", "Other earnings", inp.other_earnings)
    if inp.loan_outstanding:
        add("loans", "Outstanding loan instalments", -abs(inp.loan_outstanding))
    if inp.recoverable_outstanding:
        add("recoverables", "Outstanding recoverables", -abs(inp.recoverable_outstanding))
    if inp.carryover_incoming:
        add("carryover", "Unapplied deduction carryover", -abs(inp.carryover_incoming))
    if inp.entries_outstanding is None:
        add("deduction_entries", "Advances and other deductions not yet recovered", Decimal(0),
            "unevaluated", "a deduction entry is in another currency")
    elif inp.entries_outstanding:
        add("deduction_entries", "Advances and other deductions not yet recovered",
            -abs(inp.entries_outstanding))
    if inp.other_deductions:
        add("other_deductions", "Other deductions", -abs(inp.other_deductions))

    earn = sum((l.amount for l in lines if l.amount > 0), Decimal(0))
    ded = sum((-l.amount for l in lines if l.amount < 0), Decimal(0))
    due = (inp.end_of_service_date + timedelta(days=14)) if inp.end_of_service_date else None
    return Settlement(inp.regime, g, e, tuple(lines), _money(earn), _money(ded),
                      _money(earn - ded), not unevaluated, tuple(unevaluated), due)


# ----------------------------------------------------------------------------
# D18 — manual lines (reason mandatory)
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class ManualLine:
    label: str
    amount: Decimal          # signed: + addition, − deduction
    reason: str
    entered_by: str

    def __post_init__(self):
        if not self.label.strip():
            raise ValueError("manual settlement line needs a label")
        if not self.reason.strip():
            raise ValueError("manual settlement line needs a reason")
        if not self.entered_by.strip():
            raise ValueError("manual settlement line needs entered_by")
        if self.amount == 0:
            raise ValueError("manual settlement line cannot be zero")


def with_manual_lines(settlement: Settlement, manual: tuple) -> Settlement:
    """Return a new Settlement with manual lines appended and totals recomputed.
    The auto lines are untouched — manual lines sit alongside, never replace."""
    lines = list(settlement.lines)
    for i, m in enumerate(manual, 1):
        lines.append(SettlementLine(f"manual_{i}", m.label, _money(m.amount), "manual",
                                    f"{m.reason} (by {m.entered_by})"))
    earn = sum((l.amount for l in lines if l.amount > 0), Decimal(0))
    ded = sum((-l.amount for l in lines if l.amount < 0), Decimal(0))
    return Settlement(settlement.regime, settlement.gratuity, settlement.encashment,
                      tuple(lines), _money(earn), _money(ded), _money(earn - ded),
                      settlement.complete, settlement.unevaluated, settlement.due_by)


# ----------------------------------------------------------------------------
# D19 — payment window and allocation
# ----------------------------------------------------------------------------

PAYMENT_WINDOW_DAYS = 365


@dataclass(frozen=True)
class PaymentWindow:
    allowed: bool
    days_after_exit: int
    reason: str
    accounting_year: int
    accounting_month: int


def payment_window(resignation_date: date, payment_date: date,
                   max_days: int = PAYMENT_WINDOW_DAYS) -> PaymentWindow:
    days = (payment_date - resignation_date).days
    ym = (payment_date.year, payment_date.month)
    if days < 0:
        return PaymentWindow(False, days, "payment date precedes resignation date", *ym)
    if days > max_days:
        return PaymentWindow(False, days, f"{days} days after exit exceeds the {max_days}-day window", *ym)
    return PaymentWindow(True, days, "within window", *ym)


@dataclass(frozen=True)
class PaymentPosition:
    net: Decimal
    paid: Decimal
    outstanding: Decimal
    status: str              # 'unpaid' | 'partly_paid' | 'paid'
    overpaid_by: Decimal


def payment_position(net: Decimal, payments: tuple) -> PaymentPosition:
    """payments: iterable of Decimal amounts already made. Overpayment is reported, not hidden."""
    for p in payments:
        if p <= 0:
            raise ValueError("a settlement payment must be positive")
    paid = _money(sum(payments, Decimal(0)))
    net = _money(net)
    if net <= 0:
        # employee owes the company or nothing is due; any payment would be an overpayment
        return PaymentPosition(net, paid, Decimal(0), "paid" if paid == 0 else "unpaid", paid)
    outstanding = net - paid
    if outstanding < 0:
        return PaymentPosition(net, paid, Decimal(0), "paid", -outstanding)
    status = "unpaid" if paid == 0 else ("paid" if outstanding == 0 else "partly_paid")
    return PaymentPosition(net, paid, outstanding, status, Decimal(0))
