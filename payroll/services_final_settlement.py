"""
Final settlement — a live, advisory ESTIMATE of what an in-house employee
would be owed (or owes back) if their employment ended on a given date.

THIS IS NOT A PAYROLL TRANSACTION
----------------------------------
Nothing here writes a DeductionEntry, a PaidSalaryRecord, or anything else.
It is read-only, in the same spirit as services_paid_leave.py and the
Profitability report: it exists so a manager can look at one employee and
understand the number, not so the number gets paid automatically. Actually
settling someone remains a manual payroll action outside this module.

WHAT IT DELIBERATELY DOES NOT GUESS
------------------------------------
Consistent with services_leave_earnings.py (which this module is built on
top of): every figure that depends on data the system does not actually have
comes back as None with a note, never as a fabricated number. Concretely:
  - gratuity and the statutory leave-encashment floor need `basic` — with no
    approved SalaryStructure, both are None, not zero.
  - notice-period pay/recovery is NOT computed at all: nothing in the system
    records a contractual notice-period LENGTH (only notice_date, the date
    notice started), so there is nothing honest to calculate from. Flagged
    as a note rather than silently left off the total.
  - gratuity assumes an ordinary separation. Article 44 dismissal-for-cause
    forfeiture is not modelled — there is no field anywhere recording "this
    was a for-cause dismissal" to key it off. Flagged as a risk note when the
    employee has an active final warning/suspension or is marked absconded,
    but never applied as a reduction.

LEGAL BASIS
-----------
Gratuity: Federal Decree-Law No. 33 of 2021, Article 51 — 21 days' basic wage
per year for the first 5 years, 30 days' basic wage per year after that,
capped at 2 years' total wage; nothing for less than one year of service.
The post-2022 law applies this formula regardless of contract type or who
initiated the separation (the limited/unlimited-contract split from the old
Federal Law 8/1980 no longer applies), so there is deliberately no
reduction-for-resignation branch here.

Leave encashment: reuses services_leave_earnings.leave_summary(), which
already carries both the POLICY figure (what the company actually pays, 50%
of gross) and the STATUTORY floor (Article 29, 100% of basic) side by side —
this module surfaces both rather than picking one.
"""

import datetime
import logging
from decimal import Decimal, ROUND_HALF_UP

logger = logging.getLogger('payroll')

CENT = Decimal('0.01')
GRATUITY_YEARS_TIER1 = 5
GRATUITY_DAYS_TIER1 = 21
GRATUITY_DAYS_TIER2 = 30
GRATUITY_CAP_YEARS_WAGE = 2


def _q(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def gratuity_days(years_of_service):
    """Article 51 day count. 0 below one year — the law grants nothing until
    a full year is completed, so a partial-first-year figure is not computed
    rather than pro-rated down to something that looks like an entitlement."""
    if years_of_service is None or years_of_service < 1:
        return 0.0
    tier1 = min(years_of_service, GRATUITY_YEARS_TIER1) * GRATUITY_DAYS_TIER1
    tier2 = max(0.0, years_of_service - GRATUITY_YEARS_TIER1) * GRATUITY_DAYS_TIER2
    return tier1 + tier2


def gratuity_amount(basic_monthly, years_of_service):
    """Gratuity in money, or None if basic is unknown. Capped at 2 years' wage."""
    if basic_monthly is None or years_of_service is None:
        return None
    days = gratuity_days(years_of_service)
    if days <= 0:
        return Decimal('0.00')
    daily = Decimal(basic_monthly) / Decimal(30)
    amount = daily * Decimal(str(days))
    cap = Decimal(basic_monthly) * (GRATUITY_CAP_YEARS_WAGE * 12)
    return _q(min(amount, cap))


def _prorate_final_period(employee, as_of, full_wage):
    """Pay for the final, partial pay-period up to `as_of`, at the same
    full-wage daily rate (÷30) the rest of this module uses.
    Returns (amount_or_None, days_worked, period_start, period_end)."""
    try:
        from attendance.services_salary_cycle import get_employee_pay_period
        period_start, period_end, _days_in_period, _holidays = get_employee_pay_period(
            employee, as_of.year, as_of.month)
    except Exception:
        logger.exception('pay period unavailable for %s', employee.pk)
        return None, None, None, None

    effective_end = min(as_of, period_end)
    days_worked = (effective_end - period_start).days + 1

    if full_wage is None:
        return None, days_worked, period_start, period_end
    from .services_leave_earnings import daily_rate
    rate = daily_rate(full_wage)
    if rate is None:
        return None, days_worked, period_start, period_end
    return _q(rate * Decimal(days_worked)), days_worked, period_start, period_end


def _person_filter(employee):
    """Dual-employee FK scope. `employee=person` on its own quietly matches
    nothing for a remote employee, which would understate a settlement by
    dropping everything they owe back."""
    from attendance.models import Employee
    if isinstance(employee, Employee):
        return {'employee': employee, 'remote_employee': None}
    return {'employee': None, 'remote_employee': employee}


def _has_active_severe_warning(employee):
    try:
        from attendance.services_warnings import active_warnings
        return active_warnings(employee).filter(severity__in=('final', 'suspension')).exists()
    except Exception:
        return False


def _outstanding_recoverables(employee, target_currency, year, month, notes):
    from attendance.models import Recoverable
    from .services import convert_amount

    rows = list(Recoverable.objects.filter(**_person_filter(employee))
                .exclude(status__in=('settled', 'waived') + Recoverable.NOT_CHECKED))
    total = Decimal('0')
    skipped = 0
    for r in rows:
        amt = r.outstanding_balance or Decimal('0')
        cur = r.currency or 'AED'
        if cur != target_currency:
            converted = convert_amount(amt, cur, target_currency, year, month)
            if converted is None:
                skipped += 1
                continue
            amt = converted
        total += amt
    if skipped:
        notes.append(f'{skipped} outstanding recoverable(s) are in a different currency with '
                      f'no exchange rate on file for {year}-{month:02d} — excluded from the '
                      f'total below.')
    return total, len(rows)


def _outstanding_carryovers(employee, target_currency, year, month, notes):
    from payroll.models import DeductionCarryover
    from .services import convert_amount

    rows = list(DeductionCarryover.objects.filter(**_person_filter(employee), is_skipped=False))
    total = Decimal('0')
    skipped = 0
    for c in rows:
        amt = max(Decimal('0'), (c.overflow_amount or 0) - (c.applied_amount or 0))
        if amt <= 0:
            continue
        cur = c.currency or 'AED'
        if cur != target_currency:
            converted = convert_amount(amt, cur, target_currency, year, month)
            if converted is None:
                skipped += 1
                continue
            amt = converted
        total += amt
    if skipped:
        notes.append(f'{skipped} outstanding carryover(s) are in a different currency with no '
                      f'exchange rate on file for {year}-{month:02d} — excluded from the total '
                      f'below.')
    return total


def estimate(employee, as_of=None):
    """Full settlement estimate for one Employee or RemoteEmployee.

    `as_of` defaults to the employee's relieving_date, then leaving_date,
    then today — whichever of those is actually set is the most authoritative
    "when did/does this end" the system has. When none are set, the result is
    a hypothetical "if this ended today" figure (`is_hypothetical=True`), not
    presented as if a real exit date exists.
    """
    from . import services_leave_earnings as le

    today = datetime.date.today()
    exit_date = employee.relieving_date or employee.leaving_date
    is_hypothetical = exit_date is None
    as_of = as_of or exit_date or today

    joining = employee.joining_date
    full, basic, wage_source = le.wage_components(employee, as_of)
    months = le.months_of_service(joining, as_of)
    years = months / 12.0 if months is not None else None

    notes = []
    if joining is None:
        notes.append('No joining date on record — gratuity and leave figures cannot be computed.')
    if basic is None:
        notes.append(f'Basic salary unknown ({wage_source}) — gratuity and the statutory '
                      f'leave-encashment floor are not computed rather than estimated.')

    # ── Gratuity (Article 51) ───────────────────────────────────────────────
    grat_days = gratuity_days(years) if years is not None else None
    grat_amount = (gratuity_amount(basic, years)
                   if (basic is not None and years is not None) else None)
    if years is not None and years < 1:
        notes.append('Under one year of service — no gratuity is due under Article 51.')

    for_cause_risk = (
        getattr(employee, 'employment_status', '') == 'absconded'
        or _has_active_severe_warning(employee)
    )
    if for_cause_risk:
        notes.append('Employee has an active final warning/suspension, or is marked '
                      'absconded — gratuity may be reduced or forfeited under Article 44 if '
                      'the separation is found to be for cause. This estimate assumes an '
                      'ordinary separation and does NOT apply any forfeiture.')

    # ── Leave encashment — reuse the same audited figures the header uses ──
    ls = le.leave_summary(employee, as_of)

    # ── Final, partial pay-period pro-ration ────────────────────────────────
    prorated_salary, prorated_days, period_start, period_end = _prorate_final_period(
        employee, as_of, full)

    # ── What the employee owes back ─────────────────────────────────────────
    currency = getattr(employee, 'currency', 'AED') or 'AED'
    recoverables_total, recoverables_count = _outstanding_recoverables(
        employee, currency, as_of.year, as_of.month, notes)
    carryover_total = _outstanding_carryovers(
        employee, currency, as_of.year, as_of.month, notes)

    assets_outstanding = None
    try:
        from attendance.models import EmployeeAsset
        assets_outstanding = EmployeeAsset.objects.filter(
            **_person_filter(employee), status='issued').count()
        if assets_outstanding:
            notes.append(f'{assets_outstanding} company asset(s) not yet marked returned — '
                         f'not included as a money figure below; a lost/damaged asset only '
                         f'becomes a Recoverable once assessed.')
    except Exception:
        logger.debug('asset count unavailable for %s', employee.pk)

    # ── Net figure — only when every component that feeds it is known ──────
    components = {
        'prorated_final_salary': prorated_salary,
        'gratuity': grat_amount,
        'leave_encashment_policy': ls['encashment_value'],
    }
    net = None
    if all(v is not None for v in components.values()):
        net = _q(sum(components.values()) - recoverables_total - carryover_total)
    else:
        notes.append('Net estimate withheld — one or more components above could not be '
                      'computed (see notes). Showing partial figures rather than a total that '
                      'would silently drop what is missing.')

    return {
        'employee': employee,
        'as_of': as_of,
        'is_hypothetical': is_hypothetical,
        'exit_date': exit_date,
        'joining_date': joining,
        'years_of_service': years,
        'wage_source': wage_source,
        'full_wage': full,
        'basic_wage': basic,
        'currency': currency,
        'gratuity_days': grat_days,
        'gratuity_amount': grat_amount,
        'prorated_salary': prorated_salary,
        'prorated_days': prorated_days,
        'period_start': period_start,
        'period_end': period_end,
        'leave_balance_days': ls['balance_days'],
        'leave_encashment_policy': ls['encashment_value'],
        'leave_encashment_statutory': ls['encashment_statutory'],
        'leave_encashment_shortfall': ls['encashment_shortfall'],
        'recoverables_total': recoverables_total,
        'recoverables_count': recoverables_count,
        'carryover_total': carryover_total,
        'assets_outstanding': assets_outstanding,
        'net_estimate': net,
        'for_cause_risk': for_cause_risk,
        'notes': notes + ls['notes'],
    }
