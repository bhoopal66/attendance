"""
Salary cycle history — payroll-side surface.

Thin, gated wrappers around `attendance.services_salary_cycle` so the
Payroll → Employees page can manage pay-cycle history without depending on
the `'employees'` section grant (attendance's own copy of these endpoints,
in `attendance/views/employee_management.py`, is gated `'employees'`
instead — the same field is already editable from both apps' pages today).

The company-wide default timeline ("for everyone") only lives here — it is
not per-employee, so it does not need an attendance-side counterpart.

Access: the 'payroll' section grant, same as the rest of this page.
"""

import datetime
import json
import logging

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from attendance.views.employee_management import CYCLE_ON_PROFILE_ONLY
from attendance.views.utils import section_required
from attendance.services_held_changes import HELD_MESSAGE
from payroll import services_held_settings as held_settings

logger = logging.getLogger('payroll')


def _serialize_cycle_row(row):
    return {
        'id': row.id,
        'cycle_start_day': row.cycle_start_day,
        'effective_date': row.effective_date.isoformat(),
        'note': row.note,
        'created_by': row.created_by,
        'created_at': row.created_at.strftime('%Y-%m-%d %H:%M'),
    }


def _get_employee(emp_type, employee_id):
    from attendance.models import Employee, RemoteEmployee
    try:
        if emp_type == 'inhouse':
            return Employee.objects.get(id=employee_id)
        return RemoteEmployee.objects.get(id=employee_id)
    except (Employee.DoesNotExist, RemoteEmployee.DoesNotExist, ValueError, TypeError):
        return None


def _group_context(emp):
    """(group_key_or_None, group_label_or_None, group_timeline_rows)."""
    from payroll.services_payroll_engine import SECTION_LABELS, classify_employee_section
    from attendance.services_salary_cycle import group_cycle_timeline

    group_key = classify_employee_section(emp)
    if not group_key:
        return None, None, []
    return group_key, SECTION_LABELS.get(group_key, group_key), group_cycle_timeline(group_key)


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def employee_salary_cycle_history(request, emp_type, employee_id):
    """Current pay cycle + this employee's override/group/company timelines."""
    from attendance.services_salary_cycle import default_cycle_timeline, employee_cycle_timeline

    emp = _get_employee(emp_type, employee_id)
    if not emp:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

    group_key, group_label, group_rows = _group_context(emp)

    return JsonResponse({
        'success': True,
        'current_cycle_start_day': emp.salary_cycle_start_day,
        'group': {'key': group_key, 'label': group_label} if group_key else None,
        'history': [_serialize_cycle_row(r) for r in employee_cycle_timeline(emp)],
        'group_history': [_serialize_cycle_row(r) for r in group_rows],
        'defaults': [_serialize_cycle_row(r) for r in default_cycle_timeline()],
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def employee_salary_cycle_history_add(request, emp_type, employee_id):
    """Retired: an employee's own pay cycle is set on the profile only (decision,
    6 Dec 2026). The profile's Payroll & Bank card writes it, with a dated history."""
    return JsonResponse({'success': False, 'error': CYCLE_ON_PROFILE_ONLY}, status=400)


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def employee_salary_cycle_history_delete(request, emp_type, employee_id, history_id):
    """Retired: undo the latest override from the employee's profile instead."""
    return JsonResponse({'success': False, 'error': CYCLE_ON_PROFILE_ONLY}, status=400)


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def salary_cycle_default_list(request):
    """The company-wide default pay-cycle timeline."""
    from attendance.services_salary_cycle import current_default_cycle, default_cycle_timeline

    current = current_default_cycle()
    return JsonResponse({
        'success': True,
        'current': _serialize_cycle_row(current) if current else None,
        'defaults': [_serialize_cycle_row(r) for r in default_cycle_timeline()],
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def salary_cycle_default_add(request):
    """Add (or correct) one dated entry on the company-wide default timeline."""
    from attendance.services_salary_cycle import default_cycle_timeline

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    eff_date = data.get('effective_date') or datetime.date.today().isoformat()
    try:
        change = held_settings.hold_default_cycle(
            data.get('cycle_start_day'), eff_date, request.user, data.get('note', ''))
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': '; '.join(e.messages)}, status=400)

    return JsonResponse({
        'success': True, 'held': True, 'held_id': change.pk, 'message': HELD_MESSAGE,
        'defaults': [_serialize_cycle_row(r) for r in default_cycle_timeline()],
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def salary_cycle_default_delete(request, default_id):
    """Undo the most recent company-wide default entry only."""
    from attendance.services_salary_cycle import default_cycle_timeline

    try:
        change = held_settings.hold_default_cycle_delete(default_id, request.user)
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': '; '.join(e.messages)}, status=400)

    return JsonResponse({
        'success': True, 'held': True, 'held_id': change.pk, 'message': HELD_MESSAGE,
        'defaults': [_serialize_cycle_row(r) for r in default_cycle_timeline()],
    })


# ------------------------------------------------------------------ page

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def pay_cycle_management(request):
    """The Pay Cycle Management page — Groups + Company Default tabs."""
    from payroll.services_payroll_engine import SECTION_LABELS, select_employees

    counts = select_employees()
    groups = [
        {'key': key, 'label': label, 'employee_count': len(counts.get(key, []))}
        for key, label in SECTION_LABELS.items()
    ]
    return render(request, 'payroll/pay_cycle_management.html', {
        'groups': groups, 'people': _bulk_people(),
    })


def _bulk_people():
    """Active employees for the Selected employees tab: kind, name, ID,
    payroll group and the cycle day in force today."""
    from attendance.models import Employee, RemoteEmployee
    from payroll.services_payroll_engine import SECTION_LABELS, classify_employees_bulk

    out = []
    for model, kind, ident in ((Employee, 'inhouse', 'person_id'),
                               (RemoteEmployee, 'remote', 'extension_id')):
        emps = list(model.objects.filter(is_active=True).order_by('name'))
        groups = classify_employees_bulk(emps)  # keyed by pk: one kind per call
        for e in emps:
            out.append({
                'type': kind, 'id': e.pk, 'name': e.name,
                'ident': e.tcr_id or getattr(e, ident),
                'kind_label': 'In-house' if kind == 'inhouse' else 'Remote',
                'group': SECTION_LABELS.get(groups.get(e.pk), '—'),
                'day': e.salary_cycle_start_day,
            })
    out.sort(key=lambda r: r['name'].lower())
    return out


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def salary_cycle_bulk_set(request):
    """Set one pay cycle day for a chosen set of employees (bhoopal, 12 Dec 2026).

    Writes one dated personal entry per person through
    set_employee_cycle_override (audited, same as the profile's own entry),
    so each person's profile timeline shows it. People already on that day
    on the effective date are skipped, not given a duplicate entry. A note
    is required: it is the only record of why a whole batch moved.
    """
    # Retired (bhoopal, 13 Dec 2026: one place per input): a person's pay
    # cycle is set by approving their Pay terms; group defaults stay here.
    from attendance.views.employee_profile import CYCLE_ON_PAY_TERMS
    return JsonResponse({'success': False, 'error': CYCLE_ON_PAY_TERMS}, status=400)
    from attendance.services_salary_cycle import (
        current_cycle_start_day, set_employee_cycle_override,
    )

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    note = (data.get('note') or '').strip()
    if not note:
        return JsonResponse({'success': False, 'error': 'Give a reason for this change.'}, status=400)
    people = data.get('people') or []
    if not isinstance(people, list) or not people:
        return JsonResponse({'success': False, 'error': 'Choose at least one employee.'}, status=400)
    if len(people) > 1000:
        return JsonResponse({'success': False, 'error': 'Too many employees in one change.'}, status=400)
    try:
        day = int(data.get('cycle_start_day'))
        eff = datetime.date.fromisoformat(data.get('effective_date') or '')
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Choose a cycle day and an effective date.'},
                            status=400)

    changed, skipped, warnings, errors = [], [], [], []
    with transaction.atomic():
        for p in people:
            emp = _get_employee((p or {}).get('type'), (p or {}).get('id'))
            if emp is None:
                errors.append(f"Employee {p!r} not found")
                continue
            if current_cycle_start_day(emp, as_of=eff) == day:
                skipped.append(emp.name)
                continue
            try:
                row = set_employee_cycle_override(
                    emp, day, eff, actor=request.user.username,
                    note=f'{note} (bulk change)', allow_noop_skip=False)
            except ValidationError as e:
                return JsonResponse({'success': False,
                                     'error': f'{emp.name}: ' + '; '.join(e.messages)}, status=400)
            changed.append(emp.name)
            if getattr(row, 'warning', None):
                warnings.append(f'{emp.name}: {row.warning}')
    if errors:
        logger.warning('Bulk pay cycle change: %s', '; '.join(errors))
    return JsonResponse({
        'success': True, 'changed': len(changed), 'skipped': len(skipped),
        'skipped_names': skipped, 'warnings': warnings, 'not_found': len(errors),
    })


# ---------------------------------------------------------------- groups

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def salary_cycle_groups_list(request):
    """All 4 groups' current cycle + timeline, in one response."""
    from payroll.services_payroll_engine import SECTION_LABELS
    from attendance.services_salary_cycle import current_group_cycle, group_cycle_timeline

    out = []
    for key, label in SECTION_LABELS.items():
        current = current_group_cycle(key)
        out.append({
            'key': key,
            'label': label,
            'current': _serialize_cycle_row(current) if current else None,
            'timeline': [_serialize_cycle_row(r) for r in group_cycle_timeline(key)],
        })
    return JsonResponse({'success': True, 'groups': out})


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def salary_cycle_group_add(request, group_key):
    """Add (or correct) one dated entry on one payroll group's timeline."""
    from attendance.services_salary_cycle import group_cycle_timeline

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    eff_date = data.get('effective_date') or datetime.date.today().isoformat()
    try:
        change = held_settings.hold_group_cycle(
            group_key, data.get('cycle_start_day'), eff_date, request.user, data.get('note', ''))
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': '; '.join(e.messages)}, status=400)

    return JsonResponse({
        'success': True, 'held': True, 'held_id': change.pk, 'message': HELD_MESSAGE,
        'timeline': [_serialize_cycle_row(r) for r in group_cycle_timeline(group_key)],
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(["POST"])
def salary_cycle_group_delete(request, group_key, entry_id):
    """Undo the most recent entry for one payroll group only."""
    from attendance.services_salary_cycle import group_cycle_timeline

    try:
        change = held_settings.hold_group_cycle_delete(group_key, entry_id, request.user)
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': '; '.join(e.messages)}, status=400)

    return JsonResponse({
        'success': True, 'held': True, 'held_id': change.pk, 'message': HELD_MESSAGE,
        'timeline': [_serialize_cycle_row(r) for r in group_cycle_timeline(group_key)],
    })
