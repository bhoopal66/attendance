"""
Employee management views for admin users.
Custom interface for managing all employees without Django admin.
"""

import datetime
import json
import logging
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import render
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.hashers import make_password
from django.views.decorators.http import require_http_methods

from ..models import (
    AttendanceRecord, Department, EarlyLeaveRequest, Employee, EmployeeIDAlias,
    LeaveRequest, MonthlySummary, RemoteCallRecord, RemoteEmployee,
    RemoteEmployeeIDAlias, RemoteMonthlySummary, ShiftHistory,
)
from .utils import section_required, is_super_admin
from ..audit import log_audit
from ..models import AuditLog

logger = logging.getLogger('attendance')

# Fields that are safe to update via the API
ALLOWED_UPDATE_FIELDS = {
    'name', 'email', 'phone', 'department', 'location', 'team',
    'is_active', 'designation', 'joining_date', 'leaving_date',
    'tcr_id',
    # payroll fields
    'currency', 'payroll_type', 'is_fixed_salary', 'visa_provider', 'salary_cycle_start_day',
    # attendance source (Employee only — RemoteEmployee derives status from call minutes)
    'attendance_source',
    # remote sales onboarding fields (RemoteEmployee only)
    'warning_count', 'last_warning_date',
}
# 'department' left out since 6 Dec 2026: it is changed on the profile only,
# where every change is kept in the employment history.
ALLOWED_BULK_FIELDS = {'location', 'team', 'is_active', 'org_department', 'country_of_work'}



SALARY_ON_PROFILE_ONLY = (
    "Salary is set on the employee's profile, Pay terms card. "
    "It is read-only here so every change is approved and dated in one place."
)


def _refuse_salary_change(emp, data):
    """Salary is entered on the profile's Salary tab only (decision, 6 Dec 2026).

    The profile is the one screen that writes a full SalaryStructure revision
    (components, effective date, reason, history). A figure typed here could
    only be booked as an all-basic estimate, so a different value is refused.
    An unchanged value (an older page resending what it loaded) is dropped,
    never written. Returns an error message, or None.
    """
    if 'salary' not in data:
        return None
    def _d(v):
        return Decimal(str(v)) if v not in (None, '') else None
    try:
        changed = _d(data['salary']) != _d(emp.salary)
    except InvalidOperation:
        return 'Invalid salary value.'
    if changed:
        return SALARY_ON_PROFILE_ONLY
    data.pop('salary', None)
    data.pop('salary_loaded', None)
    return None

CYCLE_ON_PROFILE_ONLY = (
    "The pay cycle is changed on the employee's profile, Payroll & Bank card. "
    "It is read-only here."
)


def _refuse_cycle_change(emps, data):
    """An employee's own pay cycle is set on the profile only (decision, 6 Dec 2026).

    A changed cycle day is refused; an unchanged echo (an old open tab that
    still sends the value it loaded) is dropped so the rest of the save goes
    through.
    """
    if 'salary_cycle_start_day' not in data:
        return None
    try:
        day = int(data['salary_cycle_start_day'])
    except (TypeError, ValueError):
        return 'Invalid pay cycle day.'
    if any(day != (e.salary_cycle_start_day or 21) for e in emps):
        return CYCLE_ON_PROFILE_ONLY
    for k in ('salary_cycle_start_day', 'salary_cycle_effective_date', 'salary_cycle_note'):
        data.pop(k, None)
    return None


EMPLOYMENT_ON_PROFILE_ONLY = (
    "Department, designation and visa provider are changed on the employee's "
    "profile, Employment card, which keeps a history of every change. "
    "They are read-only here."
)
PROFILE_ONLY_EMPLOYMENT_FIELDS = ('department', 'designation', 'visa_provider')


def _refuse_employment_change(emps, data):
    """Department / designation / visa provider are set on the profile only
    (decision, 6 Dec 2026). The popup still sends the values it loaded, so an
    unchanged echo is dropped and the rest of the save goes through; a changed
    value is refused.
    """
    def _norm(v):
        v = (str(v).strip() if v is not None else '')
        return v or None
    for field in PROFILE_ONLY_EMPLOYMENT_FIELDS:
        if field not in data:
            continue
        for e in emps:
            if hasattr(e, field) and _norm(data[field]) != _norm(getattr(e, field)):
                return EMPLOYMENT_ON_PROFILE_ONLY
        data.pop(field, None)
    return None


PAY_TERMS_ONLY = (
    "Fixed or variable salary, payroll type and currency are set on the "
    "employee's profile, Pay terms card, where every change waits for a second "
    "person and is kept in its history. They are read-only here."
)
PAY_TERMS_FIELDS = ('is_fixed_salary', 'payroll_type', 'currency')
NEW_HIRE_PAY_ON_PAY_TERMS = (
    "Add the person first, then set their salary, currency, payroll type and "
    "fixed or variable pay on the profile's Pay terms card, where a second "
    "person approves it."
)
LEAVING_ON_DEACTIVATE_ONLY = (
    "The leaving date is set with Deactivate (and cleared with Reactivate), "
    "which records the reason. It is read-only here."
)


def _refuse_single_place_fields(emps, data):
    """One place per input (bhoopal, 13 Dec 2026): pay-terms fields and the
    leaving date are refused when changed; an unchanged echo from an open
    page is dropped so the rest of the save goes through."""
    def _norm(field, v):
        if field == 'is_fixed_salary':
            return bool(v) if not isinstance(v, str) else v.lower() in ('1', 'true', 'yes', 'on')
        if field == 'payroll_type':
            return (v or 'attendance')
        if field == 'currency':
            return (v or 'AED')
        if field == 'leaving_date':
            return str(v)[:10] if v else None
        return v
    for field in PAY_TERMS_FIELDS + ('leaving_date',):
        if field not in data:
            continue
        for e in emps:
            if e is None or not hasattr(e, field):
                continue
            if _norm(field, data[field]) != _norm(field, getattr(e, field)):
                return LEAVING_ON_DEACTIVATE_ONLY if field == 'leaving_date' else PAY_TERMS_ONLY
        data.pop(field, None)
        if field == 'currency':
            data.pop('currency_loaded', None)
    return None


def _stale_pay_fields(emp, data):
    """Reject a salary/currency write made from an out-of-date page.

    The edit popup posts the salary and currency it *loaded* alongside the
    new values (`salary_loaded` / `currency_loaded`). If the record changed
    since the page was opened -- e.g. a revision saved on the profile's Salary
    card -- writing the popup's figure would silently undo it. That is what
    reverted a 35,000 revision back to 30,000 on 3 Nov 2026, with no audit
    trail. A post carrying salary/currency without the loaded value comes from
    a page served before this guard existed, so it is refused the same way.
    Returns an error message, or None when the write is safe.
    """
    stale = ('This employee\'s pay was changed elsewhere since this page was '
             'opened. Reload the page and make your change again.')
    if 'salary' in data:
        if 'salary_loaded' not in data:
            return stale
        def _d(v):
            return Decimal(str(v)) if v not in (None, '') else None
        try:
            if _d(data['salary_loaded']) != _d(emp.salary):
                return stale
        except InvalidOperation:
            return 'Invalid salary value.'
    if 'currency' in data:
        if 'currency_loaded' not in data:
            return stale
        if (data['currency_loaded'] or 'AED') != (emp.currency or 'AED'):
            return stale
    return None


def _serialize_employee(emp, emp_type, remote_by_tcr=None, inhouse_by_tcr=None):
    """Serialize an employee (in-house or remote) to a dict.

    Pass pre-fetched tcr_id→employee dicts to avoid N+1 queries.
    """
    data = {
        'id': emp.id,
        'type': emp_type,
        'identifier': emp.person_id if emp_type == 'inhouse' else emp.extension_id,
        'tcr_id': emp.tcr_id or '',
        'name': emp.name,
        'email': emp.email or '',
        'phone': emp.phone or '',
        'department': emp.department or '',
        'org_department': emp.org_department.name if emp.org_department_id else '',
        'country_of_work': emp.country_of_work or '',
        'country_label': emp.get_country_of_work_display() if emp.country_of_work else '',
        'location': emp.location or '',
        'team': emp.team or '',
        'is_active': emp.is_active,
        'joining_date': emp.joining_date.strftime('%Y-%m-%d') if emp.joining_date else '',
        'leaving_date': emp.leaving_date.strftime('%Y-%m-%d') if emp.leaving_date else '',
    }
    data['salary'] = float(emp.salary) if emp.salary else None
    data['designation'] = emp.designation or ''
    data['is_fixed_salary'] = getattr(emp, 'is_fixed_salary', False)
    data['currency'] = getattr(emp, 'currency', 'AED') or 'AED'
    data['payroll_type'] = getattr(emp, 'payroll_type', 'attendance') or 'attendance'
    data['visa_provider'] = getattr(emp, 'visa_provider', '') or ''
    data['salary_cycle_start_day'] = getattr(emp, 'salary_cycle_start_day', 21) or 21
    # Blank for remote employees — the field does not exist there, and an
    # invented default would read as a deliberate answer.
    data['attendance_source'] = getattr(emp, 'attendance_source', '') or ''
    data['warning_count'] = getattr(emp, 'warning_count', 0) or 0
    last_warning_date = getattr(emp, 'last_warning_date', None)
    data['last_warning_date'] = last_warning_date.strftime('%Y-%m-%d') if last_warning_date else ''
    if emp.tcr_id:
        if emp_type == 'inhouse':
            remote = (remote_by_tcr or {}).get(emp.tcr_id)
            if remote is None and remote_by_tcr is None:
                remote = RemoteEmployee.objects.filter(tcr_id=emp.tcr_id).first()
            data['linked_remote_id'] = remote.id if remote else None
            data['linked_remote_name'] = remote.name if remote else None
            data['linked_remote_identifier'] = remote.extension_id if remote else None
        else:
            inhouse = (inhouse_by_tcr or {}).get(emp.tcr_id)
            if inhouse is None and inhouse_by_tcr is None:
                inhouse = Employee.objects.filter(tcr_id=emp.tcr_id).first()
            data['linked_inhouse_id'] = inhouse.id if inhouse else None
            data['linked_inhouse_name'] = inhouse.name if inhouse else None
    else:
        if emp_type == 'inhouse':
            data['linked_remote_id'] = None
            data['linked_remote_name'] = None
            data['linked_remote_identifier'] = None
        else:
            data['linked_inhouse_id'] = None
            data['linked_inhouse_name'] = None
    return data



@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def employee_management(request):
    """Display all employees (in-house and remote) in a unified management page."""
    inhouse_employees = list(Employee.objects.select_related('org_department').order_by('name'))
    remote_employees = list(RemoteEmployee.objects.select_related('org_department').order_by('name'))

    # Build tcr_id lookup maps to avoid per-employee queries
    remote_by_tcr = {e.tcr_id: e for e in remote_employees if e.tcr_id}
    inhouse_by_tcr = {e.tcr_id: e for e in inhouse_employees if e.tcr_id}

    all_employees = []
    for emp in inhouse_employees:
        all_employees.append(_serialize_employee(emp, 'inhouse', remote_by_tcr=remote_by_tcr))
    for emp in remote_employees:
        all_employees.append(_serialize_employee(emp, 'remote', inhouse_by_tcr=inhouse_by_tcr))

    def _dept_sort_key(emp):
        dept = (emp.get('department') or '').lower()
        if dept == 'admin':
            order = 0
        elif dept == 'sales':
            order = 1
        else:
            order = 2
        return (order, emp['name'].lower())

    all_employees.sort(key=_dept_sort_key)

    departments = sorted(set(e['department'] for e in all_employees if e['department']))
    locations = sorted(set(e['location'] for e in all_employees if e['location']))
    teams = sorted(set(e['team'] for e in all_employees if e['team']))

    context = {
        'employees': all_employees,
        'departments': departments,
        'locations': locations,
        'teams': teams,
        'total_count': len(all_employees),
        'inhouse_count': len(inhouse_employees),
        'remote_count': len(remote_employees),
        'can_delete': is_super_admin(request.user),
        'org_departments': Department.objects.filter(is_active=True).order_by('name'),
        'country_choices': Employee.COUNTRY_CHOICES,
    }

    return render(request, 'attendance/employee_management.html', context)


def _get_employee_by_type(employee_id, employee_type):
    """Look up an employee by ID and type. Returns employee or None."""
    try:
        if employee_type == 'inhouse':
            return Employee.objects.get(id=employee_id)
        else:
            return RemoteEmployee.objects.get(id=employee_id)
    except (Employee.DoesNotExist, RemoteEmployee.DoesNotExist):
        return None


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
@require_http_methods(["POST"])
def create_employee(request):
    """Create an in-house employee by hand, for someone with no biometric record.

    In-house only, deliberately. A RemoteEmployee's day status is derived from
    call minutes rather than stored, so "mark this day present" has nowhere to
    live on that model; an Employee row covers every payroll section a manually
    tracked person can belong to.

    Everything downstream then treats them as an ordinary attendance-based
    employee — the payroll math, the summaries and the calendar are untouched.
    The only difference is that HR writes the AttendanceRecord rows instead of
    the upload.
    """
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    name = (data.get('name') or '').strip()
    if not name:
        return JsonResponse({'success': False, 'error': 'Name is required'}, status=400)

    department = (data.get('department') or '').strip()
    # Required, and not merely for tidiness: payroll.services_payroll_engine
    # .select_employees() picks in-house staff by department='Admin' or
    # department='Sales'. An employee with neither lands in NO payroll section
    # and is silently never paid — no error, no empty row, just absence. Better
    # to refuse the record than to create one that cannot be paid.
    valid_departments = {c[0] for c in Employee.DEPARTMENT_CHOICES}
    if department not in valid_departments:
        return JsonResponse({
            'success': False,
            'error': ('Department must be one of: ' + ', '.join(sorted(valid_departments)) +
                      '. Without it the employee would not appear in any payroll section.'),
        }, status=400)

    joining_date = (data.get('joining_date') or '').strip()
    try:
        joining_obj = datetime.datetime.date.fromisoformat(joining_date) if joining_date else None
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Joining date is not a valid date'},
                            status=400)

    # The company employee ID, always supplied by HR — nothing is generated
    # here. Its format is enforced by the model's TCR\d+ validator on
    # full_clean() below, and its uniqueness by the column itself.
    tcr_id = (data.get('tcr_id') or '').strip().upper()

    person_id = (data.get('person_id') or '').strip()
    if not person_id and not tcr_id:
        # person_id is required at the database level and is the identifier
        # shown on the report and in the profile URL. With no fingerprint slot
        # to use, the TCR ID has to be the one, so it cannot also be blank.
        return JsonResponse({
            'success': False,
            'error': ('Enter a TCR ID. It becomes this employee\'s identifier '
                      'when they have no fingerprint Person ID.'),
        }, status=400)

    if person_id:
        # An admin who already knows the machine slot can pre-register the
        # employee against it; they are biometric from the start and the next
        # upload will find them via Tier 0 instead of creating a duplicate.
        attendance_source = Employee.SOURCE_BIOMETRIC
        if Employee.objects.filter(person_id=person_id, name=name).exists():
            return JsonResponse({
                'success': False,
                'error': f'An employee named {name} already exists with person ID {person_id}.',
            }, status=400)
    else:
        # No machine slot, so person_id — a required field, and the identifier
        # shown on the report and in the profile URL — carries the TCR ID HR
        # gave. The machine only ever exports numeric IDs (_clean_id even
        # strips their leading zeros), so a TCR-prefixed value cannot collide
        # with a real slot.
        person_id = tcr_id
        attendance_source = Employee.SOURCE_MANUAL

    emp = Employee(
        person_id=person_id,
        name=name,
        department=department,
        tcr_id=tcr_id or None,
        joining_date=joining_obj,
        attendance_source=attendance_source,
    )

    optional = ('email', 'phone', 'location', 'team', 'visa_provider')
    for field in optional:
        if data.get(field):
            setattr(emp, field, data[field])

    # Salary and pay type have one home, the Pay terms card (bhoopal, 13 and
    # 14 Dec 2026), where every value waits for a second person. A new record
    # starts with none of them; anything else sent here is refused by the same
    # guard as the edit pop-up, an unchanged default echo is dropped.
    if data.get('salary') not in (None, ''):
        return JsonResponse({'success': False, 'error': NEW_HIRE_PAY_ON_PAY_TERMS}, status=400)
    refusal = _refuse_single_place_fields([Employee()], data)
    if refusal:
        return JsonResponse({'success': False, 'error': NEW_HIRE_PAY_ON_PAY_TERMS}, status=400)
    if data.get('shift_start'):
        emp.shift_start = data['shift_start']
    if data.get('shift_end'):
        emp.shift_end = data['shift_end']

    try:
        emp.full_clean()
        emp.save()
    except ValidationError as e:
        flat = '; '.join(
            f"{f}: {', '.join(msgs)}" for f, msgs in e.message_dict.items()
        ) if hasattr(e, 'message_dict') else str(e)
        return JsonResponse({'success': False, 'error': flat}, status=400)
    except Exception:
        logger.exception("Error creating employee '%s'", name)
        return JsonResponse({'success': False, 'error': 'Failed to create employee.'}, status=500)

    from ..audit import log_audit
    log_audit(
        request.user.username, 'create', emp,
        note=(f'Employee added manually via Employee Management '
              f'(attendance source: {emp.get_attendance_source_display()})'),
    )

    logger.info(
        "Employee created: '%s' (id=%s, person_id=%s, source=%s) by %s",
        emp.name, emp.id, emp.person_id, emp.attendance_source, request.user.username,
    )
    return JsonResponse({
        'success': True,
        'message': f'{emp.name} added.',
        'employee': _serialize_employee(emp, 'inhouse'),
    })


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def update_employee(request):
    """API endpoint to update employee data."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    employee_id = data.get('id')
    employee_type = data.get('type')

    if not employee_id or not employee_type:
        return JsonResponse({'success': False, 'error': 'Missing id or type'}, status=400)

    # Handle linked employees — sync shared fields to both in-house and remote records
    if employee_type == 'linked':
        linked_remote_id = data.get('linked_remote_id')
        if not linked_remote_id:
            return JsonResponse({'success': False, 'error': 'Missing linked_remote_id'}, status=400)
        try:
            inhouse = Employee.objects.get(id=employee_id)
            remote = RemoteEmployee.objects.get(id=linked_remote_id)
        except (Employee.DoesNotExist, RemoteEmployee.DoesNotExist):
            return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

        # The popup shows the in-house record's figures for a linked pair.
        stale = _stale_pay_fields(inhouse, data)
        if stale:
            return JsonResponse({'success': False, 'error': stale}, status=409)
        refused = (_refuse_salary_change(inhouse, data) or _refuse_cycle_change((inhouse, remote), data)
                   or _refuse_employment_change((inhouse, remote), data)
                   or _refuse_single_place_fields((inhouse, remote), data))
        if refused:
            return JsonResponse({'success': False, 'error': refused}, status=400)

        from ..audit import audit_pay_fields, pay_snapshot
        _before = {'inhouse': pay_snapshot(inhouse), 'remote': pay_snapshot(remote)}
        old_currencies = {'inhouse': inhouse.currency, 'remote': remote.currency}
        for emp_key, emp in (('inhouse', inhouse), ('remote', remote)):
            for field in ALLOWED_UPDATE_FIELDS:
                if field not in data or field == 'salary_cycle_start_day':
                    continue
                # designation/warning fields only exist on RemoteEmployee,
                # attendance_source only on Employee
                if field in ('designation', 'warning_count', 'last_warning_date',
                             'attendance_source') and not hasattr(emp, field):
                    continue
                value = data[field]
                if field in ('email', 'phone', 'department', 'location', 'team', 'designation',
                             'joining_date', 'leaving_date', 'tcr_id', 'visa_provider', 'last_warning_date'):
                    value = value or None
                elif field == 'is_fixed_salary':
                    value = bool(value)
                elif field == 'warning_count':
                    value = int(value) if value is not None else 0
                setattr(emp, field, value)
            if data.get('portal_password'):
                emp.portal_password = make_password(data['portal_password'])

        try:
            inhouse.full_clean(exclude=['person_id'])
            remote.full_clean(exclude=['extension_id'])
            inhouse.save()
            remote.save()
            audit_pay_fields(request.user.username, inhouse, _before['inhouse'], 'Employee edited (Employee Management)')
            audit_pay_fields(request.user.username, remote, _before['remote'], 'Employee edited (Employee Management)')
            if old_currencies['inhouse'] != inhouse.currency or old_currencies['remote'] != remote.currency:
                from payroll.services import convert_employee_deduction_currency
                if old_currencies['inhouse'] != inhouse.currency:
                    convert_employee_deduction_currency('inhouse', inhouse.id, old_currencies['inhouse'], inhouse.currency)
                if old_currencies['remote'] != remote.currency:
                    convert_employee_deduction_currency('remote', remote.id, old_currencies['remote'], remote.currency)
            logger.info("Linked employees updated: %s (inhouse=%s, remote=%s) by %s",
                        inhouse.name, inhouse.id, remote.id, request.user.username)
            return JsonResponse({'success': True, 'message': 'Employee updated successfully'})
        except ValidationError as e:
            flat = '; '.join(
                f"{f}: {', '.join(msgs)}" for f, msgs in e.message_dict.items()
            ) if hasattr(e, 'message_dict') else str(e)
            return JsonResponse({'success': False, 'error': flat}, status=400)
        except Exception:
            logger.exception("Error updating linked employees inhouse=%s remote=%s", employee_id, linked_remote_id)
            return JsonResponse({'success': False, 'error': 'Failed to update employee.'}, status=500)

    emp = _get_employee_by_type(employee_id, employee_type)
    if not emp:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

    stale = _stale_pay_fields(emp, data)
    if stale:
        return JsonResponse({'success': False, 'error': stale}, status=409)
    refused = (_refuse_salary_change(emp, data) or _refuse_cycle_change((emp,), data)
               or _refuse_employment_change((emp,), data)
               or _refuse_single_place_fields((emp,), data))
    if refused:
        return JsonResponse({'success': False, 'error': refused}, status=400)

    old_currency = emp.currency
    from ..audit import audit_pay_fields, pay_snapshot
    _before = pay_snapshot(emp)

    # Update allowed fields
    for field in ALLOWED_UPDATE_FIELDS:
        if field not in data or field == 'salary_cycle_start_day':
            continue
        # designation/warning fields only exist on RemoteEmployee,
        # attendance_source only on Employee
        if field in ('designation', 'warning_count', 'last_warning_date',
                     'attendance_source') and not hasattr(emp, field):
            continue
        value = data[field]
        if field in ('email', 'phone', 'department', 'location', 'team', 'designation',
                     'joining_date', 'leaving_date', 'tcr_id', 'visa_provider', 'last_warning_date'):
            value = value or None
        elif field == 'is_fixed_salary':
            value = bool(value)
        elif field == 'warning_count':
            value = int(value) if value is not None else 0
        setattr(emp, field, value)

    # Handle password separately (needs hashing)
    if data.get('portal_password'):
        emp.portal_password = make_password(data['portal_password'])

    try:
        emp.full_clean(exclude=['person_id', 'extension_id'])
        emp.save()
        audit_pay_fields(request.user.username, emp, _before, 'Employee edited (Employee Management)')
        if old_currency != emp.currency:
            from payroll.services import convert_employee_deduction_currency
            emp_key = 'inhouse' if employee_type == 'inhouse' else 'remote'
            convert_employee_deduction_currency(emp_key, emp.id, old_currency, emp.currency)
        logger.info("Employee updated: %s (id=%s) by %s", emp.name, emp.id, request.user.username)
        return JsonResponse({'success': True, 'message': 'Employee updated successfully'})
    except ValidationError as e:
        flat = '; '.join(
            f"{f}: {', '.join(msgs)}" for f, msgs in e.message_dict.items()
        ) if hasattr(e, 'message_dict') else str(e)
        return JsonResponse({'success': False, 'error': flat}, status=400)
    except Exception:
        logger.exception("Error updating employee id=%s", employee_id)
        return JsonResponse({'success': False, 'error': 'Failed to update employee.'}, status=500)


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def bulk_update_employees(request):
    """API endpoint to bulk update employee fields."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    employee_ids = data.get('employees', [])
    updates = data.get('updates', {})

    if not employee_ids:
        return JsonResponse({'success': False, 'error': 'No employees selected'})

    # Only allow safe fields for bulk update
    if 'department' in updates:
        return JsonResponse({'success': False, 'error': EMPLOYMENT_ON_PROFILE_ONLY}, status=400)
    safe_updates = {k: v for k, v in updates.items() if k in ALLOWED_BULK_FIELDS}
    if not safe_updates:
        return JsonResponse({'success': False, 'error': 'No valid fields to update'})

    # Org department / country: validated once, up front, so a bad value
    # fails the whole request instead of half the selection.
    org_dept = None
    if 'org_department' in safe_updates and safe_updates['org_department']:
        org_dept = Department.objects.filter(id=safe_updates['org_department']).first()
        if org_dept is None:
            return JsonResponse({'success': False, 'error': 'Unknown department'}, status=400)
    country = (safe_updates.get('country_of_work') or '').upper()
    if country and country not in dict(Employee.COUNTRY_CHOICES):
        return JsonResponse({'success': False, 'error': 'Unknown country'}, status=400)

    updated_count = 0
    for emp_info in employee_ids:
        emp = _get_employee_by_type(emp_info.get('id'), emp_info.get('type'))
        if not emp:
            continue

        from ..audit import audit_pay_fields, pay_snapshot
        _before = pay_snapshot(emp)
        for field, value in safe_updates.items():
            if field in ('department', 'location', 'team'):
                setattr(emp, field, value or None)
            elif field == 'is_active':
                emp.is_active = value
            elif field == 'org_department':
                emp.org_department = org_dept
            elif field == 'country_of_work':
                emp.country_of_work = country

        emp.save()
        audit_pay_fields(request.user.username, emp, _before, 'Employee bulk update')
        updated_count += 1

    logger.info("Bulk update: %d employees updated by %s", updated_count, request.user.username)
    return JsonResponse({
        'success': True,
        'message': f'Updated {updated_count} employees'
    })


def _merge_inhouse_employees(keep, drop):
    """
    Transfer all records from drop → keep, then delete drop.
    On date conflicts the keep record takes priority (drop's record is discarded).
    """
    # Attendance records — skip dates already present on keep
    existing_dates = set(
        AttendanceRecord.objects.filter(employee=keep).values_list('date', flat=True)
    )
    AttendanceRecord.objects.filter(employee=drop).exclude(date__in=existing_dates).update(employee=keep)

    # Monthly summaries — skip months already present on keep
    existing_months = set(
        MonthlySummary.objects.filter(employee=keep).values_list('year', 'month')
    )
    for s in MonthlySummary.objects.filter(employee=drop):
        if (s.year, s.month) not in existing_months:
            s.employee = keep
            s.save(update_fields=['employee'])

    # Requests and shift history
    EarlyLeaveRequest.objects.filter(employee=drop).update(employee=keep)
    LeaveRequest.objects.filter(employee=drop).update(employee=keep)
    ShiftHistory.objects.filter(employee=drop).update(employee=keep)

    # Transfer existing aliases from drop to keep
    for alias in EmployeeIDAlias.objects.filter(employee=drop):
        EmployeeIDAlias.objects.get_or_create(employee=keep, person_id=alias.person_id)

    # Archive drop's current person_id so future uploads still resolve correctly
    EmployeeIDAlias.objects.get_or_create(employee=keep, person_id=drop.person_id)

    # If a manually-marked record absorbs a biometric one, the survivor is
    # biometric from here on: it now holds machine punches and the machine's
    # slot. Left as 'manual' it would keep being skipped by every matching
    # tier in _lookup_or_create_employee — including the alias just written
    # above — and the next upload would create a THIRD record for the same
    # person, which is precisely the duplicate the merge was meant to end.
    # The machine id is taken over directly rather than left to resolve via
    # the alias, so the very next upload matches on the Tier 0 fast path.
    # Applied AFTER drop.delete() below: the two records usually share a name,
    # and Employee is unique on (person_id, name).
    promote_to_person_id = (
        drop.person_id
        if (keep.attendance_source == Employee.SOURCE_MANUAL
            and drop.attendance_source == Employee.SOURCE_BIOMETRIC)
        else None
    )

    # Rebuild keep's monthly summaries. The transfers above are bulk queryset
    # updates, so the MonthlySummary invalidation signals never fire for them,
    # and the summary rows carried over from drop describe only drop's half of
    # the merged attendance. Payroll computes these figures live, but the
    # reports and exports that read the stored rows would otherwise show the
    # pre-merge numbers indefinitely.
    from ..services_summary import store as _store_summary
    merged_months = sorted({
        (d.year, d.month) for d in
        AttendanceRecord.objects.filter(employee=keep).values_list('date', flat=True)
    })
    for _year, _month in merged_months:
        _store_summary(keep, _year, _month)

    drop.delete()

    if promote_to_person_id:
        old_manual_id = keep.person_id
        keep.person_id = promote_to_person_id
        keep.attendance_source = Employee.SOURCE_BIOMETRIC
        keep.save(update_fields=['person_id', 'attendance_source', 'updated_at'])
        logger.info(
            "Merge promoted manually-marked employee %s (id=%s) to biometric: "
            "person_id %s → %s",
            keep.name, keep.id, old_manual_id, keep.person_id,
        )


def _move_paid_records(keep, drop, fk):
    """Paid salary records are protected (phase 2, 12 Dec 2026), so a merge
    moves the dropped record's payments to the kept one. Returns an error if
    both were paid for the same month, and moves nothing in that case."""
    from payroll.models import PaidSalaryRecord
    drop_qs = PaidSalaryRecord.objects.filter(**{fk: drop})
    keep_months = set(PaidSalaryRecord.objects.filter(**{fk: keep}).values_list('year', 'month'))
    clash = sorted(set(drop_qs.values_list('year', 'month')) & keep_months)
    if clash:
        y, m = clash[0]
        return (f'Both records were paid for {m:02d}/{y}. Unmark one of those payments '
                'before merging.')
    drop_qs.update(**{fk: keep})
    return None


def _merge_remote_employees(keep, drop):
    """
    Transfer all records from drop → keep, then delete drop.
    On date conflicts the keep record takes priority.
    """
    existing_dates = set(
        RemoteCallRecord.objects.filter(employee=keep).values_list('date', flat=True)
    )
    RemoteCallRecord.objects.filter(employee=drop).exclude(date__in=existing_dates).update(employee=keep)

    existing_months = set(
        RemoteMonthlySummary.objects.filter(employee=keep).values_list('year', 'month')
    )
    for s in RemoteMonthlySummary.objects.filter(employee=drop):
        if (s.year, s.month) not in existing_months:
            s.employee = keep
            s.save(update_fields=['employee'])

    EarlyLeaveRequest.objects.filter(remote_employee=drop).update(remote_employee=keep)

    for alias in RemoteEmployeeIDAlias.objects.filter(employee=drop):
        RemoteEmployeeIDAlias.objects.get_or_create(employee=keep, extension_id=alias.extension_id)

    RemoteEmployeeIDAlias.objects.get_or_create(employee=keep, extension_id=drop.extension_id)

    drop.delete()


def _paid_clash(keep, drop, fk):
    """The same check _move_paid_records makes, without moving anything."""
    from payroll.models import PaidSalaryRecord
    keep_months = set(PaidSalaryRecord.objects.filter(**{fk: keep}).values_list('year', 'month'))
    clash = sorted(set(PaidSalaryRecord.objects.filter(**{fk: drop})
                       .values_list('year', 'month')) & keep_months)
    if clash:
        y, m = clash[0]
        return (f'Both records were paid for {m:02d}/{y}. Unmark one of those payments '
                'before merging.')
    return None


def _merge_work(data, apply):
    """Check a merge and, when apply is true, do it. Returns (status, body).

    The Employees page calls this with apply=False and files a held
    request; the approver's decision calls it with apply=True, so every
    check runs again against the records as they are at that moment."""
    keep_id = data.get('keep_id')
    drop_id = data.get('drop_id')
    emp_type = data.get('type')

    if not all([keep_id, drop_id, emp_type]):
        return 400, {'success': False, 'error': 'Missing required fields'}
    if str(keep_id) == str(drop_id):
        return 400, {'success': False, 'error': 'Cannot merge an employee with themselves'}
    if emp_type not in ('inhouse', 'remote'):
        return 400, {'success': False, 'error': 'Invalid employee type'}

    model, fk = (Employee, 'employee') if emp_type == 'inhouse' else (RemoteEmployee, 'remote_employee')
    try:
        keep = model.objects.get(id=keep_id)
        drop = model.objects.get(id=drop_id)
    except model.DoesNotExist:
        return 404, {'success': False, 'error': 'Employee not found'}
    drop_name = drop.name
    clash = _paid_clash(keep, drop, fk)
    if clash:
        return 409, {'success': False, 'error': clash}
    summary = f'Merge {drop_name} (id {drop.id}) into {keep.name} (id {keep.id}), {emp_type}'
    if not apply:
        return 200, {'success': True, 'summary': summary}
    _move_paid_records(keep, drop, fk)
    if emp_type == 'inhouse':
        _merge_inhouse_employees(keep, drop)
    else:
        _merge_remote_employees(keep, drop)
    return 200, {'success': True, 'message': f'Merged {drop_name} into {keep.name} successfully',
                 'summary': summary}


def _ask(request, kind, work):
    """File a held request for kind after checking it with work(apply=False)."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
    status, body = work(data, apply=False)
    if status != 200:
        return JsonResponse(body, status=status)
    from .. import services_record_requests as rr
    req = rr.submit(kind, data, request.user.username, body['summary'],
                    reason=(data.get('reason') or '').strip())
    return JsonResponse({
        'success': True, 'pending_approval': True, 'request_id': req.pk,
        'message': ('Sent for approval: %s. Another approver applies it on the '
                    'Record changes page.' % body['summary'])})


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def merge_employees(request):
    """
    Ask to merge two employee records of the same type. Since 14 Dec 2026
    (bhoopal) nothing moves until another approver accepts the request; the
    dropped record's data then moves to the kept one and the dropped record
    is deleted (see _merge_work).
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)
    return _ask(request, 'merge', _merge_work)


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def delete_employee(request):
    """Permanently delete an employee and all their associated data."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    # Deleting a person is for super admins only (bhoopal, 5 Dec 2026). Everyone
    # else (including section-restricted staff) deactivates. Checked here, not
    # just by hiding the button.
    if not is_super_admin(request.user):
        return JsonResponse({
            'success': False,
            'error': 'Only a super admin can delete an employee. Use Deactivate instead.',
        }, status=403)

    employee_id = data.get('id')
    employee_type = data.get('type')

    if not employee_id or not employee_type:
        return JsonResponse({'success': False, 'error': 'Missing id or type'}, status=400)

    emp = _get_employee_by_type(employee_id, employee_type)
    if not emp:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

    password = data.get('password', '')
    if not password or not request.user.check_password(password):
        return JsonResponse({'success': False, 'error': 'Incorrect password'}, status=403)

    emp_name = emp.name
    # Paid salary records are protected (phase 2, 12 Dec 2026): someone who
    # was paid is deactivated, never deleted, so the payment history stays.
    if emp.paid_salary_records.exists():
        return JsonResponse({'success': False, 'error': (
            f'{emp.name} has paid salary records, so they can\'t be deleted. '
            'Deactivate them instead.')}, status=409)
    # AuditLog keeps no FK, so this row outlives the deleted employee.
    log_audit(request.user.username, AuditLog.ACTION_DELETE, emp,
              note=f'Employee deleted ({employee_type})')
    emp.delete()

    logger.info(
        "Employee deleted: '%s' (id=%s, type=%s) by %s",
        emp_name, employee_id, employee_type, request.user.username
    )
    return JsonResponse({'success': True, 'message': f'{emp_name} has been permanently deleted'})


def _link_work(data, apply):
    """Check a link and, when apply is true, set the shared TCR ID."""
    inhouse_id = data.get('inhouse_id')
    remote_id = data.get('remote_id')
    tcr_id = (data.get('tcr_id') or '').strip() or None

    if not inhouse_id or not remote_id:
        return 400, {'success': False, 'error': 'Missing inhouse_id or remote_id'}
    if not tcr_id:
        return 400, {'success': False, 'error': 'TCR ID is required to link employees'}
    try:
        inhouse = Employee.objects.get(id=inhouse_id)
    except Employee.DoesNotExist:
        return 404, {'success': False, 'error': 'In-house employee not found'}
    try:
        remote = RemoteEmployee.objects.get(id=remote_id)
    except RemoteEmployee.DoesNotExist:
        return 404, {'success': False, 'error': 'Remote employee not found'}

    # Check if either employee is already linked to someone else via a different tcr_id
    if inhouse.tcr_id and inhouse.tcr_id != tcr_id:
        other = RemoteEmployee.objects.filter(tcr_id=inhouse.tcr_id).first()
        if other:
            return 400, {'success': False, 'error': f'{inhouse.name} is already linked to {other.name}'}
    if remote.tcr_id and remote.tcr_id != tcr_id:
        other = Employee.objects.filter(tcr_id=remote.tcr_id).first()
        if other:
            return 400, {'success': False, 'error': f'{remote.name} is already linked to {other.name}'}

    # Check tcr_id not used by a completely different employee
    for model, exclude_id in [(Employee, inhouse.id), (RemoteEmployee, remote.id)]:
        conflict = model.objects.filter(tcr_id=tcr_id).exclude(id=exclude_id).first()
        if conflict:
            return 400, {'success': False, 'error': f'TCR ID {tcr_id} is already assigned to {conflict.name}'}

    summary = f'Link {inhouse.name} (in-house) with {remote.name} (remote) as {tcr_id}'
    if not apply:
        return 200, {'success': True, 'summary': summary}
    inhouse.tcr_id = tcr_id
    inhouse.save(update_fields=['tcr_id'])
    remote.tcr_id = tcr_id
    remote.save(update_fields=['tcr_id'])
    return 200, {'success': True, 'summary': summary,
                 'message': f'Linked {inhouse.name} (In-House) with {remote.name} (Remote) as {tcr_id}'}


def _unlink_work(data, apply):
    """Check an unlink and, when apply is true, clear the shared TCR ID."""
    remote_id = data.get('remote_id')
    if not remote_id:
        return 400, {'success': False, 'error': 'Missing remote_id'}
    try:
        remote = RemoteEmployee.objects.get(id=remote_id)
    except RemoteEmployee.DoesNotExist:
        return 404, {'success': False, 'error': 'Remote employee not found'}
    if not remote.tcr_id:
        return 400, {'success': False, 'error': 'Employee is not linked'}

    tcr_id = remote.tcr_id
    inhouse = Employee.objects.filter(tcr_id=tcr_id).first()
    inhouse_name = inhouse.name if inhouse else tcr_id
    summary = f'Unlink {remote.name} (remote) from {inhouse_name} ({tcr_id})'
    if not apply:
        return 200, {'success': True, 'summary': summary}
    remote.tcr_id = None
    remote.save(update_fields=['tcr_id'])
    if inhouse:
        inhouse.tcr_id = None
        inhouse.save(update_fields=['tcr_id'])
    return 200, {'success': True, 'summary': summary,
                 'message': f'Unlinked {remote.name} from {inhouse_name}'}


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def link_employees(request):
    """
    Ask to link an in-house and a remote employee as the same person (same
    TCR ID). The link decides who payroll pays in which section, so it waits
    for another approver (bhoopal, 14 Dec 2026).
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)
    return _ask(request, 'link', _link_work)


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def unlink_employees(request):
    """Ask to remove the TCR ID link between an in-house and remote employee."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)
    return _ask(request, 'unlink', _unlink_work)


def _serialize_cycle_row(row):
    return {
        'id': row.id,
        'cycle_start_day': row.cycle_start_day,
        'effective_date': row.effective_date.isoformat(),
        'note': row.note,
        'created_by': row.created_by,
        'created_at': row.created_at.strftime('%Y-%m-%d %H:%M'),
    }


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def employee_salary_cycle_history(request, emp_type, employee_id):
    """Current pay cycle + this employee's override/group/company timelines."""
    from ..services_salary_cycle import default_cycle_timeline, employee_cycle_timeline, group_cycle_timeline

    emp = _get_employee_by_type(employee_id, emp_type)
    if not emp:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)

    from payroll.services_payroll_engine import SECTION_LABELS, classify_employee_section
    group_key = classify_employee_section(emp)
    group_label = SECTION_LABELS.get(group_key, group_key) if group_key else None
    group_rows = group_cycle_timeline(group_key) if group_key else []

    return JsonResponse({
        'success': True,
        'current_cycle_start_day': emp.salary_cycle_start_day,
        'group': {'key': group_key, 'label': group_label} if group_key else None,
        'history': [_serialize_cycle_row(r) for r in employee_cycle_timeline(emp)],
        'group_history': [_serialize_cycle_row(r) for r in group_rows],
        'defaults': [_serialize_cycle_row(r) for r in default_cycle_timeline()],
    })


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
@require_http_methods(["POST"])
def employee_salary_cycle_history_add(request, emp_type, employee_id):
    """Retired: an employee's own pay cycle is set on the profile only (decision,
    6 Dec 2026). The profile's Payroll & Bank card writes it, with a dated history."""
    return JsonResponse({'success': False, 'error': CYCLE_ON_PROFILE_ONLY}, status=400)


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
@require_http_methods(["POST"])
def employee_salary_cycle_history_delete(request, emp_type, employee_id, history_id):
    """Retired (bhoopal, 13 Dec 2026): an employee's pay cycle is set by
    approving Pay terms, so a personal entry is no longer deleted by hand."""
    from .employee_profile import CYCLE_ON_PAY_TERMS
    return JsonResponse({'success': False, 'error': CYCLE_ON_PAY_TERMS}, status=400)


DEACTIVATE_REASONS = {
    'resigned': 'Resigned',
    'ended_with_notice': 'Ended with notice',
    'dismissed_art44': 'Dismissed under Art. 44',
    'contract_ended': 'Contract ended',
    'absence_reported': 'Absence report filed with MOHRE',
    'other': 'Other',
}


def _open_exit_items(emp, employee_type):
    """What is still owed either way, for the deactivate confirmation."""
    from payroll.models import Loan
    key = 'employee' if employee_type == 'inhouse' else 'remote_employee'
    items = []
    loans = Loan.objects.filter(**{key: emp}, status=Loan.STATUS_ACTIVE).count()
    if loans:
        items.append(f'{loans} active loan{"s" if loans > 1 else ""}')
    return items


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def deactivate_employee(request):
    """
    Mark someone as having left, without deleting anything.

    Sets is_active=False, leaving_date and employment_status='relieved'; every
    attendance, payroll and document record stays. Undone by reactivate_employee.
    The reason is kept in the audit log (no schema change).
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    employee_type = data.get('type')
    emp = _get_employee_by_type(data.get('id'), employee_type)
    if not emp:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
    if not emp.is_active:
        return JsonResponse({'success': False, 'error': f'{emp.name} is already inactive'}, status=400)

    reason = data.get('reason') or ''
    if reason not in DEACTIVATE_REASONS:
        return JsonResponse({'success': False, 'error': 'Choose a reason'}, status=400)
    note = (data.get('note') or '').strip()
    if reason in ('other', 'absence_reported') and not note:
        return JsonResponse({'success': False, 'error': 'Add a note (for an absence report, its reference)'}, status=400)

    try:
        last_day = datetime.date.fromisoformat(data.get('last_working_day') or '')
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Last working day is required'}, status=400)
    if emp.joining_date and last_day < emp.joining_date:
        return JsonResponse({'success': False, 'error': 'Last working day is before the joining date'}, status=400)

    before = {'is_active': emp.is_active, 'leaving_date': emp.leaving_date,
              'employment_status': emp.employment_status}
    emp.is_active = False
    emp.leaving_date = last_day
    emp.employment_status = 'relieved'
    emp.save(update_fields=['is_active', 'leaving_date', 'employment_status'])

    log_audit(
        request.user.username, AuditLog.ACTION_TRANSITION, emp,
        changes={k: [str(v) if v is not None else None, str(getattr(emp, k))] for k, v in before.items()},
        note=f'Deactivated: {DEACTIVATE_REASONS[reason]}' + (f' - {note}' if note else ''),
    )
    logger.info("Employee deactivated: '%s' (id=%s, type=%s) reason=%s by %s",
                emp.name, emp.id, employee_type, reason, request.user.username)
    return JsonResponse({
        'success': True,
        'message': f'{emp.name} deactivated. Records kept.',
        'open_items': _open_exit_items(emp, employee_type),
    })


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def reactivate_employee(request):
    """Undo a deactivation: active again, leaving date cleared."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
    employee_type = data.get('type')
    emp = _get_employee_by_type(data.get('id'), employee_type)
    if not emp:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
    if emp.is_active:
        return JsonResponse({'success': False, 'error': f'{emp.name} is already active'}, status=400)

    before = {'is_active': emp.is_active, 'leaving_date': emp.leaving_date,
              'employment_status': emp.employment_status}
    emp.is_active = True
    emp.leaving_date = None
    emp.employment_status = 'active'
    emp.save(update_fields=['is_active', 'leaving_date', 'employment_status'])
    log_audit(
        request.user.username, AuditLog.ACTION_TRANSITION, emp,
        changes={k: [str(v) if v is not None else None, str(getattr(emp, k))] for k, v in before.items()},
        note='Reactivated',
    )
    return JsonResponse({'success': True, 'message': f'{emp.name} is active again.'})
