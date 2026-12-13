"""Run the Submission Tracker import from the app (phase 4, 12 Dec 2026).
Approvers only: an import applies counts directly."""
import json

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from attendance.views.utils import can_approve


@login_required
@require_POST
def tracker_import(request):
    from . import services_tracker_import as tracker
    if not can_approve(request.user):
        return JsonResponse({'success': False, 'error': 'Only a super admin, or an admin with the '
                             'Approvals section, can import from the Submission Tracker.'}, status=403)
    try:
        data = json.loads(request.body or b'{}') if request.content_type == 'application/json' else request.POST
        year, month = int(data.get('year')), int(data.get('month'))
        if not (2020 <= year <= 2100 and 1 <= month <= 12):
            raise ValueError
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid year/month'}, status=400)
    try:
        stats = tracker.run_import(year, month, request.user.username)
    except tracker.TrackerNotConfigured as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=503)
    except tracker.TrackerError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=502)
    return JsonResponse({'success': True, 'stats': stats})
