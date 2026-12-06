"""Approval for annual leave entered on the Annual Leave page (bhoopal, 6 Dec 2026).

Annual leave changes pay, so it counts only with an admin's permission:
leave entered by anyone who is not a super admin (views.utils.is_super_admin)
is held as a pending AnnualLeaveRequest and creates nothing until a super
admin approves it. Approval creates the AnnualLeave row from the values frozen
in the request, so every reader of AnnualLeave (payroll, calendars, leave
balance, EOS) sees approved leave only. Every request and decision is audited.
"""
from django.db import transaction
from django.utils import timezone

from .audit import log_audit
from .models import AnnualLeave, AuditLog
from .models import AnnualLeaveRequest as Req


def create_leave(person_kwargs, start_date, end_date, is_paid, pct, reason, admin_notes):
    return AnnualLeave.objects.create(
        **person_kwargs, start_date=start_date, end_date=end_date, is_paid=is_paid,
        salary_percentage=pct if is_paid else 0, reason=reason, admin_notes=admin_notes)


def request_leave(person_kwargs, start_date, end_date, is_paid, pct, reason, admin_notes, actor):
    req = Req.objects.create(
        **person_kwargs, start_date=start_date, end_date=end_date, is_paid=is_paid,
        salary_percentage=pct if is_paid else 0, reason=reason, admin_notes=admin_notes,
        requested_by=actor)
    log_audit(actor, AuditLog.ACTION_CREATE, req,
              changes={'dates': [None, f'{start_date}..{end_date}'],
                       'paid': [None, f"{'paid' if is_paid else 'unpaid'} {req.salary_percentage}%"]},
              note=f'Annual leave requested {start_date} to {end_date} (awaiting approval)')
    return req


@transaction.atomic
def approve(req, actor):
    req = Req.objects.select_for_update().get(pk=req.pk)
    if req.status != Req.STATUS_PENDING:
        raise ValueError('This request has already been decided.')
    person = {'employee': req.employee} if req.is_inhouse else {'remote_employee': req.remote_employee}
    overlap = AnnualLeave.objects.filter(
        **person, start_date__lte=req.end_date, end_date__gte=req.start_date).exists()
    if overlap:
        raise ValueError('This employee already has annual leave on some of these days. '
                         'Reject the request, or remove the other leave first.')
    al = create_leave(person, req.start_date, req.end_date, req.is_paid,
                      req.salary_percentage, req.reason, req.admin_notes)
    req.status = Req.STATUS_APPROVED
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.annual_leave = al
    req.save(update_fields=['status', 'decided_by', 'decided_at', 'annual_leave'])
    log_audit(actor, AuditLog.ACTION_CREATE, al,
              note=f'Annual leave approved {req.start_date} to {req.end_date} (requested by {req.requested_by})')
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
              note=f'Annual leave request rejected: {reason}'[:255])
    return req


def pending_count():
    return Req.objects.filter(status=Req.STATUS_PENDING).count()
