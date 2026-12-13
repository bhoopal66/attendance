"""Commission engine (bhoopal, 13 Dec 2026).

Commission is worked out apart from payroll, in three steps:

1. Cases. Each approved or funded case comes from the Submission Tracker
   (`import_from_tracker`), or from a file while the tracker's address is
   not known (`upload_cases`). Accounts imports; every import (file or
   tracker) is a batch whose cases count, and whose changes to counted
   cases apply, only once an approver other than the importer accepts it.

2. Rules, on the Business Rules page. A bank payout rate per bank and
   product, from a payroll month on: account opening pays a fixed amount
   per case, a loan pays a % of the disbursed amount. The target rules
   (TargetPlan, CommissionTierSettings) and contests stay where they were
   and are shown on the same page. Accounts proposes a rule; it applies
   only once an admin with the Approvals section or a super admin, who is
   not its maker, approves it. Every step is audited.

3. Statements. `prepare_month` prices every case in each person's pay
   period and writes one CommissionStatement per person: Accounts prepares,
   HR checks, Management (a super admin) approves, nobody signs two steps.
   Payroll's existing Commission columns use the approved figure
   (`approved_commission`); with no approved statement, today's
   count-based calculation stands, so nothing moves until a statement is
   approved.

How a case is priced
--------------------
- A case belongs to the payroll month whose pay period holds its date: the
  approval date, or the funding date when its bank's rate says "pay when
  funded" (a loan not yet funded waits).
- Remote target-based staff (Method 2, foreign currency): reaching the
  target buys the full salary, so only the cases above the target are paid,
  at their bank's rate (bhoopal, 13 Dec 2026). Cases are lined up bank A
  to Z, as today's tier counts them; the last ones are above target.
  Target not met: nothing. Other salaried staff get none (as today).
- Other foreign-currency staff keep today's tier: the first `threshold`
  cases at the bank's rate, the rest at the flat overflow rate.
- AED staff: every case at its bank's rate.
- Loans pay `percent` of the disbursed AED amount, converted at the month's
  exchange rate for non-AED staff.
- In-house Admin and fixed-salary staff are paid the pay-terms share of
  it (switch, start/stop month, percentage; from
  FIXED_SALARY_COMMISSION_FROM), the same rule payroll uses.

Anything that can't be priced (no rate, no amount for the currency, no
exchange rate) is listed on the statement as a warning and priced at 0,
never guessed.
"""
import csv
import datetime
import hashlib
import io
import json
import logging
import urllib.parse
import urllib.request
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from attendance.audit import log_audit
from attendance.models import AuditLog, Employee, RemoteEmployee, UploadRecord

from . import services_run_workflow as wf
from .models import (Bank, BankSubmission, CaseUpload, CommissionCase, CommissionStatement, Contest,
                     ContestAward, ExchangeRate, PayoutRate, TargetPlan)

logger = logging.getLogger('payroll')

CENT = Decimal('0.01')
CURRENCIES = ('AED', 'INR', 'NPR')


class CommissionError(Exception):
    """A refusal to show the user as it is."""


def _d(v):
    return Decimal(str(v)).quantize(CENT, ROUND_HALF_UP)


def _fk(person):
    return {'employee': person} if isinstance(person, Employee) else {'remote_employee': person}


def _ym_le(y, m):
    return Q(effective_year__lt=y) | Q(effective_year=y, effective_month__lte=m)


# ── Rule approval ────────────────────────────────────────────────────────────

def stamp(obj, step, actor, note=''):
    """Add one step (who, when) to a record's history. The caller saves,
    with 'history' among the fields."""
    actor = actor if isinstance(actor, str) else actor.get_username()
    # Start from the stored trail, so a stale copy never drops a step.
    stored = (type(obj).objects.filter(pk=obj.pk).values_list('history', flat=True).first()
              if obj.pk else None)
    obj.history = list(stored if stored is not None else (obj.history or [])) + [{
        'step': step, 'by': actor, 'at': timezone.now().isoformat(), 'note': (note or '')[:255]}]


def can_approve_rules(user):
    from attendance.views.utils import can_approve
    return can_approve(user)


def maker_refusal(user):
    """Rules are proposed by Accounts (or a super admin)."""
    if not wf.has_role(user, wf.ROLE_ACCOUNTS):
        return 'Business rules are proposed by Accounts (or a super admin).'
    return None


def rule_refusal(user, row):
    if not can_approve_rules(user):
        return 'Business rules are approved by an admin with the Approvals section or a super admin.'
    if row.created_by and row.created_by == user.get_username():
        return 'You set this rule, so someone else must approve it.'
    if row.status != row.STATUS_PENDING:
        return 'This rule is not waiting for approval.'
    return None


def _decide(row, user, approve, note=''):
    refusal = rule_refusal(user, row)
    if refusal:
        raise CommissionError(refusal)
    if not approve and not (note or '').strip():
        raise CommissionError('Give a reason for rejecting it.')
    row.status = row.STATUS_APPROVED if approve else row.STATUS_REJECTED
    row.decided_by = user.get_username()
    row.decided_at = timezone.now()
    row.decision_note = (note or '')[:255]
    stamp(row, 'Approved' if approve else 'Rejected', user, note)
    row.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_note', 'history'])
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, row,
              changes={'status': ['pending', row.status]},
              note=f"Business rule {'approved' if approve else 'rejected'}: {row}"[:255])
    return row


def decide_rate(rate, user, approve, note=''):
    row = _decide(rate, user, approve, note)
    if approve and rate.product == PayoutRate.PRODUCT_ACCOUNT:
        today = timezone.localdate()
        sync_bank_charges(today.year, today.month, user.get_username())
    return row


def sync_bank_charges(year, month, actor='system'):
    """Bank rates per account opening are entered on Business Rules >
    Payout rates only (bhoopal, 13 Dec 2026: one place per input). The
    Banks page's per-account charges, which payroll still reads for a month
    with no approved commission statement, are copied from the account
    opening rate in force for (year, month). Called when a rate is approved
    and nightly by run_checks, so a rate dated ahead takes over when its
    month comes. Returns the banks changed."""
    changed = []
    for (bank_id, product), rate in current_rates(year, month).items():
        if product != PayoutRate.PRODUCT_ACCOUNT:
            continue
        bank = rate.bank
        want = {'per_account_charge': rate.amount_aed if rate.amount_aed is not None else Decimal('0'),
                'inr_per_account_charge': rate.amount_inr,
                'npr_per_account_charge': rate.amount_npr}
        diff = {f: [str(getattr(bank, f)) if getattr(bank, f) is not None else None,
                    str(v) if v is not None else None]
                for f, v in want.items() if getattr(bank, f) != v}
        if not diff:
            continue
        for f, v in want.items():
            setattr(bank, f, v)
        bank.save(update_fields=list(want))
        log_audit(actor, AuditLog.ACTION_UPDATE, bank, changes=diff,
                  note=f'Bank rates copied from the approved payout rate from '
                       f'{rate.effective_month:02d}/{rate.effective_year}'[:255])
        changed.append(bank)
    return changed


def decide_target_plan(plan, user, approve, note=''):
    """Approve or reject a waiting target plan. Approving replaces the
    plan approved for the same month (kept, marked superseded)."""
    from .models import TargetPlan
    from .services_contests import month_closed
    if approve and month_closed(plan.effective_year, plan.effective_month):
        raise CommissionError('That payroll month is already approved or frozen; '
                              'the target must start from an open month.')
    with transaction.atomic():
        if approve and rule_refusal(user, plan) is None:
            for old in TargetPlan.objects.filter(
                    effective_year=plan.effective_year, effective_month=plan.effective_month,
                    status=TargetPlan.STATUS_APPROVED):
                old.status = TargetPlan.STATUS_SUPERSEDED
                stamp(old, 'Superseded', user, f'Replaced by the plan proposed by {plan.created_by}')
                old.save(update_fields=['status', 'history'])
        return _decide(plan, user, approve, note)


def add_rate(user, *, bank, product, pay_on, year, month, amounts=None, percent=None, reason=''):
    """A new payout rate, held until an approver other than its maker
    approves it (maker-checker, bhoopal 13 Dec 2026)."""
    from .services_contests import month_closed
    if maker_refusal(user):
        raise CommissionError(maker_refusal(user))
    if month_closed(year, month):
        raise CommissionError(f'{month:02d}/{year} payroll is already approved or frozen. '
                              'Start the new rate from the next open month.')
    if not (reason or '').strip():
        raise CommissionError('Give a reason for the rate.')
    amounts = amounts or {}
    rate = PayoutRate(
        bank=bank, product=product, pay_on=pay_on,
        effective_year=year, effective_month=month,
        amount_aed=amounts.get('AED'), amount_inr=amounts.get('INR'), amount_npr=amounts.get('NPR'),
        percent=percent, reason=reason[:255], created_by=user.get_username())
    if product == PayoutRate.PRODUCT_LOAN:
        rate.amount_aed = rate.amount_inr = rate.amount_npr = None
    else:
        rate.percent = None
    rate.full_clean()
    stamp(rate, 'Proposed', user, reason)
    rate.save()
    log_audit(user.get_username(), AuditLog.ACTION_CREATE, rate,
              note=f'Payout rate {"set" if rate.status == "approved" else "requested"}: {rate}'[:255])
    return rate


def rate_for(bank_id, product, year, month, _cache=None):
    """The approved payout rate in force for (bank, product) in (year, month)."""
    key = (bank_id, product, year, month)
    if _cache is not None and key in _cache:
        return _cache[key]
    rate = (PayoutRate.objects.filter(bank_id=bank_id, product=product,
                                      status=PayoutRate.STATUS_APPROVED)
            .filter(_ym_le(year, month))
            .order_by('-effective_year', '-effective_month', '-id').first())
    if _cache is not None:
        _cache[key] = rate
    return rate


def current_rates(year, month):
    """{(bank_id, product): rate} in force in (year, month)."""
    out = {}
    for r in (PayoutRate.objects.filter(status=PayoutRate.STATUS_APPROVED).filter(_ym_le(year, month))
              .order_by('effective_year', 'effective_month', 'id')):
        out[(r.bank_id, r.product)] = r
    return out


def fx_rate(currency, year, month):
    if currency == 'AED':
        return Decimal('1')
    r = ExchangeRate.objects.filter(currency=currency, year=year, month=month).first()
    return r.rate if r else None


# ── Cases ────────────────────────────────────────────────────────────────────

CASE_COLUMNS = ('case_id', 'tcr_id', 'agent', 'bank', 'product', 'approved_on', 'funded_on',
                'loan_amount', 'customer')


def _date(v):
    if v in (None, ''):
        return None
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    s = str(v).strip()[:10]
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y'):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f'unreadable date "{v}"')


def _product(v):
    s = str(v or '').strip().lower()
    if s.startswith('loan') or s in ('pl', 'personal loan'):
        return PayoutRate.PRODUCT_LOAN
    if s.startswith('acc') or s in ('casa', 'card', 'credit card', 'cc', ''):
        return PayoutRate.PRODUCT_ACCOUNT
    raise ValueError(f'unknown product "{v}" (use account or loan)')


def _amount(v):
    if v in (None, ''):
        return None
    return Decimal(str(v).replace(',', '').strip())


def normalise_row(row, banks):
    """One tracker / file row -> dict of CommissionCase fields. Raises
    ValueError with a short reason when the row can't be used."""
    from .services_tracker_import import _bank_for, _person_for
    row = {str(k).strip().lower().replace(' ', '_'): v for k, v in row.items()}
    ref = str(row.get('case_id') or row.get('id') or '').strip()
    if not ref:
        raise ValueError('no case id')
    person = _person_for(row)
    if person is None:
        raise ValueError(f'agent "{row.get("tcr_id") or row.get("agent") or "?"}" not found')
    bank = _bank_for(row.get('bank'), banks)
    if bank is None:
        raise ValueError(f'bank "{row.get("bank") or "?"}" not found')
    product = _product(row.get('product'))
    approved_on = _date(row.get('approved_on') or row.get('approved_date'))
    funded_on = _date(row.get('funded_on') or row.get('funded_date') or row.get('disbursed_on'))
    if not approved_on and not funded_on:
        raise ValueError('no approval or funding date')
    loan_amount = _amount(row.get('loan_amount') or row.get('disbursed_amount'))
    if product == PayoutRate.PRODUCT_LOAN and funded_on and not loan_amount:
        raise ValueError('funded loan with no disbursed amount')
    return dict(case_ref=ref[:80], person=person, bank=bank, product=product,
                approved_on=approved_on, funded_on=funded_on, loan_amount=loan_amount,
                customer=str(row.get('customer') or row.get('customer_name') or row.get('company')
                             or row.get('company_name') or '')[:150],
                raw={k: (str(v) if v is not None else None) for k, v in row.items()})


_CASE_FIELDS = ('bank_id', 'product', 'customer', 'approved_on', 'funded_on', 'loan_amount',
                'employee_id', 'remote_employee_id')


def _jsonable(v):
    if isinstance(v, (datetime.date, Decimal)):
        return str(v)
    return v


def _store(fields, source, actor, upload):
    """Create or stage one case in an import batch. A new case belongs to the
    batch and counts once the batch is accepted; a change to a case that
    already counts is staged on the batch and applied on acceptance. A case
    priced in an approved statement is left alone. Returns 'created' /
    'updated' (staged) / 'unchanged' / 'locked'."""
    person = fields.pop('person')
    existing = CommissionCase.objects.filter(case_ref=fields['case_ref']).first()
    values = dict(fields, source=source, **_fk(person))
    if existing:
        if any(l.get('case') == existing.case_ref
               for s in CommissionStatement.objects.filter(
                   status=CommissionStatement.STATUS_APPROVED, **_fk(existing.person))
               for l in s.lines):
            return 'locked'
        if existing.source == CommissionCase.SOURCE_TRACKER and source == CommissionCase.SOURCE_UPLOAD:
            return 'locked'  # a file never overrides the tracker
        new = dict(values, employee_id=getattr(values.get('employee'), 'pk', None),
                   remote_employee_id=getattr(values.get('remote_employee'), 'pk', None),
                   bank_id=values['bank'].pk)
        diff = {k: _jsonable(new.get(k)) for k in _CASE_FIELDS
                if _jsonable(getattr(existing, k)) != _jsonable(new.get(k))}
        if not diff:
            return 'unchanged'
        if not existing.counts:
            # Not counted yet (its own batch is pending or was rejected):
            # move it into this batch with the new values.
            for k, v in values.items():
                setattr(existing, k, v)
            existing.employee = values.get('employee')
            existing.remote_employee = values.get('remote_employee')
            existing.upload, existing.imported_by = upload, actor
            existing.save()
            return 'updated'
        upload.pending_changes = list(upload.pending_changes) + [{
            'case_ref': existing.case_ref, 'fields': diff, 'source': source,
            'before': {k: _jsonable(getattr(existing, k)) for k in diff}}]
        return 'updated'
    CommissionCase.objects.create(imported_by=actor, upload=upload, **values)
    return 'created'


def _apply_staged(upload, actor):
    """Apply a batch's staged changes to cases that already count."""
    applied = 0
    for ch in upload.pending_changes:
        case = CommissionCase.objects.filter(case_ref=ch['case_ref']).first()
        if case is None:
            continue
        if any(l.get('case') == case.case_ref
               for s in CommissionStatement.objects.filter(
                   status=CommissionStatement.STATUS_APPROVED, **_fk(case.person))
               for l in s.lines):
            continue  # priced in an approved statement since: leave it
        f = ch['fields']
        for k in ('approved_on', 'funded_on'):
            if k in f:
                f[k] = _date(f[k]) if f[k] else None
        if 'loan_amount' in f:
            f['loan_amount'] = Decimal(f['loan_amount']) if f['loan_amount'] not in (None, '') else None
        for k, v in f.items():
            setattr(case, k, v)
        case.source = ch.get('source', case.source)
        case.imported_by = actor
        case.save()
        log_audit(actor, AuditLog.ACTION_UPDATE, case,
                  changes={k: [ch['before'].get(k), _jsonable(v)] for k, v in f.items()},
                  note=f'Commission case changed by accepted import {upload.pk}'[:255])
        applied += 1
    return applied


def apply_case_rows(rows, actor, source, upload):
    banks = {b.name.lower(): b for b in Bank.objects.all()}
    stats = {'rows': len(rows), 'created': 0, 'updated': 0, 'unchanged': 0, 'locked': 0,
             'problems': []}
    with transaction.atomic():
        for i, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                stats['problems'].append(f'Row {i}: not a record')
                continue
            try:
                fields = normalise_row(row, banks)
            except (ValueError, ArithmeticError) as e:
                stats['problems'].append(f'Row {i}: {e}')
                continue
            stats[_store(fields, source, actor, upload)] += 1
    return stats


def read_case_file(name, data):
    """Rows from a CSV or Excel file (first sheet, header on the first row)."""
    low = (name or '').lower()
    if low.endswith('.csv'):
        text = data.decode('utf-8-sig', errors='replace')
        return list(csv.DictReader(io.StringIO(text)))
    if low.endswith(('.xlsx', '.xlsm')):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        it = wb.worksheets[0].iter_rows(values_only=True)
        header = [str(h or '').strip() for h in next(it, [])]
        return [dict(zip(header, r)) for r in it if any(c not in (None, '') for c in r)]
    raise CommissionError('Upload a .csv or .xlsx file.')


def upload_cases(user, name, data, source=None):
    """Store a batch of cases (a file, or a tracker import), held until an
    approver other than the importer accepts it."""
    source = source or CommissionCase.SOURCE_UPLOAD
    refusal = import_refusal(user)
    if refusal:
        raise CommissionError(refusal)
    if source == CommissionCase.SOURCE_UPLOAD:
        rows = read_case_file(name, data)
    else:
        from .services_tracker_import import parse
        rows = parse(data)
    if not rows:
        raise CommissionError('The file has no rows.')
    digest = hashlib.sha256(data).hexdigest()
    with transaction.atomic():
        upload = CaseUpload.objects.create(file_name=name[:255], sha256=digest, source=source,
                                           uploaded_by=user.get_username())
        stats = apply_case_rows(rows, user.get_username(), source, upload)
        upload.rows = stats['created'] + stats['updated']
        upload.problems = stats['problems'][:200]
        stamp(upload, 'Imported from the Submission Tracker' if source == CommissionCase.SOURCE_TRACKER
              else 'Uploaded', user, f'{upload.rows} case(s)')
        upload.save()
    _register(name, data, digest, stats, user.get_username())
    log_audit(user.get_username(), AuditLog.ACTION_CREATE, upload,
              note=f'Commission cases imported, waiting for approval: {upload}'[:255])
    return upload, stats


def import_refusal(user):
    """Cases are brought in by Accounts (or a super admin)."""
    if not wf.has_role(user, wf.ROLE_ACCOUNTS):
        return 'Cases are imported by Accounts (or a super admin).'
    return None


def decide_upload(upload, user, accept, note=''):
    if not can_approve_rules(user):
        raise CommissionError('An import is accepted by an admin with the Approvals section or a super admin.')
    if upload.uploaded_by == user.get_username():
        raise CommissionError('You imported these cases, so someone else must accept them.')
    if upload.status != CaseUpload.STATUS_PENDING:
        raise CommissionError('This file is not waiting for approval.')
    if not accept and not (note or '').strip():
        raise CommissionError('Give a reason for rejecting it.')
    upload.status = CaseUpload.STATUS_ACCEPTED if accept else CaseUpload.STATUS_REJECTED
    upload.decided_by = user.get_username()
    upload.decided_at = timezone.now()
    upload.decision_note = (note or '')[:255]
    stamp(upload, 'Accepted' if accept else 'Rejected', user, note)
    with transaction.atomic():
        upload.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_note', 'history'])
        if accept:
            _apply_staged(upload, user.get_username())
            sync_approved_counts(upload, user.get_username())
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, upload,
              changes={'status': ['pending', upload.status]},
              note=f"Case file {'accepted' if accept else 'rejected'}: {upload.file_name}"[:255])
    return upload


def _register(name, data, digest, stats, actor):
    try:
        UploadRecord.objects.create(
            kind=UploadRecord.KIND_TRACKER, status=UploadRecord.STATUS_OK,
            file_name=f'Commission cases: {name}'[:255], file_size=len(data or b''), sha256=digest,
            period='', rows_saved=stats['created'] + stats['updated'],
            note=(f"{stats['created']} new, {stats['updated']} changed, {stats['unchanged']} unchanged, "
                  f"{stats['locked']} kept, {len(stats['problems'])} problems")[:2000],
            uploaded_by=actor)
    except Exception:  # noqa: BLE001
        logger.exception('Case upload register write failed')


def file_upload_allowed():
    """Cases come from the Submission Tracker (bhoopal, 13 Dec 2026); a
    file upload stands in only until the tracker is connected, or when
    COMMISSION_CASE_FILE_UPLOAD=1 forces it on."""
    return bool(getattr(settings, 'COMMISSION_CASE_FILE_UPLOAD', False)) or not tracker_configured()


def tracker_configured():
    return bool(getattr(settings, 'SUBMISSION_TRACKER_URL', '') and
                getattr(settings, 'SUBMISSION_TRACKER_API_KEY', ''))


def fetch_tracker_cases(year, month, timeout=30):
    """Raw response bytes. Expected until bhoopal confirms the real shape:

        GET {URL}/{SUBMISSION_TRACKER_CASES_PATH}?year=2027&month=1
        -> [{"case_id": "C-1001", "tcr_id": "TCR1000224", "bank": "NBF",
             "product": "account" | "loan", "approved_on": "2027-01-05",
             "funded_on": "2027-01-09", "loan_amount": 50000}, ...]
    """
    from .services_tracker_import import TrackerError, TrackerNotConfigured
    if not tracker_configured():
        raise TrackerNotConfigured(
            'The Submission Tracker is not set up: add SUBMISSION_TRACKER_URL and '
            'SUBMISSION_TRACKER_API_KEY to the server .env.')
    base = settings.SUBMISSION_TRACKER_URL.rstrip('/') + '/'
    url = urllib.parse.urljoin(base, settings.SUBMISSION_TRACKER_CASES_PATH.lstrip('/'))
    url += '?' + urllib.parse.urlencode({'year': year, 'month': month})
    req = urllib.request.Request(url, headers={
        'Authorization': f'Bearer {settings.SUBMISSION_TRACKER_API_KEY}',
        'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured URL
            return resp.read()
    except Exception as e:  # noqa: BLE001
        raise TrackerError(f'Could not reach the Submission Tracker: {e}') from e


def import_from_tracker(year, month, user, body=None):
    """Pull the month's cases from the Submission Tracker into a batch that
    waits for an approver, like a file."""
    if body is None:
        body = fetch_tracker_cases(year, month)
    return upload_cases(user, f'Submission Tracker API {year}-{month:02d}', body,
                        source=CommissionCase.SOURCE_TRACKER)


# ── Pricing ──────────────────────────────────────────────────────────────────

def case_date(case, rate, basis=''):
    """The date a case counts on: the funded date for someone paid on
    funding, else the approval date. Set per person on the Pay terms card
    only (bhoopal, 13 Dec 2026: one place per input); blank = approval.
    A payout rate's old "paid on" setting is no longer read. `rate` stays in
    the signature for callers. None = not payable yet."""
    if basis == 'funded':
        return case.funded_on
    return case.approved_on


def price_case(case, rate, currency, fx):
    """(amount in `currency`, note). Amount None = can't be priced."""
    if rate is None:
        return None, f'No approved payout rate for {case.bank.name} {case.get_product_display().lower()}'
    if case.product == PayoutRate.PRODUCT_LOAN:
        if not case.loan_amount:
            return None, 'Loan has no disbursed amount'
        aed = case.loan_amount * rate.percent / Decimal('100')
        if fx is None:
            return None, f'No {currency} exchange rate for the month'
        return _d(aed * fx), f'{rate.percent}% of AED {case.loan_amount:,.2f}'
    amount = rate.amount_for(currency)
    if amount is None:
        return None, f'{case.bank.name} has no {currency} amount for account opening'
    return _d(amount), f'{currency} {amount:,.2f} per account'


def commission_kind(person, year, month):
    """Which of payroll's commission rules applies to this person-month, so
    the statement pays exactly what the payroll row would add to pay:

    admin       in-house Admin: every case, times the pay-terms share (Dec 2026+)
    fixed       fixed-salary Sales: every case, times the share (Dec 2026+; 0 before)
    target      remote salaried foreign-currency (Method 2): only cases above target
    variable    the same staff after 4 missed targets in a row: every case at the
                flat variable rate, no salary (services_target_watch)
    salaried    other salaried attendance staff: no commission (no target model)
    commission  commission-only: every case
    """
    from .views import SALES_PERFORMANCE_V2_START, fixed_salary_commission_applies
    if isinstance(person, Employee) and person.department == 'Admin':
        return 'admin'
    if person.is_fixed_salary:
        return 'fixed'
    if getattr(person, 'payroll_type', 'attendance') == 'attendance' and person.salary:
        if (isinstance(person, RemoteEmployee) and (person.currency or 'AED') != 'AED'
                and (year, month) >= SALES_PERFORMANCE_V2_START):
            from .services_target_watch import on_variable
            if on_variable(person, year, month):
                return 'variable'
            return 'target'
        return 'salaried'
    return 'commission'


def _share(person, kind, year, month):
    """Fraction of the commission paid on the pay terms (PR 14 schedule)."""
    from .views import _commission_share, fixed_salary_commission_applies
    if kind in ('admin', 'fixed'):
        if not fixed_salary_commission_applies(year, month):
            return 1.0 if kind == 'admin' else 0.0
        return float(_commission_share(person, year, month))
    return 1.0


def target_check(person, year, month):
    """(achieved, extra accounts, detail dict) with the same rule payroll's
    Method 2 path uses (services_target_ramp, else the flat tier)."""
    from . import services_target_ramp as ramp
    from .models import BankSubmission
    from .views import _get_tier_settings
    subs = BankSubmission.objects.filter(remote_employee=person, year=year, month=month)
    if ramp.applies(year, month):
        counts = {n: (s, a) for n, s, a in subs.values_list('bank__name', 'submission_count',
                                                            'approved_count')}
        svc, ratio = ramp.service_month_for(person, year, month)
        if svc == 0:
            return False, 0, {'rule': 'Joined after this pay period'}
        res = ramp.evaluate(svc or 3, counts, ratio, ramp.plan_for(year, month))
        return res.achieved, res.extra_accounts, res.as_dict()
    threshold, _rate = _get_tier_settings(person.currency)
    total = sum(subs.values_list('submission_count', flat=True))
    ok = total >= threshold
    return ok, (total - threshold if ok else 0), {
        'rule': f'{threshold} accounts', 'submissions': total, 'achieved': ok}


def compute(person, year, month):
    """Price one person-month. Returns a dict with the statement fields;
    writes nothing. `commission` is what payroll adds to pay."""
    from attendance.services_salary_cycle import get_employee_pay_period
    from .views import _get_tier_settings

    currency = (getattr(person, 'currency', None) or 'AED')
    start, end, _d1, _h = get_employee_pay_period(person, year, month)
    fx = fx_rate(currency, year, month)
    kind = commission_kind(person, year, month)
    from .services_pay_terms import commission_basis
    basis = commission_basis(person, year, month)
    cache = {}
    warnings = []
    priced = []
    # Wide window: a case approved earlier and funded in the period counts.
    window = Q(approved_on__range=(start, end)) | Q(funded_on__range=(start, end))
    cases = (CommissionCase.objects.filter(window, **_fk(person))
             .select_related('bank', 'upload'))
    for case in cases:
        if not case.counts:
            continue
        ref_date = case.approved_on or case.funded_on
        rate = rate_for(case.bank_id, case.product, ref_date.year, ref_date.month, cache)
        d = case_date(case, rate, basis)
        if d is None or not (start <= d <= end):
            continue
        amount, note = price_case(case, rate, currency, fx)
        if amount is None:
            warnings.append(f'{case.case_ref}: {note}')
        priced.append({'case': case.case_ref, 'bank': case.bank.name,
                       'product': case.product, 'date': d.isoformat(),
                       'rate_amount': str(amount) if amount is not None else None,
                       'note': note, 'amount': '0.00', 'paid': False})
    # Bank A to Z, then date: the order today's tier counts accounts in.
    priced.sort(key=lambda l: (l['bank'].lower(), l['date'], l['case']))

    target = None
    if kind == 'target':
        achieved, extra, target = target_check(person, year, month)
        if achieved and extra:
            # Cases above the target are paid at their own bank's rate
            # (bhoopal, 13 Dec 2026); the ones before them buy the salary.
            for line in priced[max(0, len(priced) - extra):]:
                line['paid'] = True
                line['why'] = 'Above target, bank rate'
            if extra > len(priced):
                warnings.append(f'Bank counts show {extra} account(s) above target but only '
                                f'{len(priced)} case(s) are on file; {extra - len(priced)} not paid.')
        for line in priced:
            line.setdefault('why', 'Buys the target (full salary)' if achieved else 'Target not met')
    elif kind == 'variable':
        from .services_target_watch import variable_rate
        vr = variable_rate(currency, year, month)
        if vr is None:
            warnings.append(f'Variable pay: no exchange rate to convert INR 3,000 into {currency}.')
        for line in priced:
            line['paid'] = True
            line['rate_amount'] = str(vr) if vr is not None else None
            line['note'] = f'Variable pay: flat {currency} {vr:,.2f}' if vr is not None else 'No rate'
            line['why'] = '4 missed targets in a row: variable pay per case'
    elif kind == 'salaried':
        for line in priced:
            line['why'] = 'Salaried, no target model: no commission'
    elif currency != 'AED':
        threshold, overflow = _get_tier_settings(currency)
        # The tier counts account openings only; a loan is always its % of
        # the amount disbursed.
        i = -1
        for line in priced:
            line['paid'] = True
            if line['product'] == PayoutRate.PRODUCT_LOAN:
                line['why'] = 'Loan: % of amount disbursed'
                continue
            i += 1
            if i >= threshold:
                line['rate_amount'] = str(_d(overflow))
                line['note'] = f'Above {threshold} accounts: flat {currency} {overflow:,.2f}'
                line['why'] = 'Overflow rate'
            else:
                line['why'] = 'Bank rate'
    else:
        for line in priced:
            line['paid'] = True
            line['why'] = 'Bank rate'

    share = Decimal(str(_share(person, kind, year, month)))
    if share == 0 and any(l['paid'] for l in priced):
        warnings.append('Not eligible for commission this month on their pay terms: nothing paid.')
    elif share != 1:
        warnings.append(f'Pay terms pay {share * 100:.0f}% of the normal commission.')
    total = Decimal('0')
    for line in priced:
        if not line['paid']:
            continue
        if share == 0:
            line['paid'] = False
            line['why'] = 'Not commission-eligible this month'
            continue
        if line['rate_amount'] is None:
            continue
        amt = _d(Decimal(line['rate_amount']) * share)
        line['amount'] = str(amt)
        total += amt
    return {
        'currency': currency, 'period_start': start, 'period_end': end,
        'commission': _d(total), 'cases_counted': len(priced),
        'cases_paid': sum(1 for l in priced if l['paid'] and Decimal(l['amount']) > 0),
        'target': target, 'lines': priced, 'warnings': warnings, 'kind': kind,
    }


# ── Statements: Accounts prepares, HR checks, Management approves ──────────

def _closed(person, year, month):
    from .models import PaidSalaryRecord
    from .services_contests import month_closed
    return month_closed(year, month) or PaidSalaryRecord.objects.filter(
        year=year, month=month, **_fk(person)).exists()


def people_for_month(year, month):
    """Everyone with a counted case near the month, plus anyone who already
    has a statement for it."""
    first = datetime.date(year, month, 1)
    lo, hi = first - datetime.timedelta(days=62), first + datetime.timedelta(days=62)
    near = CommissionCase.objects.filter(Q(approved_on__range=(lo, hi)) | Q(funded_on__range=(lo, hi)))
    ids_in = set(near.exclude(employee=None).values_list('employee_id', flat=True))
    ids_rm = set(near.exclude(remote_employee=None).values_list('remote_employee_id', flat=True))
    st = CommissionStatement.objects.filter(year=year, month=month)
    ids_in |= set(st.exclude(employee=None).values_list('employee_id', flat=True))
    ids_rm |= set(st.exclude(remote_employee=None).values_list('remote_employee_id', flat=True))
    return (list(Employee.objects.filter(pk__in=ids_in).order_by('name'))
            + list(RemoteEmployee.objects.filter(pk__in=ids_rm).order_by('name')))


def prepare_refusal(user):
    if not wf.has_role(user, wf.ROLE_ACCOUNTS):
        return 'Commission statements are prepared by Accounts (or a super admin).'
    return None


def prepare_month(year, month, user):
    """(Re)calculate every draft statement for the month. Checked or
    approved statements are left as they are (send one back to redo it).
    Returns {'prepared': n, 'kept': n, 'closed': n, 'empty': n}."""
    refusal = prepare_refusal(user)
    if refusal:
        raise CommissionError(refusal)
    stats = {'prepared': 0, 'kept': 0, 'closed': 0, 'empty': 0}
    actor = user.get_username()
    for person in people_for_month(year, month):
        existing = CommissionStatement.objects.filter(year=year, month=month, **_fk(person)).first()
        if existing and existing.status != CommissionStatement.STATUS_DRAFT:
            stats['kept'] += 1
            continue
        if _closed(person, year, month):
            stats['closed'] += 1
            continue
        data = compute(person, year, month)
        if not data['lines'] and not existing:
            stats['empty'] += 1
            continue
        kind = data.pop('kind')
        data['target'] = dict(data['target'] or {}, kind=kind)
        stmt, _ = CommissionStatement.objects.update_or_create(
            year=year, month=month, **_fk(person),
            defaults=dict(data, status=CommissionStatement.STATUS_DRAFT,
                          prepared_by=actor, prepared_at=timezone.now(),
                          checked_by='', checked_at=None, approved_by='', approved_at=None))
        stamp(stmt, 'Recalculated' if existing else 'Calculated', actor,
              f"{stmt.currency} {stmt.commission:,.2f}, {stmt.cases_paid} case(s) paid")
        stmt.save(update_fields=['history'])
        stats['prepared'] += 1
    log_audit(actor, AuditLog.ACTION_UPDATE, _month_anchor(year, month),
              note=f'Commission statements prepared for {month:02d}/{year}: {stats}'[:255])
    return stats


def _month_anchor(year, month):
    """An object for audit rows about a whole month."""
    from .models import PayrollRun
    return PayrollRun.objects.get_or_create(year=year, month=month)[0]


def check_refusal(user, stmt):
    if not wf.has_role(user, wf.ROLE_HR):
        return 'Commission statements are checked by HR (or a super admin).'
    if stmt.status != CommissionStatement.STATUS_DRAFT:
        return 'This statement is not waiting for HR check.'
    if stmt.prepared_by == user.get_username():
        return 'You prepared this statement, so someone else must check it.'
    if wf.own_record(user, stmt.person):
        return wf.OWN_RECORD_MSG
    if _closed(stmt.person, stmt.year, stmt.month):
        return 'This payroll month is already approved, frozen or paid; it cannot change.'
    return None


def approve_refusal(user, stmt):
    from attendance.views.utils import is_super_admin
    if not is_super_admin(user):
        return 'Commission statements are approved by Management (a super admin).'
    if stmt.status != CommissionStatement.STATUS_CHECKED:
        return 'This statement has not been checked by HR yet.'
    if user.get_username() in (stmt.prepared_by, stmt.checked_by):
        return 'You already signed this statement, so someone else must approve it.'
    if wf.own_record(user, stmt.person):
        return wf.OWN_RECORD_MSG
    if _closed(stmt.person, stmt.year, stmt.month):
        return 'This payroll month is already approved, frozen or paid; it cannot change.'
    return None


def check(stmt, user):
    refusal = check_refusal(user, stmt)
    if refusal:
        raise CommissionError(refusal)
    stmt.status = CommissionStatement.STATUS_CHECKED
    stmt.checked_by, stmt.checked_at = user.get_username(), timezone.now()
    stamp(stmt, 'HR checked', user)
    stmt.save(update_fields=['status', 'checked_by', 'checked_at', 'history'])
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, stmt,
              changes={'status': ['draft', 'checked']}, note=f'Commission checked: {stmt}'[:255])


def approve(stmt, user):
    refusal = approve_refusal(user, stmt)
    if refusal:
        raise CommissionError(refusal)
    if _closed(stmt.person, stmt.year, stmt.month):
        raise CommissionError('This payroll month is already approved, frozen or paid.')
    stmt.status = CommissionStatement.STATUS_APPROVED
    stmt.approved_by, stmt.approved_at = user.get_username(), timezone.now()
    stamp(stmt, 'Approved (sealed for payroll)', user)
    stmt.save(update_fields=['status', 'approved_by', 'approved_at', 'history'])
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, stmt,
              changes={'status': ['checked', 'approved']}, note=f'Commission approved: {stmt}'[:255])


def send_back(stmt, user, reason):
    """HR or Management returns a statement to draft, with a reason."""
    if not (wf.has_role(user, wf.ROLE_HR) or can_approve_rules(user)):
        raise CommissionError('Only HR or an approver can send a statement back.')
    if not (reason or '').strip():
        raise CommissionError('Give a reason for sending it back.')
    if stmt.status == CommissionStatement.STATUS_DRAFT:
        raise CommissionError('This statement is already a draft.')
    if _closed(stmt.person, stmt.year, stmt.month):
        raise CommissionError('This payroll month is already approved, frozen or paid.')
    old = stmt.status
    stmt.status = CommissionStatement.STATUS_DRAFT
    stmt.checked_by, stmt.checked_at, stmt.approved_by, stmt.approved_at = '', None, '', None
    stamp(stmt, 'Sent back', user, reason)
    stmt.save(update_fields=['status', 'checked_by', 'checked_at', 'approved_by', 'approved_at', 'history'])
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, stmt, changes={'status': [old, 'draft']},
              note=f'Commission sent back: {reason}'[:255])


def approved_commission(year, month, employee=None, remote_employee=None):
    """The approved statement's commission for payroll, or None (then the
    old count-based calculation applies)."""
    if year is None or month is None:
        return None
    fk = {'employee': employee} if employee is not None else {'remote_employee': remote_employee}
    val = (CommissionStatement.objects.filter(
        year=year, month=month, status=CommissionStatement.STATUS_APPROVED, **fk)
        .values_list('commission', flat=True).first())
    return float(val) if val is not None else None


def awaiting_count(year, month):
    return CommissionStatement.objects.filter(year=year, month=month).exclude(
        status=CommissionStatement.STATUS_APPROVED).count()


# ── Contest rules ────────────────────────────────────────────────────────────

def _contest_cases(contest, person=None):
    """Counted cases dated inside the contest, at its banks and product."""
    qs = CommissionCase.objects.filter(
        Q(approved_on__range=(contest.start_date, contest.end_date))
        | Q(funded_on__range=(contest.start_date, contest.end_date))).select_related('bank', 'upload')
    if contest.rule_bank_ids:
        qs = qs.filter(bank_id__in=contest.rule_bank_ids)
    if contest.rule_product:
        qs = qs.filter(product=contest.rule_product)
    if person is not None:
        qs = qs.filter(**_fk(person))
    cache = {}
    bases = {}
    out = []
    allowed = set(contest.rule_people or ())
    for c in qs:
        if not c.counts:
            continue
        if allowed and person_token(c.person) not in allowed:
            continue
        ref = c.approved_on or c.funded_on
        rate = rate_for(c.bank_id, c.product, ref.year, ref.month, cache)
        tok = person_token(c.person)
        if tok not in bases:
            from .services_pay_terms import commission_basis
            bases[tok] = commission_basis(c.person, contest.end_date.year, contest.end_date.month)
        d = case_date(c, rate, bases[tok])
        if d and contest.start_date <= d <= contest.end_date:
            out.append((c, rate))
    return out


def _contest_amount(contest, currency, cases, year, month):
    """Award for one person from their cases, in their currency, with a
    note. (None, why) when it can't be worked out."""
    basis, val = contest.rule_basis, contest.rule_value
    fx = fx_rate(currency, year, month)
    per_ccy = {'INR': contest.rule_amount_inr, 'NPR': contest.rule_amount_npr}.get(currency)

    def money(aed_amount):
        if currency != 'AED' and per_ccy is not None:
            return per_ccy, None
        if fx is None:
            return None, f'no {currency} exchange rate for {month:02d}/{year}'
        return _d(aed_amount * fx), None

    n = len(cases)
    if basis == Contest.BASIS_FIXED:
        amt, err = money(val)
        return amt, err or f'{n} case(s): fixed award'
    if basis == Contest.BASIS_PER_CASE:
        unit, err = money(val)
        return (None, err) if err else (_d(unit * n), f'{n} case(s) × {currency} {unit:,.2f}')
    if basis == Contest.BASIS_LOAN_PERCENT:
        total = sum((c.loan_amount or 0) for c, _r in cases if c.product == PayoutRate.PRODUCT_LOAN)
        if fx is None:
            return None, f'no {currency} exchange rate for {month:02d}/{year}'
        return _d(Decimal(total) * val / 100 * fx), f'{val}% of AED {Decimal(total):,.2f} disbursed'
    if basis == Contest.BASIS_COMMISSION_PERCENT:
        base = Decimal('0')
        for c, r in cases:
            amt, _note = price_case(c, r, currency, fx)
            base += amt or 0
        return _d(base * val / 100), f'{val}% of {currency} {base:,.2f} payout on {n} case(s)'
    return None, 'awards are typed per person'


def person_token(person):
    return ('inhouse:%d' if isinstance(person, Employee) else 'remote:%d') % person.pk


def _valid_people(tokens):
    """Keep only tokens that name an existing employee."""
    ins, rem = set(), set()
    for t in tokens or ():
        kind, _, pk = str(t).partition(':')
        if pk.isdigit():
            (ins if kind == 'inhouse' else rem if kind == 'remote' else set()).add(int(pk))
    out = ['inhouse:%d' % i for i in Employee.objects.filter(pk__in=ins).values_list('pk', flat=True)]
    out += ['remote:%d' % i for i in RemoteEmployee.objects.filter(pk__in=rem).values_list('pk', flat=True)]
    return sorted(out)


def save_contest_rule(contest, user, *, basis, value=None, amount_inr=None, amount_npr=None,
                      min_cases=0, bank_ids=(), product='', people=None):
    if maker_refusal(user):
        raise CommissionError(maker_refusal(user))
    if contest.status != Contest.STATUS_DRAFT:
        raise CommissionError('This contest is already posted to payroll.')
    if basis not in dict(Contest.BASIS_CHOICES):
        raise CommissionError('Pick how the award is calculated.')
    if basis != Contest.BASIS_MANUAL and (value is None or value <= 0):
        raise CommissionError('Enter the amount or percentage (more than zero).')
    if basis in (Contest.BASIS_LOAN_PERCENT, Contest.BASIS_COMMISSION_PERCENT) and value > 100:
        raise CommissionError('A percentage can be at most 100.')
    if product and product not in dict(PayoutRate.PRODUCT_CHOICES):
        raise CommissionError('Unknown product.')
    valid = set(Bank.objects.values_list('id', flat=True))
    before = {f: getattr(contest, f) for f in ('rule_basis', 'rule_value', 'min_cases',
                                                'rule_bank_ids', 'rule_product', 'rule_people')}
    contest.rule_basis, contest.rule_value = basis, value
    contest.rule_amount_inr, contest.rule_amount_npr = amount_inr, amount_npr
    contest.min_cases = max(0, int(min_cases or 0))
    contest.rule_bank_ids = sorted({int(b) for b in bank_ids} & valid)
    contest.rule_product = product or ''
    if people is not None:
        contest.rule_people = _valid_people(people)
    # A changed rule needs approving again.
    contest.approved_by, contest.approved_at = '', None
    contest.prepared_by, contest.prepared_at = user.get_username(), timezone.now()
    stamp(contest, 'Rule set', user, contest_rule_text(contest))
    contest.save()
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, contest,
              changes={k: [str(v), str(getattr(contest, k))] for k, v in before.items()},
              note=f'Contest rule set: {contest.name}'[:255])


def contest_rule_text(contest):
    if contest.rule_basis == Contest.BASIS_MANUAL:
        return 'Awards typed per person'
    v = contest.rule_value
    what = {
        Contest.BASIS_FIXED: f'AED {v:,.2f} to everyone who qualifies',
        Contest.BASIS_PER_CASE: f'AED {v:,.2f} per case',
        Contest.BASIS_LOAN_PERCENT: f'{v}% of the loan amount disbursed',
        Contest.BASIS_COMMISSION_PERCENT: f'{v}% of the payout-rate commission',
    }[contest.rule_basis]
    extra = [f'{c} {a:,.2f}' for c, a in (('INR', contest.rule_amount_inr),
                                          ('NPR', contest.rule_amount_npr)) if a is not None]
    if extra and contest.rule_basis in (Contest.BASIS_FIXED, Contest.BASIS_PER_CASE):
        what += ' (' + ', '.join(extra) + ')'
    banks = (', '.join(Bank.objects.filter(id__in=contest.rule_bank_ids).values_list('name', flat=True))
             if contest.rule_bank_ids else 'all banks')
    prod = dict(PayoutRate.PRODUCT_CHOICES).get(contest.rule_product, 'all products')
    q = f', at least {contest.min_cases} case(s)' if contest.min_cases else ''
    who = ''
    if contest.rule_people:
        names = people_names(contest.rule_people)
        who = '; only ' + (', '.join(names) if len(names) <= 4 else f'{len(names)} named staff')
    return (f'{what}; {banks}; {prod.lower()}{q}{who}; '
            f'{contest.start_date:%d %b %Y} to {contest.end_date:%d %b %Y}')


def people_names(tokens):
    ins = [int(t.split(':')[1]) for t in tokens if t.startswith('inhouse:')]
    rem = [int(t.split(':')[1]) for t in tokens if t.startswith('remote:')]
    return sorted(list(Employee.objects.filter(pk__in=ins).values_list('name', flat=True))
                  + list(RemoteEmployee.objects.filter(pk__in=rem).values_list('name', flat=True)))


def calculate_contest(contest, user):
    """Replace the contest's awards with the ones its rule gives."""
    if maker_refusal(user):
        raise CommissionError(maker_refusal(user))
    if contest.status != Contest.STATUS_DRAFT:
        raise CommissionError('This contest is already posted to payroll.')
    if contest.rule_basis == Contest.BASIS_MANUAL:
        raise CommissionError('This contest has no calculation rule; awards are typed per person.')
    by_person = {}
    for c, r in _contest_cases(contest):
        by_person.setdefault((type(c.person), c.person.pk), (c.person, []))[1].append((c, r))
    y, m = contest.end_date.year, contest.end_date.month
    problems, made = [], 0
    with transaction.atomic():
        contest.awards.filter(deduction_entry__isnull=True).delete()
        for person, cases in by_person.values():
            if len(cases) < contest.min_cases:
                continue
            currency = getattr(person, 'currency', None) or 'AED'
            amount, note = _contest_amount(contest, currency, cases, y, m)
            if amount is None:
                problems.append(f'{person.name}: {note}')
                continue
            if amount <= 0:
                continue
            ContestAward.objects.create(contest=contest, amount=amount, currency=currency,
                                        reason=note[:255], created_by=user.get_username(),
                                        created_at=timezone.now(), **_fk(person))
            made += 1
        contest.approved_by, contest.approved_at = '', None
        contest.prepared_by, contest.prepared_at = user.get_username(), timezone.now()
        stamp(contest, 'Calculated', user, f'{made} award(s)')
        contest.save(update_fields=['approved_by', 'approved_at', 'prepared_by', 'prepared_at', 'history'])
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, contest,
              note=f'Contest awards calculated: {contest.name}, {made} award(s)'[:255])
    return made, problems


def approve_contest(contest, user):
    if not can_approve_rules(user):
        raise CommissionError('A contest is approved by an admin with the Approvals section or a super admin.')
    if user.get_username() in (contest.created_by, contest.prepared_by):
        raise CommissionError('You created or changed this contest, so someone else must approve it.')
    if contest.approved_by:
        raise CommissionError('This contest is already approved.')
    if contest.status != Contest.STATUS_DRAFT:
        raise CommissionError('This contest is already posted to payroll.')
    if not contest.awards.exists():
        raise CommissionError('There are no awards to approve.')
    contest.approved_by, contest.approved_at = user.get_username(), timezone.now()
    stamp(contest, 'Approved', user)
    contest.save(update_fields=['approved_by', 'approved_at', 'history'])
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, contest,
              note=f'Contest approved: {contest.name}'[:255])


def contest_changed(contest, user, note='Awards changed by hand'):
    """An award was added or removed by hand: the contest needs approving
    again, and whoever changed it can't approve it."""
    contest.approved_by, contest.approved_at = '', None
    contest.prepared_by, contest.prepared_at = user.get_username(), timezone.now()
    stamp(contest, 'Awards changed', user, note)
    contest.save(update_fields=['approved_by', 'approved_at', 'prepared_by', 'prepared_at', 'history'])


def post_refusal(contest, user):
    """Posting puts the awards into payroll: Accounts, after approval."""
    if not wf.has_role(user, wf.ROLE_ACCOUNTS):
        return 'Awards are posted to payroll by Accounts (or a super admin).'
    if not contest.approved_by:
        return ('This contest has not been approved yet. An admin with the Approvals section '
                'or a super admin who did not create or change it approves it first.')
    if contest.approved_by == user.get_username():
        return 'You approved this contest, so someone else must post it.'
    return None


# ── Entry from the Business Rules page ───────────────────────────────────────

def add_bank(user, name):
    """Ask for a new bank (held for a second person). Once approved it pays
    nothing until it has an approved payout rate, so the legacy per-account
    charges start at 0. Returns the HeldChange."""
    if maker_refusal(user):
        raise CommissionError(maker_refusal(user))
    name = (name or '').strip()[:100]
    if not name:
        raise CommissionError('Enter the bank name.')
    if Bank.objects.filter(name__iexact=name).exists():
        raise CommissionError(f'A bank called {name} already exists.')
    # Standing rule (bhoopal, 13 Dec 2026): the new bank waits for a second
    # person (Held changes); the applier creates it.
    from payroll.services_held_settings import hold_new_bank
    return hold_new_bank(name, user)


def create_contest(user, *, name, kind, description, start_date, end_date, **rule):
    """Create a contest, award or incentive with its calculation rule in one
    step (Accounts). It still needs calculating and approving before posting."""
    if maker_refusal(user):
        raise CommissionError(maker_refusal(user))
    name = (name or '').strip()[:150]
    if not name:
        raise CommissionError('Give the contest a name.')
    if kind not in dict(Contest.KIND_CHOICES):
        raise CommissionError('Pick contest, award or incentive.')
    if not start_date or not end_date or end_date < start_date:
        raise CommissionError('Enter a from date and a to date on or after it.')
    with transaction.atomic():
        contest = Contest(name=name, kind=kind, description=(description or '').strip(),
                          start_date=start_date, end_date=end_date, created_by=user.get_username())
        stamp(contest, 'Created', user)
        contest.save()
        log_audit(user.get_username(), AuditLog.ACTION_CREATE, contest,
                  note=f'Contest created: {contest.name}'[:255])
        save_contest_rule(contest, user, **rule)
    return contest


def month_cases(year, month, person_token_filter='', bank_id=None):
    """The cases that feed this payroll month's statements, each on the date
    it counts on for its person (approval or funding, from their pay terms),
    inside that person's own pay period. Returns a list of dicts sorted by
    date, then RO name."""
    import calendar
    from attendance.services_salary_cycle import get_employee_pay_period
    from .services_pay_terms import commission_basis
    first = datetime.date(year, month, 1) - datetime.timedelta(days=31)
    last = datetime.date(year, month, calendar.monthrange(year, month)[1])
    qs = (CommissionCase.objects.filter(Q(approved_on__range=(first, last)) | Q(funded_on__range=(first, last)))
          .select_related('bank', 'upload', 'employee', 'remote_employee'))
    if bank_id:
        qs = qs.filter(bank_id=bank_id)
    people, cache, rows = {}, {}, []
    for c in qs:
        tok = person_token(c.person)
        if person_token_filter and tok != person_token_filter:
            continue
        if tok not in people:
            start, end, _d, _h = get_employee_pay_period(c.person, year, month)
            people[tok] = (start, end, commission_basis(c.person, year, month))
        start, end, basis = people[tok]
        ref = c.approved_on or c.funded_on
        rate = rate_for(c.bank_id, c.product, ref.year, ref.month, cache)
        d = case_date(c, rate, basis)
        if d is None or not (start <= d <= end):
            continue
        on = basis or 'approved'
        rows.append({'case': c, 'date': d, 'ro': c.person.name, 'token': tok,
                     'basis': 'Funded' if on == 'funded' else 'Approved', 'counts': c.counts})
    rows.sort(key=lambda r: (r['date'], r['ro'].lower(), r['case'].case_ref))
    return rows


def _team_leader(person, leader_pks):
    """The in-house Employee whose team this person is in: themselves when
    they lead someone on the list, else their reporting manager."""
    if isinstance(person, Employee) and person.pk in leader_pks:
        return person
    return getattr(person, 'reporting_manager', None)


def ro_bank_summary(rows):
    """Team leader > RO (rows) x product > bank (columns) case counts, with a
    subtotal per team and a grand total (bhoopal, 13 Dec 2026).

    Columns: Account opening (one column per bank with an account case), then
    Loans (one per bank with a loan case), then Total. Rows: one group per
    team leader (their own cases first, then their team A to Z), each with a
    subtotal; people with no reporting manager form a last "No team leader"
    group."""
    acc, loan = PayoutRate.PRODUCT_ACCOUNT, PayoutRate.PRODUCT_LOAN
    acc_banks = sorted({r['case'].bank.name for r in rows if r['case'].product == acc}, key=str.lower)
    loan_banks = sorted({r['case'].bank.name for r in rows if r['case'].product == loan}, key=str.lower)
    columns = [(acc, b) for b in acc_banks] + [(loan, b) for b in loan_banks]
    index = {c: i for i, c in enumerate(columns)}

    people = {}
    counts = {}
    for r in rows:
        people[r['token']] = r['case'].person
        cells = counts.setdefault(r['token'], [0] * len(columns))
        key = (r['case'].product, r['case'].bank.name)
        if key in index:
            cells[index[key]] += 1
    leader_pks = {getattr(p, 'reporting_manager_id', None) for p in people.values()} - {None}

    groups = {}
    for tok, person in people.items():
        lead = _team_leader(person, leader_pks)
        gkey = lead.pk if lead is not None else None
        g = groups.setdefault(gkey, {'leader': lead.name if lead is not None else 'No team leader',
                                     'members': []})
        is_lead = lead is not None and isinstance(person, Employee) and person.pk == lead.pk
        g['members'].append({'ro': person.name, 'is_leader': is_lead,
                             'cells': counts[tok], 'total': sum(counts[tok])})

    def colsum(items):
        return [sum(m['cells'][i] for m in items) for i in range(len(columns))]

    out = []
    for gkey, g in sorted(groups.items(), key=lambda kv: (kv[0] is None, kv[1]['leader'].lower())):
        g['members'].sort(key=lambda m: (not m['is_leader'], m['ro'].lower()))
        sub = colsum(g['members'])
        out.append({'leader': g['leader'], 'members': g['members'],
                    'subtotal': sub, 'subtotal_total': sum(sub)})
    flat = [m for g in out for m in g['members']]
    col_totals = colsum(flat)
    return {'acc_banks': acc_banks, 'loan_banks': loan_banks,
            'banks': acc_banks + loan_banks, 'groups': out,
            'rows': flat, 'col_totals': col_totals, 'total': sum(col_totals)}

# ── Extra-case and variable rates (one place, 13 Dec 2026) ──────────────────

TIER_CURRENCIES = ('INR', 'NPR')


def propose_tier(user, currency, threshold, overflow_rate, variable_rate, reason):
    """Accounts proposes a currency's account threshold, the rate per case
    above it and the per-case variable rate. Waits for decide_tier."""
    from .models import CommissionTierSettings
    if maker_refusal(user):
        raise CommissionError(maker_refusal(user))
    if currency not in TIER_CURRENCIES:
        raise CommissionError('Pick INR or NPR.')
    if threshold is None or threshold < 0 or overflow_rate is None or overflow_rate < 0 \
            or (variable_rate is not None and variable_rate < 0):
        raise CommissionError('Give the number of accounts and the rate per extra case, 0 or more.')
    if not (reason or '').strip():
        raise CommissionError('Give a reason.')
    row, _ = CommissionTierSettings.objects.get_or_create(
        currency=currency, defaults={'threshold': 4, 'overflow_rate': Decimal('3000')})
    row.pending_threshold, row.pending_overflow_rate = threshold, overflow_rate
    row.pending_variable_rate = variable_rate
    row.pending_reason, row.pending_by, row.pending_at = reason.strip()[:255], user.get_username(), timezone.now()
    row.save()
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, row,
              changes={'proposed': [None, f'{threshold} accounts, {overflow_rate} per extra case, '
                                          f'variable {variable_rate if variable_rate is not None else "default"}']},
              note=f'Commission rates proposed for {currency}: {reason}'[:255])
    return row


def decide_tier(user, currency, approve, note=''):
    from .models import CommissionTierSettings
    row = CommissionTierSettings.objects.filter(currency=currency).first()
    if row is None or not row.has_pending:
        raise CommissionError('Nothing is waiting for approval.')
    if not can_approve_rules(user):
        raise CommissionError('Business rules are approved by an admin with the Approvals section or a super admin.')
    if row.pending_by == user.get_username():
        raise CommissionError('You proposed this change, so someone else must approve it.')
    if not approve and not (note or '').strip():
        raise CommissionError('Give a reason for rejecting it.')
    before = {'threshold': row.threshold, 'overflow_rate': str(row.overflow_rate),
              'variable_rate': str(row.variable_rate) if row.variable_rate is not None else None}
    if approve:
        row.threshold, row.overflow_rate = row.pending_threshold, row.pending_overflow_rate
        row.variable_rate = row.pending_variable_rate
    asked_by = row.pending_by
    row.pending_threshold = row.pending_overflow_rate = row.pending_variable_rate = None
    row.pending_reason, row.pending_by, row.pending_at = '', '', None
    row.save()
    after = {'threshold': row.threshold, 'overflow_rate': str(row.overflow_rate),
             'variable_rate': str(row.variable_rate) if row.variable_rate is not None else None}
    log_audit(user.get_username(), AuditLog.ACTION_UPDATE, row,
              changes={k: [before[k], after[k]] for k in before if before[k] != after[k]},
              note=(f"Commission rates for {currency} {'approved' if approve else 'rejected'} "
                    f"(asked by {asked_by}) {note}")[:255])
    return row


# ── Approved counts come from accepted cases (one place, 13 Dec 2026) ───────

def _pay_month_of(person, day):
    """The payroll month whose pay period holds `day` for this person."""
    from attendance.services_salary_cycle import get_employee_pay_period
    y, m = day.year, day.month
    for cand in ((y, m), (y + (m == 12), m % 12 + 1)):
        start, end, _d, _h = get_employee_pay_period(person, *cand)
        if start <= day <= end:
            return cand
    return (y, m)


def _account_cases(fk, start, end):
    return (CommissionCase.objects.filter(product=PayoutRate.PRODUCT_ACCOUNT,
                                          upload__status=CaseUpload.STATUS_ACCEPTED,
                                          approved_on__range=(start, end), **fk))


def cases_govern(fk, year, month):
    """True when accepted tracker cases exist for this person's pay month
    (fk = {'employee': e} or {'remote_employee': r}): then their approved
    counts come from the cases, not from typing."""
    from attendance.services_salary_cycle import get_employee_pay_period
    person = next(iter(fk.values()))
    start, end, _d, _h = get_employee_pay_period(person, year, month)
    return _account_cases(fk, start, end).exists()


def sync_approved_counts(upload, actor):
    """Approved account openings per bank and pay month are worked out from
    accepted cases (bhoopal, 13 Dec 2026: cases from the tracker are the one
    source; bank counts follow them). Submissions stay as entered. A closed
    month keeps its figures. Returns the number of counts changed."""
    from attendance.models import Employee
    from attendance.services_salary_cycle import get_employee_pay_period
    from .services_submission_approval import month_locked
    touched = set()
    for c in upload.cases.filter(product=PayoutRate.PRODUCT_ACCOUNT, approved_on__isnull=False):
        person = c.person
        touched.add((type(person), person.pk, _pay_month_of(person, c.approved_on)))
    changed = 0
    for model, pk, (y, m) in touched:
        person = model.objects.get(pk=pk)
        key = 'employee' if model is Employee else 'remote_employee'
        fk = {key: person}
        if month_locked(y, m, fk):
            continue
        start, end, _d, _h = get_employee_pay_period(person, y, m)
        per_bank = {}
        for bank_id in _account_cases(fk, start, end).values_list('bank_id', flat=True):
            per_bank[bank_id] = per_bank.get(bank_id, 0) + 1
        existing = {b.bank_id: b for b in BankSubmission.objects.filter(year=y, month=m, **fk)}
        for bank_id in set(per_bank) | set(existing):
            want = per_bank.get(bank_id, 0)
            row = existing.get(bank_id)
            if row is not None and row.approved_count == want:
                continue
            before = row.approved_count if row is not None else 0
            if row is None:
                row = BankSubmission.objects.create(bank_id=bank_id, year=y, month=m, submission_count=0,
                                                    approved_count=want, **fk)
            else:
                row.approved_count = want
                row.save(update_fields=['approved_count'])
            log_audit(actor, AuditLog.ACTION_UPDATE, row, changes={'approved_count': [before, want]},
                      note=f'Approved count from accepted tracker cases ({upload.file_name})'[:255])
            changed += 1
    return changed
