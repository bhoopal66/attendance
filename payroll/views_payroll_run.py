"""
Payroll Run lifecycle view — Phase 9.

Handles GET (status page + exception centre) and POST (status transitions)
for a single payroll month.  Kept in a separate file so the 238KB
payroll/views.py monolith is not touched.

URL: /payroll/run/<year>/<month>/   (name='payroll_run_detail')
"""

import logging
from datetime import date

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_http_methods

from attendance.views.utils import is_super_admin, section_required

logger = logging.getLogger('attendance')

MONTH_NAMES = [
    '', 'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
]


# ── Exception centre ──────────────────────────────────────────────────────────

def _build_exception_report(year, month):
    """
    Returns a dict with two lists:
        blockers  — issues that should be resolved before locking
        warnings  — informational flags that don't block progression

    Each entry is a dict:
        { 'check': str, 'severity': 'blocker'|'warning', 'items': [str, ...] }
    """
    from attendance.models import Employee, Recoverable
    from payroll.models import ExchangeRate, DeductionEntry

    blockers = []
    warnings = []

    active_employees = Employee.objects.filter(is_active=True).select_related()

    # ── CHECK 1: Missing salary structure ────────────────────────────────────
    # An employee with no approved SalaryStructure AND Employee.salary null/0
    # is a blocker — payroll cannot be calculated.
    no_salary = []
    for emp in active_employees:
        has_structure = emp.salary_structures.filter(status='approved').exists()
        has_flat_salary = emp.salary and emp.salary > 0
        if not has_structure and not has_flat_salary:
            no_salary.append(f'{emp.name} ({emp.person_id})')
    if no_salary:
        blockers.append({
            'check':    'Missing salary structure',
            'severity': 'blocker',
            'detail':   'These employees have no approved salary structure and no flat salary set.',
            'items':    no_salary,
        })

    # ── CHECK 2: Missing bank details ─────────────────────────────────────────
    # AED employees without bank_name or bank_account_number cannot be paid.
    no_bank = []
    for emp in active_employees.filter(currency='AED'):
        if not emp.bank_name or not emp.bank_account_number:
            no_bank.append(f'{emp.name} ({emp.person_id})')
    if no_bank:
        blockers.append({
            'check':    'Missing bank details',
            'severity': 'blocker',
            'detail':   'These AED employees have incomplete bank information.',
            'items':    no_bank,
        })

    # ── CHECK 3: Missing exchange rate ────────────────────────────────────────
    # Foreign-currency employees (INR, NPR, etc.) need an ExchangeRate row for
    # the current month so the payroll calculation can convert to AED.
    foreign_currencies = (
        active_employees
        .exclude(currency='AED')
        .values_list('currency', flat=True)
        .distinct()
    )
    missing_rates = []
    for ccy in foreign_currencies:
        exists = ExchangeRate.objects.filter(currency=ccy, year=year, month=month).exists()
        if not exists:
            emp_names = [
                f'{e.name} ({e.person_id})'
                for e in active_employees.filter(currency=ccy)
            ]
            missing_rates.append(f'{ccy} (affects: {", ".join(emp_names)})')
    if missing_rates:
        blockers.append({
            'check':    'Missing exchange rate',
            'severity': 'blocker',
            'detail':   f'No exchange rate entered for {MONTH_NAMES[month]} {year}.',
            'items':    missing_rates,
        })

    # ── CHECK 3c: Bank with no rate in the employee's currency ──────────────
    # Bank.charge_for_currency() falls back to the AED per-account charge when
    # a bank has no INR/NPR rate, and commission then pays that AED number as
    # rupees (AED 150 becomes 150 INR). Found 12 Dec 2026. Listed as a blocker
    # so the rate is entered before the run is locked.
    from payroll.models import BankSubmission, CommissionTierSettings
    _no_rate = {}
    for _s in (BankSubmission.objects.filter(year=year, month=month, submission_count__gt=0)
               .select_related('bank', 'employee', 'remote_employee')):
        _p = _s.employee or _s.remote_employee
        _ccy = getattr(_p, 'currency', 'AED') or 'AED'
        if _ccy == 'AED':
            continue
        _field = {'INR': 'inr_per_account_charge', 'NPR': 'npr_per_account_charge'}.get(_ccy)
        if _field is None or not getattr(_s.bank, _field):
            _no_rate.setdefault((_s.bank.name, _ccy), []).append(_p.name)
    if _no_rate:
        blockers.append({
            'check':    'Bank rate missing for a currency',
            'severity': 'blocker',
            'detail':   ('These banks have no per-account rate in the employee\'s currency, so '
                         'commission would pay the AED rate as that currency. Enter the rate on '
                         'the Banks page.'),
            'items':    [f'{b}: no {c} rate (affects: {", ".join(sorted(set(n)))})'
                         for (b, c), n in sorted(_no_rate.items())],
        })
    _no_tier = sorted({c for (_b, c) in _no_rate} | {
        c for c in BankSubmission.objects.filter(year=year, month=month, submission_count__gt=0)
        .values_list('remote_employee__currency', flat=True) if c and c != 'AED'} | {
        c for c in BankSubmission.objects.filter(year=year, month=month, submission_count__gt=0)
        .values_list('employee__currency', flat=True) if c and c != 'AED'}
        - set(CommissionTierSettings.objects.values_list('currency', flat=True)))
    if _no_tier:
        warnings.append({
            'check':    'Commission tier not set',
            'severity': 'warning',
            'detail':   ('No commission tier is saved for these currencies, so the INR default '
                         '(4 accounts, then 3,000 each) is used.'),
            'items':    _no_tier,
        })

    # ── CHECK 3b: Paid holidays not confirmed ────────────────────────────────
    # A warning, not a blocker: it must not strand a month-end close because
    # nobody was available to sign it off. It clears once the month has a
    # confirmed declaration — including a declaration of "no holidays this
    # month", which is why the check reads the declaration rather than simply
    # counting paid_holiday entries. Counting entries would flag every quiet
    # month forever, and a check that cries wolf is one people click past.
    try:
        from payroll.services_paid_holidays import declaration_for, suggested_dates
        _decl = declaration_for(year, month)
        if _decl is None or _decl.status != 'confirmed':
            _suggested = suggested_dates(year, month)
            _items = [f"{h['date']} — {h['name']}" + (' (Sunday, not payable)' if h['is_sunday'] else '')
                      for h in _suggested] or ['No public holidays recorded in this pay period.']
            warnings.append({
                'check':    'Paid holidays not confirmed',
                'severity': 'warning',
                'detail':   (f'Paid holidays for {MONTH_NAMES[month]} {year} have not been confirmed. '
                             'Confirm them on the Paid Holidays page before this run is paid — '
                             'confirming with no dates is a valid answer and clears this.'),
                'items':    _items,
            })
    except Exception:
        # A reporting check must never break the run page it is reported on.
        logger.exception('Paid-holiday check failed — omitted from the exception report')

    # ── CHECK 4: Status anomalies ─────────────────────────────────────────────
    # Employees who are exited/inactive but have active deduction entries this month.
    inactive_with_deductions = []
    inactive_emps = Employee.objects.filter(is_active=False)
    for emp in inactive_emps:
        for de in DeductionEntry.objects.filter(employee=emp):
            if de.is_active_in(year, month):
                inactive_with_deductions.append(f'{emp.name} ({emp.person_id})')
                break
    if inactive_with_deductions:
        warnings.append({
            'check':    'Inactive employees with active deductions',
            'severity': 'warning',
            'detail':   'These employees are marked inactive but still have deduction entries active this month.',
            'items':    list(set(inactive_with_deductions)),
        })

    # ── CHECK 5: Open recoverables with no matching deduction this month ──────
    open_recoverables_no_deduction = []
    open_recs = Recoverable.objects.filter(
        status='active',
        employee__isnull=False,
        recovery_start_year__lte=year,
    ).select_related('employee')
    for rec in open_recs:
        # Check start date: only flag if recovery should have started
        start_idx  = rec.recovery_start_year * 12 + (rec.recovery_start_month - 1)
        target_idx = year * 12 + (month - 1)
        if start_idx > target_idx:
            continue  # recovery hasn't started yet
        # Check if there's a linked DeductionEntry active this month
        linked = rec.deduction_entries.filter(
            start_year__lte=year,
        ).exists()
        if not linked and rec.monthly_recovery > 0:
            emp_name = rec.employee.name if rec.employee else '?'
            open_recoverables_no_deduction.append(
                f'{emp_name} — {rec.get_recoverable_type_display()} '
                f'({rec.currency} {rec.outstanding_balance:,.2f} outstanding)'
            )
    if open_recoverables_no_deduction:
        warnings.append({
            'check':    'Open recoverables without linked deductions',
            'severity': 'warning',
            'detail':   'These recoverables are active but have no DeductionEntry linked. Recovery may not be processing.',
            'items':    open_recoverables_no_deduction,
        })

    # ── CHECK 6: Payments not yet confirmed by HR ────────────────────────────
    from payroll.models import PaidSalaryRecord as _PSR
    _open = list(_PSR.objects.filter(year=year, month=month, confirmed_at__isnull=True)
                 .select_related('employee', 'remote_employee'))
    if _open:
        warnings.append({
            'check':    'Payments not yet confirmed by HR',
            'severity': 'warning',
            'detail':   ('Accounts recorded these payments; HR has not matched them to the bank '
                         'statement yet. The month closes as paid once all are confirmed.'),
            'items':    [('%s%s' % ((r.employee or r.remote_employee).name,
                                     ' (queried: %s)' % r.query_reason if r.query_reason else ''))
                         for r in _open if (r.employee or r.remote_employee)],
        })

    # ── CHECK 7 (phase 7, 12 Dec 2026): inputs still waiting for a check ─────
    import datetime as _dt
    from payroll.models import (BankSubmissionChangeRequest as _BSR, DeductionCarryover as _DCO,
                                DeductionEntry as _DE)
    from payroll.services_run_workflow import months_of as _months_of
    _pending_entries = [e for e in _DE.all_objects.filter(status='pending')
                        .select_related('employee', 'remote_employee')
                        if (year, month) in _months_of(e.start_year, e.start_month, e.split_months)]
    if _pending_entries:
        blockers.append({
            'check':    'Additions/deductions awaiting HR check',
            'severity': 'blocker',
            'detail':   ('These hand entries touch this month but HR has not confirmed them, so the '
                         'figures would change after approval. Confirm or reject them first.'),
            'items':    ['%s: %s %s' % ((e.employee or e.remote_employee).name, e.get_category_display(),
                                        e.total_amount) for e in _pending_entries],
        })
    _pending_waivers = list(_DCO.objects.filter(to_year=year, to_month=month, is_skipped=False)
                            .exclude(waiver_requested_by='').select_related('employee', 'remote_employee'))
    if _pending_waivers:
        blockers.append({
            'check':    'Balance waivers awaiting HR check',
            'severity': 'blocker',
            'detail':   'A waiver of a carried balance in this month has been asked for and not decided.',
            'items':    ['%s: %s' % ((c.employee or c.remote_employee).name, c.overflow_amount)
                         for c in _pending_waivers],
        })
    from .models import PayTerms as _PT
    _idx = year * 12 + month - 1
    _pending_terms = [t for t in _PT.objects.filter(status='pending')
                      .select_related('employee', 'remote_employee') if t.effective_index <= _idx]
    if _pending_terms:
        blockers.append({
            'check':    'Pay-term changes awaiting approval',
            'severity': 'blocker',
            'detail':   ('A change to someone\'s pay terms (UAE/outside, fixed/variable, remote pay) '
                         'starting this month or earlier waits for an admin or super admin.'),
            'items':    ['%s: %s' % (t.person.name, t.summary()) for t in _pending_terms],
        })
    from . import services_pay_terms as _pt
    if _pt.past_cutoff(year, month):
        warnings.append({
            'check':    'Past the %s cutoff' % _pt.cutoff_date(year, month).strftime('%d %b %Y'),
            'severity': 'warning',
            'detail':   ('Payroll for this month should have been finished by Accounts and HR by the '
                         'cutoff. Any change now needs an admin or super admin.'),
            'items':    [],
        })
    _missing = _pt.missing_terms(year, month)
    if _missing:
        warnings.append({
            'check':    'People with no pay terms recorded',
            'severity': 'warning',
            'detail':   'Record UAE/outside, fixed/variable and remote pay on each profile.',
            'items':    [p.name for p in _missing[:50]],
        })
    from .models import LoanInstallment as _LI
    _pending_inst = list(_LI.objects.filter(year=year, month=month, status__in=['scheduled', 'posted'])
                         .exclude(waiver_requested_by='')
                         .select_related('loan', 'loan__employee', 'loan__remote_employee'))
    if _pending_inst:
        blockers.append({
            'check':    'Loan instalment waivers awaiting HR check',
            'severity': 'blocker',
            'detail':   ('A waiver of a loan instalment due this month has been asked for and not '
                         'decided. Confirm or reject it on the HR check page first.'),
            'items':    ['%s: %s instalment %s, %s' % (i.loan.person.name if i.loan.person else '?',
                                                       i.loan.reference, i.sequence, i.due_amount)
                         for i in _pending_inst],
        })
    _pending_counts = list(_BSR.objects.filter(year=year, month=month, status='pending')
                           .select_related('employee', 'remote_employee', 'bank'))
    if _pending_counts:
        blockers.append({
            'check':    'Bank counts awaiting approval',
            'severity': 'blocker',
            'detail':   'Bank counts for this month are waiting for an approver; commission depends on them.',
            'items':    ['%s: %s %s' % ((r.employee or r.remote_employee).name, r.bank.name,
                                        r.new_submission_count) for r in _pending_counts],
        })
    from .models import CommissionStatement as _CS
    _open_stmts = list(_CS.objects.filter(year=year, month=month)
                       .exclude(status=_CS.STATUS_APPROVED)
                       .select_related('employee', 'remote_employee'))
    if _open_stmts:
        blockers.append({
            'check':    'Commission statements not approved',
            'severity': 'blocker',
            'detail':   ('Commission statements for this month are calculated but not yet checked by HR '
                         'and approved. Finish them on the Business Rules page, or the month would be '
                         'sealed with the old count-based commission.'),
            'items':    ['%s: %s' % (st.person.name, st.get_status_display()) for st in _open_stmts],
        })
    from attendance.models import AttendanceMarkRequest as _AMR
    _start = (_dt.date(year - 1, 12, 21) if month == 1 else _dt.date(year, month - 1, 21))
    _end = (_dt.date(year + 1, 1, 1) if month == 12 else _dt.date(year, month + 1, 1)) - _dt.timedelta(days=1)
    _pending_marks = list(_AMR.objects.filter(status='pending', date__gte=_start, date__lte=_end)
                          .select_related('employee', 'remote_employee'))
    if _pending_marks:
        warnings.append({
            'check':    'Attendance changes awaiting approval',
            'severity': 'warning',
            'detail':   ('Hand marks or typed punch times in this pay period are waiting at Approvals. '
                         'Until approved, pay uses the uploaded attendance.'),
            'items':    ['%s: %s' % (r.person.name, r.date.strftime('%d %b')) for r in _pending_marks],
        })
    from attendance.models import ApprovalRequest as _AR
    _pending_bank = list(_AR.objects.filter(request_type='bank_details', status='pending')[:50])
    if _pending_bank:
        warnings.append({
            'check':    'Bank detail changes awaiting approval',
            'severity': 'warning',
            'detail':   'Payments go to the old account until these are approved.',
            'items':    [str(r) for r in _pending_bank],
        })
    from . import services_target_watch as _watch
    _flagged = [r for r in _watch.watch_list(year, month) if r['status']]
    if _flagged:
        warnings.append({
            'check':    'Sales targets missed months in a row',
            'severity': 'warning',
            'detail':   ('3 missed months in a row: warning due this month (pay follows attendance). '
                         '4 or more: paid on the variable basis (INR 3,000 per approved case, no salary) '
                         'and termination review. HR decides any action.'),
            'items':    ['%s: %s (%d missed)' % (r['employee'].name, r['label'], r['misses']) for r in _flagged],
        })
    _no_ref = [r for r in _PSR.objects.filter(year=year, month=month, payment_method__in=('wps', 'bank_transfer'),
                                                payment_reference='').select_related('employee', 'remote_employee')]
    if _no_ref:
        warnings.append({
            'check':    'Bank payments without a reference',
            'severity': 'warning',
            'detail':   'Recorded before references were required. Add the WPS or transfer reference.',
            'items':    [(r.employee or r.remote_employee).name for r in _no_ref if (r.employee or r.remote_employee)],
        })

    return {
        'blockers': blockers,
        'warnings': warnings,
        'total_blockers': len(blockers),
        'total_warnings': len(warnings),
        'is_clear': len(blockers) == 0,
    }


def _audit_trail(run):
    """(stage, by, at) rows. Runs advanced before 12 Dec 2026 stamped each
    step in the field of the step before it; those rows are read that way.
    New code never writes reviewed_by, so a value there marks an old row."""
    if run.reviewed_by:
        return [
            ('Submitted', run.prepared_by, run.prepared_at),
            ('Approved', run.reviewed_by, run.reviewed_at),
            ('Locked (old stage)', run.approved_by, run.approved_at),
            ('Marked as paid', run.locked_by, run.locked_at),
            ('Posted to finance', run.paid_by or run.posted_by, run.paid_at or run.posted_at),
        ]
    return [
        ('Prepared and submitted (Accounts)', run.prepared_by, run.prepared_at),
        ('Checked and confirmed for approval (HR)', run.checked_by, run.checked_at),
        ('Approved for payment (Management)', run.approved_by, run.approved_at),
        ('Closed as paid (HR, after confirming payments)', run.paid_by, run.paid_at),
        ('Posted to finance (Accounts)', run.posted_by, run.posted_at),
    ]


def _payment_counts(year, month):
    """How many of the month's payments are recorded, confirmed or queried."""
    from payroll.models import PaidSalaryRecord
    counts = {'recorded': 0, 'confirmed': 0, 'queried': 0}
    for rec in PaidSalaryRecord.objects.filter(year=year, month=month).only(
            'confirmed_at', 'query_reason'):
        counts[rec.payment_state] += 1
    counts['total'] = sum(counts.values())
    return counts


# ── View ──────────────────────────────────────────────────────────────────────

@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(['GET', 'POST'])
def payroll_run_detail(request, year, month):
    """
    GET  — Render the PayrollRun status page with exception centre.
    POST — Advance the run one stage (JSON response).
    """
    from payroll.models import PayrollRun

    if month < 1 or month > 12:
        from django.http import Http404
        raise Http404('Invalid month')

    run = PayrollRun.get_or_create_for_month(year, month)

    if request.method == 'POST':
        return _handle_transition(request, run)

    from payroll.services_run_workflow import send_back_refusal
    exception_report = _build_exception_report(year, month)

    # Build ordered stage list for the stepper
    stages = [
        {
            'key':   status,
            'label': label,
            'order': idx,
            'is_current': status == run.status,
            'is_done':    idx < run.status_order,
            'is_future':  idx > run.status_order,
        }
        for idx, (status, label) in enumerate(
            (st, dict(PayrollRun.STATUS_CHOICES)[st]) for st in PayrollRun.FLOW)
    ]

    context = {
        'run':              run,
        'year':             year,
        'month':            month,
        'month_name':       MONTH_NAMES[month],
        'stages':           stages,
        'exception_report': exception_report,
        'next_action':      run.next_action_label,
        'next_status':      run.next_status,
        'can_reopen':       is_super_admin(request.user),
        'can_send_back':    run.status in (PayrollRun.STATUS_REVIEW, PayrollRun.STATUS_CHECKED)
                            and send_back_refusal(request.user, run) is None,
        'payments':         _payment_counts(year, month),
        'audit_trail':      _audit_trail(run),
        'today':            date.today(),
    }
    return render(request, 'payroll/payroll_run.html', context)


def advance_refusal(user, run, override_reason=''):
    """Why this user may not move the run on now, or None if they may.
    The rules live in services_run_workflow (who signs which step)."""
    from payroll.services_run_workflow import advance_refusal as _refusal
    return _refusal(user, run, override_reason,
                    blockers=lambda: _build_exception_report(run.year, run.month).get('blockers'))


def _handle_transition(request, run):
    """
    POST handler — dispatches on 'action' query param.

    Supported actions:
        advance     — advance the run one lifecycle stage (JSON response)
        save_notes  — persist free-text notes on the run (JSON response)

    Returns JSON { ok, ... } or { ok: false, error }.
    """
    action = request.POST.get('action', '').strip()

    # ── save_notes ────────────────────────────────────────────────────────────
    if action == 'save_notes':
        notes = request.POST.get('notes', '')
        run.notes = notes
        run.save(update_fields=['notes', 'updated_at'])
        logger.info(
            'PayrollRun %s/%s notes updated by %s',
            run.year, run.month,
            request.user.username if request.user.is_authenticated else 'system',
        )
        return JsonResponse({'ok': True})

    # ── describe_rerun ────────────────────────────────────────────────────────
    # Read-only. Powers the confirmation dialog: the operator sees exactly what
    # a re-run destroys before deciding, rather than after.
    if action == 'describe_rerun':
        from payroll.services_payroll_rerun import describe_month
        return JsonResponse({'ok': True, 'summary': describe_month(run.year, run.month)})

    # ── reopen ────────────────────────────────────────────────────────────────
    # Destructive: deletes this month's locked figures and resets the run to
    # Draft. Permitted at any stage, including Paid and Posted — an explicit
    # decision, not an oversight. Requires a typed reason.
    if action == 'reopen':
        from attendance.views.utils import is_super_admin
        from payroll.services_payroll_rerun import reopen_run
        if not is_super_admin(request.user):
            # Re-running deletes the month's paid records. Like deleting an
            # employee, that is a super admin's call only.
            return JsonResponse({'ok': False, 'error': (
                'Only a super admin can re-run a month: it deletes the '
                "month's paid records.")}, status=403)
        username = request.user.username if request.user.is_authenticated else 'system'
        try:
            result = reopen_run(run.year, run.month, username,
                                request.POST.get('reason', ''))
        except ValueError as exc:
            return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
        return JsonResponse({
            'ok': True,
            'deleted_paid_records': result['deleted_paid_records'],
            'deleted_frozen': result['deleted_frozen'],
            'reopened_count': result['reopened_count'],
            'status': result['run'].status,
        })

    # ── send_back ─────────────────────────────────────────────────────────────
    # HR (from Awaiting HR check) or a super admin (from Awaiting approval)
    # returns the month to Accounts with a reason.
    if action == 'send_back':
        from payroll.services_run_workflow import send_back_refusal
        why = send_back_refusal(request.user, run)
        if why:
            return JsonResponse({'ok': False, 'error': why}, status=403)
        ok, result = run.send_back(request.user.username, request.POST.get('reason', ''))
        if not ok:
            return JsonResponse({'ok': False, 'error': result}, status=400)
        return JsonResponse({'ok': True, 'status': run.status,
                             'status_label': run.get_status_display()})

    # ── advance ───────────────────────────────────────────────────────────────
    if action != 'advance':
        return JsonResponse({'ok': False, 'error': 'Unknown action.'}, status=400)

    username = request.user.username if request.user.is_authenticated else 'system'
    refusal = advance_refusal(request.user, run,
                              (request.POST.get('override_reason') or '').strip())
    if refusal is not None:
        return JsonResponse(dict(refusal, ok=False), status=403 if refusal.get('forbidden') else 409)
    # Phase 2: approval seals each person's figure; Mark as Paid then pays
    # exactly that or refuses (bhoopal, 12 Dec 2026).
    from payroll.models import PayrollRun as _PR
    from payroll import services_run_workflow as _wf
    _sealing = _PR.TRANSITIONS.get(run.status) == _PR.STATUS_APPROVED
    if _sealing:
        _figures, _failures = _wf.compute_seal(run.year, run.month)
    ok, result = run.advance(username)
    if ok and _sealing:
        _wf.store_seal(run, _figures, username, _failures)

    if ok:
        logger.info(
            'PayrollRun %s/%s advanced to %s by %s',
            run.year, run.month, result, username,
        )
        return JsonResponse({
            'ok':             True,
            'status':         run.status,
            'status_display': run.get_status_display(),
            'next_action':    run.next_action_label,
        })
    else:
        return JsonResponse({'ok': False, 'error': result}, status=400)
