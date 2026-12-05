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

Reaching the target pays full salary for the period. Every approval above
the target's approval count is paid at the currency's overflow rate
(INR 3,000). Missing the target leaves pay on attendance.

Month 1 is the pay period that contains the joining date. An employee with
no joining date is treated as month 3+, and the result says so.

Pure functions only. The one database-aware helper is
`service_month_for`, which resolves pay periods.
"""
import math
from dataclasses import dataclass, field

TARGET_RAMP_START = (2027, 1)

MONTH1_APPROVALS = 1
MONTH1_SUBMISSIONS = 3
MONTH2_APPROVALS = 2
MONTH2_SUBMISSIONS = 5
STEADY_NBF = 1
STEADY_WIO_MASHREQ = 3
STEADY_RAK = 1
STEADY_TOTAL = STEADY_NBF + STEADY_WIO_MASHREQ + STEADY_RAK
NO_NBF_PENALTY = 3

NBF = 'nbf'
WIO = 'wio'
MASHREQ = 'mashreq'
RAK = 'rak'


def applies(year, month):
    return (year, month) >= TARGET_RAMP_START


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


def _norm(counts):
    """{bank name: (submissions, approvals)} with lower-case, trimmed names."""
    out = {}
    for name, (subs, appr) in counts.items():
        key = (name or '').strip().lower()
        s0, a0 = out.get(key, (0, 0))
        out[key] = (s0 + int(subs or 0), a0 + int(appr or 0))
    return out


def evaluate(service_month, counts, proration=1.0):
    """Check the target for one employee-month.

    counts: {bank name: (submissions, approvals)}.
    proration: working days from joining to period end ÷ working days in the
    period; used in month 1 only.
    """
    c = _norm(counts)
    total_subs = sum(s for s, _ in c.values())
    total_appr = sum(a for _, a in c.values())

    if service_month <= 1:
        ra = prorate(MONTH1_APPROVALS, proration)
        rs = prorate(MONTH1_SUBMISSIONS, proration)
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
        ok = total_appr >= MONTH2_APPROVALS and total_subs >= MONTH2_SUBMISSIONS
        return TargetResult(
            service_month=2, achieved=ok,
            required_approvals=MONTH2_APPROVALS,
            required_submissions=MONTH2_SUBMISSIONS,
            approvals=total_appr, counted_approvals=total_appr,
            submissions=total_subs,
            extra_accounts=max(0, total_appr - MONTH2_APPROVALS) if ok else 0,
            rule=f'Month 2: {MONTH2_APPROVALS} approvals and {MONTH2_SUBMISSIONS} submissions',
        )

    nbf_subs, nbf_appr = c.get(NBF, (0, 0))
    wm = c.get(WIO, (0, 0))[1] + c.get(MASHREQ, (0, 0))[1]
    rak = c.get(RAK, (0, 0))[1]
    notes = []
    mix_ok = wm >= STEADY_WIO_MASHREQ and rak >= STEADY_RAK
    if nbf_subs == 0 and nbf_appr == 0:
        counted = max(0, total_appr - NO_NBF_PENALTY)
        ok = mix_ok and counted >= STEADY_TOTAL
        notes.append(f'No NBF submitted: {NO_NBF_PENALTY} taken off approvals')
    else:
        counted = total_appr
        ok = mix_ok and nbf_appr >= STEADY_NBF
    return TargetResult(
        service_month=service_month, achieved=ok,
        required_approvals=STEADY_TOTAL,
        approvals=total_appr, counted_approvals=counted,
        submissions=total_subs,
        extra_accounts=max(0, counted - STEADY_TOTAL) if ok else 0,
        rule=(f'Month 3+: {STEADY_NBF} NBF approval, {STEADY_WIO_MASHREQ} WIO/MASHREQ '
              f'approvals and {STEADY_RAK} RAK approval'),
        notes=notes,
    )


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
