"""Payments this month: every payment made against one paid month, in order.

Pure read of a PaidSalaryRecord. Each part payment already keeps its own
method, amount and date in payment_splits (add_partial_payment appends, never
overwrites), so this only lays them out: running balance after each payment,
totals by method, and how late each payment was.

Due date: under UAE Ministerial Resolution No. 340 of 2026 (in force 1 Jun
2026) wages for a month are due on the 1st of the following month, and at
least 85% must be paid on time. For a 21st-to-20th pay cycle that date is an
assumption pending legal confirmation, so it is labelled as such on screen.
"""
import datetime
from decimal import Decimal

METHOD_LABELS = {'wps': 'WPS', 'bank_transfer': 'Bank Transfer', 'cash': 'Cash'}
ON_TIME_THRESHOLD = Decimal('0.85')


def wage_due_date(year, month):
    """1st of the month after the payroll month."""
    return datetime.date(year + (month == 12), month % 12 + 1, 1)


def _splits(rec):
    """The record's payments as (date, method, amount), oldest first.

    A record with no split list was paid in one go: its single method, amount
    and date stand for the whole payment (same fold-in add_partial_payment
    uses before appending).
    """
    raw = rec.payment_splits or [{
        'method': rec.payment_method or '',
        'amount': str(rec.effective_amount_paid),
        'date': str(rec.payment_date or (rec.paid_at.date() if rec.paid_at else '')),
    }]
    out = []
    for i, s in enumerate(raw):
        try:
            d = datetime.date.fromisoformat(s.get('date') or '')
        except ValueError:
            d = None
        out.append((d, i, s.get('method') or '', Decimal(str(s.get('amount') or '0'))))
    # Stable: same-day payments keep the order they were recorded in.
    out.sort(key=lambda t: (t[0] is None, t[0] or datetime.date.min, t[1]))
    return [(d, m, a) for d, _, m, a in out]


def payment_history(rec):
    final = Decimal(str(rec.final_salary))
    due = wage_due_date(rec.year, rec.month)
    rows, by_method, paid, on_time = [], {}, Decimal('0'), Decimal('0')
    for d, method, amount in _splits(rec):
        paid += amount
        if d is not None and d <= due:
            on_time += amount
        by_method[method] = by_method.get(method, Decimal('0')) + amount
        rows.append({
            'date': d.isoformat() if d else None,
            'method': method,
            'method_label': METHOD_LABELS.get(method, method or 'Unknown'),
            'amount': float(amount),
            'balance_after': float(max(final - paid, Decimal('0'))),
            'days_late': max((d - due).days, 0) if d else None,
        })
    carried = Decimal(str(getattr(rec, 'balance_carried', 0) or 0))
    balance = max(final - paid - carried, Decimal('0'))
    on_time_share = (on_time / final) if final > 0 else Decimal('1')
    return {
        'final_salary': float(final),
        'paid': float(min(paid, final)),
        'balance_due': float(balance),
        'paid_in_full': balance == 0 and carried == 0,
        'balance_carried': float(carried),
        'carried_to': getattr(rec, 'carried_label', '') or '',
        'due_date': due.isoformat(),
        'on_time_pct': float(round(on_time_share * 100, 1)),
        'below_on_time_threshold': on_time_share < ON_TIME_THRESHOLD,
        'by_method': [{'method': m, 'method_label': METHOD_LABELS.get(m, m or 'Unknown'),
                       'amount': float(a)} for m, a in by_method.items()],
        'payments': rows,
    }
