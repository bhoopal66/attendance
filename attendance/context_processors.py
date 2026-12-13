"""
Context processors for the attendance app.
These make data available to all templates.
"""

import datetime

from .models import EarlyLeaveRequest
from .views.utils import get_user_nav_sections, has_section_access, MONTH_CHOICES, YEAR_RANGE


# A request can reach template rendering WITHOUT `request.user`: when Django
# rejects it before AuthenticationMiddleware runs (a disallowed Host header is
# the common case), the 400 page is still rendered with these processors.
# Reading `request.user` unguarded there turned every such 400 into a 500.


def pending_requests_processor(request):
    """
    Add pending on-duty requests count and list to all templates.
    Only for users with access to the On-Duty Requests page.
    """
    user = getattr(request, 'user', None)
    if user is not None and has_section_access(user, 'on_duty_requests'):
        pending_requests = EarlyLeaveRequest.objects.filter(
            status='pending'
        ).order_by('-request_date', '-id')
        return {
            'nav_pending_requests': pending_requests,
            'nav_pending_count': pending_requests.count()
        }
    return {
        'nav_pending_requests': [],
        'nav_pending_count': 0
    }


def nav_sections_processor(request):
    """Expose the set of sidebar page keys the current user may access."""
    user = getattr(request, 'user', None)
    if user is None:
        return {'nav_sections': set()}
    return {'nav_sections': get_user_nav_sections(user)}


def global_period_processor(request):
    """Expose the app-wide working month/year (session-backed) for the sidebar
    period selector, so it stays in sync with whatever month/year the report
    or payroll pages currently have selected."""
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {}
    now = datetime.datetime.now()
    session = request.session
    return {
        'global_selected_month': session.get('selected_month') or now.month,
        'global_selected_year': session.get('selected_year') or now.year,
        'global_month_choices': MONTH_CHOICES,
        'global_year_choices': YEAR_RANGE,
    }


def mark_approvals_processor(request):
    """Pending hand-mark approvals, for super admins (bhoopal, 6 Dec 2026)."""
    from .views.utils import can_approve
    user = getattr(request, 'user', None)
    if user is None or not can_approve(user):
        return {'nav_is_super_admin': False, 'nav_mark_pending_count': 0}
    from .models import AnnualLeaveRequest, AttendanceMarkRequest
    from payroll.models import BankSubmissionChangeRequest
    return {
        'nav_is_super_admin': True,
        # Hand marks plus annual leave waiting for approval (6 Dec 2026).
        'nav_mark_pending_count': AttendanceMarkRequest.objects.filter(
            status=AttendanceMarkRequest.STATUS_PENDING).count()
            + AnnualLeaveRequest.objects.filter(
                status=AnnualLeaveRequest.STATUS_PENDING).count()
            + BankSubmissionChangeRequest.objects.filter(status='pending').count(),
    }


def hr_requests_processor(request):
    """HR change requests waiting on this user (bhoopal, 12 Dec 2026)."""
    user = getattr(request, 'user', None)
    if user is None or not getattr(user, 'is_authenticated', False):
        return {'nav_hr_requests_visible': False, 'nav_hr_requests_count': 0}
    from .views.hr_requests import may_open
    if not may_open(user):
        return {'nav_hr_requests_visible': False, 'nav_hr_requests_count': 0}
    from . import services_hr_requests as hr
    try:
        count = len(hr.waiting_for(user))
    except Exception:                                           # noqa: BLE001
        count = 0
    return {'nav_hr_requests_visible': True, 'nav_hr_requests_count': count}


def inbox_processor(request):
    """Total waiting in the one inbox for this user (bhoopal, 13 Dec 2026)."""
    user = getattr(request, 'user', None)
    if user is None or not getattr(user, 'is_authenticated', False) or not user.is_superuser:
        return {'nav_inbox_count': 0}
    from . import services_inbox
    try:
        return {'nav_inbox_count': services_inbox.count_for(user)}
    except Exception:                                           # noqa: BLE001
        return {'nav_inbox_count': 0}
