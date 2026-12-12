"""
Employee deduction & addition ledger — the data behind the Deductions tab.

One employee at a time, as a running account: every `DeductionEntry` is
expanded into the individual months it actually runs in, grouped under those
months, and each month is closed off with its own totals.

Four decisions worth knowing:

* **Instalments, not entries.** An entry split over six months is six separate
  events to payroll, landing in six different months. A ledger that listed it
  once, under the month it was raised, would not reconcile against any single
  month's pay. Each row here is one instalment, valued at
  `DeductionEntry.amount_at(month)` — the same figure the payroll engine
  applies — so a month's ledger total and that month's payroll agree by
  construction, rounding included.

* **Every month closes with a two-line breakdown: what was applied, and what
  carries.** They answer the two questions a month raises — how much of this
  actually came off the pay, and how much is still to come.

  - A month with a `PaidSalaryRecord` was run and paid. What it *demanded* is
    the month footer (anything brought forward, plus that month's own
    instalments); what payroll could not take out of the pay is its
    `DeductionCarryover`, and the rest was recovered. So
    `recovered = demanded − shortfall`, and the shortfall is what carries.
  - A month payroll has not applied recovers nothing. Its whole total carries.

  This is why the carried figure reconciles with payroll rather than merely
  resembling it: for a paid month the ledger's brought-forward line *is*
  payroll's `carryover_in`, and the month footer *is* its `total_deductions`.

  What payroll charged comes from the locked `PaidSalaryRecord.snapshot`, never
  assumed from the entries — an entry raised *after* a month was marked paid is
  in this ledger but was never in that payroll, and only the snapshot separates
  the two. That gap is reported as `unbilled` and carried, not called recovered.

  A `DeductionCarryover` on an *unpaid* month is deliberately ignored: payroll
  books one whenever it computes a negative month, paid or not, and nothing was
  actually recovered from a month that was never paid.

* **Grand totals count instalments only**, never the brought-forward lines —
  see `employee_ledger()`.

Sign convention throughout: additions are positive, deductions negative, so a
balance reads as what the account is worth to the employee. A negative
outstanding balance is money still to come off their pay.
"""

from collections import defaultdict

from django.utils import timezone

from attendance.models import Employee, RemoteEmployee

from .models import (DeductionCarryover, DeductionEntry, LoanInstallment,
                     PaidSalaryRecord, deduction_type_meta)

MONTH_NAMES = ['', 'January', 'February', 'March', 'April', 'May', 'June',
               'July', 'August', 'September', 'October', 'November', 'December']
MONTH_ABBR = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
              'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def _idx(year, month):
    """Months since year 0 — lets month arithmetic be plain integer maths."""
    return year * 12 + (month - 1)


def _ym(idx):
    y, m = divmod(idx, 12)
    return y, m + 1


def resolve_person(emp_type, emp_id):
    """The employee behind an (emp_type, id) pair, or None."""
    model = Employee if emp_type == 'inhouse' else RemoteEmployee
    return model.objects.filter(id=emp_id).first()


def _entry_scope(emp_type, emp_id):
    key = 'employee_id' if emp_type == 'inhouse' else 'remote_employee_id'
    return {key: emp_id}


def _key_for(obj):
    """(emp_type, id) for any dual-FK row."""
    return (('inhouse', obj.employee_id) if obj.employee_id
            else ('remote', obj.remote_employee_id))


def payroll_applied_map(keys=None):
    """{(emp_type, id): {month_idx: {...}}} — what payroll actually did per month.

    Only months with a `PaidSalaryRecord` appear: that row is the immutable
    record of a month having been computed and paid, and its `snapshot` is the
    authority for what was charged, not an assumption we make from the entries.
    The distinction matters — an entry raised *after* a month was marked paid
    is in this ledger but was never in that payroll, and only the snapshot can
    tell the two apart.

    Per month: `paid_on`, `applied_deduction` / `applied_addition` (what the
    pay actually carried, `None` on a legacy snapshot that recorded no totals)
    and `carryover_out` (what payroll could not take and books itself into the
    following month).

    Partial payment is not a different answer here: `payment_splits` describes
    how the money was disbursed, while the deductions were applied in full when
    the locked `final_salary` was computed.
    """
    out = defaultdict(dict)
    for rec in PaidSalaryRecord.objects.all():
        key = _key_for(rec)
        if keys is not None and key not in keys:
            continue
        snap = rec.snapshot or {}
        out[key][_idx(rec.year, rec.month)] = {
            'paid_on': rec.payment_date,
            # None, not 0.0, when the key is absent: a legacy snapshot that
            # never recorded totals must not be read as "payroll charged
            # nothing", which would carry the whole month forward wrongly.
            'applied_deduction': (None if snap.get('total_deductions') is None
                                  else float(snap['total_deductions'])),
            'applied_addition': (None if snap.get('total_additions') is None
                                 else float(snap['total_additions'])),
            'carryover_out': (None if snap.get('carryover_out') is None
                              else float(snap['carryover_out'])),
        }

    # Fill the shortfall from the carryover table wherever the snapshot did not
    # record one — the two agree where both exist, and this keeps legacy months
    # from reading as fully recovered.
    for co in DeductionCarryover.objects.filter(is_skipped=False):
        key = _key_for(co)
        if keys is not None and key not in keys:
            continue
        month = out.get(key, {}).get(_idx(co.from_year, co.from_month))
        if month is not None and month['carryover_out'] is None:
            month['carryover_out'] = float(co.overflow_amount)
    return out


def loan_context(emp_type, emp_id):
    """What the loan tracker knows about this employee, for the ledger rows.

    Returns `{'by_entry': {deduction_entry_id: info}, 'pending': [info, ...]}`.

    An active loan posts one ordinary `DeductionEntry` per instalment, so its
    repayments are already in this ledger — but as a bare "Loan Repayment"
    category, indistinguishable from a manually raised one. `by_entry` gives
    those rows their loan back: reference, which instalment of how many, and
    whether the tracker considers it recovered.

    `pending` is the other half, and the reason this function exists at all:
    an instalment of a loan still in **draft** posts nothing, so a loan can sit
    on the books with money scheduled and leave no trace whatsoever on the
    account it belongs to. Those instalments are surfaced in the month they are
    due, marked as not posted, and deliberately kept out of every total — they
    are not deductions yet, and counting them would charge an employee for a
    loan nobody has activated.
    """
    return loan_context_map({(emp_type, emp_id)}).get(
        (emp_type, emp_id), {'by_entry': {}, 'pending': []})


def loan_context_map(keys=None):
    """`loan_context()` for everyone at once — one query, whatever the count."""
    out = defaultdict(lambda: {'by_entry': {}, 'pending': []})
    qs = (LoanInstallment.objects
          .select_related('loan')
          .order_by('year', 'month', 'sequence'))
    for inst in qs:
        loan = inst.loan
        key = (('inhouse', loan.employee_id) if loan.employee_id
               else ('remote', loan.remote_employee_id))
        if key[1] is None or (keys is not None and key not in keys):
            continue
        info = {
            'ref': loan.reference,
            'sequence': inst.sequence,
            'count': loan.installment_count,
            'purpose': loan.get_purpose_display(),
            'loan_status': loan.status,
            'inst_status': inst.status,
            'due_amount': float(inst.due_amount),
            'year': inst.year,
            'month': inst.month,
        }
        if inst.deduction_entry_id:
            out[key]['by_entry'][inst.deduction_entry_id] = info
        elif inst.status not in ('waived', 'skipped'):
            out[key]['pending'].append(info)
    return out


def carryover_map(keys=None):
    """{(emp_type, id): {from_month_idx: info}} — payroll's own carryover rows.

    A `DeductionCarryover` is not part of this ledger's arithmetic — it is the
    payroll engine's record of a deduction the pay could not cover, which
    payroll then charges itself the following month. Folding it into the entry
    totals would state the same shortfall twice.

    It is carried here so the account can *show* it: the amount, where it goes,
    how much of it has since been recovered, and the waive control. Skipped
    rows are included deliberately — a waived carryover is exactly the thing
    someone needs to see, and hiding it would leave the fact that a debt was
    written off visible nowhere.
    """
    out = defaultdict(dict)
    for co in (DeductionCarryover.objects
               .select_related('employee', 'remote_employee')
               .order_by('from_year', 'from_month')):
        key = _key_for(co)
        if key[1] is None or (keys is not None and key not in keys):
            continue
        amount = float(co.overflow_amount)
        applied = float(co.applied_amount or 0)
        remaining = round(max(0.0, amount - applied), 2)
        if co.is_skipped:
            status, status_label = 'skipped', 'Waived'
        elif remaining <= 0.005:
            status, status_label = 'cleared', 'Fully recovered'
        elif applied > 0.005:
            status, status_label = 'partial', 'Partly deducted'
        else:
            status, status_label = 'pending', 'Not yet deducted'
        out[key][_idx(co.from_year, co.from_month)] = {
            'id': co.id,
            'amount': round(amount, 2),
            'applied': round(applied, 2),
            'remaining': remaining,
            'to_year': co.to_year,
            'to_month': co.to_month,
            'to_label': '%s %d' % (MONTH_NAMES[co.to_month], co.to_year),
            'to_short': '%s %d' % (MONTH_ABBR[co.to_month], co.to_year),
            'is_skipped': co.is_skipped,
            'status': status,
            'status_label': status_label,
            'currency': co.currency,
        }
    return out


def _instalments(entries, category_names, loans_by_entry=None):
    """Expand entries into {month_idx: [instalment, ...]}.

    Ordered within a month by the date the entry was raised, so a month reads
    in the order things actually happened to the employee.
    """
    by_month = defaultdict(list)
    for entry in entries:
        start = _idx(entry.start_year, entry.start_month)
        is_ded = entry.entry_type == 'deduction'
        label = category_names.get(entry.category) or entry.get_category_display()
        loan = (loans_by_entry or {}).get(entry.id)
        # A loan posts its own note ("LN-2026-0007 instalment 1/1 - ...") and
        # the row's loan badge already says all of that. Kept only when a human
        # has written something the badge does not carry.
        note = entry.note or ''
        if loan and note.startswith(loan['ref']):
            note = ''
        # `split_months` is a PositiveIntegerField, so 0 is storable. An entry
        # that expands to nothing would silently vanish from the ledger while
        # still being an entry on record; one month is the only reading of a
        # zero split that keeps the account honest.
        for i in range(max(1, entry.split_months)):
            amount = float(entry.amount_at(start + i))
            by_month[start + i].append({
                'kind': 'entry',
                'entry_id': entry.id,
                'category': entry.category,
                'loan': loan,
                'ref': 'DE-%05d' % entry.id,
                'date': entry.created_at.strftime('%d %b %Y'),
                'date_sort': entry.created_at.strftime('%Y-%m-%d'),
                'particular': label,
                'note': note,
                'instalment': i + 1,
                'split_months': max(1, entry.split_months),
                'entry_type': 'deduction' if is_ded else 'addition',
                'currency': entry.currency,
                'addition': 0.0 if is_ded else amount,
                'deduction': amount if is_ded else 0.0,
            })
    for rows in by_month.values():
        rows.sort(key=lambda r: (r['date_sort'], r['entry_id']))
    return by_month


def _build_months(by_month, applied, currency, selected_idx=None, pending_loans=None,
                  carryovers=None):
    """Walk an employee's months once, settling each against payroll.

    The single place the ledger's arithmetic lives: `employee_ledger()` and
    `ledger_index()` both come through here, so a list row and the account it
    opens cannot disagree.
    """
    months = []
    balance = 0.0          # what the previous month handed on
    prev_label = ''
    prev_note = ''

    # Loan instalments scheduled but not posted to payroll, by the month they
    # fall due. Kept in their own bucket, never merged into `by_month`: they
    # must be visible without being counted.
    pending_by_month = defaultdict(list)
    for info in (pending_loans or []):
        pending_by_month[_idx(info['year'], info['month'])].append(info)

    carryovers = carryovers or {}
    if not by_month and not pending_by_month and not carryovers:
        return months

    start_idx = min(list(by_month) + list(pending_by_month) + list(carryovers))
    # The walk runs past the last instalment while payroll is still working a
    # balance down: an employee can stop accruing entries in June and have
    # July's and August's pay chip away at what June left behind.
    #
    # It also runs to the present month regardless of what is on record. An
    # outstanding balance is live money, and ending the walk at the last thing
    # that happened went dark on it — an account whose last entry was June, and
    # whose one later carryover row was then deleted, ended at June with 1,488
    # still to come off the employee's pay and no month left to show it in. The
    # months an open balance survives are part of its history, whether or not
    # payroll has got round to them. Trailing months that turn out to hold
    # nothing are dropped again after the walk, so an account that settled long
    # ago still ends where it settled.
    now = timezone.localdate()
    end_idx = max(list(by_month) + list(pending_by_month) + list(carryovers)
                  + [i for i in applied if i >= start_idx]
                  + [_idx(now.year, now.month)])

    for idx in range(start_idx, end_idx + 1):
        rows = by_month.get(idx, [])
        pending = pending_by_month.get(idx, [])
        carryover = carryovers.get(idx)
        if carryover:
            # `applied_amount` records that the carryover was fed into the next
            # month's CALCULATION, which the retired Carryovers tab labelled
            # "fully recovered". In this ledger that word means the pay actually
            # took it, so a carryover applied to a month payroll has not paid is
            # re-labelled rather than allowed to overstate itself.
            dest_idx = _idx(int(carryover['to_year']), int(carryover['to_month']))
            if carryover['status'] == 'cleared' and dest_idx not in applied:
                carryover = dict(carryover, status='applied',
                                 status_label='Charged to %s, not yet paid' % carryover['to_short'])
            elif carryover['status'] == 'partial' and dest_idx not in applied:
                carryover = dict(carryover, status='applied',
                                 status_label='Part-charged to %s, not yet paid' % carryover['to_short'])
        run = applied.get(idx)
        is_paid = run is not None
        # Every month in the span is rendered, quiet ones included. An earlier
        # version skipped a month with no entries of its own unless payroll had
        # paid it, on the grounds that it only restated the balance under a new
        # heading. That reasoning ignored what the gap looked like: a June
        # footer reading "carried to Jul 2026" followed by a September heading,
        # with the two months the money passed through nowhere on the page and
        # no way to tell an unrun payroll from a lost record. A continuous run
        # of months is what makes this a statement rather than a list, and a
        # month that carries a balance forward untouched is itself the answer
        # to where the money went.
        year, month = _ym(idx)
        opening = balance
        lines = []
        if abs(opening) >= 0.005:
            lines.append({
                'kind': 'brought_forward',
                'entry_id': None,
                'ref': '',
                'date': '',
                'particular': 'Balance brought forward',
                'note': prev_note,
                'instalment': 0,
                'split_months': 1,
                'entry_type': 'addition' if opening > 0 else 'deduction',
                'currency': currency,
                'addition': opening if opening > 0 else 0.0,
                'deduction': -opening if opening < 0 else 0.0,
                'balance': round(opening, 2),
            })
        running = round(opening, 2)
        for row in rows:
            running = round(running + row['addition'] - row['deduction'], 2)
            line = dict(row)
            line['balance'] = running
            lines.append(line)
        total_add = round(sum(l['addition'] for l in lines), 2)
        total_ded = round(sum(l['deduction'] for l in lines), 2)
        # Closing is the difference of the two footer figures — including the
        # brought-forward line, which is why that is a real ledger line and not
        # a caption. It equals the last row's running balance.
        closing = round(total_add - total_ded, 2)
        # ---- What was applied, and what carries ------------------------
        # Three figures, in the order they constrain each other:
        #   demanded  — this month's footer: anything brought in, plus its own
        #               instalments. What the account asked of the pay.
        #   charged   — what payroll actually put on the payslip, from the
        #               locked snapshot. Usually the same; lower when an entry
        #               was raised after the month was paid, since the snapshot
        #               is immutable and that entry was never in that payroll.
        #   shortfall — of what it charged, what the pay could not cover.
        #               Payroll books this as a carryover and applies it itself
        #               the following month.
        # Hence: recovered = charged − shortfall, and everything else carries.
        short = 0.0
        charged_ded = total_ded
        unbilled = 0.0
        if is_paid:
            short = round(run.get('carryover_out') or 0.0, 2)
            _snap_ded = run.get('applied_deduction')
            # Capped at what this account demanded: payroll's total also covers
            # deductions this ledger doesn't hold (auto-computed late and leave
            # time), and those are not this account's to call recovered.
            charged_ded = (total_ded if _snap_ded is None
                           else min(round(_snap_ded, 2), total_ded))
            unbilled = round(total_ded - charged_ded, 2)
            short = min(short, charged_ded)
            _snap_add = run.get('applied_addition')
            paid_addition = (total_add if _snap_add is None
                             else min(round(_snap_add, 2), total_add))
            recovered_deduction = round(charged_ded - short, 2)
            carried_deduction = round(total_ded - recovered_deduction, 2)
        else:
            # Payroll has not run this month for this employee. Nothing was
            # applied, whatever a carryover row may say — payroll books one
            # whenever it computes a negative month, paid or not.
            paid_addition = 0.0
            recovered_deduction = 0.0
            carried_deduction = total_ded
        # Both sides carry, and both carry GROSS. An addition the pay never
        # made is owed to the employee exactly as an unrecovered deduction is
        # owed by them — carrying only the deduction side (which an earlier
        # version did) silently dropped money owed to people whose account was
        # in credit. Gross rather than net so that `applied + carried` restores
        # each column of the month's own footer.
        carried_addition = round(total_add - paid_addition, 2)
        carry_out = round(carried_addition - carried_deduction, 2) + 0.0
        label = '%s %d' % (MONTH_NAMES[month], year)
        months.append({
            'year': year,
            'month': month,
            'label': label,
            'short_label': '%s %d' % (MONTH_ABBR[month], year),
            'is_selected': idx == selected_idx,
            'is_paid': is_paid,
            'paid_on': (run['paid_on'].strftime('%d %b %Y')
                        if is_paid and run.get('paid_on') else ''),
            'opening': round(opening, 2),
            'rows': lines,
            'entry_rows': len(rows),
            # Shown under the month's transactions, excluded from every figure
            # above and below them.
            'pending_loans': pending,
            # Payroll's own carryover for this month, if it booked one. Shown,
            # never added: `carried_deduction` above is this account's figure,
            # and where the two agree the carryover only contributes its status
            # and its waive control to that line rather than a second one.
            'carryover': carryover,
            'carryover_matches': bool(
                carryover and abs(carryover['amount'] - carried_deduction) < 0.011
            ),
            'total_addition': total_add,
            'total_deduction': total_ded,
            'closing': closing,
            'carry_out': carry_out,
            # The month-end breakdown, in the two columns it belongs to.
            'paid_addition': round(paid_addition, 2),
            'recovered_deduction': recovered_deduction,
            'carried_deduction': round(carried_deduction, 2),
            'carried_addition': carried_addition,
            'payroll_shortfall': short,
            # Demanded but never charged to that payroll — an entry raised
            # after the month was marked paid. Called out separately: it is a
            # different problem from a shortfall, and the fix is different too.
            'unbilled': unbilled,
            'fully_recovered': bool(is_paid and total_ded and not carried_deduction),
        })
        balance = carry_out
        prev_label = label
        # Why the balance moved, carried on the next month's opening line. The
        # two reasons are not interchangeable: one is money payroll tried to
        # take and could not, the other is money payroll has not looked at yet.
        prev_note = ('from %s · not recovered from that pay' % label if is_paid
                     else 'from %s · payroll not marked paid' % label)

    # Trailing months holding nothing at all — no instalment, no balance
    # brought in, no carryover — exist only because the walk runs to the
    # present. An account settled in March should close in March, not trail
    # blank headings to today. Interior quiet months are kept: those are what
    # make the run continuous, and a gap in the middle is the thing this
    # ledger cannot afford. A month with no rows has no balance either — an
    # open one would have put a brought-forward line in it — so trimming here
    # cannot drop money.
    while months and not (months[-1]['rows'] or months[-1]['pending_loans']
                          or months[-1]['carryover']):
        months.pop()
    return months


def _open_carryover(cos):
    """What payroll still has to recover, from the head of the carryover chain.

    A carryover re-books itself every month it is not recovered, so the chain
    is the same money moving, not new money each time. Only the most recent row
    counts, and a waived one counts for nothing.
    """
    if not cos:
        return 0.0
    head = cos[max(cos)]
    return 0.0 if head['is_skipped'] else head['remaining']


def employee_ledger(emp_type, emp_id, selected_year=None, selected_month=None):
    """Full month-by-month ledger for one employee.

    Returns None when the employee doesn't exist. `selected_year`/`month` only
    flag which month block the dashboard is currently sitting on — they do not
    limit the ledger, which always covers the employee's entire history.
    """
    person = resolve_person(emp_type, emp_id)
    if person is None:
        return None

    entries = list(
        DeductionEntry.objects
        .filter(**_entry_scope(emp_type, emp_id))
        .order_by('created_at', 'id')
    )
    category_names = {c: n for c, n, _t in deduction_type_meta()}
    loans = loan_context(emp_type, emp_id)
    by_month = _instalments(entries, category_names, loans['by_entry'])

    key = (emp_type, emp_id)
    currency = getattr(person, 'currency', None) or 'AED'
    selected_idx = (_idx(selected_year, selected_month)
                    if selected_year and selected_month else None)
    cos = carryover_map({key}).get(key, {})
    months = _build_months(
        by_month,
        payroll_applied_map({key}).get(key, {}),
        currency,
        selected_idx,
        loans['pending'],
        cos,
    )

    return {
        'employee': {
            'id': person.id,
            'type': emp_type,
            'name': person.name,
            'currency': currency,
            'identifier': getattr(person, 'person_id', None) or getattr(person, 'extension_id', '') or '',
            'tcr_id': getattr(person, 'tcr_id', '') or '',
            'department': getattr(person, 'department', '') or '',
            'designation': getattr(person, 'designation', '') or '',
            'is_active': bool(getattr(person, 'is_active', True)),
        },
        'months': months,
        'month_count': len(months),
        'entry_count': len(entries),
        'instalment_count': sum(len(v) for v in by_month.values()),
        # Grand totals count instalments only. The months' own footers include
        # their brought-forward line — that is what makes each footer equal its
        # closing balance — so summing those footers would count a carried
        # balance again in every month it survived.
        'total_addition': round(sum(r['addition'] for m in months
                                    for r in m['rows'] if r['kind'] == 'entry'), 2),
        'total_deduction': round(sum(r['deduction'] for m in months
                                     for r in m['rows'] if r['kind'] == 'entry'), 2),
        # How each column splits: what the pay actually made, and what is still
        # to come. `applied_* + open_* == total_*` for both columns by
        # construction, which is what makes the grand-total block a real
        # breakdown rather than three figures sitting next to each other.
        'applied_addition': round(sum(m['paid_addition'] for m in months), 2),
        'applied_deduction': round(sum(m['recovered_deduction'] for m in months), 2),
        # The carry-out of the last month: everything payroll has not applied.
        'outstanding': months[-1]['carry_out'] if months else 0.0,
        'unpaid_months': sum(1 for m in months if not m['is_paid']),
        'first_month': months[0]['short_label'] if months else '',
        'last_month': months[-1]['short_label'] if months else '',
        'loan_count': len({i['ref'] for i in loans['by_entry'].values()}
                          | {i['ref'] for i in loans['pending']}),
        'loan_pending': len(loans['pending']),
        # Payroll carryover still to come off the pay, netted over the chain:
        # each month's carryover supersedes the one before it, so only the most
        # recent open row is money still owed — summing the chain would count
        # the same shortfall once per month it survived.
        'carryover_open': _open_carryover(cos),
    }


def ledger_index(selected_year=None, selected_month=None):
    """One summary row per employee who has any deduction/addition on record.

    Every figure comes from the same month walk `employee_ledger()` uses, so a
    list row and the ledger it opens can never disagree by a rounding cent.
    """
    category_names = {c: n for c, n, _t in deduction_type_meta()}
    selected_idx = (_idx(selected_year, selected_month)
                    if selected_year and selected_month else None)

    entries_by_person = defaultdict(list)
    people = {}
    for entry in (DeductionEntry.objects
                  .select_related('employee', 'remote_employee')
                  .order_by('created_at', 'id')):
        person = entry.employee or entry.remote_employee
        if person is None:
            continue
        key = ('inhouse' if entry.employee_id else 'remote', person.id)
        entries_by_person[key].append(entry)
        people[key] = person

    # Employees with a payroll carryover but no entry of their own would
    # otherwise be missing from this list entirely — and a carryover is money
    # coming off their pay. They belong here even with nothing else on record.
    carryovers_all = carryover_map()
    for key in carryovers_all:
        if key in entries_by_person:
            continue
        person = resolve_person(*key)
        if person is None:
            continue
        entries_by_person[key] = []
        people[key] = person

    keys = set(entries_by_person)
    applied_all = payroll_applied_map(keys)
    loans_all = loan_context_map(keys)

    out = []
    for key, entries in entries_by_person.items():
        emp_type, emp_id = key
        person = people[key]
        currency = getattr(person, 'currency', None) or 'AED'
        loans = loans_all.get(key) or {'by_entry': {}, 'pending': []}
        cos = carryovers_all.get(key, {})
        by_month = _instalments(entries, category_names, loans['by_entry'])
        months = _build_months(by_month, applied_all.get(key, {}),
                               currency, selected_idx, loans['pending'], cos)
        sel = next((m for m in months if m['is_selected']), None)
        cats = sorted({category_names.get(e.category) or e.get_category_display()
                       for e in entries})
        row = {
            'employee': person,
            'employee_type': emp_type,
            'employee_id': emp_id,
            'name': person.name,
            'currency': currency,
            'is_active': bool(getattr(person, 'is_active', True)),
            'entry_count': len(entries),
            'instalment_count': sum(len(v) for v in by_month.values()),
            'total_addition': round(sum(r['addition'] for m in months
                                        for r in m['rows'] if r['kind'] == 'entry'), 2),
            'total_deduction': round(sum(r['deduction'] for m in months
                                         for r in m['rows'] if r['kind'] == 'entry'), 2),
            'applied_addition': round(sum(m['paid_addition'] for m in months), 2),
            'applied_deduction': round(sum(m['recovered_deduction'] for m in months), 2),
            'outstanding': months[-1]['carry_out'] if months else 0.0,
            'unpaid_months': sum(1 for m in months if not m['is_paid']),
            'month_count': len(months),
            'first_month': months[0]['short_label'] if months else '',
            'last_month': months[-1]['short_label'] if months else '',
            'month_span': len(months),
            'categories': cats,
            'last_raised_display': (max(e.created_at for e in entries).strftime('%d %b %Y')
                                    if entries else ''),
            'carryover_open': _open_carryover(cos),
            'loan_count': len({i['ref'] for i in loans['by_entry'].values()}
                              | {i['ref'] for i in loans['pending']}),
            # A loan instalment scheduled but never posted to payroll — money
            # on the books that this account would otherwise never show.
            'loan_pending': len(loans['pending']),
        }
        # The selected month's own movement — its instalments only, NOT its
        # brought-forward line. This is what payroll applies in that month, and
        # it feeds the dashboard's month strip; counting a balance carried in
        # from an earlier month here would inflate the strip by money payroll
        # is not taking this month.
        _sel_rows = [r for r in sel['rows'] if r['kind'] == 'entry'] if sel else []
        row['month_addition'] = round(sum(r['addition'] for r in _sel_rows), 2)
        row['month_deduction'] = round(sum(r['deduction'] for r in _sel_rows), 2)
        row['month_net'] = round(row['month_addition'] - row['month_deduction'], 2)
        row['month_is_paid'] = bool(sel and sel['is_paid'])
        row['is_active_this_month'] = bool(sel and sel['entry_rows'])
        row['search'] = ' '.join(
            [row['name']] + cats
            + (['carryover'] if row['carryover_open'] else [])).lower()
        out.append(row)

    out.sort(key=lambda r: r['name'].lower())
    return out


def index_totals(rows):
    """Footer figures for the employee list."""
    return {
        'employees': len(rows),
        'entries': sum(r['entry_count'] for r in rows),
        'total_addition': round(sum(r['total_addition'] for r in rows), 2),
        'total_deduction': round(sum(r['total_deduction'] for r in rows), 2),
        'outstanding': round(sum(r['outstanding'] for r in rows), 2),
        'carryover_open': round(sum(r['carryover_open'] for r in rows), 2),
        'month_addition': round(sum(r['month_addition'] for r in rows), 2),
        'month_deduction': round(sum(r['month_deduction'] for r in rows), 2),
        'active_employees': sum(1 for r in rows if r['is_active_this_month']),
    }
