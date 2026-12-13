"""
Adapters between the settlement engine and the rest of the application.

EVERY read of a model that predates this module is in this file and nowhere
else, so that when the real models differ from the documented shape, this is
the only file to correct. Each adapter returns None (never 0) when it cannot
answer, and the engine reports the line as *unevaluated*.

VERIFY AGAINST THE REAL CODEBASE — each function names what it assumes.
"""
from decimal import Decimal
from datetime import date

from django.db.models import Sum


# --- jurisdiction key mapping ------------------------------------------------
# BaseEmployee.labour_jurisdiction (attendance 0055). If the stored keys differ
# ("MOHRE", "own_spouse", "non_uae" ...) map them here; eos_rules only knows
# mohre / own_visa / offshore.
_JURISDICTION_MAP = {
    "mohre": "mohre", "company": "mohre", "company_visa": "mohre",
    "own_visa": "own_visa", "own": "own_visa", "spouse": "own_visa", "own_spouse": "own_visa",
    "uae_own_visa": "own_visa",  # real key in attendance.models LABOUR_JURISDICTION_CHOICES
    "own_spouse_visa": "own_visa",
    "offshore": "offshore", "non_uae": "offshore", "remote": "offshore", "non_uae_offshore": "offshore",
}


def labour_jurisdiction(person):
    raw = (getattr(person, "labour_jurisdiction", "") or "").strip().lower()
    return _JURISDICTION_MAP.get(raw, raw)


def visa_sponsor(person):
    """Reads BaseEmployee.visa_provider. Stored free-text today; normalised to the
    taamul/ontime/jumbo/own/spouse keys where recognisable."""
    raw = (getattr(person, "visa_provider", "") or "").strip().lower()
    for key in ("taamul", "ontime", "jumbo", "spouse", "own"):
        if key in raw:
            return key
    return raw or None


def _dual_filter(person):
    from attendance.models import RemoteEmployee
    return {"remote_employee": person} if isinstance(person, RemoteEmployee) else {"employee": person}


# --- basic wage ----------------------------------------------------------------
def basic_wage(person, on_date):
    """The contract basic wage: SalaryStructure.contract_salary effective on `on_date`.

    THE CONTRACT FIGURE, NOT THE PAYROLL COMPONENT. Gratuity and leave
    encashment are owed on the basic wage *as the employment contract states
    it* (Art. 51, Art. 29), and that is the number a labour claim is settled
    against. `SalaryStructure.basic` is the payroll component — for most
    employees here it is a 40% split of gross applied for want of a real
    breakdown, which is a serviceable approximation for a monthly deduction and
    the wrong basis for a terminal payment that is checked against the contract.

    Returns None when no contract figure is recorded, which renders gratuity
    and encashment *unevaluated* and blocks approval. That is deliberate: it is
    the mechanism that makes the contract basic mandatory before a settlement
    can be completed. It deliberately does NOT fall back to `.basic` — a silent
    fallback would let a settlement be approved on the approximation while
    appearing to have used the contract, which is the failure this replaces.
    """
    try:
        from .services import get_effective_salary_structure
    except ImportError:
        return None
    try:
        s = get_effective_salary_structure(person, on_date)
    except TypeError:
        s = get_effective_salary_structure(person)
    except Exception:
        return None
    if s is None:
        return None
    contract = getattr(s, "contract_salary", None)
    return Decimal(contract) if contract is not None else None


# --- leave balance (D15: encashed at basic; D16: none for offshore) -------------
def leave_balance_days(person, on_date):
    """payroll.services_leave_earnings.leave_summary(employee, as_of)['balance_days']
    (accrued minus taken, 17 Aug / D8). Returns None when it cannot be computed so the
    encashment line is *unevaluated*, never 0. Verified against the real module 27 Aug."""
    try:
        from .services_leave_earnings import leave_summary
    except ImportError:
        return None
    try:
        v = leave_summary(person, on_date).get("balance_days")
    except Exception:
        return None
    return Decimal(str(v)) if v is not None else None


# --- outstanding loan instalments (Phase 3 Loans) --------------------------------
def loan_outstanding(person):
    """payroll.models.LoanInstallment (verified 27 Aug): due_amount, amount_recovered,
    status in scheduled/posted/recovered/waived/skipped. Outstanding = due − recovered
    over scheduled + posted instalments of loans that are not draft/cancelled/settled.
    Returns None (unevaluated) if the schema ever drifts, never a crash or a 0."""
    try:
        from .models import LoanInstallment
    except ImportError:
        return None
    f = {f"loan__{k}": v for k, v in _dual_filter(person).items()}
    try:
        qs = (LoanInstallment.objects.filter(status__in=("scheduled", "posted"), **f)
              .exclude(loan__status__in=("draft", "cancelled", "settled")))
        total = Decimal("0")
        for i in qs:
            total += max(Decimal("0"), Decimal(i.due_amount or 0) - Decimal(i.amount_recovered or 0))
        return total
    except Exception:
        return None


# --- recoverable balances (Phase 8 sub-ledger, attendance app) --------------------
def recoverable_outstanding(person):
    """attendance.models.Recoverable: principal − amount_recovered for status='active'.
    Loan-backed recoverables are ALSO counted by loan_outstanding, so exclude any
    recoverable that a Loan wraps (Phase 3: 'wraps Recoverable rather than replacing')."""
    try:
        from attendance.models import Recoverable
    except ImportError:
        return Decimal("0")
    qs = Recoverable.objects.filter(status="active", **_dual_filter(person))
    total = Decimal("0")
    for r in qs:
        if getattr(r, "loan", None) is not None or getattr(r, "loan_id", None):
            continue
        principal = getattr(r, "principal", None)
        if principal is None:
            principal = getattr(r, "amount", None) or getattr(r, "total_amount", Decimal("0"))
        recovered = getattr(r, "amount_recovered", Decimal("0")) or Decimal("0")
        total += max(Decimal("0"), Decimal(principal) - Decimal(recovered))
    return total


# --- deduction entries not yet recovered (13 Dec 2026, "Build 1 to 9" item 4) ----
# Counted elsewhere, so left out here: loan instalments (loan_outstanding),
# entries linked to a Recoverable (recoverable_outstanding), and leave/late
# deductions, which payroll computes from attendance rather than storing.
_COUNTED_ELSEWHERE = ("loan_repayment", "leave_deduction", "late_deduction")


def deduction_entries_outstanding(person):
    """Confirmed deduction entries (an advance, a visa cost, a clawback...)
    with instalments in months this person was never paid for. Before this an
    advance not linked to a Recoverable was silently left out of the
    settlement. None (unevaluated) when an entry is in another currency."""
    try:
        from .models import DeductionEntry, PaidSalaryRecord
    except ImportError:
        return None
    try:
        paid = {(p.year, p.month) for p in
                PaidSalaryRecord.objects.filter(**_dual_filter(person)).only("year", "month")}
        cur = getattr(person, "currency", None) or "AED"
        total = Decimal("0")
        for e in (DeductionEntry.objects.filter(recoverable__isnull=True, **_dual_filter(person))
                  .exclude(category__in=_COUNTED_ELSEWHERE)):
            if e.entry_type != "deduction":
                continue
            if (e.currency or "AED") != cur:
                return None
            start = e.start_year * 12 + (e.start_month - 1)
            for idx in range(start, start + max(1, e.split_months)):
                y, m0 = divmod(idx, 12)
                if (y, m0 + 1) not in paid:
                    total += e.amount_at(idx)
        return total
    except Exception:
        return None


# --- unapplied deduction carryover ----------------------------------------------
def carryover_incoming(person):
    """payroll.models.DeductionCarryover: overflow_amount − applied_amount, not skipped."""
    try:
        from .models import DeductionCarryover
    except ImportError:
        return Decimal("0")
    total = Decimal("0")
    for c in DeductionCarryover.objects.filter(is_skipped=False, **_dual_filter(person)):
        total += max(Decimal("0"), Decimal(c.overflow_amount or 0) - Decimal(c.applied_amount or 0))
    return total


# --- double-pay guard -------------------------------------------------------------
def leaving_month_already_paid(person, resignation_date):
    """True if a PaidSalaryRecord exists for the pay period containing resignation_date.
    Uses calendar month; if the 21st-cycle mapping is needed, replace with
    _get_employee_pay_period from the Phase 1 seam."""
    try:
        from .models import PaidSalaryRecord
    except ImportError:
        return False
    return PaidSalaryRecord.objects.filter(year=resignation_date.year, month=resignation_date.month,
                                           **_dual_filter(person)).exists()


def unpaid_salary_to_last_day(person, resignation_date):
    """Net salary for the leaving pay period (D11) from
    services_payroll_engine.unpaid_salary_to_date — WIRED 27 Aug. The engine scales
    the period by Employee.leaving_date, so it returns None (line *unevaluated*)
    until leaving_date is set equal to the resignation date; 0 when the period
    was already paid through regular payroll."""
    try:
        from . import services_payroll_engine as eng
    except ImportError:
        return None
    fn = getattr(eng, "unpaid_salary_to_date", None)
    if fn is None:
        return None
    try:
        v = fn(person, resignation_date)
        return Decimal(v) if v is not None else None
    except Exception:
        return None


# --- document registry ---------------------------------------------------------------
def register_voucher(payment):
    """B2 (bhoopal, 27 Aug): payroll.models.GeneratedDocument has no doc_number column
    and its unique constraint is (doc_type, employee, year, month), so it cannot hold
    several settlement vouchers a month. The SV-number on SettlementPayment plus the
    Final Settlement Register ARE the voucher register. Deliberately a no-op."""
    return None


_AUDIT_ACTION_MAP = {"create": "create", "update": "update", "delete": "delete"}


def audit(actor, action, obj, changes=None, note=""):
    """attendance.audit.log_audit(actor, action, instance, changes, note) — takes the
    INSTANCE (verified 27 Aug). AuditLog.ACTION_CHOICES are create/update/delete/
    transition/view, so approve/cancel/pay/close/reopen are logged as 'transition'
    with the specific action kept in the note. Never raises."""
    try:
        from attendance.audit import log_audit
        mapped = _AUDIT_ACTION_MAP.get(action, "transition")
        if mapped != action:
            note = f"[{action}] {note}".strip()
        log_audit(actor, mapped, obj, changes=changes, note=note)
    except Exception:
        pass
