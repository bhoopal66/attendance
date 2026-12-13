"""Payment check page (phase 5, 12 Dec 2026): /payroll/payments/<y>/<m>/."""
import calendar

from django.contrib.auth.decorators import login_required, user_passes_test
from django.shortcuts import render

from attendance.views.utils import section_required


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def payment_check(request, year, month):
    from . import services_payment_recon as recon
    from attendance.models import UploadRecord
    from attendance.services_upload_register import register
    data = recon.month_payments(year, month)
    statement, error = None, ''
    if request.method == 'POST' and request.FILES.get('statement'):
        f = request.FILES['statement']
        try:
            lines = recon.parse_statement(f)
            statement = recon.match_statement(data['refs'], lines)
            upload = register(request.user, UploadRecord.KIND_BANK_STATEMENT, f, period=f'{year}-{month:02d}',
                     rows_saved=len(lines),
                     note=(f"{len(lines)} statement lines; "
                           f"{sum(1 for s in statement if s['status'] == 'Matched')} references matched, "
                           f"{sum(1 for s in statement if s['status'] != 'Matched')} not matched: "
                           + ', '.join(f"{s['ref']} ({s['status']})" for s in statement
                                       if s['status'] != 'Matched')))
            recon.save_statement_lines(year, month, lines, statement, request.user, upload=upload)
        except ValueError as e:
            error = str(e)
            register(request.user, UploadRecord.KIND_BANK_STATEMENT, f, period=f'{year}-{month:02d}',
                     ok=False, note=error)
    return render(request, 'payroll/payment_check.html', dict(
        data, year=year, month=month, month_name=calendar.month_name[month],
        statement=statement, error=error, saved_checks=recon.saved_checks(year, month)))
