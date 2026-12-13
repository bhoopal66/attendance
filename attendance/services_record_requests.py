"""Held changes to who an employee record is: merge, link, unlink.

bhoopal's standing rule (14 Dec 2026): every input and every edit needs a
second person's approval and a dated audit entry. The Employees page files a
RecordChangeRequest; an approver who is not the asker applies it here. The
approver's own requests wait too, for someone else. Every step is audited.
"""
import logging

from django.db import transaction
from django.utils import timezone

from .audit import log_audit
from .models import AuditLog, RecordChangeRequest

logger = logging.getLogger('attendance')


def _work(kind):
    import importlib
    em = importlib.import_module("attendance.views.employee_management")
    return {RecordChangeRequest.KIND_MERGE: em._merge_work,
            RecordChangeRequest.KIND_LINK: em._link_work,
            RecordChangeRequest.KIND_UNLINK: em._unlink_work}[kind]


def submit(kind, payload, actor, summary, reason=''):
    req = RecordChangeRequest.objects.create(
        kind=kind, payload=payload, summary=summary[:300], requested_by=actor,
        reason=reason[:255])
    log_audit(actor, AuditLog.ACTION_CREATE, req, note=f'Asked: {summary}'[:255])
    return req


def _check_decider(req, actor_user):
    from .views.utils import can_approve
    if req.status != RecordChangeRequest.STATUS_PENDING:
        raise ValueError('This request has already been decided.')
    if not can_approve(actor_user):
        raise ValueError('Only an approver can decide record changes.')
    if req.requested_by == actor_user.username:
        raise ValueError('You cannot approve your own request. Ask another approver.')


def approve(req, actor_user):
    """Apply the change. A failed re-check leaves nothing half-done and marks
    the request failed, with the reason, instead of hiding it."""
    _check_decider(req, actor_user)
    actor = actor_user.username
    try:
        with transaction.atomic():
            status, body = _work(req.kind)(req.payload, apply=True)
            if status != 200:
                raise ValueError(body.get('error') or 'The change no longer applies.')
    except ValueError as exc:
        req.status = RecordChangeRequest.STATUS_FAILED
        req.result = str(exc)[:300]
    else:
        req.status = RecordChangeRequest.STATUS_APPLIED
        req.result = (body.get('message') or '')[:300]
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.save()
    log_audit(actor, AuditLog.ACTION_UPDATE, req,
              changes={'status': ['pending', req.status]},
              note=f'{req.get_status_display()}: {req.summary}. {req.result}'[:255])
    return req


def reject(req, actor_user, reason):
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Give a reason for rejecting.')
    from .views.utils import can_approve
    if req.status != RecordChangeRequest.STATUS_PENDING:
        raise ValueError('This request has already been decided.')
    if not can_approve(actor_user) and req.requested_by != actor_user.username:
        raise ValueError('Only an approver, or the person who asked, can reject this.')
    req.status = RecordChangeRequest.STATUS_REJECTED
    req.decided_by = actor_user.username
    req.decided_at = timezone.now()
    req.decision_note = reason[:255]
    req.save()
    log_audit(actor_user.username, AuditLog.ACTION_UPDATE, req,
              changes={'status': ['pending', 'rejected']},
              note=f'Rejected: {req.summary}. {reason}'[:255])
    return req
