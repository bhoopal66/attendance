"""
Deductions tab — per-employee ledger endpoint.

The Deductions tab lists employees; opening one fetches that employee's whole
month-by-month account from here. Fetched rather than embedded in the
dashboard page: the ledger covers an employee's entire history, and rendering
every employee's history into a page that already carries six payroll sections
would multiply its size for data almost none of which is looked at.

Access: the 'payroll' section grant, the same gate as the dashboard the tab
lives on.
"""

import logging

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from attendance.views.utils import section_required

from .services_deduction_ledger import employee_ledger

logger = logging.getLogger('payroll')


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_GET
def deduction_ledger_api(request, emp_type, emp_id):
    if emp_type not in ('inhouse', 'remote'):
        return JsonResponse({'success': False, 'error': 'Unknown employee type.'}, status=400)

    try:
        year = int(request.GET.get('year') or 0) or None
        month = int(request.GET.get('month') or 0) or None
    except (TypeError, ValueError):
        year = month = None

    ledger = employee_ledger(emp_type, emp_id, year, month)
    if ledger is None:
        return JsonResponse({'success': False, 'error': 'Employee not found.'}, status=404)

    return JsonResponse({'success': True, 'ledger': ledger})
