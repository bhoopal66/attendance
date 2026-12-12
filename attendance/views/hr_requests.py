"""HR Requests: salary and job changes waiting for approval (bhoopal, 12 Dec 2026).

Flow 4 of the HRMS workflow: a change is submitted, each step of its chain
(HR, then Director) decides in order, and only then is it applied. This page is
the inbox for those decisions and the record of what was decided.
"""
import logging

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render

from .. import services_hr_requests as hr
from .utils import has_section_access

logger = logging.getLogger('attendance')


def may_open(user):
    return has_section_access(user, 'employees') or bool(hr.user_role(user))


@login_required
def hr_requests(request):
    from ..models import ApprovalRequest
    if not may_open(request.user):
        return render(request, 'attendance/no_access.html', status=403)

    error = ''
    if request.method == 'POST':
        req = get_object_or_404(hr.hr_requests(), pk=request.POST.get('request_id'))
        action = request.POST.get('action')
        note = (request.POST.get('reason') or '').strip()
        try:
            if action == 'approve':
                hr.decide(request.user, req, True, note)
            elif action == 'reject':
                hr.decide(request.user, req, False, note)
            elif action == 'cancel':
                hr.cancel(request.user, req, note)
            else:
                raise ValidationError('Unknown action.')
            return redirect('hr_requests')
        except ValidationError as exc:
            error = '; '.join(exc.messages)

    def rows(qs):
        out = []
        for r in qs:
            out.append({'req': r, 'label': hr.TYPE_LABELS.get(r.request_type, r.request_type),
                        'steps': sorted(r.steps.all(), key=lambda s: s.sequence),
                        'step': r.pending_step,
                        'can_decide': hr.can_decide(request.user, r),
                        'can_cancel': hr.can_cancel(request.user, r)})
        return out

    pending = hr.hr_requests().filter(status=ApprovalRequest.STATUS_PENDING).order_by('submitted_at')
    done = hr.hr_requests().exclude(status=ApprovalRequest.STATUS_PENDING).order_by('-decided_at')[:40]
    pending_rows = rows(pending)
    return render(request, 'attendance/hr_requests.html', {
        'mine': [r for r in pending_rows if r['can_decide']],
        'others': [r for r in pending_rows if not r['can_decide']],
        'done': rows(done),
        'error': error,
    })
