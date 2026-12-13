"""Approval for hand-marked attendance days (bhoopal, 6 Dec 2026).

A hand mark overrides the automatic attendance result and changes pay:
in-house Half Day / Training / Paid Leave (AttendanceRecord.is_half_day /
is_training_day / is_paid_leave; Paid Leave added 6 Dec 2026: a paid leave
day can be given in any month, but only with approval) and remote Present / Half Day / Absent
(RemoteCallRecord.manual_status). A mark made by anyone who is not a super
admin (views.utils.is_super_admin) is stored as a pending
AttendanceMarkRequest and changes nothing until a super admin approves it.
Since 13 Dec 2026 (bhoopal's standing rule) an approver's own mark is held
too, and nobody approves their own request. Every request and decision is
audited.
"""
import logging

from django.db import transaction
from django.utils import timezone

from .audit import log_audit
from .models import AttendanceMarkRequest as Req
from .models import AttendanceRecord, AuditLog, RemoteCallRecord
from .views.utils import can_approve

logger = logging.getLogger('attendance')


def needs_approval(user):
    """Every hand mark and typed change waits for a second person, an
    approver's own included (bhoopal's standing rule, 13 Dec 2026; before
    that a super admin's own change applied at once)."""
    return True


# --- reading and writing the mark itself -----------------------------------

def inhouse_mark(record):
    if record is None:
        return Req.MARK_NONE
    if record.is_paid_leave:
        return Req.MARK_PAID_LEAVE
    if record.is_training_day:
        return Req.MARK_TRAINING
    if record.is_half_day:
        return Req.MARK_HALF_DAY
    if record.is_work_from_home:
        return Req.MARK_WFH
    return Req.MARK_NONE


def inhouse_flags(mark):
    """(is_half_day, is_training_day, is_paid_leave) for a mark."""
    return (mark == Req.MARK_HALF_DAY, mark == Req.MARK_TRAINING, mark == Req.MARK_PAID_LEAVE)


def _duration(date, first_in, last_out):
    import datetime
    if not (first_in and last_out):
        return None
    return max(datetime.datetime.combine(date, last_out) - datetime.datetime.combine(date, first_in),
               datetime.timedelta(0))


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
def request_mark(person, is_inhouse, date, previous, requested, actor, punch=None, figures=None):
    """Hold a mark (and, in-house, typed punch times; remote, typed call
    figures) for approval. Replaces this day's earlier pending request.
    `punch` = (old_in, old_out, new_in, new_out) when the times were changed;
    `figures` = (old_minutes, old_answered, new_minutes, new_answered)."""
    Req.objects.filter(status=Req.STATUS_PENDING, date=date, **_scope(person, is_inhouse)).update(
        status=Req.STATUS_SUPERSEDED, decided_by=actor, decided_at=timezone.now(),
        decision_reason='Replaced by a newer request')
    extra = {}
    if punch:
        extra = dict(punch_change=True, previous_first_in=punch[0], previous_last_out=punch[1],
                     requested_first_in=punch[2], requested_last_out=punch[3])
    if figures:
        extra.update(figures_change=True, previous_talk_minutes=figures[0],
                     previous_answered_calls=figures[1], requested_talk_minutes=figures[2],
                     requested_answered_calls=figures[3])
    req = Req.objects.create(date=date, previous_mark=previous, requested_mark=requested,
                             requested_by=actor, **extra, **_scope(person, is_inhouse))
    changes = {'mark': [previous, requested]}
    what = req.get_requested_mark_display()
    if punch:
        changes['punch'] = [f'{punch[0]}-{punch[1]}', f'{punch[2]}-{punch[3]}']
        what = (what + ', ' if requested != previous else '') + f'punch times {punch[2]}-{punch[3]}'
    if figures:
        changes['call_figures'] = [f'{figures[0]} min/{figures[1]} calls', f'{figures[2]} min/{figures[3]} calls']
        what = ((what + ', ' if requested != previous else '')
                + f'call figures {figures[2]} min, {figures[3]} answered')
    log_audit(actor, AuditLog.ACTION_CREATE, req, changes=changes,
              note=f'Attendance change requested for {date}: {what} (awaiting approval)'[:255])
    return req


def remote_day_unmarkable(person, date):
    """True on a Sunday, holiday or leave day: the same refusal as
    update_remote_attendance, re-checked at approval because leave or a
    holiday can be added while a request waits. A half mark on a paid
    leave day would pay the day and a half."""
    from .models import AnnualLeave, Holiday
    from .views.utils import get_approved_leave_days
    return bool(
        date.weekday() == 6
        or Holiday.objects.filter(date=date).exists()
        or get_approved_leave_days(person, date, date)
        or AnnualLeave.objects.filter(
            remote_employee=person, start_date__lte=date, end_date__gte=date).exists())


@transaction.atomic
def approve(req, actor):
    req = Req.objects.select_for_update().get(pk=req.pk)
    if req.status != Req.STATUS_PENDING:
        raise ValueError('This request has already been decided.')
    if (not req.is_inhouse and req.requested_mark != Req.MARK_NONE
            and (req.requested_mark != req.previous_mark or not req.figures_change)
            and remote_day_unmarkable(req.remote_employee, req.date)):
        raise ValueError('This day is now a Sunday, holiday or leave day, so it cannot be marked. '
                         'Reject the request instead.')
    if req.is_inhouse and req.requested_mark == Req.MARK_PAID_LEAVE and req.previous_mark != req.requested_mark:
        from .services_leave_overlap import clash
        why = clash(req.employee, True, req.date, req.date)
        if why:
            raise ValueError(f'{why} One day can carry one leave only. Reject the request instead.')
    from payroll.services_corrections import apply_with_correction
    holder = {}

    def _apply():
        holder['record'], holder['before'] = _write_approved(req)

    apply_with_correction(req.employee or req.remote_employee,
                          req.is_inhouse, req.date, _apply, actor,
                          f'Approved hand change to {req.date}')
    record, before = holder['record'], holder['before']
    req.status = Req.STATUS_APPROVED
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.save(update_fields=['status', 'decided_by', 'decided_at'])
    changes = {'mark': [before, req.requested_mark]}
    if req.figures_change:
        changes['call_figures'] = [
            f'{req.previous_talk_minutes} min/{req.previous_answered_calls} calls',
            f'{req.requested_talk_minutes} min/{req.requested_answered_calls} calls']
    log_audit(actor, AuditLog.ACTION_UPDATE, record, changes=changes,
              note=f'Hand mark approved for {req.date} (requested by {req.requested_by})')
    return req


def _write_approved(req):
    """Write an approved request's change to the day. Returns (record, mark before)."""
    if req.is_inhouse:
        half, training, paid_leave = inhouse_flags(req.requested_mark)
        record, _ = AttendanceRecord.objects.get_or_create(employee=req.employee, date=req.date)
        before = inhouse_mark(record)
        if req.requested_mark != req.previous_mark or not req.punch_change:
            record.is_half_day, record.is_training_day, record.is_paid_leave = half, training, paid_leave
            # Half Day, Training, WFH and Paid Leave are mutually exclusive in the editor.
            record.is_work_from_home = req.requested_mark == Req.MARK_WFH
        if req.punch_change:
            record.first_in, record.last_out = req.requested_first_in, req.requested_last_out
            record.work_duration = _duration(req.date, record.first_in, record.last_out)
        record.save()
        from .views.api import recalculate_monthly_summary
        recalculate_monthly_summary(req.employee, req.date.year, req.date.month)
    else:
        record, _ = RemoteCallRecord.objects.get_or_create(employee=req.remote_employee, date=req.date)
        before = remote_mark(record)
        if req.requested_mark != req.previous_mark or not req.figures_change:
            record.manual_status = remote_status(req.requested_mark)
        if req.figures_change:
            import datetime
            stored = record.total_talk_duration
            minutes = req.requested_talk_minutes or 0
            # Whole minutes only on the form: keep the seconds of an unchanged figure.
            if minutes != (int(stored.total_seconds() / 60) if stored else 0):
                record.total_talk_duration = datetime.timedelta(minutes=minutes) if minutes else None
            record.answered_calls = req.requested_answered_calls or 0
        record.save()
    return record, before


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
