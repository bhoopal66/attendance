"""
Custom User Management views for admin login accounts (django.contrib.auth.User).

Access is restricted to superusers flagged as IT Admin (see UserProfile.is_it_admin),
which is a narrower gate than the general superuser_required check used elsewhere.
"""

import json
import logging
from collections import OrderedDict

from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from ..models import UserProfile
from .utils import it_admin_required, is_super_admin, NAV_SECTIONS, NAV_SECTION_KEYS

logger = logging.getLogger('attendance')


def _clean_allowed_sections(raw):
    """Filter incoming section keys down to known, valid ones."""
    if not isinstance(raw, list):
        return []
    return [key for key in raw if key in NAV_SECTION_KEYS]


def _grouped_nav_permissions():
    """NAV_SECTIONS clustered by group label, preserving definition order."""
    groups = OrderedDict()
    for key, label, group in NAV_SECTIONS:
        groups.setdefault(group, []).append((key, label))
    return groups


def _clean_role(raw):
    """Only a role from the model's own choices is accepted.

    An unrecognised string must fall back to no role, never to a granted one:
    a typo in a request body should cost visibility, not hand it out.
    """
    valid = {c for c, _label in UserProfile.ROLE_CHOICES}
    value = (raw or '').strip()
    return value if value in valid else UserProfile.ROLE_NONE


# ── Phase 7 (12 Dec 2026): who may grant what ─────────────────────────────
# Powers that move or approve money: being a super admin (an unrestricted
# superuser), a business role, the Approvals or Payroll section, IT admin.
# Only a super admin may grant or remove them, nobody changes their own, and
# every access change is written to the audit log.
SENSITIVE_SECTIONS = {'approvals', 'payroll'}


def _access_state(user, profile):
    return {
        'is_superuser': bool(user.is_superuser) if user else False,
        'is_staff': bool(user.is_staff) if user else False,
        'is_active': bool(user.is_active) if user else False,
        'role': (profile.role if profile else '') or '',
        'is_it_admin': bool(profile.is_it_admin) if profile else False,
        'sections_restricted': bool(profile.sections_restricted) if profile else False,
        'allowed_sections': sorted((profile.allowed_sections or []) if profile else []),
        'linked_employee': _linked_label(profile),
    }


def _linked_label(profile):
    if not profile:
        return ''
    if profile.employee_id:
        return f'inhouse:{profile.employee_id}'
    if profile.remote_employee_id:
        return f'remote:{profile.remote_employee_id}'
    return ''


def _is_super(state):
    return state['is_superuser'] and not state['sections_restricted']


def _grant_refusal(actor, target, before, after):
    """Why `actor` may not move `target` from `before` to `after`."""
    changed = {k for k in after if after[k] != before.get(k)}
    if not changed:
        return None
    if target is not None and target.pk == actor.pk:
        return 'You cannot change your own access. Ask another administrator.'
    if is_super_admin(actor):
        return None
    sens_before = set(before.get('allowed_sections') or []) & SENSITIVE_SECTIONS
    sens_after = set(after.get('allowed_sections') or []) & SENSITIVE_SECTIONS
    if (_is_super(before) != _is_super(after) or 'role' in changed or 'is_it_admin' in changed
            or sens_before != sens_after
            or ('allowed_sections' in changed and not after['sections_restricted'] and after['is_superuser'])):
        return ('Only a super admin can grant or remove super admin, a role (Accounts, HR Admin, '
                'Executive Director…), IT admin, or the Payroll / Approvals sections.')
    return None


def _audit_access(actor, target, before, after, what):
    from ..audit import log_audit
    from ..models import AuditLog
    changes = {k: [before.get(k), after[k]] for k in after if after[k] != before.get(k)}
    if changes:
        log_audit(actor.username, AuditLog.ACTION_UPDATE if before else AuditLog.ACTION_CREATE,
                  target, changes=changes, note=f'User access {what}: {target.username}')


def _resolve_link(raw):
    """(employee, remote_employee) from a TCR ID, person ID or extension; '' clears."""
    from ..models import Employee, RemoteEmployee
    raw = (raw or '').strip()
    if not raw:
        return None, None, None
    emp = Employee.objects.filter(tcr_id=raw).first() or Employee.objects.filter(person_id=raw).first()
    if emp:
        return emp, None, None
    rem = RemoteEmployee.objects.filter(tcr_id=raw).first() or RemoteEmployee.objects.filter(extension_id=raw).first()
    if rem:
        return None, rem, None
    return None, None, f'No employee found for "{raw}" (use a TCR ID, person ID or extension).'


@login_required
@user_passes_test(it_admin_required)
def user_management(request):
    """Admin page to manage Django auth User accounts."""
    users = User.objects.select_related('profile').order_by('username')

    from ..role_can_do import ROLE_CAN_DO
    context = {
        'role_can_do': ROLE_CAN_DO,
        'users': users,
        'total_count': users.count(),
        'superuser_count': users.filter(is_superuser=True).count(),
        'active_count': users.filter(is_active=True).count(),
        'nav_permission_groups': _grouped_nav_permissions(),
        'role_choices': UserProfile.ROLE_CHOICES,
    }
    return render(request, 'attendance/user_management.html', context)


@login_required
@user_passes_test(it_admin_required)
@require_http_methods(["POST"])
def create_user(request):
    """Create a new Django auth User account."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    email = (data.get('email') or '').strip()

    if not username:
        return JsonResponse({'success': False, 'error': 'Username is required'}, status=400)
    if User.objects.filter(username__iexact=username).exists():
        return JsonResponse({'success': False, 'error': 'A user with this username already exists'}, status=400)
    if not password:
        return JsonResponse({'success': False, 'error': 'Password is required'}, status=400)

    try:
        validate_password(password)
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': ' '.join(e.messages)}, status=400)

    _after = {
        'is_superuser': bool(data.get('is_superuser', False)), 'is_staff': bool(data.get('is_staff', False)),
        'is_active': bool(data.get('is_active', True)), 'role': _clean_role(data.get('role')),
        'is_it_admin': bool(data.get('is_it_admin', False)),
        'sections_restricted': bool(data.get('sections_restricted', False)),
        'allowed_sections': sorted(_clean_allowed_sections(data.get('allowed_sections'))),
        'linked_employee': '',
    }
    _blank = {k: (False if isinstance(v, bool) else ([] if isinstance(v, list) else '')) for k, v in _after.items()}
    _refused = _grant_refusal(request.user, None, _blank, _after)
    if _refused:
        return JsonResponse({'success': False, 'error': _refused}, status=403)
    _emp, _rem, _link_err = _resolve_link(data.get('linked_employee'))
    if _link_err:
        return JsonResponse({'success': False, 'error': _link_err}, status=400)

    user = User.objects.create_user(
        username=username,
        email=email,
        password=password,
        first_name=(data.get('first_name') or '').strip(),
        last_name=(data.get('last_name') or '').strip(),
        is_active=bool(data.get('is_active', True)),
        is_staff=bool(data.get('is_staff', False)),
        is_superuser=bool(data.get('is_superuser', False)),
    )
    UserProfile.objects.create(
        user=user,
        role=_clean_role(data.get('role')),
        is_it_admin=bool(data.get('is_it_admin', False)),
        sections_restricted=bool(data.get('sections_restricted', False)),
        allowed_sections=_clean_allowed_sections(data.get('allowed_sections')),
        employee=_emp, remote_employee=_rem,
    )
    _after['linked_employee'] = _linked_label(user.profile)
    _audit_access(request.user, user, _blank, _after, 'created')

    logger.info(f"User account '{username}' created by {request.user.username}")
    return JsonResponse({'success': True})


@login_required
@user_passes_test(it_admin_required)
@require_http_methods(["POST"])
def update_user(request, user_id):
    """Update an existing Django auth User account."""
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'User not found'}, status=404)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    _profile = UserProfile.objects.filter(user=user).first()
    _before = _access_state(user, _profile)
    _after = dict(_before)
    for _k in ('is_superuser', 'is_staff', 'is_active', 'is_it_admin', 'sections_restricted'):
        if _k in data:
            _after[_k] = bool(data.get(_k))
    if 'role' in data:
        _after['role'] = _clean_role(data.get('role'))
    if 'allowed_sections' in data:
        _after['allowed_sections'] = sorted(_clean_allowed_sections(data.get('allowed_sections')))
    _emp = _rem = None
    if 'linked_employee' in data:
        _emp, _rem, _link_err = _resolve_link(data.get('linked_employee'))
        if _link_err:
            return JsonResponse({'success': False, 'error': _link_err}, status=400)
        _after['linked_employee'] = (f'inhouse:{_emp.pk}' if _emp else f'remote:{_rem.pk}' if _rem else '')
    _refused = _grant_refusal(request.user, user, _before, _after)
    if _refused:
        return JsonResponse({'success': False, 'error': _refused}, status=403)

    if 'email' in data:
        user.email = (data.get('email') or '').strip()
    if 'first_name' in data:
        user.first_name = (data.get('first_name') or '').strip()
    if 'last_name' in data:
        user.last_name = (data.get('last_name') or '').strip()

    # Guard against locking everyone out of Django Admin / this page.
    revoking_superuser = 'is_superuser' in data and not bool(data.get('is_superuser'))
    revoking_active = 'is_active' in data and not bool(data.get('is_active'))
    if (revoking_superuser or revoking_active) and user.is_superuser:
        if User.objects.filter(is_superuser=True, is_active=True).exclude(id=user.id).count() == 0:
            return JsonResponse({'success': False, 'error': 'Cannot remove the last active superuser'}, status=400)

    if 'is_active' in data:
        user.is_active = bool(data.get('is_active'))
    if 'is_staff' in data:
        user.is_staff = bool(data.get('is_staff'))
    if 'is_superuser' in data:
        user.is_superuser = bool(data.get('is_superuser'))

    password = data.get('password')
    if password:
        try:
            validate_password(password, user=user)
        except ValidationError as e:
            return JsonResponse({'success': False, 'error': ' '.join(e.messages)}, status=400)
        user.set_password(password)

    user.save()
    if password or any(k in data for k in ('email', 'first_name', 'last_name')):
        from ..audit import log_audit
        from ..models import AuditLog
        log_audit(request.user.username, AuditLog.ACTION_UPDATE, user,
                  changes={'details': [None, sorted(k for k in ('email', 'first_name', 'last_name')
                                                    if k in data) + (['password reset'] if password else [])]},
                  note=f'Login details changed: {user.username}')

    if ('is_it_admin' in data or 'sections_restricted' in data
            or 'allowed_sections' in data or 'role' in data or 'linked_employee' in data):
        profile, _ = UserProfile.objects.get_or_create(user=user)
        if 'role' in data:
            _old_role = profile.role
            profile.role = _clean_role(data.get('role'))
            if _old_role != profile.role:
                # A role change alters who can read identity numbers and bank
                # details. That is exactly the kind of grant an auditor asks
                # about later, so it is logged on its own line.
                logger.warning(
                    "COMPLIANCE ROLE CHANGE: '%s' %s -> %s by %s",
                    user.username, _old_role or 'none',
                    profile.role or 'none', request.user.username)
        if 'is_it_admin' in data:
            profile.is_it_admin = bool(data.get('is_it_admin'))
        if 'sections_restricted' in data:
            profile.sections_restricted = bool(data.get('sections_restricted'))
        if 'allowed_sections' in data:
            profile.allowed_sections = _clean_allowed_sections(data.get('allowed_sections'))
        if 'linked_employee' in data:
            profile.employee, profile.remote_employee = _emp, _rem
        profile.save()
    _audit_access(request.user, user, _before, _after, 'changed')

    logger.info(f"User account '{user.username}' updated by {request.user.username}")
    return JsonResponse({'success': True})


@login_required
@user_passes_test(it_admin_required)
@require_http_methods(["POST"])
def delete_user(request, user_id):
    """Delete a Django auth User account."""
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'User not found'}, status=404)

    if user.id == request.user.id:
        return JsonResponse({'success': False, 'error': 'You cannot delete your own account'}, status=400)

    if user.is_superuser and User.objects.filter(is_superuser=True, is_active=True).exclude(id=user.id).count() == 0:
        return JsonResponse({'success': False, 'error': 'Cannot delete the last active superuser'}, status=400)

    username = user.username
    from ..audit import log_audit
    from ..models import AuditLog
    log_audit(request.user.username, AuditLog.ACTION_DELETE, user,
              changes={'access': [_access_state(user, UserProfile.objects.filter(user=user).first()), None]},
              note=f'Login deleted: {username}')
    user.delete()
    logger.info(f"User account '{username}' deleted by {request.user.username}")
    return JsonResponse({'success': True})
