"""
API endpoints for attendance management.
Handles attendance updates, request approval, and related API calls.
"""

import json
import datetime
import logging
from datetime import timedelta

from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.auth.decorators import login_required, user_passes_test

from ..audit import log_audit
from ..models import (
    AnnualLeave, AttendanceRecord, AuditLog, EarlyLeaveRequest, Employee, Holiday,
    RemoteCallRecord, RemoteEmployee,
)
from .utils import (
    get_approved_leave_days, superuser_required, has_section_access,
    section_required,
)

logger = logging.getLogger('attendance')


@login_required
def set_period(request):
    """Set the app-wide working month/year (stored in session) and bounce back
    to the referring page with month/year applied to its query string, so the
    same period follows the user across the report, payroll, etc."""
    next_url = request.GET.get('next', '')
    if not next_url or not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = reverse('report')

    try:
        month = int(request.GET.get('month'))
        year = int(request.GET.get('year'))
        if 1 <= month <= 12 and 2000 <= year <= 2099:
            request.session['selected_month'] = month
            request.session['selected_year'] = year
    except (TypeError, ValueError):
        month = request.session.get('selected_month')
        year = request.session.get('selected_year')

    if month and year:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        parts = urlsplit(next_url)
        query = dict(parse_qsl(parts.query))
        query['month'] = month
        query['year'] = year
        next_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))

    return redirect(next_url)


@login_required
def get_pending_count(request):
    """API endpoint to get current pending request count for real-time updates."""
    if not has_section_access(request.user, 'on_duty_requests'):
        return JsonResponse({'count': 0})
    count = EarlyLeaveRequest.objects.filter(status='pending').count()
    return JsonResponse({'count': count})


@login_required
def get_pending_requests(request):
    """API endpoint to get all pending requests with full details for real-time dropdown."""
    if not has_section_access(request.user, 'on_duty_requests'):
        return JsonResponse({'requests': [], 'count': 0})

    pending = EarlyLeaveRequest.objects.filter(
        status='pending'
    ).select_related(
        'employee', 'remote_employee'
    ).order_by('-request_date')[:10]

    requests_data = [{
        'id': req.id,
        'employee_name': req.get_employee_name(),
        'request_date': req.request_date.strftime('%Y-%m-%d'),
        'destination': req.destination,
        'customer_name': req.customer_name,
        'leaving_time': req.leaving_time.strftime('%H:%M'),
        'return_time': req.return_time.strftime('%H:%M') if req.return_time else None,
    } for req in pending]

    return JsonResponse({
        'requests': requests_data,
        'count': len(requests_data)
    })


@login_required
def update_attendance(request):
    """API endpoint to update attendance records. Super admin only."""
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    if request.method != 'POST':
        return JsonResponse({'error': 'Only POST method allowed'}, status=405)

    try:
        data = json.loads(request.body)
        employee_id = data.get('employee_id')
        date_str = data.get('date')
        first_in = data.get('first_in')
        last_out = data.get('last_out')
        is_work_from_home = bool(data.get('is_work_from_home', False))
        is_paid_leave = bool(data.get('is_paid_leave', False))
        is_half_day = bool(data.get('is_half_day', False))
        is_training_day = bool(data.get('is_training_day', False))

        if not employee_id or not date_str:
            return JsonResponse({'error': 'Missing required fields: employee_id, date'}, status=400)

        record_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()

        try:
            employee = Employee.objects.get(id=employee_id)
        except Employee.DoesNotExist:
            return JsonResponse({'error': 'Employee not found'}, status=404)

        first_in_time = datetime.datetime.strptime(first_in, '%H:%M').time() if first_in else None
        last_out_time = datetime.datetime.strptime(last_out, '%H:%M').time() if last_out else None

        work_duration = None
        if first_in_time and last_out_time:
            first_dt = datetime.datetime.combine(record_date, first_in_time)
            last_dt = datetime.datetime.combine(record_date, last_out_time)
            work_duration = max(last_dt - first_dt, timedelta(0))

        # Hand marks (Half Day / Training / Paid Leave) change pay, so one from anyone but
        # a super admin waits for approval (bhoopal, 6 Dec 2026). The rest of
        # the edit applies now; the stored mark is kept until approved.
        from .. import services_mark_approval as marks
        existing = AttendanceRecord.objects.filter(employee=employee, date=record_date).first()
        stored_mark = marks.inhouse_mark(existing)
        wanted_mark = (marks.Req.MARK_PAID_LEAVE if is_paid_leave
                       else marks.Req.MARK_TRAINING if is_training_day
                       else marks.Req.MARK_HALF_DAY if is_half_day
                       else marks.Req.MARK_WFH if is_work_from_home else marks.Req.MARK_NONE)
        # Phase 4 (bhoopal, 12 Dec 2026): typed punch times and WFH change pay
        # too, so from anyone but an approver they wait with the mark.
        old_in = existing.first_in if existing else None
        old_out = existing.last_out if existing else None
        punch_changed = (first_in_time, last_out_time) != (old_in, old_out)
        pending_mark = None
        if wanted_mark == marks.Req.MARK_PAID_LEAVE and stored_mark != wanted_mark:
            from ..services_leave_overlap import clash
            why = clash(employee, True, record_date, record_date)
            if why:
                return JsonResponse({'success': False,
                                     'error': f'{why} One day can carry one leave only.'}, status=400)
        if (wanted_mark != stored_mark or punch_changed) and marks.needs_approval(request.user):
            pending_mark = marks.request_mark(
                employee, True, record_date, stored_mark, wanted_mark, request.user.username,
                punch=((old_in, old_out, first_in_time, last_out_time) if punch_changed else None))
            if existing is None:
                return JsonResponse({
                    'success': True, 'pending_mark': {'id': pending_mark.id,
                                                      'requested': pending_mark.requested_mark},
                    'message': 'Sent for approval. Nothing changes until an approver accepts it.'})
            is_half_day, is_training_day, is_paid_leave = marks.inhouse_flags(stored_mark)
            is_work_from_home = existing.is_work_from_home
            first_in_time, last_out_time = old_in, old_out
            work_duration = existing.work_duration
        elif wanted_mark != stored_mark or punch_changed:
            marks.supersede_pending(employee, True, record_date, request.user.username)
            from ..audit import log_audit
            log_audit(request.user.username, 'update', existing or employee,
                      changes={'mark': [stored_mark, wanted_mark],
                               'punch': [f'{old_in}-{old_out}', f'{first_in_time}-{last_out_time}']},
                      note=f'Attendance edited directly for {record_date} by an approver')

        def _write():
            AttendanceRecord.objects.update_or_create(
                employee=employee,
                date=record_date,
                defaults={
                    'first_in': first_in_time,
                    'last_out': last_out_time,
                    'work_duration': work_duration,
                    'is_work_from_home': is_work_from_home,
                    'is_paid_leave': is_paid_leave,
                    'is_half_day': is_half_day,
                    'is_training_day': is_training_day,
                }
            )
            recalculate_monthly_summary(employee, record_date.year, record_date.month)

        if pending_mark:
            _write()
        else:
            # A month already approved or paid keeps its figure; the
            # difference goes to the next open month for HR's check.
            from payroll.services_corrections import apply_with_correction
            apply_with_correction(employee, True, record_date, _write, request.user.username,
                                  f'Attendance for {record_date} edited by an approver')

        logger.info(
            "Attendance updated by %s: employee=%s date=%s",
            request.user.username, employee.name, date_str
        )

        return JsonResponse({
            'success': True,
            'message': ('Sent for approval. The day stays as it was until an approver (a super admin or an admin with the Approvals section) accepts it.'
                        if pending_mark else 'Attendance updated successfully'),
            'pending_mark': ({'id': pending_mark.id, 'requested': pending_mark.requested_mark}
                             if pending_mark else None),
            'data': {
                'employee_id': employee.id,
                'date': date_str,
                'first_in': first_in,
                'last_out': last_out,
                'work_duration': str(work_duration) if work_duration else None,
                'is_work_from_home': is_work_from_home,
                'is_paid_leave': is_paid_leave,
                'is_half_day': is_half_day,
                'is_training_day': is_training_day,
            }
        })

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON data'}, status=400)
    except ValueError as e:
        return JsonResponse({'error': f'Invalid data format: {e}'}, status=400)
    except Exception:
        logger.exception("Error updating attendance")
        return JsonResponse({'error': 'An internal error occurred.'}, status=500)


def recalculate_monthly_summary(employee, year, month):
    """Recalculate one employee's monthly summary after an attendance edit.

    Thin wrapper kept for its existing callers and re-export. The calculation
    itself lives in attendance/services_summary.py — this used to be a second,
    hand-maintained copy of the recalculate_summaries command's logic and had
    already drifted from it (it ignored SpecialShiftPeriod, and counted
    late/half days for fixed-salary staff and on Sundays/holidays).
    """
    from ..services_summary import store
    return store(employee, year, month)


@login_required
@user_passes_test(section_required('on_duty_requests'), login_url='/report/')
def get_request_attendance_data(request, request_id):
    """Get attendance data for a pending early leave request."""
    try:
        early_leave = EarlyLeaveRequest.objects.select_related(
            'employee', 'remote_employee'
        ).get(id=request_id)
    except EarlyLeaveRequest.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Request not found'})

    request_date = early_leave.request_date

    if early_leave.employee:
        attendance = AttendanceRecord.objects.filter(
            employee=early_leave.employee,
            date=request_date
        ).first()

        has_data = attendance is not None
        first_in = attendance.first_in.strftime('%H:%M') if attendance and attendance.first_in else ''
        last_out = attendance.last_out.strftime('%H:%M') if attendance and attendance.last_out else ''
        employee_name = early_leave.employee.name
        employee_type = 'inhouse'
    else:
        call_record = RemoteCallRecord.objects.filter(
            employee=early_leave.remote_employee,
            date=request_date
        ).first()

        has_data = call_record is not None
        first_in = ''
        last_out = ''
        employee_name = early_leave.remote_employee.name
        employee_type = 'remote'

    return JsonResponse({
        'success': True,
        'has_data': has_data,
        'employee_name': employee_name,
        'employee_type': employee_type,
        'request_date': request_date.strftime('%Y-%m-%d'),
        'first_in': first_in,
        'last_out': last_out,
        'leaving_time': early_leave.leaving_time.strftime('%H:%M'),
        'return_time': early_leave.return_time.strftime('%H:%M') if early_leave.return_time else '',
        'destination': early_leave.destination,
        'customer_name': early_leave.customer_name,
        'reason': early_leave.reason,
    })


@login_required
@user_passes_test(section_required('on_duty_requests'), login_url='/report/')
def approve_early_leave(request, request_id):
    """Approve an early leave request and update attendance times."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    try:
        early_leave = EarlyLeaveRequest.objects.get(id=request_id)
    except EarlyLeaveRequest.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Request not found'})

    if early_leave.status != 'pending':
        return JsonResponse({'success': False, 'error': 'Request already processed'})
    from .leave_management import OWN_REQUEST, _own
    if _own(request.user, early_leave):
        return JsonResponse({'success': False, 'error': OWN_REQUEST}, status=403)

    if early_leave.employee:
        new_first_in = request.POST.get('new_first_in', '').strip()
        new_last_out = request.POST.get('new_last_out', '').strip()

        try:
            first_in_time = datetime.datetime.strptime(new_first_in, '%H:%M').time() if new_first_in else None
            last_out_time = datetime.datetime.strptime(new_last_out, '%H:%M').time() if new_last_out else None

            if not last_out_time and early_leave.return_time:
                last_out_time = early_leave.return_time

            early_leave.approved_first_in = first_in_time
            early_leave.approved_last_out = last_out_time

            attendance, created = AttendanceRecord.objects.get_or_create(
                employee=early_leave.employee,
                date=early_leave.request_date,
                defaults={
                    'first_in': first_in_time,
                    'last_out': last_out_time,
                    'work_duration': None
                }
            )

            if not created:
                if first_in_time:
                    attendance.first_in = first_in_time
                if last_out_time:
                    attendance.last_out = last_out_time

            if attendance.first_in and attendance.last_out:
                today = datetime.date.today()
                dt_in = datetime.datetime.combine(today, attendance.first_in)
                dt_out = datetime.datetime.combine(today, attendance.last_out)
                attendance.work_duration = max(dt_out - dt_in, timedelta(0))

            attendance.save()

        except ValueError:
            return JsonResponse({'success': False, 'error': 'Invalid time format'})

    early_leave.status = 'approved'
    early_leave.reviewed_at = timezone.now()
    early_leave.save()
    _audit_on_duty(request.user, early_leave, 'On-duty request approved')

    logger.info(
        "Early leave approved: request_id=%s by %s",
        request_id, request.user.username
    )
    return JsonResponse({'success': True, 'message': 'Request approved successfully'})


@login_required
@user_passes_test(section_required('on_duty_requests'), login_url='/report/')
def decline_early_leave(request, request_id):
    """Decline an early leave request."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    try:
        early_leave = EarlyLeaveRequest.objects.get(id=request_id)
    except EarlyLeaveRequest.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Request not found'})

    if early_leave.status != 'pending':
        return JsonResponse({'success': False, 'error': 'Request already processed'})

    from .leave_management import OWN_REQUEST, _own
    if _own(request.user, early_leave):
        return JsonResponse({'success': False, 'error': OWN_REQUEST}, status=403)
    admin_notes = request.POST.get('admin_notes', '').strip()

    early_leave.status = 'rejected'
    early_leave.admin_notes = admin_notes
    early_leave.reviewed_at = timezone.now()
    early_leave.save()
    _audit_on_duty(request.user, early_leave, 'On-duty request declined')

    logger.info(
        "Early leave declined: request_id=%s by %s",
        request_id, request.user.username
    )
    return JsonResponse({'success': True, 'message': 'Request declined'})


@login_required
@user_passes_test(section_required('on_duty_requests'), login_url='/report/')
def approve_all_on_duty(request):
    """Bulk-approve all pending on-duty requests using each request's own times."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    pending = EarlyLeaveRequest.objects.filter(status='pending').select_related(
        'employee', 'remote_employee'
    )
    now = timezone.now()
    approved_count = 0

    from .leave_management import _own
    for early_leave in pending:
        if _own(request.user, early_leave):
            continue   # nobody approves their own request
        if early_leave.employee:
            first_in_time = early_leave.leaving_time
            last_out_time = early_leave.return_time

            early_leave.approved_first_in = first_in_time
            early_leave.approved_last_out = last_out_time

            attendance, created = AttendanceRecord.objects.get_or_create(
                employee=early_leave.employee,
                date=early_leave.request_date,
                defaults={
                    'first_in': first_in_time,
                    'last_out': last_out_time,
                    'work_duration': None,
                }
            )
            if not created:
                if first_in_time:
                    attendance.first_in = first_in_time
                if last_out_time:
                    attendance.last_out = last_out_time

            if attendance.first_in and attendance.last_out:
                today = datetime.date.today()
                dt_in = datetime.datetime.combine(today, attendance.first_in)
                dt_out = datetime.datetime.combine(today, attendance.last_out)
                attendance.work_duration = max(dt_out - dt_in, timedelta(0))

            attendance.save()

        early_leave.status = 'approved'
        early_leave.reviewed_at = now
        early_leave.save()
        _audit_on_duty(request.user, early_leave, 'On-duty request approved (approve all)')
        approved_count += 1

    logger.info(
        "Bulk on-duty approval: %d requests approved by %s",
        approved_count, request.user.username
    )
    return JsonResponse({'success': True, 'approved_count': approved_count})


@login_required
@user_passes_test(superuser_required, login_url='/report/')
def update_remote_attendance(request):
    """API endpoint to update a remote call record. Super admin only."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Only POST method allowed'}, status=405)

    try:
        data = json.loads(request.body)
        employee_id = data.get('employee_id')
        date_str = data.get('date')
        talk_minutes = data.get('talk_minutes')
        answered_calls = data.get('answered_calls', 0)
        # Absent key = leave the mark alone (e.g. a tab on an older report.js),
        # never "remove it"; only an explicit null removes.
        mark_sent = 'manual_status' in data
        manual_status = data.get('manual_status') or None

        if not employee_id or not date_str:
            return JsonResponse({'error': 'Missing required fields: employee_id, date'}, status=400)
        if manual_status not in (None, RemoteCallRecord.MANUAL_PRESENT,
                                 RemoteCallRecord.MANUAL_HALF_DAY, RemoteCallRecord.MANUAL_ABSENT):
            return JsonResponse({'error': 'Invalid manual_status'}, status=400)

        record_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()

        try:
            employee = RemoteEmployee.objects.get(id=employee_id)
        except RemoteEmployee.DoesNotExist:
            return JsonResponse({'error': 'Employee not found'}, status=404)

        # A day before joining is never read (RemoteCallRecordQuerySet
        # .from_joining), so an edit here would vanish without a word.
        if employee.predates_joining(record_date):
            return JsonResponse(
                {'error': f'{employee.name} joined on {employee.joining_date:%d %b %Y}. '
                          'Days before that cannot be edited.'},
                status=400,
            )

        # Refused on non-working days and on leave, which outranks attendance.
        # AnnualLeave is checked separately: payroll pays those days whatever
        # the attendance, so a half mark on one would pay the day and a half.
        if manual_status and (
            record_date.weekday() == 6
            or Holiday.objects.filter(date=record_date).exists()
            or get_approved_leave_days(employee, record_date, record_date)
            or AnnualLeave.objects.filter(
                remote_employee=employee, start_date__lte=record_date, end_date__gte=record_date,
            ).exists()
        ):
            return JsonResponse(
                {'error': 'This day is a Sunday, holiday or leave day, so it cannot be marked.'},
                status=400,
            )

        talk_minutes_int = int(talk_minutes) if talk_minutes is not None else 0
        talk_duration = datetime.timedelta(minutes=talk_minutes_int) if talk_minutes_int > 0 else None

        from .. import services_mark_approval as marks
        record = RemoteCallRecord.objects.filter(employee=employee, date=record_date).first()
        created = record is None
        stored_remote = None if created else record.manual_status
        figures_before = (None, None) if created else (
            int(record.total_talk_duration.total_seconds() / 60) if record.total_talk_duration else 0,
            record.answered_calls)
        figures_after = (talk_minutes_int, int(answered_calls))
        figures_changed = (figures_after != (0, 0)) if created else figures_before != figures_after
        mark_changed = mark_sent and manual_status != stored_remote

        pending_mark = None
        if marks.needs_approval(request.user):
            # Hand marks (bhoopal, 6 Dec 2026) and typed call figures (13 Dec
            # 2026) from anyone who can't approve are held; nothing on the day
            # changes, and a day with no record gets none, until an approver
            # accepts. The CSV upload stays the direct source.
            if mark_changed or figures_changed:
                keep = stored_remote or marks.Req.MARK_NONE
                pending_mark = marks.request_mark(
                    employee, False, record_date, keep,
                    (manual_status or marks.Req.MARK_NONE) if mark_changed else keep,
                    request.user.username,
                    figures=((figures_before[0], figures_before[1]) + figures_after
                             if figures_changed else None))
        else:
            if mark_changed:
                marks.supersede_pending(employee, False, record_date, request.user.username)
            holder = {'record': record}

            def _write():
                if created:
                    holder['record'] = RemoteCallRecord.objects.create(
                        employee=employee, date=record_date, total_talk_duration=talk_duration,
                        answered_calls=int(answered_calls),
                        manual_status=manual_status if mark_sent else None)
                else:
                    rec = holder['record']
                    # The form only carries whole minutes, so an unchanged figure must
                    # not be written back: 33m47s would become 33m00s, and sub-minute
                    # talk would vanish.
                    if talk_minutes_int != figures_before[0]:
                        rec.total_talk_duration = talk_duration
                    rec.answered_calls = int(answered_calls)
                    if mark_sent:
                        rec.manual_status = manual_status
                    rec.save()

            from payroll.services_corrections import apply_with_correction
            apply_with_correction(employee, False, record_date, _write, request.user.username,
                                  f'Call figures/mark for {record_date} edited by an approver')
            record = holder['record']

            if figures_changed:
                log_audit(
                    request.user.username, AuditLog.ACTION_UPDATE, record,
                    changes={'talk_minutes': [figures_before[0], figures_after[0]],
                             'answered_calls': [figures_before[1], figures_after[1]]},
                    note=f'Remote call figures typed by hand: {date_str}',
                )
            if stored_remote != record.manual_status:
                log_audit(
                    request.user.username, AuditLog.ACTION_UPDATE, record,
                    changes={'manual_status': [stored_remote, record.manual_status]},
                    note=f'Remote day marked by hand: {date_str}',
                )

        logger.info(
            "Remote attendance updated by %s: employee=%s date=%s talk_min=%s held=%s",
            request.user.username, employee.name, date_str, talk_minutes_int, bool(pending_mark)
        )

        shown = record
        return JsonResponse({
            'success': True,
            'message': ('Saved for approval. Nothing changes on this day until an approver '
                        '(a super admin or an admin with the Approvals section) accepts it.'
                        if pending_mark else 'Remote attendance updated successfully'),
            'pending_mark': ({'id': pending_mark.id, 'requested': pending_mark.requested_mark,
                              'figures': pending_mark.figures_change}
                             if pending_mark else None),
            'data': {
                'employee_id': employee.id,
                'date': date_str,
                'talk_minutes': (figures_before[0] or 0) if pending_mark else talk_minutes_int,
                'answered_calls': (figures_before[1] or 0) if pending_mark else int(answered_calls),
                'manual_status': shown.manual_status if shown else None,
                'status': shown.attendance_status if shown else None,
            }
        })

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON data'}, status=400)
    except ValueError as e:
        return JsonResponse({'error': f'Invalid data format: {e}'}, status=400)
    except Exception:
        logger.exception("Error updating remote attendance")
        return JsonResponse({'error': 'An internal error occurred.'}, status=500)


def _audit_on_duty(user, req, note):
    """Every on-duty decision is logged with who and when (bhoopal, 13 Dec 2026)."""
    person = req.employee or req.remote_employee
    log_audit(user.username, 'update', req,
              changes={'status': ['pending', req.status],
                       'approved_first_in': [None, str(req.approved_first_in or '')],
                       'approved_last_out': [None, str(req.approved_last_out or '')]},
              note=f'{note}: {getattr(person, "name", "?")} {req.request_date}')
