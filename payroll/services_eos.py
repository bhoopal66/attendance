"""
Final settlement services (D13–D20).

    preview(person, resignation_date, ...)   -> eos_rules.Settlement, nothing written
    create_settlement(...)                   -> FinalSettlement (draft) with auto lines
    add_manual_line(settlement, ...)         -> FinalSettlementLine  (D18)
    approve(settlement, actor)               -> freezes lines
    record_payment(settlement, ...)          -> SettlementPayment + voucher  (D19/D20)
    cancel(settlement, actor, reason)
    close(settlement, actor, note)           -> HR closes a fully paid settlement (D22)
    reopen(settlement, actor, reason)        -> admin re-opens a closed one for correction (D22)
    register(filters)                        -> rows for the Final Settlement Register
    accrued_gratuity(person, on_date)        -> profile card figure (statutory regime only)

Nothing here recomputes after approval (D17). Payment never re-runs the arithmetic.
"""
from dataclasses import asdict
from decimal import Decimal
from datetime import date

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import eos_rules as R
from . import services_eos_adapters as A
from .models_eos import (FinalSettlement, FinalSettlementLine, SettlementPayment,
                         GratuityRuleVersion)


# ---------------------------------------------------------------------------
# calculation inputs
# ---------------------------------------------------------------------------

class SettlementError(Exception):
    pass


def _serialise(obj):
    """dataclass -> JSON-safe dict (Decimal->str, date->iso)."""
    def conv(v):
        if isinstance(v, Decimal):
            return str(v)
        if isinstance(v, date):
            return v.isoformat()
        if isinstance(v, (list, tuple)):
            return [conv(x) for x in v]
        if isinstance(v, dict):
            return {k: conv(x) for k, x in v.items()}
        if hasattr(v, "__dataclass_fields__"):
            return conv(asdict(v))
        return v
    return conv(obj)


def _rule_for(jurisdiction, on_date):
    row = GratuityRuleVersion.effective_on(on_date, jurisdiction)
    return row, (row.to_rule() if row else None)


def _inputs(person, resignation_date, unpaid_days, include_unpaid_salary, rule):
    jur = A.labour_jurisdiction(person)
    regime = R.eos_regime(jur, A.visa_sponsor(person))
    period = None
    try:
        period = R.service_period(person.joining_date, resignation_date, unpaid_days,
                                  rule.year_divisor if rule else Decimal("365"))
    except ValueError:
        period = None
    basic = A.basic_wage(person, resignation_date)
    leave_days = None
    if regime.regime == R.STATUTORY:
        leave_days = A.leave_balance_days(person, resignation_date)     # D16: offshore never reaches here
    unpaid_salary = A.unpaid_salary_to_last_day(person, resignation_date) if include_unpaid_salary else Decimal("0")
    return R.SettlementInputs(
        regime=regime, basic_monthly=basic, period=period,
        rule=rule or R.statutory_rule_2021(),
        unpaid_salary=unpaid_salary, leave_balance_days=leave_days,
        loan_outstanding=A.loan_outstanding(person),
        recoverable_outstanding=A.recoverable_outstanding(person),
        carryover_incoming=A.carryover_incoming(person),
        entries_outstanding=A.deduction_entries_outstanding(person),
        end_of_service_date=resignation_date,
    ), regime, jur, period


def preview(person, resignation_date, unpaid_days=0, include_unpaid_salary=None):
    """Compute without writing. include_unpaid_salary=None -> apply the double-pay guard."""
    if include_unpaid_salary is None:
        include_unpaid_salary = not A.leaving_month_already_paid(person, resignation_date)
    jur = A.labour_jurisdiction(person)
    rule_row, rule = _rule_for(jur, resignation_date)
    inp, regime, jur, period = _inputs(person, resignation_date, unpaid_days, include_unpaid_salary, rule)
    if regime.regime == R.STATUTORY and rule is None:
        # statutory regime but no active rule version: refuse rather than fall back to code constants
        regime = R.RegimeDecision(R.UNEVALUATED, f"no active gratuity rule version for '{jur}' on {resignation_date}",
                                  regime.sponsor_is_company)
        inp.regime = regime
    settlement = R.final_settlement(inp)
    return settlement, rule_row, regime, jur, period, include_unpaid_salary


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------

@transaction.atomic
def create_settlement(person, resignation_date, actor, exit_type="resignation",
                      unpaid_days=0, include_unpaid_salary=None, notes=""):
    calc, rule_row, regime, jur, period, inc = preview(person, resignation_date, unpaid_days, include_unpaid_salary)
    from attendance.models import RemoteEmployee
    fs = FinalSettlement(
        employee=None if isinstance(person, RemoteEmployee) else person,
        remote_employee=person if isinstance(person, RemoteEmployee) else None,
        resignation_date=resignation_date, exit_type=exit_type,
        unpaid_days_excluded=unpaid_days, include_unpaid_salary=inc,
        regime=regime.regime, regime_reason=regime.reason, labour_jurisdiction=jur,
        visa_sponsor=A.visa_sponsor(person) or "", rule_version=rule_row,
        calculation=_serialise(calc), currency=getattr(person, "currency", "AED") or "AED",
        total_earnings=calc.total_earnings, total_deductions=calc.total_deductions,
        net_amount=calc.net, is_complete=calc.complete, due_by=calc.due_by,
        status="draft", prepared_by=str(actor), notes=notes,
    )
    fs.full_clean()
    fs.save()
    for i, line in enumerate(calc.lines):
        FinalSettlementLine.objects.create(settlement=fs, kind="auto", code=line.code, label=line.label,
                                           amount=line.amount, status=line.status, reason=line.reason,
                                           entered_by=str(actor), sort_order=i)
    A.audit(actor, "create", fs, changes={"net": str(fs.net_amount), "regime": fs.regime},
            note=f"Final settlement drafted as of {resignation_date}")
    return fs


def _recompute_totals(fs):
    lines = list(fs.lines.all())
    earn = sum((l.amount for l in lines if l.amount > 0), Decimal("0"))
    ded = sum((-l.amount for l in lines if l.amount < 0), Decimal("0"))
    fs.total_earnings = earn
    fs.total_deductions = ded
    fs.net_amount = earn - ded
    fs.is_complete = not any(l.status == "unevaluated" for l in lines)
    fs.save(update_fields=["total_earnings", "total_deductions", "net_amount", "is_complete", "updated_at"])


@transaction.atomic
def add_manual_line(fs, label, amount, reason, actor):
    """D18. Allowed in draft freely. After approval: allowed (a correction is a new
    line, never an edit), audited, and it moves net/outstanding — the register shows it."""
    if fs.status == "closed":
        raise SettlementError("The settlement is closed. An admin must re-open it before corrections.")
    if fs.status in ("paid", "cancelled"):
        raise SettlementError(f"Cannot add lines to a {fs.status} settlement"
                              + (" — ask an admin to re-open it for correction." if fs.status == "paid" else "."))
    amount = Decimal(amount)
    ml = R.ManualLine(label=label, amount=amount, reason=reason, entered_by=str(actor))  # validates
    line = FinalSettlementLine(settlement=fs, kind="manual", code=f"manual_{fs.lines.count()+1}",
                               label=ml.label, amount=ml.amount, status="manual", reason=ml.reason,
                               entered_by=ml.entered_by, sort_order=900 + fs.lines.count())
    line.save()
    _recompute_totals(fs)
    A.audit(actor, "update", fs, changes={"manual_line": {"label": label, "amount": str(amount)}},
            note=f"Manual line added ({'post-approval' if fs.is_locked else 'draft'}): {reason}")
    return line


@transaction.atomic
def resolve_unevaluated(fs, code, amount, reason, actor):
    """Replace an *unevaluated* auto line's figure with a supplied one, in draft only.
    Recorded as a manual override on the same line, reason mandatory."""
    if fs.status != "draft":
        raise SettlementError("Unevaluated lines can only be resolved in draft.")
    if not (reason or "").strip():
        raise SettlementError("A reason is required to resolve an unevaluated line.")
    line = fs.lines.filter(code=code).first()
    if line is None:
        raise SettlementError(f"No line '{code}' on this settlement.")
    if line.status != "unevaluated":
        raise SettlementError(f"Line '{code}' is not unevaluated.")
    old = line.reason
    line.amount = Decimal(amount)
    line.status = "manual"
    line.kind = "manual"
    line.reason = f"{reason} (was unevaluated: {old})"
    line.entered_by = str(actor)
    line.save()
    _recompute_totals(fs)
    A.audit(actor, "update", fs, changes={"resolved": code, "amount": str(amount)}, note=reason)
    return line


@transaction.atomic
def approve(fs, actor):
    if fs.status != "draft":
        raise SettlementError(f"Only a draft can be approved (status: {fs.status}).")
    if not fs.is_complete:
        pending = [l.code for l in fs.lines.filter(status="unevaluated")]
        raise SettlementError(f"Cannot approve: unevaluated lines {pending}. Resolve them first.")
    if fs.regime == R.UNEVALUATED:
        raise SettlementError(f"Cannot approve: {fs.regime_reason}")
    fs.status = "approved"
    fs.approved_by = str(actor)
    fs.approved_at = timezone.now()
    if fs.net_amount <= 0:
        fs.status = "paid"      # nothing to pay out; employee owes or nets to zero
    fs.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
    A.audit(actor, "approve", fs, changes={"net": str(fs.net_amount)}, note="Final settlement approved")
    return fs


@transaction.atomic
def cancel(fs, actor, reason):
    if fs.status in ("paid", "partly_paid"):
        raise SettlementError("A settlement with payments cannot be cancelled.")
    if not (reason or "").strip():
        raise SettlementError("A cancellation reason is required.")
    fs.status = "cancelled"
    fs.cancelled_by = str(actor)
    fs.cancelled_at = timezone.now()
    fs.cancel_reason = reason
    fs.save(update_fields=["status", "cancelled_by", "cancelled_at", "cancel_reason", "updated_at"])
    A.audit(actor, "cancel", fs, note=reason)
    return fs


# ---------------------------------------------------------------------------
# payments (D19) and vouchers (D20)
# ---------------------------------------------------------------------------

def _next_voucher_number():
    last = SettlementPayment.objects.exclude(voucher_number__isnull=True).exclude(voucher_number="") \
        .order_by("-id").values_list("voucher_number", flat=True).first()
    n = 0
    if last and last.startswith("SV-"):
        try:
            n = int(last[3:])
        except ValueError:
            n = 0
    return f"SV-{n + 1:05d}"


@transaction.atomic
def record_payment(fs, payment_date, amount, actor, method="bank", reference="", splits=None, note=""):
    if fs.status not in ("approved", "partly_paid", "reopened"):
        raise SettlementError(f"Payments can only be recorded against an approved or re-opened settlement (status: {fs.status}).")
    window = R.payment_window(fs.resignation_date, payment_date)
    if not window.allowed:
        raise SettlementError(f"Payment refused: {window.reason}.")
    amount = Decimal(amount)
    existing = tuple(p.amount for p in fs.payments.all())
    before = R.payment_position(fs.net_amount, existing)
    after = R.payment_position(fs.net_amount, existing + (amount,))
    pay = SettlementPayment(
        settlement=fs, payment_date=payment_date, amount=amount, method=method, reference=reference,
        payment_splits=splits, accounting_year=window.accounting_year, accounting_month=window.accounting_month,
        days_after_exit=window.days_after_exit, voucher_number=_next_voucher_number(),
        paid_by=str(actor), note=note)
    pay.save()
    A.register_voucher(pay)
    fs.status = "paid" if after.status == "paid" else "partly_paid"
    fs.save(update_fields=["status", "updated_at"])
    A.audit(actor, "pay", fs,
            changes={"voucher": pay.voucher_number, "amount": str(amount), "payment_date": payment_date.isoformat(),
                     "accounting_month": f"{window.accounting_year}-{window.accounting_month:02d}",
                     "days_after_exit": window.days_after_exit,
                     "outstanding_before": str(before.outstanding), "outstanding_after": str(after.outstanding),
                     "overpaid_by": str(after.overpaid_by)},
            note=("OVERPAYMENT " if after.overpaid_by else "") + f"Settlement payment {pay.voucher_number}")
    return pay, after


# ---------------------------------------------------------------------------
# D22: close (HR, six months after the last payment) and re-open (admin)
# ---------------------------------------------------------------------------

@transaction.atomic
def close(fs, actor, note=""):
    """HR closes a fully paid settlement once SETTLEMENT_CLOSE_AFTER_DAYS have passed
    since the last payment. Closed = immutable: no lines, no payments, no cancel."""
    if fs.status not in ("paid", "reopened"):
        raise SettlementError(f"Only a paid settlement can be closed (status: {fs.status}).")
    if fs.outstanding > 0:
        raise SettlementError(f"Cannot close: {fs.currency} {fs.outstanding:,.2f} still outstanding.")
    eligible = fs.close_eligible_from
    if eligible is None:
        raise SettlementError("Cannot close: no payment or approval date to count six months from.")
    today = timezone.localdate()
    if today < eligible:
        raise SettlementError(f"Cannot close before {eligible.isoformat()} "
                              f"(six months after the last payment; {(eligible - today).days} days to go).")
    fs.status = "closed"
    fs.closed_by = str(actor)
    fs.closed_at = timezone.now()
    fs.close_note = note or ""
    fs.save(update_fields=["status", "closed_by", "closed_at", "close_note", "updated_at"])
    A.audit(actor, "close", fs, changes={"last_payment": str(fs.last_payment_date), "net": str(fs.net_amount)},
            note=f"Settlement closed by HR. {note}".strip())
    return fs


@transaction.atomic
def reopen(fs, actor, reason):
    """Admin re-opens a closed settlement so a correction line / payment can be made.
    Status becomes 'reopened'; HR closes it again afterwards (same six-month rule,
    counted from the last payment, which may be the original one)."""
    if fs.status != "closed":
        raise SettlementError(f"Only a closed settlement can be re-opened (status: {fs.status}).")
    if not (reason or "").strip():
        raise SettlementError("A re-open reason is required.")
    fs.status = "reopened"
    fs.reopened_by = str(actor)
    fs.reopened_at = timezone.now()
    fs.reopen_reason = reason
    fs.save(update_fields=["status", "reopened_by", "reopened_at", "reopen_reason", "updated_at"])
    A.audit(actor, "reopen", fs, changes={"previously_closed_by": fs.closed_by,
                                          "previously_closed_at": fs.closed_at.isoformat() if fs.closed_at else None},
            note=f"Re-opened for correction: {reason}")
    return fs


def payments_for_month(year, month):
    """Post-resignation settlements accounted in this payroll month (dashboard block)."""
    return (SettlementPayment.objects.filter(accounting_year=year, accounting_month=month)
            .select_related("settlement", "settlement__employee", "settlement__remote_employee"))


# ---------------------------------------------------------------------------
# register & profile card
# ---------------------------------------------------------------------------

def register(status=None, year=None, employee_type=None, overdue_days=None):
    qs = FinalSettlement.objects.select_related("employee", "remote_employee").prefetch_related("payments")
    if status:
        qs = qs.filter(status=status)
    if year:
        qs = qs.filter(resignation_date__year=year)
    if employee_type == "remote":
        qs = qs.filter(remote_employee__isnull=False)
    elif employee_type == "inhouse":
        qs = qs.filter(employee__isnull=False)
    rows = []
    today = timezone.localdate()
    for fs in qs:
        pays = list(fs.payments.all())
        paid = sum((p.amount for p in pays), Decimal("0"))
        last_pay = pays[-1].payment_date if pays else None
        # Outstanding and overpayment come from eos_rules.payment_position, the
        # same function the detail page uses — never recomputed here. The
        # register used to inline `max(0, paid - net)`, which silently assumed a
        # settlement is always net-positive. On a net-NEGATIVE settlement (the
        # employee owes the company, e.g. nothing but an unrecovered carryover)
        # that reads 0 - (-1688.57) = 1688.57 and reported an untouched, unpaid,
        # cancelled settlement as "overpaid by 1,688.57" — while the detail page
        # for the same row correctly showed nothing owed either way.
        try:
            pos = R.payment_position(fs.net_amount, tuple(p.amount for p in pays))
            outstanding, overpaid_by = pos.outstanding, pos.overpaid_by
        except ValueError:
            # A non-positive stored payment amount: bad data rather than a
            # calculation this function can complete. Report nothing owed in
            # either direction rather than inventing a figure from it.
            logger.warning("settlement %s has a non-positive payment amount", fs.pk)
            outstanding, overpaid_by = Decimal("0"), Decimal("0")
        row = {
            "settlement": fs, "person": fs.person, "is_remote": fs.is_remote,
            "resignation_date": fs.resignation_date, "settlement_date": fs.resignation_date,
            "approved_at": fs.approved_at, "net": fs.net_amount, "paid": paid,
            "outstanding": outstanding, "status": fs.status,
            "payments": pays, "vouchers": [p.voucher_number for p in pays],
            "last_payment_date": last_pay,
            "days_to_last_payment": (last_pay - fs.resignation_date).days if last_pay else None,
            "days_open": (today - fs.resignation_date).days if fs.status in ("approved", "partly_paid", "reopened") else None,
            "close_eligible_from": fs.close_eligible_from, "can_close": fs.can_close,
            "overpaid_by": overpaid_by,
            "window_closes": None,
        }
        from datetime import timedelta
        row["window_closes"] = fs.resignation_date + timedelta(days=R.PAYMENT_WINDOW_DAYS)
        if overdue_days is not None and (row["days_open"] is None or row["days_open"] < overdue_days):
            continue
        rows.append(row)
    return rows


def accrued_gratuity(person, on_date=None):
    """Profile card: gratuity accrued to date under the statutory regime. Returns a dict
    with 'status' in statutory/not_applicable/unevaluated so the card can say the right thing."""
    on_date = on_date or timezone.localdate()
    jur = A.labour_jurisdiction(person)
    regime = R.eos_regime(jur, A.visa_sponsor(person))
    out = {"regime": regime.regime, "reason": regime.reason, "jurisdiction": jur,
           "sponsor": A.visa_sponsor(person), "as_of": on_date}
    if regime.regime != R.STATUTORY:
        return out
    row, rule = _rule_for(jur, on_date)
    if rule is None:
        out.update(regime=R.UNEVALUATED, reason=f"no active gratuity rule version for '{jur}'")
        return out
    try:
        period = R.service_period(person.joining_date, on_date, 0, rule.year_divisor)
    except ValueError as e:
        out.update(regime=R.UNEVALUATED, reason=str(e))
        return out
    g = R.gratuity(A.basic_wage(person, on_date), period, rule)
    out.update(gratuity=g, rule=row, service_years=period.years, counted_days=period.counted_days)
    return out
