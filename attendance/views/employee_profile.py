"""
Employee Profile view — Phase 3 + Phase 4 + Phase 5 + Phase 6 + Phase 7 + Phase 8.

Provides a 360° read/edit view for a single in-house Employee.
Each section (personal, contact, identity, employment, salary, bank, cost,
document, recoverable, onboarding) submits independently via POST ?section=<name>.

Phase 4 addition:
  _save_employment and _save_bank now compare before/after values and
  create EmploymentHistory rows for every tracked field that changed.

Phase 5 addition:
  New _save_salary handler manages SalaryStructure revisions.
  Salary/currency fields removed from _save_bank (they now live in salary section).
  GET context includes current_salary and salary_history.

Phase 6 addition:
  New _save_cost handler manages EmployerCostSetup records (effective-dated).
  GET context includes current_cost and cost_history.

Phase 7 addition:
  New _save_document handler creates EmployeeDocument rows.
  GET context includes documents queryset (ordered by type then created_at).

Phase 8 addition:
  New _save_recoverable handler creates Recoverable sub-ledger rows.
  GET context includes recoverables queryset and type/status choices.

Phase 10 addition:
  GET context includes perf_trend (12-month target-vs-achieved series) and
  perf_current (latest month's performance row). Read-only on the profile —
  targets are edited on the Team Performance page or in Django admin.

360 Coverage addition:
  GET context now also includes: return-to-work records, the current
  payroll period's weekly-off (Sunday) entitlement, the current EmployeeVisa
  (masked identity numbers, revealed via the existing compliance_reveal
  endpoint with group='visa_number'), an itemized leave ledger, active/past
  warnings, the asset register, and a cross-model audit trail. New handlers:
  _save_return_to_work, _save_sunday_override, _save_visa, _save_visa_cancel,
  _save_warning, _save_asset.
"""

import json
import logging
from datetime import date

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from django.utils import timezone

import datetime

from ..models import (
    AuditLog, Employee, EmployeeAsset, EmployeeReturnToWork, EmployeeVisa,
    EmployeeWarning, EmploymentHistory, LeaveLedgerEntry, RemoteEmployee,
    SalaryStructure,
    EmployerCostSetup, EmployeeDocument, Recoverable,
)
from ..audit import log_audit
from .. import compliance_access as access
from .. import services_compliance as svc_compliance
from ..services_compliance import build_block as build_compliance_block
from ..services_profile_header import build as build_profile_header
from .utils import is_super_admin, section_required

logger = logging.getLogger('attendance')


def _get_employee_by_person_id(person_id):
    """Resolve an Employee for a profile URL keyed on person_id.

    person_id is only unique together with name (attendance/models.py:
    Employee.Meta.unique_together) — biometric machine slots get reassigned
    to a different named employee over time, so two Employee rows can
    legitimately share a person_id (one active, one a former leaver).
    get_object_or_404 with a plain person_id= filter would raise
    MultipleObjectsReturned (an uncaught 500) in that case, so disambiguate
    here instead: prefer an active employee, then the most recently updated.
    """
    from django.http import Http404
    matches = list(Employee.objects.filter(person_id=person_id).order_by('-updated_at'))
    if not matches:
        raise Http404('Employee not found')
    if len(matches) > 1:
        logger.warning(
            'Duplicate person_id=%s shared by employee ids %s — picking best match',
            person_id, [m.pk for m in matches])
        active = [m for m in matches if m.is_active]
        if active:
            matches = active
    return matches[0]


def _get_remote_by_extension_id(extension_id):
    """Resolve a RemoteEmployee for a profile URL keyed on extension_id.

    Same disambiguation as the in-house resolver above: extension_id is only
    unique together with name (RemoteEmployee.Meta.unique_together), because a
    phone extension gets reassigned when someone leaves.
    """
    from django.http import Http404
    matches = list(RemoteEmployee.objects.filter(extension_id=extension_id)
                   .order_by('-updated_at'))
    if not matches:
        raise Http404('Employee not found')
    if len(matches) > 1:
        logger.warning(
            'Duplicate extension_id=%s shared by remote employee ids %s — picking best match',
            extension_id, [m.pk for m in matches])
        active = [m for m in matches if m.is_active]
        if active:
            matches = active
    return matches[0]


def _is_inhouse(person):
    return isinstance(person, Employee)


def _kind(person):
    """'inhouse' | 'remote' — the string the payroll services take."""
    return 'inhouse' if _is_inhouse(person) else 'remote'


def _scope(person):
    """Dual-employee FK filter/create kwargs.

    Writing `employee=person` for a RemoteEmployee does not raise — it just
    matches or creates nothing useful, which is how the same bug keeps
    reappearing in this codebase. Everything person-scoped goes through here.
    """
    if _is_inhouse(person):
        return {'employee': person, 'remote_employee': None}
    return {'employee': None, 'remote_employee': person}


def _identifier(person):
    """The human-facing ID for this person — person_id or extension_id."""
    return getattr(person, 'person_id', None) or getattr(person, 'extension_id', '')


def _profile_url(person):
    from django.urls import reverse
    if _is_inhouse(person):
        return reverse('employee_profile', args=[person.person_id])
    return reverse('remote_employee_profile', args=[person.extension_id])


def _reveal_url(person):
    from django.urls import reverse
    if _is_inhouse(person):
        return reverse('compliance_reveal', args=[person.person_id])
    return reverse('remote_compliance_reveal', args=[person.extension_id])


# Default onboarding checklist items — keys are stable IDs, values are labels
ONBOARDING_ITEMS = {
    'offer_letter':       'Offer letter signed',
    'id_documents':       'ID documents collected',
    'bank_details':       'Bank details captured',
    'it_access':          'IT access provisioned',
    'wps_registration':   'WPS / payroll registration',
    'eid_application':    'Emirates ID / visa application',
    'induction_complete': 'Induction / orientation done',
    'policy_ack':         'Company policy acknowledged',
}


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def employee_profile(request, person_id):
    """
    GET  — render 360° profile page for the given in-house employee.
    POST — update the section specified by ?section= query param.
    """
    return _render_profile(request, _get_employee_by_person_id(person_id))


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
def remote_employee_profile(request, extension_id):
    """The same 360° profile, for a remote employee.

    Deliberately the same view body rather than a parallel implementation:
    a second copy would drift, and the drift would be invisible because
    nobody opens both pages side by side. What differs between the two is
    handled by `_scope()`/`_kind()` and the three `not is_inhouse` branches
    below, all of which are about data that genuinely does not exist for
    remote staff rather than about rendering a lesser page.
    """
    return _render_profile(request, _get_remote_by_extension_id(extension_id))


def _render_profile(request, employee):
    is_inhouse = _is_inhouse(employee)
    kind = _kind(employee)
    scope = _scope(employee)

    if request.method == 'POST':
        return _handle_section_post(request, employee)

    # Build onboarding checklist as list of (key, label, is_done) tuples — no custom tag needed
    saved = employee.onboarding_checklist or {}
    checklist_rows = [
        (key, label, saved.get(key, False))
        for key, label in ONBOARDING_ITEMS.items()
    ]
    checklist_done = sum(1 for _, _, done in checklist_rows if done)

    from attendance.services_first_week import build_rows, plan_for, should_show
    first_week_show = should_show(employee.joining_date, saved,
                                  force=request.GET.get('first_week') == '1')
    first_week_rows = build_rows(is_inhouse, saved)
    first_week_title = plan_for(is_inhouse)['title']
    first_week_done = sum(1 for r in first_week_rows if r['done'])

    # All active in-house employees for the reporting_manager dropdown.
    # Self-exclusion applies only in-house — a RemoteEmployee pk is a different
    # table's pk and excluding by it would drop an unrelated manager.
    managers = Employee.objects.filter(is_active=True).order_by('name')
    if is_inhouse:
        managers = managers.exclude(pk=employee.pk)

    # Employment history — newest first, all entries
    employment_history = employee.employment_history.order_by(
        '-effective_date', '-changed_at'
    )

    # Salary structure — current approved revision + full history
    current_salary = (
        employee.salary_structures.filter(status='approved')
        .order_by('-effective_from', '-created_at')
        .first()
    )
    salary_history = employee.salary_structures.order_by('-effective_from', '-created_at')

    # Employer cost setup — most recent entry + full history
    current_cost = (
        employee.cost_setups
        .order_by('-effective_from', '-created_at')
        .first()
    )
    cost_history = employee.cost_setups.order_by('-effective_from', '-created_at')

    # Salary cycle — employee override + group + company default timelines
    from ..services_salary_cycle import default_cycle_timeline, employee_cycle_timeline, group_cycle_timeline
    from payroll.services_payroll_engine import SECTION_LABELS, classify_employee_section
    salary_cycle_history = employee_cycle_timeline(employee)
    salary_cycle_defaults = default_cycle_timeline()
    salary_cycle_group_key = classify_employee_section(employee)
    salary_cycle_group_label = SECTION_LABELS.get(salary_cycle_group_key, salary_cycle_group_key) if salary_cycle_group_key else None
    salary_cycle_group_history = group_cycle_timeline(salary_cycle_group_key) if salary_cycle_group_key else []

    # Employee documents — all records, ordered by type then newest first
    documents = employee.documents.order_by('document_type', '-created_at')

    # Recoverables — all records, newest first; split by status for display
    recoverables = employee.recoverables.order_by('-created_at')

    # Salary advances are entered on Payroll -> Deductions only (decision,
    # 6 Dec 2026); the profile lists them read-only beside the recoverables.
    from payroll.models import DeductionEntry
    advance_entries = DeductionEntry.objects.filter(
        **scope, category='advance').order_by('-start_year', '-start_month', '-id')

    # Return to work — every recorded coming-back-from-leave event.
    return_to_work_records = EmployeeReturnToWork.objects.filter(
        **scope).order_by('-actual_return', '-id')

    # Current visa + full renewal history, identity numbers masked per the
    # same role matrix as Emirates ID/passport.
    from ..services_identity import current_visa, visa_history, visa_masked_fields
    visa_role = access.role_of(request.user)
    visa_current = current_visa(employee)
    visa_history_rows = visa_history(employee)
    visa_masked = visa_masked_fields(visa_current, visa_role)

    # Itemized leave: the ledger (every movement) plus request history (status/approver).
    leave_ledger = LeaveLedgerEntry.objects.filter(**scope).order_by('-entry_date', '-id')
    # Both kinds raise leave from the employee portal, and `LeaveRequest`
    # carries both FKs, so the same related name works either way.
    leave_requests = employee.leave_requests.order_by('-start_date')

    # Warnings — full history, newest first.
    from ..services_warnings import warning_history
    warnings = warning_history(employee)

    # Assets — full custody register.
    from ..services_assets import asset_history
    assets = asset_history(employee)

    # Phase 10 — performance trend (12 months ending this month).
    # Imported lazily to avoid a module-level attendance→payroll import cycle.
    today_d = date.today()
    try:
        from payroll.services_performance import person_trend
        perf_trend = person_trend(employee, kind, today_d.year, today_d.month, months=12)
        perf_current = perf_trend[-1] if perf_trend else None
        perf_max = max(
            (max(p['target'], p['achieved']) for p in perf_trend),
            default=0,
        )
        perf_has_data = any(p['target'] or p['achieved'] for p in perf_trend)
    except Exception:
        logger.exception('Performance trend unavailable for employee %s', employee.pk)
        perf_trend, perf_current, perf_max, perf_has_data = [], None, 0, False

    # Weekly-off (Sunday) entitlement for the current payroll period. Imported
    # lazily — same attendance→payroll cycle concern as perf_trend above.
    try:
        from payroll.services_sunday_entitlement_db import entitlement_summary
        sunday_entitlement = entitlement_summary(employee, kind, today_d.year, today_d.month)
    except Exception:
        logger.exception('Sunday entitlement unavailable for employee %s', employee.pk)
        sunday_entitlement = None

    # Cross-model audit trail — paginated, newest first.
    from ..services_audit_trail import employee_audit_trail
    audit_trail_page = Paginator(employee_audit_trail(employee), 25).get_page(
        request.GET.get('audit_page'))

    # Final settlement — a live, read-only estimate (see services_final_settlement
    # for what it deliberately refuses to guess). Imported lazily, same
    # attendance→payroll cycle concern as perf_trend/sunday_entitlement above.
    try:
        from payroll.services_final_settlement import estimate as estimate_final_settlement
        final_settlement = estimate_final_settlement(employee)
    except Exception:
        logger.exception('Final settlement estimate unavailable for employee %s', employee.pk)
        final_settlement = None

    context = {
        'employee':           employee,
        # Everything URL- and kind-dependent is resolved here rather than in
        # the template, so the 22 section includes stay identical for both
        # employee kinds — they only ever read `profile_url`.
        'person_kind':        kind,
        'is_inhouse':         is_inhouse,
        'identifier':         _identifier(employee),
        'profile_url':        _profile_url(employee),
        'reveal_url':         _reveal_url(employee),
        'managers':           managers,
        'checklist_rows':     checklist_rows,
        'checklist_done':     checklist_done,
        'checklist_total':    len(ONBOARDING_ITEMS),
        'first_week_show':    first_week_show,
        'first_week_rows':    first_week_rows,
        'first_week_title':   first_week_title,
        'first_week_done':    first_week_done,
        'completeness':       employee.profile_completeness,
        'employment_history': employment_history,
        'current_salary':     current_salary,
        'salary_history':     salary_history,
        'current_cost':       current_cost,
        'cost_history':       cost_history,
        'salary_cycle_history':  salary_cycle_history,
        'salary_cycle_group_label':   salary_cycle_group_label,
        'salary_cycle_group_history': salary_cycle_group_history,
        'salary_cycle_defaults': salary_cycle_defaults,
        'documents':          documents,
        'document_type_choices': EmployeeDocument.DOCUMENT_TYPES,
        'recoverables':            recoverables,
        'recoverable_type_choices': RECOVERABLE_TYPES_OFFERED,
        'advance_entries':          advance_entries,
        'recoverable_status_choices': Recoverable.STATUS_CHOICES,
        # 360 coverage additions
        'return_to_work_records': return_to_work_records,
        'sunday_entitlement':     sunday_entitlement,
        'visa_current':           visa_current,
        'visa_history_rows':      visa_history_rows,
        'visa_masked':            visa_masked,
        'visa_status_choices':    EmployeeVisa.VISA_STATUS_CHOICES,
        'visa_sponsor_type_choices': EmployeeVisa.SPONSOR_TYPE_CHOICES,
        'leave_ledger':           leave_ledger,
        'leave_requests':         leave_requests,
        'warnings':               warnings,
        'warning_severity_choices': EmployeeWarning.SEVERITY_CHOICES,
        'warning_category_choices': EmployeeWarning.CATEGORY_CHOICES,
        'assets':                 assets,
        'asset_type_choices':     EmployeeAsset.ASSET_TYPE_CHOICES,
        'asset_condition_choices': EmployeeAsset.CONDITION_CHOICES,
        'audit_trail_page':       audit_trail_page,
        'final_settlement':       final_settlement,
        # Phase 10 — performance
        'perf_trend':    perf_trend,
        'perf_current':  perf_current,
        'perf_max':      perf_max,
        'perf_has_data': perf_has_data,
        'perf_year':     today_d.year,
        'perf_month':    today_d.month,
        # Field choices exposed to template
        'gender_choices':       Employee.GENDER_CHOICES,
        'blood_group_choices':  Employee.BLOOD_GROUP_CHOICES,
        'status_choices':       Employee.EMPLOYMENT_STATUS_CHOICES,
        'currency_choices':     Employee._meta.get_field('currency').choices,
        # Compliance block — assembled per viewer. A field this user may not
        # see is ABSENT from the context, not present and hidden by the
        # template, so it never reaches the browser at all.
        'compliance':           build_compliance_block(employee, request.user),
        # Redesigned header: state, alerts and key facts. An empty alert list
        # renders nothing at all — see services_profile_header for why there is
        # no "everything is fine" banner.
        **build_profile_header(employee),
        'visa_type_choices':    Employee.VISA_TYPE_CHOICES,
        'contract_type_choices': Employee.CONTRACT_TYPE_CHOICES,
        'commission_plans':     _commission_plans(),
        # Salary and job changes by anyone but a super admin wait for
        # approval (bhoopal, 12 Dec 2026); the cards say so, and the
        # requests still waiting are listed at the top.
        'can_edit_directly':    is_super_admin(request.user),
        'hr_pending_requests':  _hr_pending(employee),
    }
    context.update(_pay_terms_context(employee))
    try:
        from payroll.services_balance_account import account
        context['balance_account'] = account(employee)
    except Exception:
        logger.exception('Balance account unavailable for %s', employee.pk)
        context['balance_account'] = None
    return render(request, 'attendance/employee_profile.html', context)


def _pay_terms_context(employee):
    """Pay terms card (bhoopal, 13 Dec 2026): UAE / outside UAE, fixed /
    variable, UAE remote at 50% or an agreed amount."""
    from django.utils import timezone
    from payroll import services_pay_terms as pt
    from payroll.models import PayTerms
    scope = _scope(employee)
    today = timezone.localdate()
    nxt = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return {
        'pay_terms_current': pt.current_terms(employee),
        'contract_basic': pt.contract_basic(employee, today),
        'pay_terms_pending': pt.pending_terms(employee),
        'pay_terms_history': list(PayTerms.objects.filter(**scope)
                                  .exclude(status=PayTerms.STATUS_SUPERSEDED)[:12]),
        'pay_terms_region_default': pt.suggested_region(employee),
        'pay_terms_commission_default': pt.commission_eligible(employee, today.year, today.month),
        'pay_terms_months': [(today.year, today.month), nxt],
        'pay_terms_emp_type': _kind(employee),
    }


def _hr_pending(employee):
    from .. import services_hr_requests as hr
    return [{'req': r, 'label': hr.TYPE_LABELS.get(r.request_type, r.request_type),
             'step': r.pending_step} for r in hr.pending_for_person(employee)]


# ── Section POST handlers ──────────────────────────────────────────────────────

# Sections that edit fields on the employee row itself and had no audit
# entry (bhoopal, 14 Dec 2026: every input and edit carries a dated audit).
# The others write their own rows and audit them where they are saved.
_FIELD_AUDITED_SECTIONS = ('personal', 'contact', 'identity', 'onboarding', 'first_week')
# Identity numbers go into the audit masked to their last 4 characters, the
# same way bank account numbers are.
_MASKED_FIELDS = ('national_id', 'passport_number')


def _field_snapshot(emp):
    snap = {}
    for f in emp._meta.concrete_fields:
        val = getattr(emp, f.attname)
        if f.get_internal_type() in ('FileField', 'ImageField'):
            val = val.name or None
        snap[f.attname] = val
    return snap


def _mask(val):
    if val in (None, ''):
        return val
    val = str(val)
    return '****' + val[-4:] if len(val) > 4 else '****'


def _audit_field_edit(request, emp, section, before):
    from ..audit import diff_fields
    changes = diff_fields(before, _field_snapshot(emp))
    changes.pop('updated_at', None)
    if not changes:
        return
    for key in _MASKED_FIELDS:
        if key in changes:
            changes[key] = [_mask(changes[key][0]), _mask(changes[key][1])]
    log_audit(_actor(request), AuditLog.ACTION_UPDATE, emp, changes=changes,
              note=f'Profile {section} edited for {emp.name} ({_identifier(emp)})'[:255])


def _handle_section_post(request, employee):
    section = request.GET.get('section', '')
    handlers = {
        'personal':     _save_personal,
        'contact':      _save_contact,
        'identity':     _save_identity,
        'employment':   _save_employment,
        'salary':       _save_salary,
        'bank':         _save_bank,
        'cost':         _save_cost,
        'document':     _save_document,
        'recoverable':  _save_recoverable,
        'recoverable_check': _check_recoverable,
        'onboarding':   _save_onboarding,
        'first_week':   _save_first_week,
        'compliance':   _save_compliance,
        'return_to_work':     _save_return_to_work,
        'sunday_entitlement': _save_sunday_override,
        'visa':               _save_visa,
        'visa_cancel':        _save_visa_cancel,
        'warning':            _save_warning,
        'asset':              _save_asset,
    }
    handler = handlers.get(section)
    if not handler:
        return JsonResponse({'ok': False, 'error': f'Unknown section: {section}'}, status=400)

    try:
        before = _field_snapshot(employee) if section in _FIELD_AUDITED_SECTIONS else None
        result = handler(request, employee)
        employee.save()
        if before is not None:
            _audit_field_edit(request, employee, section, before)
        body = {'ok': True, 'completeness': employee.profile_completeness}
        if isinstance(result, dict):
            body.update(result)
        return JsonResponse(body)
    except Exception as exc:
        logger.exception('Employee profile save error (section=%s, id=%s)', section, employee.pk)
        msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        return JsonResponse({'ok': False, 'error': msg}, status=400)


def _get(request, key, default=''):
    return request.POST.get(key, default).strip()


def _save_personal(request, emp):
    emp.date_of_birth = _get(request, 'date_of_birth') or None
    emp.gender        = _get(request, 'gender') or None
    emp.blood_group   = _get(request, 'blood_group') or None
    if 'profile_photo' in request.FILES:
        emp.profile_photo = request.FILES['profile_photo']


def _save_contact(request, emp):
    emp.email                   = _get(request, 'email') or None
    emp.phone                   = _get(request, 'phone') or None
    emp.emergency_contact_name  = _get(request, 'emergency_contact_name') or None
    emp.emergency_contact_phone = _get(request, 'emergency_contact_phone') or None
    emp.uae_address             = _get(request, 'uae_address') or None
    emp.home_country_address    = _get(request, 'home_country_address') or None


def _save_identity(request, emp):
    emp.national_id      = _get(request, 'national_id') or None
    emp.passport_number  = _get(request, 'passport_number') or None


# ── Fields tracked for Employment History ────────────────────────────────────

# Each entry: (model_attr, change_type_key, human_label_fn)
# human_label_fn converts the raw DB value → a human-readable string for history display.

def _label_mgr(emp, mgr_id):
    """Resolve a reporting_manager_id to a display name."""
    if not mgr_id:
        return None
    try:
        mgr = Employee.objects.get(pk=int(mgr_id))
        return f"{mgr.name} ({mgr.person_id})"
    except (Employee.DoesNotExist, ValueError):
        return str(mgr_id)


# Employment fields that wait for approval when a non-super-admin edits them.
_HELD_EMPLOYMENT_FIELDS = ('designation', 'department', 'team', 'location',
                           'employment_status')

# Held for a second person on the Held changes page (13 Dec 2026).
_HELD_PROFILE_FIELDS = ('joining_date', 'notice_date', 'relieving_date', 'visa_provider')

_EMPLOYMENT_TRACKED = [
    # (field_attr, change_type)
    ('designation',       'designation'),
    ('department',        'department'),
    ('team',              'team'),
    ('location',          'location'),
    ('employment_status', 'employment_status'),
    ('visa_provider',     'visa_provider'),
]
# reporting_manager_id needs special handling (FK → display name)


def _save_employment(request, emp):
    """Save employment section and auto-log any changed tracked fields."""
    # ── Snapshot before ────────────────────────────────────────────────────────
    before = {
        'designation':       emp.designation,
        'department':        emp.department,
        'team':              emp.team,
        'location':          emp.location,
        'employment_status': emp.employment_status,
        'visa_provider':     emp.visa_provider,
        'reporting_manager': _label_mgr(emp, emp.reporting_manager_id),
    }
    before_mgr_id = emp.reporting_manager_id
    before_dates = {f: getattr(emp, f) for f in _HELD_PROFILE_FIELDS}

    # ── Apply new values ───────────────────────────────────────────────────────
    emp.employment_status = _get(request, 'employment_status') or 'active'
    emp.joining_date      = _get(request, 'joining_date') or None
    emp.notice_date       = _get(request, 'notice_date') or None
    emp.relieving_date    = _get(request, 'relieving_date') or None
    emp.designation       = _get(request, 'designation') or None
    department            = _get(request, 'department') or None
    if department not in (None, 'Sales', 'Admin'):
        raise ValueError('Department must be Sales or Admin (it decides the payroll section).')
    emp.department        = department
    # Visa provider is set here only (decision, 6 Dec 2026). An old form
    # without the field leaves it unchanged.
    if 'visa_provider' in request.POST:
        vp = _get(request, 'visa_provider') or None
        if vp not in (None, 'Jumbo', 'OnTime', 'Taamul'):
            raise ValueError('Unknown visa provider.')
        emp.visa_provider = vp
    emp.location          = _get(request, 'location') or None
    emp.team              = _get(request, 'team') or None
    mgr_id = _get(request, 'reporting_manager')
    emp.reporting_manager_id = int(mgr_id) if mgr_id.isdigit() else None

    # Salary and job changes wait for approval (bhoopal, 12 Dec 2026), a
    # super admin's own included since 13 Dec 2026 (standing rule: every
    # edit needs a second person). The held fields go back to what they
    # were; the proposed values become requests after the rest is saved.
    proposed = None
    if True:
        from ..models import Employee as _Emp
        proposed = {f: getattr(emp, f) for f in _HELD_EMPLOYMENT_FIELDS}
        proposed['reporting_manager'] = (
            _Emp.objects.filter(pk=emp.reporting_manager_id).first()
            if emp.reporting_manager_id else None)
        for f in _HELD_EMPLOYMENT_FIELDS:
            setattr(emp, f, before[f])
        emp.reporting_manager_id = before_mgr_id

    # Dates and the visa provider move pay (proration, WPS file), so they wait
    # for a second person too (Held changes, 13 Dec 2026).
    dated = {}
    for f in _HELD_PROFILE_FIELDS:
        old = before_dates[f]
        new = getattr(emp, f) or None
        if str(new or '') != str(old or ''):
            dated[f] = str(new) if new else None
            setattr(emp, f, old)

    # ── Snapshot after ─────────────────────────────────────────────────────────
    after = {
        'designation':       emp.designation,
        'department':        emp.department,
        'team':              emp.team,
        'location':          emp.location,
        'employment_status': emp.employment_status,
        'visa_provider':     emp.visa_provider,
        'reporting_manager': _label_mgr(emp, emp.reporting_manager_id),
    }

    # ── Write history rows for changed fields ──────────────────────────────────
    reason       = _get(request, 'history_reason')
    changed_by   = request.user.username if request.user.is_authenticated else 'system'
    today        = date.today()

    for field, change_type in _EMPLOYMENT_TRACKED:
        prev_val = before[field]
        new_val  = after[field]
        if prev_val != new_val:
            EmploymentHistory.objects.create(
                **_scope(emp),
                change_type=change_type,
                effective_date=today,
                previous_value=prev_val,
                new_value=new_val,
                reason=reason,
                changed_by=changed_by,
            )

    # reporting_manager handled separately (uses resolved display labels)
    if before['reporting_manager'] != after['reporting_manager']:
        EmploymentHistory.objects.create(
            **_scope(emp),
            change_type='reporting_manager',
            effective_date=today,
            previous_value=before['reporting_manager'],
            new_value=after['reporting_manager'],
            reason=reason,
            changed_by=changed_by,
        )

    messages = []
    if proposed is not None:
        from .. import services_hr_requests as hr
        opened = hr.submit_employment(
            emp, proposed, changed_by,
            effective_from=_get(request, 'effective_from') or None, reason=reason)
        if opened:
            messages.append('Sent for approval: ' + '; '.join(r.summary for r in opened)
                            + '. It takes effect once HR and the Director approve.')
    if dated:
        from ..services_held_people import hold_profile_fields
        change = hold_profile_fields(emp, _kind(emp), dated, request.user, reason)
        messages.append(f'Saved as a request: {change.summary}. It takes effect once a second '
                        'person approves it (Inbox, or Held changes).')
    if messages:
        return {'message': ' '.join(messages), 'pending_approval': True}


def _save_salary(request, emp):
    """
    Phase 5 — Save a new salary structure revision.

    Steps:
      1. Read and validate the five component values.
      2. Supersede any existing 'approved' rows for this employee.
      3. Create the new 'approved' SalaryStructure row.
      4. Sync Employee.salary to the new gross so payroll code is unaffected.
      5. Log a 'salary' EmploymentHistory row.
    """
    def _dec(key):
        raw = _get(request, key) or '0'
        try:
            from decimal import Decimal, InvalidOperation
            val = Decimal(raw)
            return val if val >= 0 else Decimal('0')
        except Exception:
            return 0

    def _dec_or_none(key):
        """Reference figures are optional: blank means "not recorded", which
        is a different fact from a recorded zero and must not become one."""
        raw = (_get(request, key) or '').strip()
        if raw == '':
            return None
        try:
            from decimal import Decimal
            val = Decimal(raw)
            return val if val >= 0 else None
        except Exception:
            return None

    basic           = _dec('basic')
    housing         = _dec('housing')
    transport       = _dec('transport')
    phone           = _dec('phone')
    other_allowance = _dec('other_allowance')
    offer_letter    = _dec_or_none('offer_letter_salary')
    # The contract basic is set on the Pay terms card only (bhoopal, 13 Dec
    # 2026). A new revision keeps the figure already on file; a changed one
    # posted from an old page is refused, never applied.
    _cur = (emp.salary_structures.filter(status='approved')
            .order_by('-effective_from', '-created_at').first())
    contract = _cur.contract_salary if _cur is not None else None
    if _get(request, 'contract_salary'):
        posted = _dec_or_none('contract_salary')
        if posted is not None and (contract is None or posted != contract):
            raise ValueError('The contract basic salary is set on the Pay terms card.')
    currency        = _get(request, 'currency') or emp.currency or 'AED'
    revision_reason = _get(request, 'revision_reason')
    raw_date        = _get(request, 'effective_from')
    effective_from  = raw_date or str(date.today())

    from decimal import Decimal
    new_gross = sum([basic, housing, transport, phone, other_allowance], Decimal('0'))

    # Salary is set on the Pay terms card only (bhoopal, 13 Dec 2026). This
    # card splits that figure into basic, housing and the rest, so the parts
    # must add up to it; a different total is refused, never applied.
    current = Decimal(str(emp.salary)) if emp.salary is not None else None
    if current is None:
        raise ValueError('Set the salary on the Pay terms card first. '
                         'This card only splits it into basic, housing and allowances.')
    if abs(new_gross - current) > Decimal('0.01'):
        raise ValueError(
            f'The parts add up to {new_gross:,.2f} but the salary is {current:,.2f}. '
            f'Salary is changed on the Pay terms card; here it can only be split '
            f'into basic, housing and allowances.')
    if currency != (emp.currency or 'AED'):
        raise ValueError('Currency is part of the pay terms. Change it on the Pay terms card.')

    # Everyone proposes; the change waits for approval (bhoopal, 12 Dec 2026;
    # a super admin's own too since 13 Dec 2026). Nothing changes here.
    if True:
        from .. import services_hr_requests as hr
        opened = hr.submit_salary(emp, {
            'basic': basic, 'housing': housing, 'transport': transport,
            'phone': phone, 'other_allowance': other_allowance,
            'currency': currency, 'offer_letter_salary': offer_letter,
            'contract_salary': contract, 'effective_from': raw_date or None,
            'reason': revision_reason,
        }, request.user.username)
        return {'message': 'Sent for approval: ' + opened[0].summary
                + '. It takes effect once HR and the Director approve.',
                'pending_approval': True}

    # Snapshot previous salary for history log
    prev_salary = emp.salary
    prev_currency = emp.currency or 'AED'

    # Supersede current approved rows
    emp.salary_structures.filter(status='approved').update(status='superseded')

    # Create new approved revision
    created_by = request.user.username if request.user.is_authenticated else 'system'
    new_structure = SalaryStructure.objects.create(
        **_scope(emp),
        effective_from=effective_from,
        basic=basic,
        housing=housing,
        transport=transport,
        phone=phone,
        other_allowance=other_allowance,
        # Recorded, never calculated with — see the model's field comments.
        offer_letter_salary=offer_letter,
        contract_salary=contract,
        currency=currency,
        revision_reason=revision_reason,
        status='approved',
        created_by=created_by,
    )

    # Keep Employee.salary in sync with new gross (payroll reads this)
    emp.salary   = new_gross
    emp.currency = currency

    # Phase 13 — audit trail
    try:
        from ..audit import log_audit, diff_fields
        from ..models import AuditLog
        log_audit(
            actor=created_by, action=AuditLog.ACTION_CREATE, instance=new_structure,
            changes=diff_fields(
                {'salary': f'{prev_currency} {prev_salary}' if prev_salary is not None else None},
                {'salary': f'{currency} {new_gross}'},
            ),
            note=f'Salary revision for {emp.name} ({_identifier(emp)})',
        )
    except Exception:
        pass

    # Log to EmploymentHistory
    salary_before_str = f"{prev_currency} {prev_salary}" if prev_salary is not None else None
    salary_after_str  = f"{currency} {new_gross}"
    EmploymentHistory.objects.create(
        **_scope(emp),
        change_type='salary',
        effective_date=date.today(),
        previous_value=salary_before_str,
        new_value=salary_after_str,
        reason=revision_reason,
        changed_by=created_by,
    )


def _save_bank(request, emp):
    """Save bank / payroll-admin section (bank details + pay cycle only).

    Salary and currency are now managed exclusively through the Salary Structure
    section (_save_salary). This handler no longer touches emp.salary or
    emp.currency.
    """
    # Phase 3 (bhoopal, 12 Dec 2026): the account salary goes to changes only
    # through approval (HR, then Director); a super admin's edit applies at
    # once. Either way the change is audited, account number masked.
    from .. import services_transactions as TX
    from .utils import is_super_admin
    actor = request.user.username if request.user.is_authenticated else 'system'
    proposed = {f: _get(request, f) for f in TX.BANK_FIELDS if f in request.POST}
    changes = TX.bank_changes(emp, proposed)
    result = None
    # A super admin's own change waits too since 13 Dec 2026 (standing rule).
    if changes:
        from .. import services_hr_requests as hr
        req = hr.submit_bank(emp, proposed, actor, reason=_get(request, 'bank_change_reason'))
        result = {'message': f'Sent for approval: {req.summary}. It takes effect once HR '
                             'and the Director approve.', 'pending_approval': True}

    # The pay cycle is set by approving Pay terms (bhoopal, 13 Dec 2026: one
    # place per input); an unchanged value from an old page is ignored.
    posted_cycle = _get(request, 'salary_cycle_start_day')
    if posted_cycle and str(posted_cycle) != str(emp.salary_cycle_start_day):
        raise ValueError(CYCLE_ON_PAY_TERMS)
    return result


CYCLE_ON_PAY_TERMS = ('The pay cycle is set by approved Pay terms (UAE staff 21st to 20th, '
                      'outside the UAE 1st to the last day). Change it on the Pay terms card.')


def _save_cost(request, emp):
    """
    Phase 6 — Save a new EmployerCostSetup revision for an in-house employee.

    Each save creates a new row; no existing rows are altered.
    The most recent row (by effective_from) is treated as "current".
    """
    from decimal import Decimal

    def _dec(key):
        raw = request.POST.get(key, '0').strip() or '0'
        try:
            val = Decimal(raw)
            return val if val >= 0 else Decimal('0')
        except Exception:
            return Decimal('0')

    effective_from = _get(request, 'effective_from') or str(date.today())
    try:
        date.fromisoformat(effective_from)
    except ValueError:
        raise ValueError('Effective from must be a date.')
    fields = {k: str(_dec(k)) for k in COST_FIELDS}
    fields.update(effective_from=effective_from, notes=_get(request, 'notes'))
    total = sum(Decimal(fields[k]) for k in COST_FIELDS)
    # Employer cost feeds profitability, so a new revision waits for a second
    # person (bhoopal's standing rule, 13 Dec 2026) and is written on approval.
    from ..services_held_controls import hold_employer_cost
    hold_employer_cost(emp, _kind(emp), fields, request.user,
                       f'Employer cost for {emp.name} ({_identifier(emp)}) from {effective_from}: '
                       f'AED {total:,.2f} a month')
    return {'pending_approval': True,
            'message': 'Saved as a request. The new employer cost takes effect once a second '
                       'person approves it (Inbox, or Held changes).'}


COST_FIELDS = ('manpower_monthly_fee', 'visa_amortisation_monthly', 'visa_status_change_amortisation',
               'medical_insurance_monthly', 'eos_provision_monthly', 'leave_salary_provision_monthly',
               'air_ticket_provision_monthly', 'recruitment_cost_allocation', 'other_cost_monthly')


def _write_employer_cost(change, actor):
    """Applier for a held employer cost revision: one new row, never an edit."""
    from decimal import Decimal
    from django.core.exceptions import ValidationError
    from ..audit import log_audit
    from ..models import AuditLog, Employee, RemoteEmployee
    p = change.payload
    model = Employee if p['kind'] == 'inhouse' else RemoteEmployee
    emp = model.objects.filter(pk=p['id']).first()
    if emp is None:
        raise ValidationError('Employee not found.')
    f = p['fields']
    new_cost = EmployerCostSetup.objects.create(
        **_scope(emp), effective_from=f['effective_from'], notes=f.get('notes', ''),
        created_by=change.requested_by,
        **{k: Decimal(f[k]) for k in COST_FIELDS})
    log_audit(actor=actor, action=AuditLog.ACTION_CREATE, instance=new_cost,
              changes={'asked_by': [None, change.requested_by]},
              note=f'Employer cost setup for {emp.name} ({_identifier(emp)}), total AED '
                   f'{new_cost.total_monthly_cost:,.2f} (approved)')


def _save_document(request, emp):
    """
    Phase 7 — Add a new EmployeeDocument row for an in-house employee.

    Each call creates one new document record.
    Existing documents are never modified through this handler —
    corrections go through the Django admin.
    File upload is handled via request.FILES['file'] if provided.
    """
    created_by = request.user.username if request.user.is_authenticated else 'system'

    doc = EmployeeDocument(
        **_scope(emp),
        document_type=_get(request, 'document_type') or 'other',
        document_number=_get(request, 'document_number'),
        issuing_country=_get(request, 'issuing_country'),
        notes=_get(request, 'notes'),
        created_by=created_by,
    )

    raw_issue  = _get(request, 'issue_date')
    raw_expiry = _get(request, 'expiry_date')
    doc.issue_date  = raw_issue  or None
    doc.expiry_date = raw_expiry or None

    if 'file' in request.FILES:
        doc.file = request.FILES['file']

    doc.save()
    log_audit(created_by, AuditLog.ACTION_CREATE, doc,
              note=f'Document added for {emp.name} ({_identifier(emp)}): '
                   f'{doc.document_type}, expires {doc.expiry_date or "-"}'[:255])
    # _save_document creates a standalone row — does NOT set fields on emp,
    # so the caller's emp.save() is a no-op for this section (harmless).


ADVANCE_ON_DEDUCTIONS_ONLY = (
    'Salary advances are entered on Payroll, Deductions tab, as an Advance, '
    'which is what deducts them from pay.'
)

#: What the Add Recoverable form offers. 'advance' stays a valid type so old
#: rows keep their label, but new advances go through Payroll -> Deductions.
RECOVERABLE_TYPES_OFFERED = [
    (v, label) for v, label in Recoverable.RECOVERABLE_TYPES if v != 'advance'
]


def _save_recoverable(request, emp):
    """
    Phase 8 — Create a new Recoverable sub-ledger row for an in-house employee.

    Each call inserts one row. Existing recoverables are never modified here —
    updates (marking settled, changing monthly_recovery, recording waivers) go
    through the Django admin or a dedicated admin action.
    """
    if _get(request, 'recoverable_type') == 'advance':
        raise ValueError(ADVANCE_ON_DEDUCTIONS_ONLY)
    created_by = request.user.username if request.user.is_authenticated else 'system'

    def _dec(key, default='0'):
        raw = _get(request, key) or default
        try:
            from decimal import Decimal, InvalidOperation
            return Decimal(raw)
        except (InvalidOperation, ValueError):
            return Decimal(default)

    def _int(key, default=0):
        raw = _get(request, key)
        try:
            return int(raw)
        except (ValueError, TypeError):
            return default

    rec = Recoverable(
        **_scope(emp),
        recoverable_type=_get(request, 'recoverable_type') or 'other',
        description=_get(request, 'description'),
        total_amount=_dec('total_amount'),
        currency=_get(request, 'currency') or 'AED',
        monthly_recovery=_dec('monthly_recovery'),
        recovery_start_year=_int('recovery_start_year'),
        recovery_start_month=_int('recovery_start_month', default=1),
        notes=_get(request, 'notes'),
        created_by=created_by,
        status='pending',
    )
    rec.save()
    # _save_recoverable creates a standalone row — does NOT set fields on emp,
    # so the caller's emp.save() is a no-op for this section (harmless).

    # Phase 13 — audit trail
    try:
        from ..audit import log_audit
        from ..models import AuditLog
        log_audit(
            actor=created_by, action=AuditLog.ACTION_CREATE, instance=rec,
            note=f'Recoverable for {emp.name} ({_identifier(emp)}): {rec.currency} {rec.total_amount:,.2f}, waiting for HR check',
        )
    except Exception:
        pass
    return {'pending_approval': True,
            'message': 'Saved. It counts once HR (not you) checks it.'}


def _check_recoverable(request, emp):
    """HR confirms or rejects a typed recoverable (bhoopal, 14 Dec 2026).
    Same rule as hand deductions: HR's step, never the person who typed it,
    never on one's own record. A rejection needs a reason. Audited."""
    from django.utils import timezone
    from payroll.services_deduction_confirm import confirm_refusal
    rec = Recoverable.objects.get(pk=int(_get(request, 'recoverable_id')), **_scope(emp))
    if rec.status != 'pending':
        raise ValueError('This recoverable has already been checked.')
    refusal = confirm_refusal(request.user, rec.created_by, rec)
    if refusal:
        raise ValueError(refusal)
    decision = _get(request, 'decision')
    reason = _get(request, 'reason')
    if decision == 'reject' and not reason:
        raise ValueError('Give a reason for rejecting.')
    if decision not in ('confirm', 'reject'):
        raise ValueError('Unknown decision.')
    new_status = 'active' if decision == 'confirm' else 'rejected'
    rec.status = new_status
    rec.checked_by = _actor(request)
    rec.checked_at = timezone.now()
    rec.check_note = reason[:255]
    rec.save()
    log_audit(_actor(request), AuditLog.ACTION_UPDATE, rec,
              changes={'status': ['pending', new_status]},
              note=(f'Recoverable {"confirmed" if new_status == "active" else "rejected"} by HR '
                    f'for {emp.name}. {reason}')[:255])
    return {'message': 'Confirmed.' if new_status == 'active' else 'Rejected.'}


def _save_onboarding(request, emp):
    # Keep keys this form doesn't own (the first-week ticks live here too).
    checklist = dict(emp.onboarding_checklist or {})
    for key in ONBOARDING_ITEMS:
        checklist[key] = request.POST.get(f'checklist_{key}') == 'on'
    emp.onboarding_checklist = checklist


def _save_first_week(request, emp):
    from attendance.services_first_week import DAY_KEYS, apply_ticks
    ticked = {k for k in DAY_KEYS if request.POST.get(f'fw_{k}') == 'on'}
    emp.onboarding_checklist = apply_ticks(emp.onboarding_checklist, ticked, _actor(request))


def _actor(request):
    return request.user.username if request.user.is_authenticated else 'system'


def _save_return_to_work(request, emp):
    """Create a new EmployeeReturnToWork row. Existing rows are never edited
    here — this section is add-only, like Documents and Recoverables."""
    def _date(key):
        return _get(request, key) or None

    expected = _date('expected_return')
    actual = _date('actual_return')
    delay_days = None
    if expected and actual:
        delay_days = (datetime.date.fromisoformat(actual) - datetime.date.fromisoformat(expected)).days

    rtw = EmployeeReturnToWork.objects.create(
        **_scope(emp),
        leave_type_code=_get(request, 'leave_type_code'),
        leave_start=_date('leave_start'),
        expected_return=expected,
        actual_return=actual,
        delay_days=delay_days,
        delay_authorised=request.POST.get('delay_authorised') == 'on',
        payroll_effective_date=_date('payroll_effective_date'),
        attendance_effective_date=_date('attendance_effective_date'),
        notes=_get(request, 'notes'),
        approved_by=_get(request, 'approved_by'),
        created_by=_actor(request),
    )
    log_audit(_actor(request), AuditLog.ACTION_CREATE, rtw,
              note=f'Return to work recorded for {emp.name} ({_identifier(emp)})'[:255])
    # Standalone row — emp.save() afterward is a harmless no-op, same as Documents.


def _save_sunday_override(request, emp):
    from payroll.services_sunday_entitlement_db import apply_override, save_entitlement

    year = int(_get(request, 'year'))
    month = int(_get(request, 'month'))
    new_count = _get(request, 'override_count')
    reason = _get(request, 'override_reason')

    record = save_entitlement(emp, _kind(emp), year, month)
    apply_override(record, new_count, reason, _actor(request))
    # apply_override already writes its own AuditLog row — do not duplicate it here.


def _save_visa(request, emp):
    from ..services_identity import renew_visa

    fields = {}
    for key in ('uid_number', 'visa_file_number', 'residence_permit_number',
                'visa_type', 'sponsor', 'sponsor_type', 'place_of_issue', 'notes'):
        fields[key] = _get(request, key)
    fields['issue_date'] = _get(request, 'issue_date') or None
    fields['expiry_date'] = _get(request, 'expiry_date') or None
    inside = _get(request, 'inside_country')
    fields['inside_country'] = {'1': True, '0': False}.get(inside)

    new_visa = renew_visa(emp, actor=_actor(request), supersede_status='expired', **fields)
    # renew_visa records its own EmployeeTimelineEvent but not an AuditLog row —
    # the audit trail panel needs one to surface visa changes.
    log_audit(_actor(request), AuditLog.ACTION_CREATE, new_visa,
              note=f'Visa renewed for {emp.name} ({_identifier(emp)})'[:255])
    # Standalone row — emp.save() afterward is a no-op.


def _save_visa_cancel(request, emp):
    from ..services_identity import cancel_visa

    cancellation_date = _get(request, 'cancellation_date') or str(date.today())
    reference = _get(request, 'cancellation_reference')
    visa = cancel_visa(emp, cancellation_date, reference=reference, actor=_actor(request))
    log_audit(_actor(request), AuditLog.ACTION_UPDATE, visa,
              note=f'Visa cancelled for {emp.name} ({_identifier(emp)})'[:255])


def _save_warning(request, emp):
    from ..services_warnings import issue_warning

    warning = issue_warning(
        emp, actor=_actor(request),
        severity=_get(request, 'severity'),
        category=_get(request, 'category') or 'other',
        issued_date=_get(request, 'issued_date') or str(date.today()),
        incident_date=_get(request, 'incident_date') or None,
        description=_get(request, 'description'),
        valid_until=_get(request, 'valid_until') or None,
        issued_by=_get(request, 'issued_by') or _actor(request),
        notes=_get(request, 'notes'),
    )
    log_audit(_actor(request), AuditLog.ACTION_CREATE, warning,
              note=f'Warning issued to {emp.name} ({_identifier(emp)})'[:255])


def _save_asset(request, emp):
    from decimal import Decimal, InvalidOperation

    from ..services_assets import issue_asset, mark_lost, return_asset

    action = _get(request, 'asset_action') or 'issue'
    actor = _actor(request)

    if action == 'issue':
        def _dec(key):
            raw = _get(request, key)
            if not raw:
                return None
            try:
                return Decimal(raw)
            except InvalidOperation:
                return None

        issue_asset(
            emp, actor=actor,
            asset_type=_get(request, 'asset_type'),
            asset_tag=_get(request, 'asset_tag'),
            description=_get(request, 'description'),
            serial_number=_get(request, 'serial_number'),
            value=_dec('value'),
            condition_at_issue=_get(request, 'condition_at_issue') or 'new',
            issued_date=_get(request, 'issued_date') or str(date.today()),
            expected_return_date=_get(request, 'expected_return_date') or None,
            notes=_get(request, 'notes'),
        )
        return

    asset = get_object_or_404(EmployeeAsset, pk=_get(request, 'asset_id'), **_scope(emp))

    if action == 'return':
        return_asset(asset, actor, _get(request, 'returned_date') or str(date.today()),
                     condition_current=_get(request, 'condition_current'))
        return

    if action == 'mark_lost':
        def _dec(key):
            raw = _get(request, key)
            if not raw:
                return None
            try:
                return Decimal(raw)
            except InvalidOperation:
                return None

        mark_lost(asset, actor, recovery_amount=_dec('recovery_amount'),
                  currency=_get(request, 'currency') or 'AED',
                  reason=_get(request, 'reason'))
        return

    raise ValueError(f'Unknown asset action: {action}')


# ── Compliance block ──────────────────────────────────────────────────────────

def _commission_plans():
    """Active plans for the picklist. Imported lazily — attendance must not
    depend on payroll at module import time; payroll already imports
    attendance, and a module-level pair would be a cycle waiting for a
    reordering."""
    from payroll.models import CommissionPlan
    return CommissionPlan.objects.filter(is_active=True)


def _parse_date(value):
    """'' -> None, a real date -> date. Anything else is an error, not a None.

    Silently swallowing an unparseable date would clear a probation end date
    the user believed they had just set.
    """
    if not value:
        return None
    try:
        return datetime.datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        raise ValueError(f'"{value}" is not a valid date (expected YYYY-MM-DD).')


def _save_compliance(request, emp):
    """Write only the fields this user is entitled to write.

    A field the caller may not write is IGNORED, not rejected — a form that
    posts every field it rendered should not fail because one of them was
    read-only for this viewer. What matters is that it does not land.
    """
    role = access.role_of(request.user)
    writable = svc_compliance.writable_fields(role, emp)
    changed = []
    for field in svc_compliance.WRITE_RULES:
        if field not in request.POST:
            continue
        if field not in writable:
            logger.warning(
                'Compliance write REFUSED: user=%s role=%s field=%s employee=%s',
                request.user.username, role or 'none', field, emp.pk)
            continue
        value = _get(request, field)
        if field == 'probation_end_date':
            setattr(emp, field, _parse_date(value))
        else:
            setattr(emp, field, value)
        changed.append(field)

    if 'confirm_review' in request.POST:
        emp.compliance_reviewed_at = timezone.now()
        emp.compliance_reviewed_by = request.user.username
        changed.append('compliance_review')

    # Deliberately NOT full_clean(). This form touches at most seven fields on
    # a row that may have been created years ago; running whole-model
    # validation would let unrelated legacy data block a compliance edit. The
    # rules that matter here are checked directly.
    if emp.probation_end_date and emp.joining_date and \
            emp.probation_end_date < emp.joining_date:
        raise ValueError('Probation cannot end before the joining date.')
    if emp.contract_type and emp.contract_type not in dict(Employee.CONTRACT_TYPE_CHOICES):
        raise ValueError('Unrecognised contract type.')
    if emp.visa_type and emp.visa_type not in dict(Employee.VISA_TYPE_CHOICES):
        raise ValueError('Unrecognised visa type.')
    from payroll.models import CommissionPlan
    if emp.commission_plan_code and not CommissionPlan.objects.filter(
            code=emp.commission_plan_code).exists():
        raise ValueError(
            f'No commission plan with code "{emp.commission_plan_code}". '
            'Create it first rather than storing a code nothing resolves to.')

    if changed:
        log_audit(request.user.username, AuditLog.ACTION_UPDATE, emp,
                  note=f'Compliance updated: {", ".join(changed)}'[:255])


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
@require_http_methods(["POST"])
def compliance_reveal(request, person_id):
    """Hand back one full masked value, and record that it happened.

    Reading an Emirates ID is an event. If nobody can answer "who looked at
    this and when", masking it on the page was theatre.
    """
    return _do_compliance_reveal(request, _get_employee_by_person_id(person_id))


@login_required
@user_passes_test(section_required('employees'), login_url='/report/')
@require_http_methods(["POST"])
def remote_compliance_reveal(request, extension_id):
    """Same reveal, same audit obligation, for a remote employee."""
    return _do_compliance_reveal(request, _get_remote_by_extension_id(extension_id))


def _do_compliance_reveal(request, employee):
    group = (request.POST.get('group') or '').strip()
    key = (request.POST.get('key') or '').strip()

    value = svc_compliance.reveal(employee, request.user, group, key)
    if value is None:
        logger.warning(
            'Compliance REVEAL refused: user=%s role=%s group=%s key=%s employee=%s',
            request.user.username, access.role_of(request.user) or 'none',
            group, key, employee.pk)
        return JsonResponse({'ok': False, 'error': 'Not permitted, or nothing recorded.'},
                            status=403)

    log_audit(request.user.username, AuditLog.ACTION_VIEW, employee,
              note=f'Revealed {group}/{key}'[:255])
    logger.info('Compliance reveal: user=%s group=%s key=%s employee=%s',
                request.user.username, group, key, employee.pk)
    return JsonResponse({'ok': True, 'value': value})
