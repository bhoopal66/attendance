"""New-joiner target rule for remote, target-based sales staff.

Decided by bhoopal on 6 Dec 2026. It replaces the flat "4 accounts" target
(CommissionTierSettings.threshold) for remote foreign-currency employees on
Method 2 pay, from TARGET_RAMP_START on. Earlier months keep the flat rule,
because they hold no approval counts and some are already paid.

The target depends on the employee's month of service:

    Month 1  1 approval and 3 submissions, cut in proportion to the
             working days left after joining (rounded up, at least 1)
    Month 2  2 approvals and 5 submissions
    Month 3+ 1 NBF approval, 3 WIO or MASHREQ approvals and 1 RAK approval
             (5 approvals in all). With no NBF submission at all, 3 is
             taken off the approvals before the check, so the employee
             needs 8 approvals, still with 3 WIO/MASHREQ and 1 RAK.

The month 3+ banks are editable: a TargetPlan's bank_rules lists bank
groups (banks, approvals needed, and an optional penalty taken off the
approvals when nothing was submitted at that group's banks). Rules can be
added or deleted on the Sales Targets page; with none, the NBF / WIO or
MASHREQ / RAK rule above applies.

Reaching the target pays full salary for the period. Every approval above
the target's approval count is paid at the currency's overflow rate
(INR 3,000). Missing the target leaves pay on attendance.

Month 1 is the pay period that contains the joining date. An employee with
no joining date is treated as month 3+, and the result says so.

Pure functions only. The one database-aware helper is
`service_month_for`, which resolves pay periods.
"""
import math
from types import SimpleNamespace
from dataclasses import dataclass, field

TARGET_RAMP_START = (2027, 1)

# Defaults when no TargetPlan exists. A TargetPlan row (Payroll > Targets)
# overrides them from its effective month on.
DEFAULTS = SimpleNamespace(
    m1_approvals=1, m1_submissions=3,
    m2_approvals=2, m2_submissions=5,
    steady_nbf=1, steady_wio_mashreq=3, steady_rak=1,
    no_nbf_penalty=3, extra_account_rate=None,
)

NBF = 'nbf'
WIO = 'wio'
MASHREQ = 'mashreq'
RAK = 'rak'


def applies(year, month):
    """From TARGET_RAMP_START, or earlier if a TargetPlan starts earlier."""
    return (year, month) >= TARGET_RAMP_START or plan_for(year, month) is not DEFAULTS


def working_days(start, end, holiday_dates):
    """Mon-Sat days in [start, end] that are not public holidays."""
    import datetime
    n = 0
    d = start
    while d <= end:
        if d.weekday() != 6 and d not in holiday_dates:
            n += 1
        d += datetime.timedelta(days=1)
    return n


def prorate(base, ratio):
    """base × ratio rounded up to a whole account, never below 1."""
    return max(1, math.ceil(base * ratio - 1e-9))


@dataclass
class TargetResult:
    service_month: int
    achieved: bool
    required_approvals: int
    required_submissions: int = 0
    approvals: int = 0
    counted_approvals: int = 0
    submissions: int = 0
    extra_accounts: int = 0
    proration: float = 1.0
    rule: str = ''
    notes: list = field(default_factory=list)

    def as_dict(self):
        return {
            'service_month': self.service_month,
            'achieved': self.achieved,
            'required_approvals': self.required_approvals,
            'required_submissions': self.required_submissions,
            'approvals': self.approvals,
            'counted_approvals': self.counted_approvals,
            'submissions': self.submissions,
            'extra_accounts': self.extra_accounts,
            'proration': round(self.proration, 4),
            'rule': self.rule,
            'notes': list(self.notes),
        }


def bank_key(name):
    """The rule's key for a bank name: 'RAKBANK' and 'RAK Bank' are both
    'rak', 'WIO Bank' is 'wio', 'National Bank of Fujairah' is 'nbf'.
    Any other bank keeps its lower-case name and counts only to totals."""
    flat = ''.join(ch for ch in (name or '').lower() if ch.isalnum())
    if flat.startswith('nbf') or flat.startswith('nationalbankoffujairah'):
        return NBF
    for key in (WIO, MASHREQ, RAK):
        if flat.startswith(key):
            return key
    return (name or '').strip().lower()


def _norm(counts):
    """{rule bank key: (submissions, approvals)}, summed over names that map
    to the same key."""
    out = {}
    for name, (subs, appr) in counts.items():
        key = bank_key(name)
        s0, a0 = out.get(key, (0, 0))
        out[key] = (s0 + int(subs or 0), a0 + int(appr or 0))
    return out


def evaluate(service_month, counts, proration=1.0, plan=None):
    """Check the target for one employee-month.

    counts: {bank name: (submissions, approvals)}.
    proration: working days from joining to period end ÷ working days in the
    period; used in month 1 only.
    """
    p = plan or DEFAULTS
    c = _norm(counts)
    total_subs = sum(s for s, _ in c.values())
    total_appr = sum(a for _, a in c.values())

    if service_month <= 1:
        ra = prorate(p.m1_approvals, proration)
        rs = prorate(p.m1_submissions, proration)
        ok = total_appr >= ra and total_subs >= rs
        return TargetResult(
            service_month=1, achieved=ok,
            required_approvals=ra, required_submissions=rs,
            approvals=total_appr, counted_approvals=total_appr,
            submissions=total_subs,
            extra_accounts=max(0, total_appr - ra) if ok else 0,
            proration=proration,
            rule=f'Month 1: {ra} approval(s) and {rs} submission(s)',
        )

    if service_month == 2:
        ok = total_appr >= p.m2_approvals and total_subs >= p.m2_submissions
        return TargetResult(
            service_month=2, achieved=ok,
            required_approvals=p.m2_approvals,
            required_submissions=p.m2_submissions,
            approvals=total_appr, counted_approvals=total_appr,
            submissions=total_subs,
            extra_accounts=max(0, total_appr - p.m2_approvals) if ok else 0,
            rule=f'Month 2: {p.m2_approvals} approvals and {p.m2_submissions} submissions',
        )

    groups = steady_groups(p)
    total_required = sum(g['approvals'] for g in groups)
    notes = []
    mix_ok = True
    penalty = 0
    for g in groups:
        g_subs = sum(sv for k, (sv, _a) in c.items() if _in_group(k, g))
        g_appr = sum(a for k, (_sv, a) in c.items() if _in_group(k, g))
        if g['penalty'] and g_subs == 0 and g_appr == 0:
            # Nothing submitted at this bank: its own minimum is waived, but
            # its penalty comes off the approvals before the total check.
            penalty += g['penalty']
            notes.append(f"No {g['label']} submitted: {g['penalty']} taken off approvals")
            continue
        if g_appr < g['approvals']:
            mix_ok = False
    counted = max(0, total_appr - penalty)
    ok = mix_ok and counted >= total_required
    parts = ', '.join(f"{g['approvals']} {g['label']}" for g in groups)
    return TargetResult(
        service_month=service_month, achieved=ok,
        required_approvals=total_required,
        approvals=total_appr, counted_approvals=counted,
        submissions=total_subs,
        extra_accounts=max(0, counted - total_required) if ok else 0,
        rule=f'Month 3+: {parts} approval(s)' if groups else 'Month 3+: no bank rule set',
        notes=notes,
    )


def _in_group(key, g):
    return key in g['keys'] or key in g['names']


def steady_groups(plan):
    """Month 3+ bank groups for a plan, each {'label', 'keys', 'names',
    'approvals', 'penalty'}. A bank counts in a group by its rule key
    (bank_key) or by its exact lower-case name.

    A plan with bank_rules uses them (banks by id, so a renamed bank still
    counts); otherwise the fixed NBF / WIO or MASHREQ / RAK fields apply."""
    rules = getattr(plan, 'bank_rules', None) or []
    if rules:
        cached = getattr(plan, '_groups_cache', None)
        if cached is not None:
            return cached
        from payroll.models import Bank
        ids = {i for r in rules for i in r.get('bank_ids', [])}
        names = dict(Bank.objects.filter(id__in=ids).values_list('id', 'name'))
        groups = []
        for r in rules:
            bank_names = [names[i] for i in r.get('bank_ids', []) if i in names]
            groups.append({
                'label': r.get('label') or ' or '.join(bank_names) or 'Bank',
                'keys': set(),
                'names': {bank_key(n) for n in bank_names},
                'approvals': int(r.get('approvals') or 0),
                'penalty': int(r.get('penalty_if_none') or 0),
                'bank_ids': list(r.get('bank_ids', [])),
            })
        try:
            plan._groups_cache = groups
        except AttributeError:
            pass
        return groups
    return [
        {'label': 'NBF', 'keys': {NBF}, 'names': set(), 'approvals': plan.steady_nbf,
         'penalty': plan.no_nbf_penalty, 'bank_ids': []},
        {'label': 'WIO or MASHREQ', 'keys': {WIO, MASHREQ}, 'names': set(),
         'approvals': plan.steady_wio_mashreq, 'penalty': 0, 'bank_ids': []},
        {'label': 'RAK', 'keys': {RAK}, 'names': set(), 'approvals': plan.steady_rak,
         'penalty': 0, 'bank_ids': []},
    ]


def service_month_for(employee, year, month):
    """(service month, proration) for this employee's (year, month) pay period.

    Month 1 = the pay period that contains the joining date. Returns
    (None, 1.0) with no joining date, and (0, 0.0) when the employee joined
    after this period.
    """
    import datetime
    from attendance.models import Holiday
    from attendance.services_salary_cycle import get_employee_pay_period

    jd = getattr(employee, 'joining_date', None)
    if not jd:
        return None, 1.0
    start, end, _days, _hol = get_employee_pay_period(employee, year, month)
    if jd > end:
        return 0, 0.0

    # Which payroll month's period holds the joining date: its own calendar
    # month, or the next one on a 21st-style cycle.
    jy, jm = jd.year, jd.month
    for _ in range(3):
        ps, pe, _d, _h = get_employee_pay_period(employee, jy, jm)
        if ps <= jd <= pe:
            break
        if jd > pe:
            jy, jm = (jy + 1, 1) if jm == 12 else (jy, jm + 1)
        else:
            jy, jm = (jy - 1, 12) if jm == 1 else (jy, jm - 1)
    idx = (year * 12 + month) - (jy * 12 + jm) + 1

    proration = 1.0
    if idx == 1:
        holidays = set(Holiday.objects.filter(
            date__gte=start, date__lte=end).values_list('date', flat=True))
        total = working_days(start, end, holidays)
        left = working_days(max(jd, start), end, holidays)
        proration = (left / total) if total else 1.0
    return idx, proration


def plan_for(year, month):
    """The TargetPlan in force for (year, month), or DEFAULTS."""
    from django.db.models import Q
    from payroll.models import TargetPlan
    plan = TargetPlan.objects.filter(status=TargetPlan.STATUS_APPROVED).filter(
        Q(effective_year__lt=year) | Q(effective_year=year, effective_month__lte=month)
    ).order_by('-effective_year', '-effective_month').first()
    return plan or DEFAULTS


def result_for(employee, year, month, plan=None):
    """TargetResult for one remote employee's (year, month), from that month's
    bank counts. Payroll and the target watch both read this, so they agree."""
    from payroll.models import BankSubmission
    counts = {}
    for bank_name, subs, appr in BankSubmission.objects.filter(
            remote_employee=employee, year=year, month=month,
    ).values_list('bank__name', 'submission_count', 'approved_count'):
        counts[bank_name] = (subs, appr)
    if plan is None:
        plan = plan_for(year, month)
    svc, ratio = service_month_for(employee, year, month)
    if svc == 0:
        return TargetResult(service_month=0, achieved=False, required_approvals=0,
                            rule='Joined after this pay period')
    res = evaluate(svc or 3, counts, ratio, plan)
    if svc is None:
        res.notes.append('No joining date: month 3+ rule used')
    return res
