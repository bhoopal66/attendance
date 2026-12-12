"""Payment evidence and reconciliation (phase 5, 12 Dec 2026).

For one month: every recorded payment with its evidence, the exceptions an
auditor would ask about, totals per bank/WPS reference, and (optionally) a
bank statement matched against those totals."""
import csv
import io
from collections import defaultdict
from decimal import Decimal, InvalidOperation

BANK_METHODS = {'wps', 'bank_transfer'}
TOL = Decimal('0.01')


def _refs(rec):
    return [r.strip() for r in (rec.payment_reference or '').split(';') if r.strip()]


def _bank_amount(rec):
    """The part of this payment that went through the bank (WPS / transfer)."""
    if rec.payment_splits:
        total = Decimal('0')
        for sp in rec.payment_splits:
            if sp.get('method') in BANK_METHODS:
                try:
                    total += Decimal(str(sp.get('amount') or 0))
                except InvalidOperation:
                    pass
        return total
    return rec.effective_amount_paid if rec.payment_method in BANK_METHODS else Decimal('0')


def month_payments(year, month):
    from .models import PaidSalaryRecord, PayrollRun
    run = PayrollRun.objects.filter(year=year, month=month).first()
    sealed = (run.sealed_figures or {}) if (run and run.sealed_at) else None
    rows, by_ref = [], defaultdict(lambda: {'amount': Decimal('0'), 'people': 0})
    counts = defaultdict(int)
    for rec in (PaidSalaryRecord.objects.filter(year=year, month=month)
                .select_related('employee', 'remote_employee').order_by('id')):
        person = rec.employee or rec.remote_employee
        key = f"{'inhouse' if rec.employee_id else 'remote'}:{person.pk if person else ''}"
        flags = []
        refs = _refs(rec)
        bank_amt = _bank_amount(rec)
        if bank_amt > 0 and not refs:
            flags.append('No bank/WPS reference')
        if rec.effective_amount_paid - rec.final_salary > TOL:
            flags.append('Paid more than the salary')
        if sealed is not None:
            approved = sealed.get(key)
            if approved is None:
                flags.append('Not in the approved figures')
            elif abs(Decimal(str(approved)) - rec.final_salary) > TOL:
                flags.append(f'Salary {rec.final_salary} differs from approved {approved}')
        if rec.payment_state == rec.STATE_QUERIED:
            flags.append('HR query open')
        elif rec.payment_state == rec.STATE_RECORDED:
            flags.append('Awaiting HR confirmation')
        if rec.paid_by and rec.confirmed_by and rec.paid_by == rec.confirmed_by:
            flags.append('Recorded and confirmed by the same user')
        counts[rec.payment_state] += 1
        if refs and bank_amt > 0:
            # A payment with several references (further payments) is booked
            # against its first; the statement check works on totals per ref.
            by_ref[refs[0]]['amount'] += bank_amt
            by_ref[refs[0]]['people'] += 1
        rows.append({'rec': rec, 'person': person, 'refs': refs, 'bank_amount': bank_amt,
                     'approved': (sealed or {}).get(key), 'flags': flags})
    return {
        'run': run, 'sealed': sealed is not None, 'rows': rows,
        'refs': sorted(({'ref': k, **v} for k, v in by_ref.items()), key=lambda r: r['ref']),
        'totals': {
            'final': sum((r['rec'].final_salary for r in rows), Decimal('0')),
            'paid': sum((r['rec'].effective_amount_paid for r in rows), Decimal('0')),
            'bank': sum((r['bank_amount'] for r in rows), Decimal('0')),
            'flagged': sum(1 for r in rows if r['flags']),
        },
        'states': dict(counts),
    }


def parse_statement(file_obj):
    """[(reference, amount)] from a CSV with 'reference' and 'amount' columns
    (header names matched loosely: ref/reference/description, amount/debit)."""
    raw = file_obj.read()
    text = raw.decode('utf-8-sig', errors='replace') if isinstance(raw, bytes) else raw
    reader = csv.reader(io.StringIO(text))
    header = None
    out = []
    for row in reader:
        if not any(c.strip() for c in row):
            continue
        if header is None:
            low = [c.strip().lower() for c in row]
            ref_i = next((i for i, h in enumerate(low) if h in ('reference', 'ref', 'description', 'narration')), None)
            amt_i = next((i for i, h in enumerate(low) if h in ('amount', 'debit', 'value')), None)
            if ref_i is None or amt_i is None:
                raise ValueError('The statement needs a "reference" column and an "amount" column.')
            header = (ref_i, amt_i)
            continue
        try:
            amt = abs(Decimal(row[header[1]].replace(',', '').strip()))
        except (InvalidOperation, IndexError):
            continue
        out.append((row[header[0]].strip(), amt))
    if header is None:
        raise ValueError('The statement file is empty.')
    return out


def match_statement(app_refs, lines):
    """Compare app totals per reference with statement lines (summed per ref)."""
    stmt = defaultdict(Decimal)
    for ref, amt in lines:
        stmt[ref] += amt
    app = {r['ref']: r['amount'] for r in app_refs}
    result = []
    for ref in sorted(set(app) | set(stmt)):
        a, b = app.get(ref), stmt.get(ref)
        if a is None:
            status = 'Only on the statement'
        elif b is None:
            status = 'Not on the statement'
        elif abs(a - b) > TOL:
            status = 'Amounts differ'
        else:
            status = 'Matched'
        result.append({'ref': ref, 'app': a, 'statement': b, 'status': status})
    return result
