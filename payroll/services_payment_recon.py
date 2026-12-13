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


# Header names seen on UAE bank statement exports, matched after lower-casing
# and dropping punctuation and a currency suffix. Earlier names win, so a
# real reference column is preferred over a free-text description.
REF_HEADERS = ('reference', 'ref', 'ref no', 'reference no', 'reference number',
               'customer reference', 'transaction reference', 'cheque ref no', 'chq ref no',
               'description', 'narration', 'transaction details', 'details',
               'particulars', 'remarks')
AMOUNT_HEADERS = ('amount', 'debit', 'debit amount', 'withdrawal', 'withdrawals',
                  'withdrawal amount', 'dr', 'value', 'transaction amount')
HEADER_SCAN_ROWS = 40   # banks print account details above the table


def _norm_header(h):
    import re
    h = str(h if h is not None else '').strip().lower()
    h = re.sub(r'\((aed|inr|npr|usd)\)|\b(aed|inr|npr|usd)\b', '', h)
    h = re.sub(r'[^a-z0-9 ]+', ' ', h)
    return ' '.join(h.split())


def _pick(low, names):
    for name in names:
        if name in low:
            return low.index(name)
    return None


def _cell_text(v):
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _amount(v):
    if v is None or v == '':
        return None
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return abs(Decimal(str(v)))
    txt = str(v).replace(',', '').replace('AED', '').strip()
    if txt.startswith('(') and txt.endswith(')'):
        txt = txt[1:-1]
    try:
        return abs(Decimal(txt))
    except InvalidOperation:
        return None


def _rows_from_file(file_obj):
    """Every row of the first sheet as a list of cell values, for CSV, .xlsx,
    .xls and the HTML tables some banks save with an .xls name."""
    name = (getattr(file_obj, 'name', '') or '').lower()
    raw = file_obj.read()
    if hasattr(file_obj, 'seek'):
        file_obj.seek(0)
    if isinstance(raw, str):
        raw = raw.encode('utf-8')
    if raw[:2] == b'PK' or name.endswith(('.xlsx', '.xlsm')):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        except Exception:
            raise ValueError('That Excel file could not be read. Save it again as .xlsx or CSV.')
        ws = wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        return rows
    if raw[:8] == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
        import xlrd
        try:
            book = xlrd.open_workbook(file_contents=raw)
        except Exception:
            raise ValueError('That Excel file could not be read. Save it again as .xlsx or CSV.')
        sh = book.sheet_by_index(0)
        return [sh.row_values(i) for i in range(sh.nrows)]
    text = raw.decode('utf-8-sig', errors='replace')
    if '<table' in text[:5000].lower() or '<html' in text[:500].lower():
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(text, 'html.parser')
        return [[c.get_text(' ', strip=True) for c in tr.find_all(['td', 'th'])]
                for tr in soup.find_all('tr')]
    if name.endswith(('.xls', '.xlsx')):
        raise ValueError('That Excel file could not be read. Save it again as .xlsx or CSV.')
    return list(csv.reader(io.StringIO(text)))


def parse_statement(file_obj):
    """[(reference, amount)] from a bank statement in CSV or Excel (.xlsx,
    .xls) with a reference column and an amount column. Header names are
    matched loosely (see REF_HEADERS / AMOUNT_HEADERS), and the header row
    may sit below the bank's account details."""
    rows = _rows_from_file(file_obj)
    header = None
    out = []
    for n, row in enumerate(rows):
        cells = list(row or [])
        if not any(_cell_text(c) for c in cells):
            continue
        if header is None:
            low = [_norm_header(c) for c in cells]
            ref_i, amt_i = _pick(low, REF_HEADERS), _pick(low, AMOUNT_HEADERS)
            if ref_i is not None and amt_i is not None:
                header = (ref_i, amt_i)
            elif n >= HEADER_SCAN_ROWS:
                break
            continue
        try:
            ref, amt = _cell_text(cells[header[0]]), _amount(cells[header[1]])
        except IndexError:
            continue
        if amt is None or not ref:
            continue
        out.append((ref, amt))
    if header is None:
        if not any(any(_cell_text(c) for c in (r or [])) for r in rows):
            raise ValueError('The statement file is empty.')
        raise ValueError('The statement needs a reference column (Reference, Description or '
                         'Narration) and an amount column (Amount, Debit or Withdrawal).')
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


def save_statement_lines(year, month, lines, statement, user, upload=None):
    """Keep every statement line with the result its reference got
    (bhoopal, 13 Dec 2026). `lines` are parse_statement()'s (ref, amount)
    pairs in file order; `statement` is match_statement()'s result."""
    from django.utils import timezone
    from .models import BankStatementLine
    by_ref = {s['ref']: s for s in statement}
    now = timezone.now()
    who = getattr(user, 'username', None) or str(user)
    rows = [BankStatementLine(
        upload=upload, year=year, month=month, line_no=n, reference=str(ref)[:200], amount=amt,
        result=by_ref[ref]['status'], app_amount=by_ref[ref]['app'], checked_by=who, checked_at=now)
        for n, (ref, amt) in enumerate(lines, start=1)]
    BankStatementLine.objects.bulk_create(rows)
    return rows


def saved_checks(year, month):
    """Statement checks kept for a month, newest first: one entry per check
    with its lines."""
    from .models import BankStatementLine
    checks = {}
    for line in (BankStatementLine.objects.filter(year=year, month=month)
                 .select_related('upload').order_by('-checked_at', 'upload_id', 'line_no')):
        key = (line.upload_id, line.checked_at, line.checked_by)
        c = checks.setdefault(key, {'checked_at': line.checked_at, 'checked_by': line.checked_by,
                                    'file_name': line.upload.file_name if line.upload else '',
                                    'lines': [], 'not_matched': 0})
        c['lines'].append(line)
        if line.result != 'Matched':
            c['not_matched'] += 1
    return list(checks.values())
