"""Business Rules page (bhoopal, 13 Dec 2026): every commission rule in one
place, with who may do what.

Tabs: payout rates per bank, sales targets, contests and awards, cases
(imports from the Submission Tracker or a file), the month's commission
statements, and the control matrix. The rules themselves live in
services_commission.py; this view only routes the forms to it.
"""
import datetime
import json
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required, user_passes_test
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from attendance.views.utils import section_required

from . import services_commission as sc
from .models import (Bank, CaseUpload, CommissionCase, CommissionStatement, Contest,
                     PayoutRate, TargetPlan)

MONTH_NAMES = ['', 'January', 'February', 'March', 'April', 'May', 'June', 'July',
               'August', 'September', 'October', 'November', 'December']
TABS = [('rates', 'Payout rates'), ('targets', 'Sales targets'), ('contests', 'Contests & awards'),
        ('cases', 'Cases'), ('statements', 'Commission statements'), ('controls', 'Who does what')]

# Action -> maker -> checker -> approver. Shown on the page and in the PR;
# each line names the function that enforces it.
CONTROL_MATRIX = [
    ('Add a bank', 'Payroll section (Banks page)', '-', '-',
     'A bank pays nothing until it has an approved payout rate'),
    ('Set or change a payout rate', 'Accounts', '-', 'Approver (Approvals section or super admin), not the maker',
     'add_rate / decide_rate; old rates kept as history'),
    ('Set or change a sales target', 'Accounts', '-', 'Approver, not the maker',
     'views_targets.target_plans / decide_target_plan; the approved plan stays in force until then'),
    ('Contest rule, calculate or type awards', 'Accounts', '-', 'Approver, not the creator or last changer',
     'save_contest_rule / calculate_contest / approve_contest'),
    ('Post contest awards to payroll', 'Accounts, not the approver', '-', '(approved before)',
     'post_refusal; awards land under Additions'),
    ('Import cases (tracker or file)', 'Accounts', '-', 'Approver, not the importer',
     'upload_cases / decide_upload; changes to counted cases wait too'),
    ('Calculate commission statements', 'Accounts', 'HR (not the preparer)', 'Super admin (signed no earlier step)',
     'prepare_month / check / approve'),
    ('Send a statement back', 'HR or approver, with a reason', '-', '-', 'send_back; refused once the month is closed'),
    ('Payroll uses the figure', 'Automatic: approved statements only', '-', '-',
     'approved_commission; closed months never recalculate'),
]


def _ym(request):
    today = datetime.date.today()
    try:
        y = int(request.GET.get('year') or request.POST.get('year') or today.year)
        m = int(request.GET.get('month') or request.POST.get('month') or today.month)
        datetime.date(y, m, 1)
    except (TypeError, ValueError):
        y, m = today.year, today.month
    return y, m


def _dec(v):
    v = (v or '').strip()
    return Decimal(v) if v else None


def _post(request, tab, y, m):
    p = request.POST
    action = p.get('action')
    user = request.user
    if action == 'add_rate':
        ey, em = (int(x) for x in p.get('effective', '').split('-'))
        product = p.get('product')
        sc.add_rate(user, bank=get_object_or_404(Bank, pk=p.get('bank')), product=product,
                    pay_on=p.get('pay_on') or PayoutRate.PAY_ON_APPROVED, year=ey, month=em,
                    amounts={'AED': _dec(p.get('amount_aed')), 'INR': _dec(p.get('amount_inr')),
                             'NPR': _dec(p.get('amount_npr'))},
                    percent=_dec(p.get('percent')), reason=p.get('reason') or '')
        return 'Rate saved. It applies once another person approves it.'
    if action in ('approve_rate', 'reject_rate'):
        sc.decide_rate(get_object_or_404(PayoutRate, pk=p.get('id')), user,
                       action == 'approve_rate', p.get('note') or '')
        return 'Rate approved.' if action == 'approve_rate' else 'Rate rejected.'
    if action in ('approve_target', 'reject_target'):
        sc.decide_target_plan(get_object_or_404(TargetPlan, pk=p.get('id')), user,
                              action == 'approve_target', p.get('note') or '')
        return 'Target approved.' if action == 'approve_target' else 'Target rejected.'
    if action == 'upload_cases':
        f = request.FILES.get('file')
        if not f:
            raise sc.CommissionError('Choose a file.')
        upload, stats = sc.upload_cases(user, f.name, f.read())
        return (f'{stats["created"]} new and {stats["updated"]} changed case(s) are waiting for approval; '
                f'{stats["unchanged"]} unchanged, {stats["locked"]} locked, {len(stats["problems"])} problem row(s).')
    if action == 'tracker_import':
        if not sc.tracker_configured():
            raise sc.CommissionError('The Submission Tracker is not connected yet '
                                     '(SUBMISSION_TRACKER_URL and SUBMISSION_TRACKER_API_KEY in the server .env).')
        upload, stats = sc.import_from_tracker(y, m, user)
        return f'{stats["created"] + stats["updated"]} case(s) imported, waiting for approval.'
    if action in ('accept_upload', 'reject_upload'):
        sc.decide_upload(get_object_or_404(CaseUpload, pk=p.get('id')), user,
                         action == 'accept_upload', p.get('note') or '')
        return 'Import accepted.' if action == 'accept_upload' else 'Import rejected.'
    if action == 'prepare':
        st = sc.prepare_month(y, m, user)
        return (f'{st["prepared"]} statement(s) calculated; {st["kept"]} already checked or approved kept, '
                f'{st["closed"]} in closed months skipped.')
    if action in ('check', 'approve', 'send_back'):
        stmt = get_object_or_404(CommissionStatement, pk=p.get('id'))
        if action == 'check':
            sc.check(stmt, user)
            return f'{stmt.person.name}: checked.'
        if action == 'approve':
            sc.approve(stmt, user)
            return f'{stmt.person.name}: approved. Payroll now uses this figure.'
        sc.send_back(stmt, user, p.get('note') or '')
        return f'{stmt.person.name}: sent back to draft.'
    raise sc.CommissionError('Unknown action.')


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(['GET', 'POST'])
def business_rules(request):
    tab = request.GET.get('tab') or request.POST.get('tab') or 'rates'
    if tab not in dict(TABS):
        tab = 'rates'
    y, m = _ym(request)
    error = ok = ''
    if request.method == 'POST':
        try:
            ok = _post(request, tab, y, m)
            return redirect(f'/payroll/business-rules/?tab={tab}&year={y}&month={m}&ok='
                            + ok.replace('&', 'and').replace('#', '')[:300])
        except sc.CommissionError as e:
            error = str(e)
        except (ValueError, TypeError, InvalidOperation) as e:
            error = f'Check the fields. {e}'
        except Exception as e:  # noqa: BLE001 - ValidationError from full_clean
            msgs = getattr(e, 'messages', None)
            if msgs is None:
                raise
            error = '; '.join(msgs)
    ok = ok or request.GET.get('ok', '')

    ctx = {'tab': tab, 'tabs': TABS, 'year': y, 'month': m, 'month_name': MONTH_NAMES[m],
           'error': error, 'ok': ok, 'user_name': request.user.get_username(),
           'can_approve': sc.can_approve_rules(request.user),
           'months': list(enumerate(MONTH_NAMES))[1:],
           'years': list(range(y - 2, y + 2))}
    counts = {
        'rates': PayoutRate.objects.filter(status=PayoutRate.STATUS_PENDING).count(),
        'targets': TargetPlan.objects.filter(status=TargetPlan.STATUS_PENDING).count(),
        'contests': Contest.objects.filter(status=Contest.STATUS_DRAFT, approved_by='')
                                   .exclude(awards=None).distinct().count(),
        'cases': CaseUpload.objects.filter(status=CaseUpload.STATUS_PENDING).count(),
        'statements': CommissionStatement.objects.exclude(status=CommissionStatement.STATUS_APPROVED).count(),
    }
    ctx['counts'] = counts
    if tab == 'rates':
        ctx['banks'] = list(Bank.objects.filter(is_active=True).order_by('name'))
        cur = sc.current_rates(y, m)
        ctx['current_rows'] = [(b, cur.get((b.id, PayoutRate.PRODUCT_ACCOUNT)),
                                cur.get((b.id, PayoutRate.PRODUCT_LOAN))) for b in ctx['banks']]
        ctx['pending'] = list(PayoutRate.objects.filter(status=PayoutRate.STATUS_PENDING).select_related('bank'))
        ctx['history'] = list(PayoutRate.objects.exclude(status=PayoutRate.STATUS_PENDING)
                              .select_related('bank').order_by('bank__name', '-effective_year',
                                                               '-effective_month', '-id')[:300])
        ctx['products'] = PayoutRate.PRODUCT_CHOICES
        ctx['pay_on'] = PayoutRate.PAY_ON_CHOICES
    elif tab == 'targets':
        from . import services_target_ramp as ramp
        ctx['plans'] = [(p, ramp.steady_groups(p)) for p in TargetPlan.objects.all()]
        ctx['in_force'] = ramp.plan_for(y, m)
    elif tab == 'contests':
        ctx['contests'] = [(c, sc.contest_rule_text(c)) for c in Contest.objects.prefetch_related('awards')]
    elif tab == 'cases':
        ctx['uploads'] = list(CaseUpload.objects.all()[:50])
        ctx['tracker'] = sc.tracker_configured()
        ctx['columns'] = ', '.join(sc.CASE_COLUMNS)
        first = datetime.date(y, m, 1)
        nxt = datetime.date(y + (m == 12), m % 12 + 1, 1)
        ctx['cases'] = list(CommissionCase.objects.filter(
            approved_on__gte=first, approved_on__lt=nxt)
            .select_related('bank', 'employee', 'remote_employee', 'upload').order_by('approved_on')[:500])
    elif tab == 'statements':
        rows = list(CommissionStatement.objects.filter(year=y, month=m)
                    .select_related('employee', 'remote_employee'))
        for s in rows:
            s.check_block = sc.check_refusal(request.user, s)
            s.approve_block = sc.approve_refusal(request.user, s)
        ctx['statements'] = sorted(rows, key=lambda s: s.person.name.lower())
        ctx['prepare_block'] = sc.prepare_refusal(request.user)
    elif tab == 'controls':
        ctx['matrix'] = CONTROL_MATRIX
    return render(request, 'payroll/business_rules.html', ctx)


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def statement_detail(request, statement_id):
    stmt = get_object_or_404(CommissionStatement.objects.select_related('employee', 'remote_employee'),
                             pk=statement_id)
    return render(request, 'payroll/commission_statement.html', {
        'stmt': stmt, 'month_name': MONTH_NAMES[stmt.month],
        'target_json': json.dumps(stmt.target or {}, indent=1, default=str),
    })
