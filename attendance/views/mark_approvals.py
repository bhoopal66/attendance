"""Approve or reject held changes (bhoopal, 6 Dec 2026).

Super admins, and admins given the Approvals section: the people whose own
changes apply directly.
"""
import logging

from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

from ..models import AnnualLeaveRequest, AttendanceMarkRequest
from .utils import can_approve

logger = logging.getLogger('attendance')


@login_required
def mark_approvals(request):
    if not can_approve(request.user):
        return render(request, 'attendance/no_access.html', status=403)
    from .. import services_leave_approval as leaves
    from .. import services_mark_approval as marks

    error = ''
    if request.method == 'POST':
        # kind=leave: annual leave from the Annual Leave page; otherwise a hand mark.
        if request.POST.get('kind') == 'leave':
            svc, req = leaves, get_object_or_404(AnnualLeaveRequest, pk=request.POST.get('request_id'))
        elif request.POST.get('kind') == 'bank':
            from payroll import services_submission_approval as subs
            from payroll.models import BankSubmissionChangeRequest
            svc, req = subs, get_object_or_404(BankSubmissionChangeRequest, pk=request.POST.get('request_id'))
        else:
            svc, req = marks, get_object_or_404(AttendanceMarkRequest, pk=request.POST.get('request_id'))
        try:
            if (request.POST.get('action') == 'approve'
                    and req.requested_by == request.user.username):
                raise ValueError('You cannot approve your own request. Ask another approver.')
            from payroll.services_run_workflow import own_record, OWN_RECORD_MSG
            if request.POST.get('action') == 'approve' and own_record(request.user, req.person):
                raise ValueError(OWN_RECORD_MSG)
            if request.POST.get('action') == 'approve':
                svc.approve(req, request.user.username)
            elif request.POST.get('action') == 'reject':
                svc.reject(req, request.user.username, request.POST.get('reason'))
            else:
                raise ValueError('Unknown action.')
            return redirect('mark_approvals')
        except ValueError as e:
            error = str(e)

    qs = AttendanceMarkRequest.objects.select_related('employee', 'remote_employee')
    return render(request, 'attendance/mark_approvals.html', {
        'pending': qs.filter(status=AttendanceMarkRequest.STATUS_PENDING).order_by('requested_at'),
        'recent': qs.exclude(status=AttendanceMarkRequest.STATUS_PENDING).order_by('-decided_at')[:30],
        'leave_pending': AnnualLeaveRequest.objects.filter(
            status=AnnualLeaveRequest.STATUS_PENDING).select_related(
            'employee', 'remote_employee').order_by('requested_at'),
        'leave_recent': AnnualLeaveRequest.objects.exclude(
            status=AnnualLeaveRequest.STATUS_PENDING).select_related(
            'employee', 'remote_employee').order_by('-decided_at')[:30],
        'bank_pending': _bank_requests().filter(status='pending').order_by('requested_at'),
        'bank_recent': _bank_requests().exclude(status='pending').order_by('-decided_at')[:30],
        'error': error,
    })


def _bank_requests():
    from payroll.models import BankSubmissionChangeRequest
    return BankSubmissionChangeRequest.objects.select_related('employee', 'remote_employee', 'bank')
