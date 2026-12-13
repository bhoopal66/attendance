"""Second-person check for settings without a request model of their own.

bhoopal's standing rule (13 Dec 2026): every input and every edit to an input
needs a second person's approval, a check and an audit entry with date and
time. `request()` records the change and writes nothing else; `decide()` lets
someone who may approve (super admin, or an admin with the Approvals section)
and who is not the asker approve or reject it; approval runs the applier
registered for the kind, in one transaction. Every step is audited and
stamped on the row's `history`.

An applier takes (change, actor) and writes the change; it raises
ValidationError to refuse (e.g. the month has closed since it was asked),
which leaves the change `failed` with the reason, never half-applied.
"""
import logging

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .audit import log_audit
from .models import HeldChange

logger = logging.getLogger('attendance')

APPLIERS = {}
LABELS = {}

HELD_MESSAGE = ('Saved as a request. It takes effect once a second person approves it '
                '(Inbox, or Held changes).')


def register(kind, label):
    def deco(fn):
        APPLIERS[kind] = fn
        LABELS[kind] = label
        return fn
    return deco


def _stamp(change, step, by, note=''):
    trail = list(HeldChange.objects.filter(pk=change.pk).values_list('history', flat=True).first() or []) \
        if change.pk else list(change.history or [])
    trail.append({'step': step, 'by': by, 'at': timezone.now().isoformat(), 'note': note})
    change.history = trail


def username(user):
    return getattr(user, 'username', None) or str(user or 'system')


def request(kind, target, payload, actor, summary, previous=None, reason=''):
    """Hold a change for a second person. Supersedes a pending one for the same target."""
    if kind not in APPLIERS:
        raise ValidationError(f'No applier for held change "{kind}".')
    by = username(actor)
    with transaction.atomic():
        for old in HeldChange.objects.select_for_update().filter(
                kind=kind, target=target, status=HeldChange.STATUS_PENDING):
            old.status = HeldChange.STATUS_SUPERSEDED
            _stamp(old, 'superseded', by, 'A newer request for the same item was made.')
            old.save(update_fields=['status', 'history'])
        change = HeldChange(kind=kind, target=target, payload=payload or {},
                            previous=previous or {}, summary=summary[:300],
                            reason=reason or '', requested_by=by)
        _stamp(change, 'requested', by, reason or '')
        change.save()
    log_audit(by, 'create', change, changes={'requested': [previous or None, payload]},
              note=f'Held for a second person: {summary}')
    return change


def pending(kind=None, target=None):
    qs = HeldChange.objects.filter(status=HeldChange.STATUS_PENDING)
    if kind:
        qs = qs.filter(kind=kind)
    if target:
        qs = qs.filter(target=target)
    return qs.order_by('requested_at')


def refusal(change, user):
    """Why this user may not decide this change, or '' if they may."""
    from .views.utils import can_approve
    if change.status != HeldChange.STATUS_PENDING:
        return 'This request has already been decided.'
    if not can_approve(user):
        return 'Only a super admin, or an admin with the Approvals section, may decide this.'
    if username(user) == change.requested_by:
        return 'You asked for this change, so someone else must approve it.'
    return ''


def decide(change, user, approve, note=''):
    """Approve (and apply) or reject. Returns the change; raises ValidationError to refuse."""
    why = refusal(change, user)
    if why:
        raise ValidationError(why)
    by = username(user)
    if not approve and not (note or '').strip():
        raise ValidationError('Give a reason for rejecting.')
    now = timezone.now()
    if not approve:
        change.status = HeldChange.STATUS_REJECTED
        change.decided_by, change.decided_at, change.decision_note = by, now, note
        _stamp(change, 'rejected', by, note)
        change.save()
        log_audit(by, 'update', change, changes={'status': ['pending', 'rejected']},
                  note=f'Held change rejected: {change.summary}. {note}'.strip())
        return change
    try:
        with transaction.atomic():
            APPLIERS[change.kind](change, by)
            change.status = HeldChange.STATUS_APPROVED
            change.decided_by, change.decided_at, change.decision_note = by, now, note
            _stamp(change, 'approved', by, note)
            change.save()
    except ValidationError as exc:
        change.refresh_from_db()
        change.status = HeldChange.STATUS_FAILED
        change.decided_by, change.decided_at = by, now
        change.apply_error = '; '.join(exc.messages)
        _stamp(change, 'failed', by, change.apply_error)
        change.save()
        log_audit(by, 'update', change, changes={'status': ['pending', 'failed']},
                  note=f'Held change approved but refused: {change.summary}. {change.apply_error}')
        raise
    log_audit(by, 'update', change, changes={'status': ['pending', 'approved'],
                                             'applied': [change.previous or None, change.payload]},
              note=f'Held change approved and applied: {change.summary}. Asked by {change.requested_by}.')
    return change
