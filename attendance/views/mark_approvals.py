"""Approve or reject hand-marked attendance days (bhoopal, 6 Dec 2026).

Super admins only: they are the people whose own marks apply directly.
"""
import logging

from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

from ..models import AnnualLeaveRequest, AttendanceMarkRequest
from .utils import is_super_admin

logger = logging.getLogger('attendance')


@login_required
def mark_approvals(request):
    if not is_super_admin(request.user):
        return render(request, 'attendance/no_access.html', status=403)
    from .. import services_leave_approval as leaves
    from .. import services_mark_approval as marks

    error = ''
    if request.method == 'POST':
        # kind=leave: annual leave from the Annual Leave page; otherwise a hand mark.
        if request.POST.get('kind') == 'leave':
            svc, req = leaves, get_object_or_404(AnnualLeaveRequest, pk=request.POST.get('request_id'))
        else:
            svc, req = marks, get_object_or_404(AttendanceMarkRequest, pk=request.POST.get('request_id'))
        try:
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
        'error': error,
    })
