"""Pay months and late corrections (bhoopal, 13 Dec 2026).

One question for every screen: what state is this person's pay month in?
`period_state()` answers open / sealed / paid from the same facts the rest of
payroll uses (a PaidSalaryRecord; a frozen month or a run approved or later).

And one rule for a change that lands in a month that is no longer open: the
closed month keeps the figure that was approved, and the difference the
change makes is posted to the person's next open month as an addition or a
deduction waiting for HR's check (`PayCorrection`). `apply_with_correction`
wraps the code that writes the change.
"""
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction

logger = logging.getLogger('payroll')

OPEN, SEALED, PAID = 'open', 'sealed', 'paid'
STATE_LABELS = {OPEN: 'Open', SEALED: 'Approved (sealed)', PAID: 'Paid'}
TAG = '[correction:%04d-%02d]'


def _fk(person, is_inhouse):
    return {'employee': person} if is_inhouse else {'remote_employee': person}


def _kind(is_inhouse):
    return 'inhouse' if is_inhouse else 'remote'


def period_state(person, is_inhouse, year, month):
    from payroll.models import PaidSalaryRecord
    from payroll.services_contests import month_closed
    if PaidSalaryRecord.objects.filter(year=year, month=month, **_fk(person, is_inhouse)).exists():
        return PAID
    if month_closed(year, month):
        return SEALED
    return OPEN


def pay_month_for_day(person, day):
    """The payroll (year, month) whose pay period for this person holds `day`."""
    from attendance.services_salary_cycle import get_employee_pay_period
    y, m = day.year, day.month
    for _ in range(3):
        start, end, _d, _h = get_employee_pay_period(person, y, m)
        if start <= day <= end:
            return y, m
        if day > end:
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        else:
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return day.year, day.month


def _pay(person, is_inhouse, year, month):
    from payroll.services_payroll_engine import calculate_employee_payroll
    row = calculate_employee_payroll(person, _kind(is_inhouse), year, month)
    return Decimal(str(row.get('net_payroll') or 0)).quantize(Decimal('0.01'), ROUND_HALF_UP)


def moved_out_of(person, is_inhouse, year, month):
    """Total of corrections taken out of this month (float, signed). A
    correction HR rejected is not counted: the money stays in this month."""
    from django.db.models import Sum
    from payroll.models import PayCorrection
    total = (PayCorrection.objects.filter(source_year=year, source_month=month,
                                          **_fk(person, is_inhouse))
             .exclude(deduction_entry__status='rejected')
             .aggregate(t=Sum('amount'))['t'])
    return float(total or 0)


@transaction.atomic
def apply_with_correction(person, is_inhouse, day, apply, actor, reason):
    """Run `apply()` (which writes a change to `day`). If the day's pay month
    is already approved, frozen or paid, post what the change did to pay as a
    correction in the next open month. Returns the PayCorrection or None."""
    year, month = pay_month_for_day(person, day)
    return apply_month_with_correction(person, is_inhouse, year, month, apply, actor, reason, day=day)


@transaction.atomic
def apply_month_with_correction(person, is_inhouse, year, month, apply, actor, reason, day=None):
    """The same rule for a change keyed by pay month rather than by day (bank
    counts). Returns the PayCorrection or None."""
    if period_state(person, is_inhouse, year, month) == OPEN:
        apply()
        return None
    try:
        before = _pay(person, is_inhouse, year, month)
    except Exception:                                           # noqa: BLE001
        logger.exception('correction: could not price %s %s/%s before the change', person, month, year)
        apply()
        return None
    apply()
    after = _pay(person, is_inhouse, year, month)
    amount = after - before
    if abs(amount) < Decimal('0.01'):
        return None
    return _post(person, is_inhouse, year, month, day, before, after, amount, actor, reason)


class LateUploadBatch:
    """File uploads into a closed month (bhoopal, 13 Dec 2026: "corrections to
    a closed month don't cover file uploads yet ... fix").

    An upload writes many rows, so instead of pricing the month around every
    row, the batch prices each closed person-month once before its first row
    is written and once after the whole file (call `finish()` after the
    summaries are recalculated), and posts one correction for the difference.
    Rows in open months are written straight away, exactly as before.
    """

    def __init__(self, actor, reason):
        self.actor, self.reason = actor, reason
        self._periods = {}
        self._state = {}
        self._before = {}

    def _pay_month(self, person, is_inhouse, day):
        from attendance.services_salary_cycle import get_employee_pay_period
        spans = self._periods.setdefault((_kind(is_inhouse), person.pk), [])
        for start, end, y, m in spans:
            if start <= day <= end:
                return y, m
        y, m = pay_month_for_day(person, day)
        start, end, _d, _h = get_employee_pay_period(person, y, m)
        spans.append((start, end, y, m))
        return y, m

    def write(self, person, is_inhouse, day, apply):
        y, m = self._pay_month(person, is_inhouse, day)
        key = (_kind(is_inhouse), person.pk, y, m)
        if key not in self._state:
            self._state[key] = period_state(person, is_inhouse, y, m)
            if self._state[key] != OPEN:
                try:
                    self._before[key] = (person, is_inhouse, day, _pay(person, is_inhouse, y, m))
                except Exception:                               # noqa: BLE001
                    logger.exception('correction: could not price %s %s/%s before the upload', person, m, y)
        return apply()

    def finish(self):
        """Post the corrections. Returns the PayCorrection rows posted."""
        posted = []
        for (kind, _pk, y, m), (person, is_inhouse, day, before) in self._before.items():
            try:
                after = _pay(person, is_inhouse, y, m)
            except Exception:                                   # noqa: BLE001
                logger.exception('correction: could not price %s %s/%s after the upload', person, m, y)
                continue
            amount = after - before
            if abs(amount) < Decimal('0.01'):
                continue
            with transaction.atomic():
                corr = _post(person, is_inhouse, y, m, day, before, after, amount,
                             self.actor, self.reason)
            if corr is not None:
                posted.append(corr)
        self._before.clear()
        return posted

    @property
    def closed_months_touched(self):
        return sum(1 for st in self._state.values() if st != OPEN)


def _post(person, is_inhouse, year, month, day, before, after, amount, actor, reason):
    from payroll.models import DeductionEntry, PayCorrection
    from payroll.services_contests import next_payroll_month
    from attendance.services_salary_cycle import get_employee_pay_period
    _s, end, _d, _h = get_employee_pay_period(person, year, month)
    try:
        ty, tm = next_payroll_month(person, is_inhouse, end)
    except ValueError:
        # A leaver with no open month: nothing to post to. The change stays on
        # the day and the final settlement picks up the month's figure.
        logger.warning('correction: %s has no open payroll month after %s', person, end)
        return None
    tag = TAG % (year, month)
    entry = DeductionEntry.all_objects.create(
        category='other_addition' if amount > 0 else 'other_deduction',
        total_amount=abs(amount), currency=getattr(person, 'currency', None) or 'AED',
        split_months=1, start_year=ty, start_month=tm,
        status=DeductionEntry.STATUS_PENDING, created_by='system',
        note=f'{tag} {reason}. {month:02d}/{year} was already approved or paid at '
             f'{before:,.2f}; this change makes it {after:,.2f}.',
        **_fk(person, is_inhouse))
    corr = PayCorrection.objects.create(
        source_year=year, source_month=month, day=day, reason=reason[:255],
        pay_before=before, pay_after=after, amount=amount, target_year=ty, target_month=tm,
        deduction_entry=entry, created_by=actor, **_fk(person, is_inhouse))
    from attendance.audit import log_audit
    log_audit(actor, 'create', corr, changes={'amount': [None, str(amount)]},
              note=f'Late change to {month:02d}/{year} moved to {tm:02d}/{ty}: {reason}')
    return corr


def moved_out_by_person(year, month):
    """{('inhouse'|'remote', id): float} of corrections taken out of a month,
    for the screens that total a whole month at once."""
    from django.db.models import Sum
    from payroll.models import PayCorrection
    out = {}
    rows = (PayCorrection.objects.filter(source_year=year, source_month=month)
            .exclude(deduction_entry__status='rejected')
            .values('employee_id', 'remote_employee_id').annotate(t=Sum('amount')))
    for r in rows:
        key = ('inhouse', r['employee_id']) if r['employee_id'] else ('remote', r['remote_employee_id'])
        out[key] = float(r['t'] or 0)
    return out
