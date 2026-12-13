"""Pay terms: approvals, the monthly check and the profile save API
(bhoopal, 13 Dec 2026). /payroll/pay-terms/ and /payroll/api/pay-terms/save/."""
import calendar
import json

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST

from attendance.views.utils import has_section_access, section_required


def _payroll_or_employees(user):
    return has_section_access(user, 'payroll') or has_section_access(user, 'employees')


@login_required
@user_passes_test(_payroll_or_employees, login_url='/report/')
@require_POST
def pay_terms_save(request):
    from attendance.models import Employee, RemoteEmployee
    from . import services_pay_terms as pt
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Invalid data'}, status=400)
    model = Employee if data.get('emp_type') == 'inhouse' else RemoteEmployee
    person = model.objects.filter(pk=data.get('employee_id')).first()
    if person is None:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
    try:
        terms, applied = pt.request_change(person, data, request.user)
    except ValueError as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)
    return JsonResponse({'success': True, 'applied': applied, 'id': terms.pk,
                         'message': ('Saved. The profile salary is now %s.' % terms.monthly_salary if applied else
                                     'Saved for approval by an admin or super admin.')})


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def pay_terms(request):
    from . import services_pay_terms as pt
    from .models import PayTerms, PayTermsReview
    today = timezone.localdate()
    try:
        year = int(request.GET.get('year') or request.POST.get('year') or today.year)
        month = int(request.GET.get('month') or request.POST.get('month') or today.month)
    except ValueError:
        year, month = today.year, today.month
    error = message = ''
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'confirm_month':
            try:
                review = pt.confirm_review(year, month, request.user, request.POST.get('note', ''))
                message = 'Month checked. ' + review.email_status
            except ValueError as exc:
                error = str(exc)
        elif action == 'resend':
            review = PayTermsReview.objects.filter(year=year, month=month).first()
            if review:
                pt.send_review_email(review)
                message = review.email_status
        else:
            terms = PayTerms.objects.filter(pk=request.POST.get('id')).first()
            if terms is None:
                error = 'Change not found.'
            elif action == 'approve':
                error = pt.approve(terms, request.user) or ''
                message = '' if error else 'Approved. The profile salary has been updated.'
            elif action == 'reject':
                error = pt.reject(terms, request.user, request.POST.get('reason', '')) or ''
                message = '' if error else 'Rejected.'
    pending = (PayTerms.objects.filter(status=PayTerms.STATUS_PENDING)
               .select_related('employee', 'remote_employee').order_by('requested_at'))
    return render(request, 'payroll/pay_terms.html', {
        'year': year, 'month': month, 'month_name': calendar.month_name[month],
        'pending': pending, 'changes': pt.changes_for_month(year, month),
        'missing': pt.missing_terms(year, month),
        'review': PayTermsReview.objects.filter(year=year, month=month).first(),
        'cutoff': pt.cutoff_date(year, month), 'past_cutoff': pt.past_cutoff(year, month),
        'recipients': pt.recipients(), 'error': error, 'message': message,
    })
