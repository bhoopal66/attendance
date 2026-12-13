"""
Views for managing special shift periods (e.g., Ramadan reduced hours).
"""

import json
import logging
import datetime

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from ..models import SpecialShiftPeriod
from .utils import section_required
from ..services_held_changes import HELD_MESSAGE
from ..services_held_controls import hold_shift_period

logger = logging.getLogger('attendance')


@login_required
@user_passes_test(section_required('special_shifts'), login_url='/report/')
def special_shift_periods(request):
    """Display and manage special shift periods (Ramadan, etc.)."""
    today = datetime.date.today()
    periods = SpecialShiftPeriod.objects.all()

    for p in periods:
        if p.end_date < today:
            p.period_status = 'past'
        elif p.start_date > today:
            p.period_status = 'upcoming'
        else:
            p.period_status = 'active'

    from ..services_held_changes import pending
    return render(request, 'attendance/special_shift_periods.html', {
        'held_pending': pending(kind='special_shift_period'),
        'periods': periods,
        'today': today,
    })


@login_required
@user_passes_test(section_required('special_shifts'), login_url='/report/')
@require_http_methods(["POST"])
def add_special_shift_period(request):
    """Create a new special shift period."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    try:
        held = hold_shift_period('add', data, request.user)
    except Exception as e:
        return JsonResponse({'success': False, 'error': _err(e)}, status=400)

    logger.info("Special shift period add held: %s by %s", held.summary, request.user.username)
    return _held(held)


@login_required
@user_passes_test(section_required('special_shifts'), login_url='/report/')
@require_http_methods(["POST"])
def update_special_shift_period(request, period_id):
    """Update an existing special shift period."""
    try:
        period = SpecialShiftPeriod.objects.get(id=period_id)
    except SpecialShiftPeriod.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Period not found'}, status=404)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    try:
        held = hold_shift_period('update', data, request.user, period=period)
    except Exception as e:
        return JsonResponse({'success': False, 'error': _err(e)}, status=400)

    logger.info("Special shift period change held: %s by %s", held.summary, request.user.username)
    return _held(held)


@login_required
@user_passes_test(section_required('special_shifts'), login_url='/report/')
@require_http_methods(["POST"])
def delete_special_shift_period(request, period_id):
    """Delete a special shift period."""
    try:
        period = SpecialShiftPeriod.objects.get(id=period_id)
    except SpecialShiftPeriod.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Period not found'}, status=404)

    held = hold_shift_period('delete', {}, request.user, period=period)
    logger.info("Special shift period delete held: %s by %s", held.summary, request.user.username)
    return _held(held)


def _held(change):
    """Shift periods change attendance thresholds and so pay: every add,
    change and delete waits for a second person (bhoopal, 13 Dec 2026)."""
    return JsonResponse({'success': True, 'held': True, 'held_id': change.pk,
                         'message': HELD_MESSAGE})


def _err(e):
    return '; '.join(e.messages) if hasattr(e, 'messages') else str(e)


# ── helpers ──────────────────────────────────────────────────────────────────

def _parse_time(value):
    """Parse 'HH:MM' string to datetime.time. Returns None if blank."""
    if not value:
        return None
    parts = value.strip().split(':')
    if len(parts) != 2:
        raise ValueError(f"Invalid time format: {value!r}. Expected HH:MM.")
    return datetime.time(int(parts[0]), int(parts[1]))


def _build_period_from_data(data):
    period = SpecialShiftPeriod()
    _apply_data_to_period(period, data)
    return period


def _parse_int_or_none(value):
    """Parse a string to int, returning None if blank/missing."""
    if value is None or str(value).strip() == '':
        return None
    return int(value)


def _apply_data_to_period(period, data):
    period.name = (data.get('name') or '').strip()
    if not period.name:
        raise ValueError("Name is required.")
    period.start_date = datetime.date.fromisoformat(data['start_date'])
    period.end_date = datetime.date.fromisoformat(data['end_date'])
    period.shift_start = _parse_time(data['shift_start'])
    period.shift_end = _parse_time(data['shift_end'])
    period.sat_shift_start = _parse_time(data.get('sat_shift_start'))
    period.sat_shift_end = _parse_time(data.get('sat_shift_end'))
    # Remote employee call-minute thresholds
    period.remote_weekday_half_day_mins = _parse_int_or_none(data.get('remote_weekday_half_day_mins'))
    period.remote_weekday_present_mins = _parse_int_or_none(data.get('remote_weekday_present_mins'))
    period.remote_friday_half_day_mins = _parse_int_or_none(data.get('remote_friday_half_day_mins'))
    period.remote_friday_present_mins = _parse_int_or_none(data.get('remote_friday_present_mins'))
    period.remote_saturday_half_day_mins = _parse_int_or_none(data.get('remote_saturday_half_day_mins'))
    period.remote_saturday_present_mins = _parse_int_or_none(data.get('remote_saturday_present_mins'))
    period.notes = (data.get('notes') or '').strip()


def _serialize_period(period):
    today = datetime.date.today()
    if period.end_date < today:
        status = 'past'
    elif period.start_date > today:
        status = 'upcoming'
    else:
        status = 'active'
    return {
        'id': period.id,
        'name': period.name,
        'start_date': period.start_date.isoformat(),
        'end_date': period.end_date.isoformat(),
        'shift_start': period.shift_start.strftime('%H:%M'),
        'shift_end': period.shift_end.strftime('%H:%M'),
        'sat_shift_start': period.sat_shift_start.strftime('%H:%M') if period.sat_shift_start else '',
        'sat_shift_end': period.sat_shift_end.strftime('%H:%M') if period.sat_shift_end else '',
        'remote_weekday_half_day_mins': period.remote_weekday_half_day_mins or '',
        'remote_weekday_present_mins': period.remote_weekday_present_mins or '',
        'remote_friday_half_day_mins': period.remote_friday_half_day_mins or '',
        'remote_friday_present_mins': period.remote_friday_present_mins or '',
        'remote_saturday_half_day_mins': period.remote_saturday_half_day_mins or '',
        'remote_saturday_present_mins': period.remote_saturday_present_mins or '',
        'notes': period.notes,
        'status': status,
    }
