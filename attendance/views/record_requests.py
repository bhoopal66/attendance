"""Approve or reject held merges, links and unlinks of employee records
(bhoopal, 14 Dec 2026). Anyone with the Employees section can see the list
and withdraw their own request; only an approver who did not ask decides."""
from django.contrib.auth.decorators import login_required, user_passes_test
from django.shortcuts import get_object_or_404, redirect, render

from ..models import RecordChangeRequest
from .utils import can_approve, section_required


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def record_requests(request):
    from .. import services_record_requests as rr
    error = ''
    if request.method == 'POST':
        req = get_object_or_404(RecordChangeRequest, pk=request.POST.get('request_id'))
        try:
            if request.POST.get('action') == 'approve':
                rr.approve(req, request.user)
            elif request.POST.get('action') == 'reject':
                rr.reject(req, request.user, request.POST.get('reason'))
            else:
                raise ValueError('Unknown action.')
            return redirect('record_requests')
        except ValueError as exc:
            error = str(exc)
    qs = RecordChangeRequest.objects.all()
    return render(request, 'attendance/record_requests.html', {
        'pending': qs.filter(status=RecordChangeRequest.STATUS_PENDING).order_by('requested_at'),
        'recent': qs.exclude(status=RecordChangeRequest.STATUS_PENDING).order_by('-decided_at')[:30],
        'may_decide': can_approve(request.user),
        'error': error,
    })
