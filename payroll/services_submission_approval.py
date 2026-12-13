"""Approval for bank counts (bhoopal, 6 Dec 2026; tightened 12 Dec 2026).

12 Dec 2026: "both direct from submission tracker it can uploaded only by
admin/super admin approval and corrected after uploading it should be
approved by admin/superadmin". So every count typed or uploaded by someone
who may not approve is now held, a first count included; only an approver's
own entry applies at once. The 6 Dec rule below is kept for history.

"Any user can upload but if there edit super admin or admin to approve":
a first count for an employee, bank and month is saved at once, from the bank
pop-up or the Excel upload. A change to a count that is already saved, by
anyone who may not approve (attendance.views.utils.can_approve), is held as a
pending BankSubmissionChangeRequest and the stored count stays as it is until
an approver approves it. An approver's own change applies at once and closes
any pending request for the same employee, bank and month. Every request and
decision is audited.
"""
from django.db import transaction
from django.utils import timezone

from attendance.audit import log_audit
from attendance.models import AuditLog
from attendance.views.utils import can_approve

from .models import BankSubmission
from .models import BankSubmissionChangeRequest as Req

APPLIED, HELD, UNCHANGED, LOCKED = 'applied', 'held', 'unchanged', 'locked'

LOCKED_MESSAGE = ('This month is already paid for this employee, frozen or approved, '
                  'so its bank counts can no longer change.')


def month_locked(year, month, fk_kwargs):
    """True once the month's figures are signed off for this person: frozen,
    its payroll run approved or later, or their salary marked paid. Counts in
    such a month feed figures someone already approved or paid."""
    from .models import PaidSalaryRecord
    from .services_contests import month_closed
    return (month_closed(year, month)
            or PaidSalaryRecord.objects.filter(year=year, month=month, **fk_kwargs).exists())


def _pending(bank, year, month, fk_kwargs):
    return Req.objects.filter(status=Req.STATUS_PENDING, bank=bank, year=year, month=month, **fk_kwargs)


def save_or_request(user, bank, year, month, fk_kwargs, count, approved, source):
    """Save one bank's figures, or hold them for approval. Returns APPLIED,
    HELD or UNCHANGED."""
    from .views import _upsert_bank_submission
    existing = BankSubmission.objects.filter(bank=bank, year=year, month=month, **fk_kwargs).first()
    old_sub = existing.submission_count if existing else 0
    old_appr = existing.approved_count if existing else 0
    new_appr = old_appr if approved is None else approved
    if (count, new_appr) == (old_sub, old_appr):
        return UNCHANGED
    if month_locked(year, month, fk_kwargs):
        return LOCKED
    actor = user.username
    if can_approve(user):
        # An approver's own entry: save now. Anyone else's, a first count
        # included, waits for an approver (12 Dec 2026).
        _upsert_bank_submission(bank, year, month, fk_kwargs, count, approved)
        if existing is not None:
            _pending(bank, year, month, fk_kwargs).update(
                status=Req.STATUS_SUPERSEDED, decided_by=actor, decided_at=timezone.now(),
                decision_reason='Changed directly by an approver')
            log_audit(actor, AuditLog.ACTION_UPDATE, existing,
                      changes={'submission_count': [old_sub, count], 'approved_count': [old_appr, new_appr]},
                      note=f'Bank count changed directly ({source})')
        return APPLIED
    with transaction.atomic():
        _pending(bank, year, month, fk_kwargs).update(
            status=Req.STATUS_SUPERSEDED, decided_by=actor, decided_at=timezone.now(),
            decision_reason='Replaced by a newer request')
        req = Req.objects.create(
            bank=bank, year=year, month=month, **fk_kwargs,
            old_submission_count=old_sub, old_approved_count=old_appr,
            new_submission_count=count, new_approved_count=approved,
            source=source, requested_by=actor)
    log_audit(actor, AuditLog.ACTION_CREATE, req,
              changes={'submission_count': [old_sub, count], 'approved_count': [old_appr, new_appr]},
              note=f'Bank count change requested ({source}), awaiting approval')
    return HELD


@transaction.atomic
def approve(req, actor):
    from .views import _upsert_bank_submission
    req = Req.objects.select_for_update().get(pk=req.pk)
    if req.status != Req.STATUS_PENDING:
        raise ValueError('This request has already been decided.')
    if month_locked(req.year, req.month, req.fk_kwargs):
        raise ValueError(LOCKED_MESSAGE + ' Reject this request instead.')
    existing = BankSubmission.objects.filter(
        bank=req.bank, year=req.year, month=req.month, **req.fk_kwargs).first()
    before = [existing.submission_count, existing.approved_count] if existing else [0, 0]
    _upsert_bank_submission(req.bank, req.year, req.month, req.fk_kwargs,
                            req.new_submission_count, req.new_approved_count)
    req.status = Req.STATUS_APPROVED
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.save(update_fields=['status', 'decided_by', 'decided_at'])
    log_audit(actor, AuditLog.ACTION_UPDATE, req,
              changes={'counts': [before, [req.new_submission_count, req.new_approved_count]]},
              note=f'Bank count change approved (requested by {req.requested_by})')
    return req


@transaction.atomic
def reject(req, actor, reason):
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Give a reason for rejecting.')
    req = Req.objects.select_for_update().get(pk=req.pk)
    if req.status != Req.STATUS_PENDING:
        raise ValueError('This request has already been decided.')
    req.status = Req.STATUS_REJECTED
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.decision_reason = reason[:255]
    req.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_reason'])
    log_audit(actor, AuditLog.ACTION_TRANSITION, req,
              changes={'status': [Req.STATUS_PENDING, Req.STATUS_REJECTED]},
              note=f'Bank count change rejected: {reason}'[:255])
    return req
