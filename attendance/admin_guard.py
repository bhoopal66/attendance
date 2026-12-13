"""Phase 7 (12 Dec 2026): Django Admin can't be used to go round the payroll
controls. For anyone but a super admin, every payroll model and the
attendance/employee models that move pay are read-only in Django Admin.
Called once from the project urls, after every admin.py has registered."""
from django.contrib import admin

CONTROLLED_ATTENDANCE_MODELS = {
    'employee', 'remoteemployee', 'attendancerecord', 'remotecallrecord', 'salarystructure',
    'attendancemarkrequest', 'annualleave', 'annualleaverequest', 'leaverequest',
    'auditlog', 'uploadrecord', 'approvalrequest', 'approvalstep', 'approvalchain',
    'approvalchainstep', 'salarycyclehistory', 'salarycyclegroupdefault', 'salarycycledefault',
    'employercostsetup', 'recoverable', 'monthlysummary', 'remotemonthlysummary',
}


def _controlled(model):
    meta = model._meta
    return meta.app_label == 'payroll' or (
        meta.app_label == 'attendance' and meta.model_name in CONTROLLED_ATTENDANCE_MODELS)


def _guard(model_admin):
    from attendance.views.utils import is_super_admin
    for name in ('has_add_permission', 'has_change_permission', 'has_delete_permission'):
        original = getattr(model_admin, name)

        def wrapped(request, *args, _orig=original, **kwargs):
            if not is_super_admin(request.user):
                return False
            return _orig(request, *args, **kwargs)
        setattr(model_admin, name, wrapped)


def apply(site=None):
    site = site or admin.site
    for model, model_admin in list(site._registry.items()):
        if _controlled(model) and not getattr(model_admin, '_payroll_guarded', False):
            _guard(model_admin)
            model_admin._payroll_guarded = True
