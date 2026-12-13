"""HR check of hand-entered additions, advances, deductions and waivers
(phase 6, 12 Dec 2026): /payroll/deductions/awaiting/."""
from django.contrib.auth.decorators import login_required, user_passes_test
from django.shortcuts import render

from attendance.views.utils import section_required


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def awaiting_check(request):
    from .models import DeductionCarryover, DeductionEntry, LoanInstallment
    from . import services_deduction_confirm as dc
    error = message = ''
    if request.method == 'POST':
        action, kind = request.POST.get('action'), request.POST.get('kind', 'entry')
        try:
            pk = int(request.POST.get('id'))
        except (TypeError, ValueError):
            pk = None
        if kind == 'installment':
            inst = LoanInstallment.objects.select_related('loan').filter(pk=pk).first()
            if inst is None:
                error = 'Instalment not found.'
            elif action == 'confirm':
                error = dc.confirm_installment_waiver(inst, request.user) or ''
                message = '' if error else 'Instalment waived.'
            else:
                error = dc.reject_installment_waiver(inst, request.user,
                                                     request.POST.get('reason', '')) or ''
                message = '' if error else 'Waiver rejected; the instalment is still recovered.'
        elif kind == 'waiver':
            co = DeductionCarryover.objects.filter(pk=pk).first()
            if co is None or not dc.waiver_pending(co):
                error = 'That waiver request is no longer waiting.'
            elif action == 'confirm':
                error = dc.confirm_waiver(co, request.user) or ''
                message = '' if error else 'Waiver confirmed.'
            else:
                refused = dc.confirm_refusal(request.user, co.waiver_requested_by)
                if refused:
                    error = refused
                elif not (request.POST.get('reason') or '').strip():
                    error = 'Give a reason for rejecting it.'
                else:
                    dc.clear_waiver_request(co, request.user,
                                            'rejected: ' + request.POST['reason'].strip())
                    message = 'Waiver request rejected; the balance is still recovered.'
        else:
            entry = DeductionEntry.all_objects.filter(pk=pk).first()
            if entry is None:
                error = 'Entry not found.'
            elif action == 'confirm':
                error = dc.confirm(entry, request.user) or ''
                message = '' if error else 'Confirmed. It now counts in pay.'
            else:
                error = dc.reject(entry, request.user, request.POST.get('reason', '')) or ''
                message = '' if error else 'Rejected. It does not count in pay.'
    pending = (DeductionEntry.all_objects.filter(status=DeductionEntry.STATUS_PENDING)
               .select_related('employee', 'remote_employee').order_by('created_at'))
    waivers = [co for co in DeductionCarryover.objects.exclude(waiver_requested_by='')
               .filter(is_skipped=False).select_related('employee', 'remote_employee')]
    inst_waivers = (LoanInstallment.objects.exclude(waiver_requested_by='')
                    .filter(status__in=[LoanInstallment.STATUS_SCHEDULED, LoanInstallment.STATUS_POSTED])
                    .select_related('loan', 'loan__employee', 'loan__remote_employee')
                    .order_by('waiver_requested_at'))
    recent = (DeductionEntry.all_objects.filter(status=DeductionEntry.STATUS_REJECTED)
              .select_related('employee', 'remote_employee').order_by('-confirmed_at')[:20])
    return render(request, 'payroll/deductions_awaiting.html', {
        'pending': pending, 'waivers': waivers, 'inst_waivers': inst_waivers, 'recent_rejected': recent,
        'error': error, 'message': message})
