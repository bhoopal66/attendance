"""Bank counts straight from the Submission Tracker (phase 4, 12 Dec 2026).

bhoopal: counts come from the tracker; an upload or a typed count needs an
admin/super admin's approval. A tracker import is the source itself, so it
applies directly, but only an approver (or the scheduled command) may run it,
every changed count is audited, and each run is written to the upload register.

The tracker's address and key are not known yet. Expected, until bhoopal
confirms the real shape:

    GET {SUBMISSION_TRACKER_URL}/{SUBMISSION_TRACKER_COUNTS_PATH}?year=2026&month=11
    Authorization: Bearer {SUBMISSION_TRACKER_API_KEY}
    -> [{"tcr_id": "TCR1000224", "agent": "Name", "bank": "NBF",
         "submitted": 7, "approved": 2}, ...]
       (or {"results": [...]})

`approved` may be missing or null: the stored approval count is then kept.
"""
import hashlib
import json
import logging
import urllib.parse
import urllib.request

from django.conf import settings
from django.db import transaction

from attendance.audit import log_audit
from attendance.models import AuditLog, Employee, RemoteEmployee, UploadRecord

logger = logging.getLogger('payroll')


class TrackerNotConfigured(Exception):
    pass


class TrackerError(Exception):
    pass


def configured():
    return bool(getattr(settings, 'SUBMISSION_TRACKER_URL', '') and
                getattr(settings, 'SUBMISSION_TRACKER_API_KEY', ''))


def fetch(year, month, timeout=30):
    """Raw response bytes for one month."""
    if not configured():
        raise TrackerNotConfigured(
            'The Submission Tracker is not set up: add SUBMISSION_TRACKER_URL and '
            'SUBMISSION_TRACKER_API_KEY to the server .env.')
    base = settings.SUBMISSION_TRACKER_URL.rstrip('/') + '/'
    url = urllib.parse.urljoin(base, settings.SUBMISSION_TRACKER_COUNTS_PATH.lstrip('/'))
    url += '?' + urllib.parse.urlencode({'year': year, 'month': month})
    req = urllib.request.Request(url, headers={
        'Authorization': f'Bearer {settings.SUBMISSION_TRACKER_API_KEY}',
        'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured URL
            return resp.read()
    except Exception as e:  # noqa: BLE001
        raise TrackerError(f'Could not reach the Submission Tracker: {e}') from e


def parse(body):
    try:
        data = json.loads(body)
    except ValueError as e:
        raise TrackerError(f'The tracker did not return JSON: {e}') from e
    if isinstance(data, dict):
        data = data.get('results', data.get('data'))
    if not isinstance(data, list):
        raise TrackerError('The tracker returned an unexpected shape (expected a list of counts).')
    return data


def _int(v):
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return None


def _bank_for(name, banks):
    from .services_target_ramp import bank_key
    low = (name or '').strip().lower()
    if low in banks:
        return banks[low]
    key = bank_key(name)
    hits = [b for n, b in banks.items() if bank_key(b.name) == key]
    return hits[0] if len(hits) == 1 else None


def _person_for(row):
    tcr = str(row.get('tcr_id') or '').strip()
    if tcr:
        return (Employee.objects.filter(tcr_id=tcr, is_active=True).first()
                or RemoteEmployee.objects.filter(tcr_id=tcr, is_active=True).first())
    name = str(row.get('agent') or '').strip()
    if name:
        return (Employee.objects.filter(name__iexact=name, is_active=True).first()
                or RemoteEmployee.objects.filter(name__iexact=name, is_active=True).first())
    return None


def apply_rows(rows, year, month, actor, *, dry_run=False):
    """Apply tracker rows. Returns stats; writes nothing when dry_run."""
    from .models import Bank, BankSubmission, BankSubmissionChangeRequest as Req
    from .services_submission_approval import month_locked, _pending
    from .views import _upsert_bank_submission
    from django.utils import timezone

    banks = {b.name.lower(): b for b in Bank.objects.filter(is_active=True)}
    stats = {'rows': len(rows), 'changed': 0, 'unchanged': 0, 'locked': 0,
             'unmatched_agents': set(), 'unmatched_banks': set(), 'bad_rows': 0}
    with transaction.atomic():
        for row in rows:
            if not isinstance(row, dict):
                stats['bad_rows'] += 1
                continue
            count = _int(row.get('submitted'))
            if count is None:
                stats['bad_rows'] += 1
                continue
            approved = _int(row.get('approved')) if row.get('approved') is not None else None
            person = _person_for(row)
            if person is None:
                stats['unmatched_agents'].add(str(row.get('tcr_id') or row.get('agent') or '?'))
                continue
            bank = _bank_for(row.get('bank'), banks)
            if bank is None:
                stats['unmatched_banks'].add(str(row.get('bank') or '?'))
                continue
            fk = {'employee': person} if isinstance(person, Employee) else {'remote_employee': person}
            existing = BankSubmission.objects.filter(bank=bank, year=year, month=month, **fk).first()
            old = (existing.submission_count, existing.approved_count) if existing else (0, 0)
            new = (count, old[1] if approved is None else approved)
            if new == old:
                stats['unchanged'] += 1
                continue
            if month_locked(year, month, fk):
                stats['locked'] += 1
                continue
            stats['changed'] += 1
            if dry_run:
                continue
            _upsert_bank_submission(bank, year, month, fk, count, approved)
            _pending(bank, year, month, fk).update(
                status=Req.STATUS_SUPERSEDED, decided_by=actor, decided_at=timezone.now(),
                decision_reason='Replaced by the Submission Tracker import')
            target = BankSubmission.objects.filter(bank=bank, year=year, month=month, **fk).first() or person
            log_audit(actor, AuditLog.ACTION_UPDATE, target,
                      changes={'submission_count': [old[0], new[0]], 'approved_count': [old[1], new[1]]},
                      note=f'Bank count imported from the Submission Tracker ({bank.name} {month:02d}/{year})')
    stats['unmatched_agents'] = sorted(stats['unmatched_agents'])
    stats['unmatched_banks'] = sorted(stats['unmatched_banks'])
    return stats


def run_import(year, month, actor, *, dry_run=False, body=None):
    """Fetch (unless body is given), apply and register one month."""
    ok, note, stats = True, '', None
    try:
        if body is None:
            body = fetch(year, month)
        stats = apply_rows(parse(body), year, month, actor, dry_run=dry_run)
        note = (f"{stats['unchanged']} unchanged, {stats['locked']} in closed months, "
                f"{len(stats['unmatched_agents'])} unmatched agents, "
                f"{len(stats['unmatched_banks'])} unmatched banks, {stats['bad_rows']} unreadable rows")
        return stats
    except (TrackerError, TrackerNotConfigured) as e:
        ok, note = False, str(e)
        raise
    finally:
        if not dry_run:
            try:
                digest = hashlib.sha256(body).hexdigest() if body else ''
                UploadRecord.objects.create(
                    kind=UploadRecord.KIND_TRACKER, status=UploadRecord.STATUS_OK if ok else UploadRecord.STATUS_FAILED,
                    file_name='Submission Tracker API', file_size=len(body or b''), sha256=digest,
                    period=f'{year}-{month:02d}', rows_saved=(stats or {}).get('changed', 0),
                    note=note[:2000], uploaded_by=actor)
            except Exception:  # noqa: BLE001
                logger.exception('Tracker import register write failed')
