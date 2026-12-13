"""Upload register page (phase 4, 12 Dec 2026): read-only list of every
source-data upload, newest first."""
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import HttpResponseForbidden
from django.shortcuts import render

from ..models import UploadRecord
from .utils import has_section_access


@login_required
def upload_register(request):
    if not (has_section_access(request.user, 'upload') or has_section_access(request.user, 'audit_log')):
        return HttpResponseForbidden('You need the Upload Data or Audit Log section.')
    qs = UploadRecord.objects.all()
    kind = request.GET.get('kind') or ''
    if kind:
        qs = qs.filter(kind=kind)
    page = Paginator(qs, 100).get_page(request.GET.get('page'))
    return render(request, 'attendance/upload_register.html', {
        'page': page, 'kind': kind, 'kinds': UploadRecord.KIND_CHOICES,
    })
