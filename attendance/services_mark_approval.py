"""Approval for hand-marked attendance days (bhoopal, 6 Dec 2026).

A hand mark overrides the automatic attendance result and changes pay:
in-house Half Day / Training (AttendanceRecord.is_half_day /
is_training_day) and remote Half Day / Absent
(RemoteCallRecord.manual_status). A mark made by anyone who is not a super
admin (views.utils.is_super_admin) is stored as a pending
AttendanceMarkRequest and changes nothing until a super admin approves it.
A super admin's own mark applies at once and supersedes any pending
request for the same day. Every request and decision is audited.
"""
import logging

from django.db import transaction
from django.utils import timezone

from .audit import log_audit
from .models import AttendanceMarkRequest as Req
from .models import AttendanceRecord, AuditLog, RemoteCallRecord
from .views.utils import is_super_admin

logger = logging.getLogger('attendance')


def needs_approval(user):
    return not is_super_admin(user)


# --- reading and writing the mark itself -----------------------------------

def inhouse_mark(record):
    if record is None:
        return Req.MARK_NONE
    if record.is_training_day:
        return Req.MARK_TRAINING
    if record.is_half_day:
        return Req.MARK_HALF_DAY
    return Req.MARK_NONE


def inhouse_flags(mark):
    """(is_half_day, is_training_day) for a mark."""
    return (mark == Req.MARK_HALF_DAY, mark == Req.MARK_TRAINING)


def remote_mark(record):
    if record is None or not record.manual_status:
        return Req.MARK_NONE
    return record.manual_status


def remote_status(mark):
    return None if mark == Req.MARK_NONE else mark


def _scope(person, is_inhouse):
    return {'employee': person} if is_inhouse else {'remote_employee': person}


def supersede_pending(person, is_inhouse, date, actor):
    """Close any pending request for this day (a super admin decided it directly)."""
    n = Req.objects.filter(status=Req.STATUS_PENDING, date=date, **_scope(person, is_inhouse)).update(
        status=Req.STATUS_SUPERSEDED, decided_by=actor, decided_at=timezone.now(),
        decision_reason='Marked directly by a super admin')
    return n


@transaction.atomic
def request_mark(person, is_inhouse, date, previous, requested, actor):
    """Hold a mark for approval. Replaces this day's earlier pending request."""
    Req.objects.filter(status=Req.STATUS_PENDING, date=date, **_scope(person, is_inhouse)).update(
        status=Req.STATUS_SUPERSEDED, decided_by=actor, decided_at=timezone.now(),
        decision_reason='Replaced by a newer request')
    req = Req.objects.create(date=date, previous_mark=previous, requested_mark=requested,
                             requested_by=actor, **_scope(person, is_inhouse))
    log_audit(actor, AuditLog.ACTION_CREATE, req,
              changes={'mark': [previous, requested]},
              note=f'Hand mark requested for {date}: {req.get_requested_mark_display()} (awaiting approval)')
    return req


@transaction.atomic
def approve(req, actor):
    req = Req.objects.select_for_update().get(pk=req.pk)
    if req.status != Req.STATUS_PENDING:
        raise ValueError('This request has already been decided.')
    if req.is_inhouse:
        half, training = inhouse_flags(req.requested_mark)
        record, _ = AttendanceRecord.objects.get_or_create(employee=req.employee, date=req.date)
        before = inhouse_mark(record)
        record.is_half_day, record.is_training_day = half, training
        if half or training:
            # Half Day, Training, WFH and Paid Leave are mutually exclusive in the editor.
            record.is_work_from_home = False
            record.is_paid_leave = False
        record.save()
        from .views.api import recalculate_monthly_summary
        recalculate_monthly_summary(req.employee, req.date.year, req.date.month)
    else:
        record, _ = RemoteCallRecord.objects.get_or_create(employee=req.remote_employee, date=req.date)
        before = remote_mark(record)
        record.manual_status = remote_status(req.requested_mark)
        record.save()
    req.status = Req.STATUS_APPROVED
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.save(update_fields=['status', 'decided_by', 'decided_at'])
    log_audit(actor, AuditLog.ACTION_UPDATE, record,
              changes={'mark': [before, req.requested_mark]},
              note=f'Hand mark approved for {req.date} (requested by {req.requested_by})')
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
              note=f'Hand mark rejected for {req.date}: {reason}'[:255])
    return req


def pending_count():
    return Req.objects.filter(status=Req.STATUS_PENDING).count()
