"""WPS SIF page and download (bhoopal, 13 Dec 2026): /payroll/wps/<y>/<m>/."""
import calendar

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import HttpResponse
from django.shortcuts import render

from attendance.views.utils import section_required


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def wps_sif(request, year, month):
    from attendance.audit import log_audit
    from attendance.models import AuditLog
    from . import services_run_workflow as wf
    from . import services_wps_sif as sif
    from .models import PayrollRun
    run = PayrollRun.objects.filter(year=year, month=month).first()
    data = sif.build(run)
    est = request.GET.get('establishment')
    if est is not None:
        if not wf.has_role(request.user, wf.ROLE_ACCOUNTS):
            return HttpResponse('The WPS file is made by Accounts. Ask %s.'
                                % wf._who(wf.ROLE_ACCOUNTS), status=403, content_type='text/plain')
        f = data['files'].get(est)
        if data['errors'] or (f is not None and f['blocked']):
            return HttpResponse('The WPS file cannot be made until every problem on the page for '
                                'it is fixed.', status=400, content_type='text/plain')
        if f is None:
            return HttpResponse('No such establishment in this month.', status=404,
                                content_type='text/plain')
        log_audit(request.user.username, AuditLog.ACTION_VIEW, run,
                  changes={'wps_file': [None, f['filename']]},
                  note=(f"WPS file {f['filename']} made from the sealed figures: "
                        f"{f['count']} employees ({f['group']} visas), AED {f['total']:.2f}")[:255])
        resp = HttpResponse(f['content'], content_type='text/plain; charset=utf-8')
        resp['Content-Disposition'] = f'attachment; filename="{f["filename"]}"'
        return resp
    return render(request, 'payroll/wps_sif.html', dict(
        data, run=run, year=year, month=month, month_name=calendar.month_name[month],
        can_download=wf.has_role(request.user, wf.ROLE_ACCOUNTS)))
