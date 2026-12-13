"""Run the checking agents right after a change (bhoopal, 13 Dec 2026).

Only the cheap agents, and only for the person and month the change is in.
Bulk updates and uploads (which save without signals or in thousands) are
covered by the nightly `run_checks`."""
from django.db.models.signals import post_save


def _hook(person, year, month):
    from .services_checks import run_after_change
    try:
        run_after_change(person, year, month)
    except Exception:                                               # noqa: BLE001
        import logging
        logging.getLogger('attendance').exception('checks after change failed')


def register():
    from payroll.models import BankSubmission, DeductionEntry, PaidSalaryRecord, PayTerms
    from .models import AttendanceMarkRequest

    def entry(sender, instance, **kw):
        _hook(instance.employee or instance.remote_employee, instance.start_year, instance.start_month)

    def per_month(sender, instance, **kw):
        _hook(instance.employee or instance.remote_employee, instance.year, instance.month)

    def terms(sender, instance, **kw):
        if instance.status == PayTerms.STATUS_APPROVED:
            _hook(instance.employee or instance.remote_employee,
                  instance.effective_year, instance.effective_month)

    def mark(sender, instance, **kw):
        if instance.status == AttendanceMarkRequest.STATUS_APPROVED:
            _hook(instance.employee or instance.remote_employee,
                  instance.date.year, instance.date.month)

    post_save.connect(entry, sender=DeductionEntry, weak=False, dispatch_uid='checks_entry')
    post_save.connect(per_month, sender=BankSubmission, weak=False, dispatch_uid='checks_bank')
    post_save.connect(per_month, sender=PaidSalaryRecord, weak=False, dispatch_uid='checks_paid')
    post_save.connect(terms, sender=PayTerms, weak=False, dispatch_uid='checks_terms')
    post_save.connect(mark, sender=AttendanceMarkRequest, weak=False, dispatch_uid='checks_mark')
