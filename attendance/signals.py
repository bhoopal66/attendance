"""
MonthlySummary invalidation.

`MonthlySummary` is a cache, and payroll reads it for every employee on a
calendar-month salary cycle — which is nearly everyone. Before this module
nothing invalidated it: it was written only by `manage.py
recalculate_summaries` and by the single-day attendance-edit API. Assigning
annual leave, approving a leave request, declaring a public holiday or
uploading a month of punches all left the stored numbers untouched, so a
month could be summarised and then paid out against figures that no longer
matched the data. That is how one employee's unpaid leave day escaped
deduction (Feb 2026).

Every input to the calculation now marks its employee-month dirty, and the
dirty set is recomputed once on transaction commit — so a bulk upload of a
month of punches costs one recalculation per employee-month, not one per row.

Handlers never raise: a failed cache refresh must not roll back the real
mutation it was triggered by. Payroll additionally computes these figures
live (`services_summary.compute`) rather than trusting the stored row, so a
missed refresh here can no longer become a wrong salary — this keeps the
stored rows honest for the reports and exports that read them.

Wired via attendance/apps.py AttendanceConfig.ready().
"""

import logging
import threading

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

logger = logging.getLogger('attendance')

_state = threading.local()


def _pending():
    if not hasattr(_state, 'months'):
        _state.months = set()
    return _state.months


def _flush():
    """Recompute every employee-month marked dirty in this transaction."""
    months = _pending()
    _state.months = set()
    if not months:
        return

    from .models import Employee
    from . import services_summary

    employees = {e.id: e for e in Employee.objects.filter(
        id__in={emp_id for emp_id, _, _ in months}
    )}
    for emp_id, year, month in sorted(months):
        employee = employees.get(emp_id)
        if employee is None:
            continue
        try:
            services_summary.store(employee, year, month)
        except Exception:
            logger.exception(
                "MonthlySummary refresh failed for employee=%s %s-%s",
                emp_id, year, month,
            )


def _mark(employee_id, start_date, end_date=None):
    """Mark every calendar month between start_date and end_date dirty."""
    if not employee_id or start_date is None:
        return
    end_date = end_date or start_date
    if end_date < start_date:
        start_date, end_date = end_date, start_date

    months = _pending()
    year, month = start_date.year, start_date.month
    # Guard against a nonsense date range (bad import data) spinning forever.
    for _ in range(120):
        if (year, month) > (end_date.year, end_date.month):
            break
        months.add((employee_id, year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)

    # Registered on every mark rather than once per batch behind a "already
    # scheduled" flag: such a flag survives a rollback (the callback it was
    # guarding is discarded with the transaction), which would leave the flag
    # stuck on and silently disable summary refresh for the rest of that
    # worker's life. _flush drains the set, so the extra registrations after
    # the first are no-ops. robust=True keeps one failure from suppressing
    # unrelated on_commit callbacks.
    transaction.on_commit(_flush, robust=True)


def _mark_all_employees(start_date, end_date=None):
    """A holiday moves the working-day count for everyone, not one person."""
    from .models import Employee
    for emp_id in Employee.objects.values_list('id', flat=True):
        _mark(emp_id, start_date, end_date)


def _safe(handler):
    """A cache refresh must never break the write that triggered it."""
    def wrapper(*args, **kwargs):
        try:
            handler(*args, **kwargs)
        except Exception:
            logger.exception("MonthlySummary invalidation signal failed")
    wrapper.__name__ = handler.__name__
    return wrapper


def register():
    # weak=False is required: these receivers are locals of this function, and
    # Django holds receivers weakly by default — they would be garbage
    # collected the moment register() returns, silently disconnecting.
    from .models import (
        AnnualLeave, AttendanceRecord, Holiday, LeaveRequest,
    )

    from .models import RemoteEmployee

    @receiver(post_save, sender=RemoteEmployee, weak=False, dispatch_uid='remote_cycle_new')
    def _remote_created(sender, instance, created, raw=False, **kwargs):
        # New remote staff are paid on the calendar month (bhoopal, 12 Dec 2026).
        if created and not raw:
            try:
                from .services_salary_cycle import start_new_remote_on_calendar_month
                start_new_remote_on_calendar_month(instance)
            except Exception:
                logger.exception('Could not set calendar-month pay cycle for new remote employee %s',
                                  instance.pk)

    @receiver(post_save, sender=AttendanceRecord, weak=False, dispatch_uid='summary_att_save')
    @receiver(post_delete, sender=AttendanceRecord, weak=False, dispatch_uid='summary_att_del')
    @_safe
    def _attendance_changed(sender, instance, **kwargs):
        _mark(instance.employee_id, instance.date)

    @receiver(post_save, sender=AnnualLeave, weak=False, dispatch_uid='summary_al_save')
    @receiver(post_delete, sender=AnnualLeave, weak=False, dispatch_uid='summary_al_del')
    @_safe
    def _annual_leave_changed(sender, instance, **kwargs):
        _mark(instance.employee_id, instance.start_date, instance.end_date)

    @receiver(post_save, sender=LeaveRequest, weak=False, dispatch_uid='summary_lr_save')
    @receiver(post_delete, sender=LeaveRequest, weak=False, dispatch_uid='summary_lr_del')
    @_safe
    def _leave_request_changed(sender, instance, **kwargs):
        # Fires on submit and on approve/reject alike: only approved requests
        # count as paid leave, so both the grant and its withdrawal matter.
        # A remote employee's request has employee_id None and _mark returns
        # early — deliberate: MonthlySummary is an in-house cache, and remote
        # figures are computed live rather than read from a stored row.
        _mark(instance.employee_id, instance.start_date, instance.end_date)

    @receiver(post_save, sender=Holiday, weak=False, dispatch_uid='summary_hol_save')
    @receiver(post_delete, sender=Holiday, weak=False, dispatch_uid='summary_hol_del')
    @_safe
    def _holiday_changed(sender, instance, **kwargs):
        _mark_all_employees(instance.date)
