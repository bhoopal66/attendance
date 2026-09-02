"""
Range / Annual Report view — Phase D.

URL: /payroll/range-report/   (GET params: from_year, from_month, to_year, to_month)
Name: payroll_range_report

Aggregates already-paid PaidSalaryRecord snapshots across a From/To month
range, per employee. Deliberately does NOT recompute payroll itself — it
only reports on the locked historical snapshots created when a month is
marked as Paid on the main dashboard, so it can never drift from the
figures already shown/paid elsewhere in the app. A month that has not yet
been marked Paid for a given employee is simply absent from that
employee's total; each row shows "N of M months included" so an
incomplete range is always visible, never silently wrong.

Access: 'payroll' section grant (attendance NAV_SECTIONS), same
@user_passes_test(section_required(...)) pattern as the rest of the app.

Kept in a separate file so the payroll/views.py monolith is not touched.
Deploy as: payroll/views_range_report.py
"""

import json
import logging
from collections import defaultdict
from datetime import date

from django.contrib.auth.decorators import login_required, user_passes_test
from django.db import models
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from attendance.views.utils import section_required

from .models import (PaidSalaryRecord, DeductionEntry, deduction_column_codes,
                     addition_column_codes, deduction_type_meta)

logger = logging.getLogger('attendance')

MONTH_NAMES = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
               'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']



def _parse_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _shift_month(year, month, delta):
    """Return (year, month) shifted by `delta` months, wrapping across years."""
    idx = year * 12 + (month - 1) + delta
    y, m = divmod(idx, 12)
    return y, m + 1


def _build_presets(today):
    """Phase E7 quick-range presets.

    The 'last N months' windows are inclusive of the current month, and the
    arithmetic wraps years — in February, "last 3 months" correctly reaches
    back to December of the previous year rather than clamping at January.
    """
    presets = []
    for label, back in (('Last 3 months', 2), ('Last 6 months', 5)):
        fy, fm = _shift_month(today.year, today.month, -back)
        presets.append({
            'label': label,
            'query': (f'mode=range&from_month={fm}&from_year={fy}'
                      f'&to_month={today.month}&to_year={today.year}'),
        })
    presets.append({
        'label': 'This year',
        'query': f'mode=annual&annual_year={today.year}',
    })
    presets.append({
        'label': 'Since joining',
        'query': 'mode=since_joining',
        'note': 'per employee',
    })
    return presets


def _column_orders():
    """(deduction, addition) drill-down columns as [(code, label), ...].

    Read from the same DeductionType registry the dashboard aggregates by, so
    the drill-down reads like the dashboard row it is expanding rather than
    like a different report. `carryover_in` is not a DeductionEntry category —
    it is carried separately on the snapshot — so it is listed apart from these.

    This was a hard-coded six/three-item list, which silently dropped every
    category added since it was written: `loan_repayment` and `paid_holiday`
    are both in real locked snapshots and neither had a column, so the itemized
    cells stopped summing to the total beside them (a month with a 1,500 loan
    instalment showed only the clawback against a 2,000 total). Same lesson as
    `deduction_column_codes()` itself — the display must come from the same
    source as the menu.
    """
    names = {c: n for c, n, _t in deduction_type_meta()}

    def label(code):
        return names.get(code) or code.replace('_', ' ').title()

    return ([(c, label(c)) for c in deduction_column_codes()],
            [(c, label(c)) for c in addition_column_codes()])


def _entry_breakdowns(records, ded_codes, add_codes):
    """{(emp_type, emp_id, year, month): {category: amount}} rebuilt from the
    live DeductionEntry rows, for months whose snapshot has no itemization.

    Months locked before the breakdown was stored (and every month converted
    from FrozenPayrollMonth) carry only a total. The entries behind that total
    are still on file, and expanding them by instalment reproduces the split —
    so the figure can be shown rather than left as a dash nobody can explain.

    Entries can be edited, added or deleted after a month is locked, so this is
    a reconstruction and never a source of truth: `_month_detail` shows it only
    when it adds up to the locked total, which is the one thing that cannot
    have drifted. Auto-computed Late/Leave are not entries and so are absent
    here — harmlessly, since payroll only computes them for salaried staff, for
    whom they are excluded from the deductions total anyway.
    """
    wanted = defaultdict(set)          # (emp_type, emp_id) -> {(y, m), ...}
    for r in records:
        if (r.snapshot or {}).get('deductions_breakdown'):
            continue
        key = ('inhouse', r.employee_id) if r.employee_id else ('remote', r.remote_employee_id)
        if key[1]:
            wanted[key].add((r.year, r.month))
    if not wanted:
        return {}

    inhouse_ids = [i for (t, i) in wanted if t == 'inhouse']
    remote_ids = [i for (t, i) in wanted if t == 'remote']
    entries = DeductionEntry.objects.filter(
        models.Q(employee_id__in=inhouse_ids) | models.Q(remote_employee_id__in=remote_ids)
    )

    known = set(ded_codes) | set(add_codes)
    out = defaultdict(dict)
    for e in entries:
        key = ('inhouse', e.employee_id) if e.employee_id else ('remote', e.remote_employee_id)
        if e.category not in known:
            continue
        for (y, m) in wanted.get(key, ()):
            if not e.is_active_in(y, m):
                continue
            cell = out[(key[0], key[1], y, m)]
            cell[e.category] = round(cell.get(e.category, 0.0) + float(e.installment_amount), 2)
    return dict(out)


def _month_window(row, mode, month_keys, today_idx):
    """The (year, month) list this employee's drill-down should show.

    Fixed-window modes share one list. 'since_joining' is per employee by
    definition, so it is built from the joining date — falling back to the
    months actually paid when no joining date is on file, rather than
    inventing a start.
    """
    if mode != 'since_joining':
        return month_keys
    join = row.get('joining_date')
    if not join:
        return sorted(row['by_month'].keys())
    idx = join.year * 12 + (join.month - 1)
    out = []
    while idx <= today_idx:
        y, m = divmod(idx, 12)
        out.append((y, m + 1))
        idx += 1
    return out


def _counted_deduction_categories(snap, ded_codes):
    """Which deduction categories were actually counted toward the locked total.

    Mirrors the dashboard rule exactly (see `ded_for_total` in payroll/views.py):
    for Admin staff and anyone on a real salary, attendance is already priced
    into Net Payroll, so Late and Leave are NOT deducted a second time. The
    snapshot stores department, salary and payroll_type, so the same mask can
    be rebuilt from the lock rather than guessed at.

    Printing an uncounted figure here would repeat the mistake the dashboard
    documents at length: the column would read as a deduction that was never
    taken, and the itemized cells would stop summing to the total beside them.
    """
    if snap.get('employee_type') != 'inhouse':
        return set(ded_codes)
    has_salary = float(snap.get('salary') or 0) > 0 and snap.get('payroll_type') != 'performance'
    if snap.get('department') == 'Admin' or has_salary:
        return set(ded_codes) - {'leave_deduction', 'late_deduction'}
    return set(ded_codes)


def _month_detail(row, mode, ded_order, add_order, rebuilt):
    """One dict per month in the window, for the client-side detail table."""
    out = []
    ded_codes = [c for c, _ in ded_order]
    add_codes = [c for c, _ in add_order]
    for (y, m) in row['_window']:
        rec = row['by_month'].get((y, m))
        if rec is None:
            out.append({'label': f'{MONTH_NAMES[m]} {y}', 'paid': False})
            continue
        snap = rec.snapshot or {}
        cat = snap.get('deductions_breakdown') or {}
        add_src = snap.get('additions_breakdown') or snap.get('deductions_breakdown') or {}
        counted = _counted_deduction_categories(snap, ded_codes)
        carryover_in = float(snap.get('carryover_in') or 0)
        total_ded = float(snap.get('total_deductions') or 0)
        total_add = float(snap.get('total_additions') or 0)

        # Months locked before the itemized breakdown existed (and the ones
        # converted from FrozenPayrollMonth) carry an empty breakdown. Their
        # totals are authoritative; the split is not recorded — but the entries
        # behind it usually still are, so it is rebuilt from them and shown
        # only if it reproduces the locked total exactly. Each side is checked
        # on its own: a month can have provable deductions and unknowable
        # additions. Anything that does not reconcile stays a dash rather than
        # printing a figure this report cannot stand behind.
        #
        # `known` is tracked apart from the dict being non-empty: a locked
        # total of zero with no entries behind it is a fully explained month —
        # nothing was deducted — and should read as zeros, not as "unknown".
        ded_known, add_known = bool(cat), bool(add_src)
        ded_derived = add_derived = False
        if not cat:
            guess = rebuilt.get((row['employee_type'], row['employee_id'], y, m)) or {}
            if abs(round(sum(guess.get(c, 0.0) for c in counted) + carryover_in, 2) - total_ded) < 0.01:
                cat, ded_known, ded_derived = guess, True, bool(guess)
            if abs(round(sum(guess.get(c, 0.0) for c in add_codes), 2) - total_add) < 0.01:
                add_src, add_known, add_derived = guess, True, bool(guess)

        out.append({
            'label': f'{MONTH_NAMES[m]} {y}',
            'paid': True,
            'currency': rec.currency,
            'offer_salary': float(snap.get('salary') or 0),
            'net_payroll': float(snap.get('net_payroll') or 0),
            'deductions': [(float(cat.get(c) or 0) if (ded_known and c in counted) else None)
                           for c in ded_codes],
            'ded_uncaptured': not ded_known,
            'ded_derived': ded_derived,
            'carryover_in': carryover_in,
            'total_deductions': total_ded,
            'additions': [(float(add_src.get(c) or 0) if add_known else None)
                          for c in add_codes],
            'add_uncaptured': not add_known,
            'add_derived': add_derived,
            'total_additions': total_add,
            'paid_leave_value': float(snap.get('paid_leave_value') or 0),
            'annual_leave_value': float(snap.get('annual_leave_value') or 0),
            'carryover_out': float(snap.get('carryover_out') or 0),
            'final_salary': float(rec.final_salary or 0),
            'amount_paid': float(rec.effective_amount_paid or 0),
            'is_partial': bool(rec.is_partial),
            'payment_date': rec.payment_date.strftime('%d %b %Y') if rec.payment_date else '',
            'payment_method': rec.get_payment_method_display() if rec.payment_method else '',
        })
    return out


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(['GET'])
def range_report(request):
    """Render the per-employee Range / Annual report.

    Two selection modes, both aggregating the same locked PaidSalaryRecord
    snapshots — only the record filter differs:
      - 'range' (default): a contiguous From/To month window.
      - 'multi' (Phase E3): an arbitrary, non-contiguous set of months
        within a single year (e.g. Jan + Mar + Aug 2026).
    """
    today = date.today()
    mode = request.GET.get('mode') or 'range'

    from_year = _parse_int(request.GET.get('from_year'), today.year)
    from_month = min(max(_parse_int(request.GET.get('from_month'), 1), 1), 12)
    to_year = _parse_int(request.GET.get('to_year'), today.year)
    to_month = min(max(_parse_int(request.GET.get('to_month'), 12), 1), 12)

    multi_year = _parse_int(request.GET.get('multi_year'), today.year)
    _months_raw = request.GET.get('months', '')
    selected_months = sorted({
        m for m in (_parse_int(tok, 0) for tok in _months_raw.split(',') if tok.strip())
        if 1 <= m <= 12
    })

    annual_year = _parse_int(request.GET.get('annual_year'), today.year)
    today_idx = today.year * 12 + (today.month - 1)
    annual_end_month = today.month if annual_year == today.year else 12

    if mode == 'annual':
        # ---- Phase E7: Annual (year to date) ----
        # A completed year runs Jan–Dec; the current year stops at the current
        # month, so an employee never reads as "3 of 12 months" in August purely
        # because the rest of the year has not happened yet.
        total_months_in_range = annual_end_month
        candidates = PaidSalaryRecord.objects.filter(
            year=annual_year, month__lte=annual_end_month,
        ).select_related('employee', 'remote_employee')
        records = list(candidates)
        period_label = (
            f'{MONTH_NAMES[1]} – {MONTH_NAMES[annual_end_month]} {annual_year}'
            + (' (year to date)' if annual_year == today.year else '')
        )
    elif mode == 'since_joining':
        # ---- Phase E7: Since joining ----
        # Every month ever paid, up to the current one. The window is entirely
        # per-employee here, so total_months_in_range is only a display fallback
        # — the real denominator is computed per row below.
        candidates = PaidSalaryRecord.objects.filter(
            year__lte=today.year,
        ).select_related('employee', 'remote_employee')
        records = [r for r in candidates if (r.year * 12 + (r.month - 1)) <= today_idx]
        total_months_in_range = 0
        period_label = 'Since each employee joined'
    elif mode == 'multi' and selected_months:
        # ---- Phase E3: Multiple Months — arbitrary months within one year ----
        total_months_in_range = len(selected_months)
        candidates = PaidSalaryRecord.objects.filter(
            year=multi_year, month__in=selected_months,
        ).select_related('employee', 'remote_employee')
        records = list(candidates)
        period_label = ', '.join(MONTH_NAMES[m] for m in selected_months) + f' {multi_year}'
    else:
        mode = 'range'  # normalize (also covers 'multi' requested with no months picked yet)
        from_idx = from_year * 12 + (from_month - 1)
        to_idx = to_year * 12 + (to_month - 1)
        if from_idx > to_idx:
            from_idx, to_idx = to_idx, from_idx
            from_year, from_month, to_year, to_month = to_year, to_month, from_year, from_month

        total_months_in_range = to_idx - from_idx + 1

        # Narrow with a coarse year filter first (fast, indexed), then apply the
        # exact month-precision range check in Python — year/month are separate
        # integer fields, so there's no single indexed range condition for this.
        candidates = PaidSalaryRecord.objects.filter(
            year__gte=from_year, year__lte=to_year,
        ).select_related('employee', 'remote_employee')
        records = [r for r in candidates if from_idx <= (r.year * 12 + (r.month - 1)) <= to_idx]
        period_label = f'{MONTH_NAMES[from_month]} {from_year} – {MONTH_NAMES[to_month]} {to_year}'

    # Every month the window covers, paid or not — the drill-down lists them
    # all so a gap is visible as a gap. 'since_joining' is the exception: its
    # window is per employee, so it is built per row further down.
    if mode == 'annual':
        month_keys = [(annual_year, m) for m in range(1, annual_end_month + 1)]
    elif mode == 'multi' and selected_months:
        month_keys = [(multi_year, m) for m in selected_months]
    elif mode == 'since_joining':
        month_keys = []
    else:
        _fi = from_year * 12 + (from_month - 1)
        _ti = to_year * 12 + (to_month - 1)
        month_keys = []
        for _i in range(_fi, _ti + 1):
            _y, _m = divmod(_i, 12)
            month_keys.append((_y, _m + 1))

    by_emp = {}
    for r in records:
        emp = r.employee or r.remote_employee
        if emp is None:
            continue
        emp_type = 'inhouse' if r.employee_id else 'remote'
        key = (emp_type, emp.id)
        snap = r.snapshot or {}

        agg = by_emp.get(key)
        if agg is None:
            agg = {
                'employee_name': emp.name,
                'employee_type': emp_type,
                'employee_id': emp.id,
                'department': snap.get('department') or getattr(emp, 'department', '') or '',
                'currency': r.currency,
                'currency_mismatch': False,
                'joining_date': getattr(emp, 'joining_date', None),
                'months_included': 0,
                'net_payroll': 0.0,
                'total_deductions': 0.0,
                'total_additions': 0.0,
                'final_salary': 0.0,
                # Phase E15: the raw record per month, so the per-employee
                # drill-down can show a month-by-month payroll table instead of
                # a single aggregated category list.
                'by_month': {},
            }
            by_emp[key] = agg

        if agg['currency'] != r.currency:
            agg['currency_mismatch'] = True

        agg['months_included'] += 1
        agg['by_month'][(r.year, r.month)] = r
        agg['net_payroll'] = round(agg['net_payroll'] + float(snap.get('net_payroll', 0) or 0), 2)
        agg['total_deductions'] = round(agg['total_deductions'] + float(snap.get('total_deductions', 0) or 0), 2)
        agg['total_additions'] = round(agg['total_additions'] + float(snap.get('total_additions', 0) or 0), 2)
        agg['final_salary'] = round(agg['final_salary'] + float(r.final_salary or 0), 2)

    # Drill-down columns, and the entry-level rebuild used for months whose
    # snapshot kept only a total. Both are computed once for the whole report:
    # the column list is read per employee, and the rebuild is a single query
    # for every legacy month on the page.
    ded_order, add_order = _column_orders()
    rebuilt = _entry_breakdowns(records, [c for c, _ in ded_order],
                                [c for c, _ in add_order])

    rows = sorted(by_emp.values(), key=lambda x: x['employee_name'].lower())
    for row in rows:
        # ---- Phase E7: per-employee denominator ----
        # In the fixed-window modes every employee is measured against the same
        # span. In Annual and Since-joining the span starts at the employee's
        # own joining date, so someone who joined in June is not reported as
        # "3 of 8 months" — they were only ever owed 3.
        _join = row.get('joining_date')
        if mode == 'annual':
            if _join and _join.year == annual_year:
                _start_month = min(max(_join.month, 1), annual_end_month)
            elif _join and _join.year > annual_year:
                _start_month = annual_end_month + 1  # joined after this year → nothing owed
            else:
                _start_month = 1
            row['months_total'] = max(0, annual_end_month - _start_month + 1)
            row['window_note'] = (
                f'from {MONTH_NAMES[_start_month]} (joined {_join:%d %b %Y})'
                if _join and _join.year == annual_year and _start_month > 1 else ''
            )
        elif mode == 'since_joining':
            if _join:
                _join_idx = _join.year * 12 + (_join.month - 1)
                row['months_total'] = max(0, today_idx - _join_idx + 1)
                row['window_note'] = f'joined {_join:%d %b %Y}'
            else:
                # No joining date recorded — the denominator is unknowable, so
                # report what was found rather than inventing a target.
                row['months_total'] = row['months_included']
                row['window_note'] = 'no joining date on file'
        else:
            row['months_total'] = total_months_in_range
            row['window_note'] = ''
        row['is_complete'] = row['months_included'] >= row['months_total']
        # ---- Phase E15: month-by-month detail ----
        # Every month in the window gets a line, not just the paid ones. A
        # month with no locked record renders as "not paid" rather than being
        # left out, because a silently missing month is indistinguishable from
        # a month that genuinely cost nothing.
        row['_window'] = _month_window(row, mode, month_keys, today_idx)
        row['months_json'] = json.dumps(
            _month_detail(row, mode, ded_order, add_order, rebuilt))

    totals_by_currency = defaultdict(lambda: {
        'net_payroll': 0.0, 'total_deductions': 0.0, 'total_additions': 0.0,
        'final_salary': 0.0, 'employees': 0,
    })
    for row in rows:
        t = totals_by_currency[row['currency']]
        t['net_payroll'] = round(t['net_payroll'] + row['net_payroll'], 2)
        t['total_deductions'] = round(t['total_deductions'] + row['total_deductions'], 2)
        t['total_additions'] = round(t['total_additions'] + row['total_additions'], 2)
        t['final_salary'] = round(t['final_salary'] + row['final_salary'], 2)
        t['employees'] += 1

    context = {
        'mode': mode,
        'from_year': from_year, 'from_month': from_month,
        'to_year': to_year, 'to_month': to_month,
        'from_month_name': MONTH_NAMES[from_month],
        'to_month_name': MONTH_NAMES[to_month],
        'multi_year': multi_year,
        'selected_months': selected_months,
        'annual_year': annual_year,
        # Phase E7 presets — computed here rather than in the template so the
        # month arithmetic wraps across year boundaries correctly (a "last 3
        # months" link in February must reach back into the previous year).
        'presets': _build_presets(today),
        'period_label': period_label,
        'total_months_in_range': total_months_in_range,
        'rows': rows,
        'totals_by_currency': dict(totals_by_currency),
        'month_choices': list(enumerate(MONTH_NAMES))[1:],  # [(1, 'Jan'), (2, 'Feb'), ...]
        'year_choices': list(range(today.year - 3, today.year + 2)),
        'today_year': today.year,
        # Column headers for the drill-down, so the table's labels and the
        # figures behind them come from one list rather than two that drift.
        'ded_col_labels_json': json.dumps([n for _c, n in ded_order]),
        'add_col_labels_json': json.dumps([n for _c, n in add_order]),
    }
    return render(request, 'payroll/range_report.html', context)
