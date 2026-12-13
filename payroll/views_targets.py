"""Target settings and contests/awards pages (bhoopal, 6 Dec 2026).

Gated by the 'payroll' section, the same as the payroll dashboard. Every
change is audited.
"""
import datetime
import logging
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from attendance.audit import log_audit
from attendance.models import AuditLog, Employee, RemoteEmployee
from attendance.views.utils import section_required

from . import services_contests, services_target_ramp
from .models import Bank, Contest, ContestAward, TargetPlan
from .services_commission import CommissionError

logger = logging.getLogger('payroll')

PLAN_FIELDS = ('m1_approvals', 'm1_submissions', 'm2_approvals', 'm2_submissions')
MAX_RULES = 12


def _parse_bank_rules(post):
    """Month 3+ bank rule rows from the form (rule_<i>_label, rule_<i>_banks,
    rule_<i>_approvals, rule_<i>_penalty). Rows with no bank are dropped."""
    valid_ids = set(Bank.objects.values_list('id', flat=True))
    rules = []
    for i in range(MAX_RULES):
        if f'rule_{i}_approvals' not in post:
            continue
        bank_ids = sorted({int(b) for b in post.getlist(f'rule_{i}_banks')} & valid_ids)
        if not bank_ids:
            continue
        approvals = int(post.get(f'rule_{i}_approvals') or 0)
        penalty = int(post.get(f'rule_{i}_penalty') or 0)
        if approvals < 0 or penalty < 0:
            raise ValueError
        rules.append({'label': (post.get(f'rule_{i}_label') or '').strip()[:60],
                      'bank_ids': bank_ids, 'approvals': approvals,
                      'penalty_if_none': penalty})
    if not rules or sum(r['approvals'] for r in rules) < 1:
        raise ValidationError('Month 3 onward needs at least one bank rule with 1 approval or more.')
    return rules


def _rule_rows(plan, banks):
    """The current plan's month 3+ groups as editable rows, with the banks
    each one covers ticked (by id, or by name for the built-in rule)."""
    rows = []
    for g in services_target_ramp.steady_groups(plan):
        ids = set(g['bank_ids']) or {
            b.id for b in banks if services_target_ramp.bank_key(b.name) in (g['keys'] | g['names'])}
        rows.append({'label': g['label'], 'bank_ids': ids,
                     'approvals': g['approvals'], 'penalty': g['penalty']})
    return rows


def _actor(request):
    return request.user.get_username()


def _month_input(value):
    """'2027-01' -> (2027, 1)."""
    y, m = (int(x) for x in (value or '').split('-'))
    if not (2000 <= y <= 2099 and 1 <= m <= 12):
        raise ValueError
    return y, m


def save_target_from_post(request):
    """Save a proposed target plan from the form (Sales Targets page and the
    Business Rules page). Always pending until another person approves it.
    Raises ValueError/ValidationError on bad input."""
    y, m = _month_input(request.POST.get('effective'))
    values = {f: int(request.POST.get(f, '')) for f in PLAN_FIELDS}
    if any(v < 0 for v in values.values()):
        raise ValueError
    values['bank_rules'] = _parse_bank_rules(request.POST)
    from .models import PaidSalaryRecord
    if (services_contests.month_closed(y, m)
            or PaidSalaryRecord.objects.filter(year=y, month=m).exists()):
        raise ValidationError(
            f'{m:02d}/{y} payroll is already paid, frozen or approved. '
            'Start the new target from the next open month.')
    rate = (request.POST.get('extra_account_rate') or '').strip()
    rate = Decimal(rate) if rate else None
    if rate is not None and rate < 0:
        raise ValueError
    # A target takes effect once an approver (admin with the
    # Approvals section, or a super admin) other than its maker
    # accepts it on the Business Rules page (maker-checker).
    from .services_commission import maker_refusal
    if maker_refusal(request.user):
        raise ValidationError(maker_refusal(request.user))
    # One waiting change per month: a second save replaces it.
    plan, created = TargetPlan.objects.update_or_create(
        effective_year=y, effective_month=m, status=TargetPlan.STATUS_PENDING,
        defaults=dict(values, extra_account_rate=rate,
                      note=(request.POST.get('note') or '')[:255],
                      created_by=_actor(request)))
    from .services_commission import stamp
    stamp(plan, 'Proposed' if created else 'Changed', request.user, plan.note)
    plan.save(update_fields=['history'])
    log_audit(_actor(request), AuditLog.ACTION_CREATE if created else AuditLog.ACTION_UPDATE,
              plan, changes={k: [None, v if k == 'bank_rules' else str(v)]
                             for k, v in values.items()},
              note=f'Target plan from {m:02d}/{y}')
    return plan


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(['GET', 'POST'])
def target_plans(request):
    error = ''
    if request.method == 'POST':
        try:
            save_target_from_post(request)
            return redirect('/payroll/targets/?held=1')
        except (ValueError, TypeError, InvalidOperation):
            error = 'Check the fields: pick a month and enter whole numbers of 0 or more.'
        except ValidationError as e:
            error = '; '.join(e.messages)
    plans = list(TargetPlan.objects.all())
    today = datetime.date.today()
    current = services_target_ramp.plan_for(today.year, today.month)
    banks = list(Bank.objects.filter(is_active=True).order_by('name'))
    rows = _rule_rows(current, banks)
    in_rules = {i for r in rows for i in r['bank_ids']}
    banks += [b for b in Bank.objects.filter(id__in=in_rules, is_active=False)]
    history = [(p, services_target_ramp.steady_groups(p)) for p in plans]
    return render(request, 'payroll/targets.html', {
        'plans': history,
        'current': current,
        'current_groups': services_target_ramp.steady_groups(current),
        'rule_rows': rows,
        'banks': banks,
        'max_rules': MAX_RULES,
        'defaults': services_target_ramp.DEFAULTS,
        'ramp_start': '%02d/%d' % (services_target_ramp.TARGET_RAMP_START[1],
                                   services_target_ramp.TARGET_RAMP_START[0]),
        'error': error,
        'ok': request.GET.get('ok'),
        'held': request.GET.get('held'),
    })


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(['GET', 'POST'])
def contests(request):
    error = ''
    if request.method == 'POST':
        try:
            c = Contest(
                name=(request.POST.get('name') or '').strip()[:150],
                kind=request.POST.get('kind') or 'contest',
                description=(request.POST.get('description') or '').strip(),
                start_date=datetime.date.fromisoformat(request.POST.get('start_date', '')),
                end_date=datetime.date.fromisoformat(request.POST.get('end_date', '')),
                created_by=_actor(request))
            if not c.name:
                raise ValidationError('Give the contest a name.')
            c.full_clean()
            from .services_commission import stamp
            stamp(c, 'Created', request.user)
            c.save()
            log_audit(_actor(request), AuditLog.ACTION_CREATE, c, note=f'Contest created: {c.name}'[:255])
            return redirect(f'/payroll/contests/{c.pk}/')
        except ValueError:
            error = 'Enter a valid from and to date.'
        except ValidationError as e:
            error = '; '.join(e.messages)
    return render(request, 'payroll/contests.html', {
        'contests': Contest.objects.prefetch_related('awards'),
        'kinds': Contest.KIND_CHOICES,
        'error': error,
    })


def _find_person(token):
    """'inhouse:12' / 'remote:7' -> (person, is_inhouse)."""
    kind, _, pk = (token or '').partition(':')
    if kind == 'inhouse':
        return Employee.objects.get(pk=int(pk)), True
    if kind == 'remote':
        return RemoteEmployee.objects.get(pk=int(pk)), False
    raise ValueError


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(['GET', 'POST'])
def contest_detail(request, contest_id):
    contest = get_object_or_404(Contest, pk=contest_id)
    error = ''
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if contest.status != Contest.STATUS_DRAFT and action in ('add', 'remove'):
                raise ValidationError('This contest is already posted to payroll.')
            from . import services_commission as sc
            if action in ('add', 'remove') and sc.maker_refusal(request.user):
                raise ValidationError(sc.maker_refusal(request.user))
            if action == 'add':
                person, is_inhouse = _find_person(request.POST.get('person'))
                amount = Decimal(request.POST.get('amount') or '')
                award = services_contests.add_award(
                    contest, person, is_inhouse, amount, (request.POST.get('reason') or '')[:255])
                from django.utils import timezone
                award.created_by, award.created_at = _actor(request), timezone.now()
                award.save(update_fields=['created_by', 'created_at'])
                sc.contest_changed(contest, request.user,
                                   f'Added {award.currency} {award.amount:,.2f} for {person.name}')
                log_audit(_actor(request), AuditLog.ACTION_CREATE, award,
                          note=f'Award {award.amount} {award.currency} to {person.name} in {contest.name}'[:255])
            elif action == 'remove':
                award = get_object_or_404(ContestAward, pk=request.POST.get('award_id'), contest=contest)
                log_audit(_actor(request), AuditLog.ACTION_DELETE, award,
                          note=f'Award removed from {contest.name}'[:255])
                gone = f'Removed {award.currency} {award.amount:,.2f} for {award.person.name}'
                award.delete()
                sc.contest_changed(contest, request.user, gone)
            elif action == 'rule':
                p = request.POST
                dec = lambda k: Decimal(p[k]) if (p.get(k) or '').strip() else None
                sc.save_contest_rule(contest, request.user, basis=p.get('basis') or 'manual',
                                     value=dec('value'), amount_inr=dec('amount_inr'),
                                     amount_npr=dec('amount_npr'), min_cases=int(p.get('min_cases') or 0),
                                     bank_ids=p.getlist('banks'), product=p.get('product') or '',
                                     people=p.getlist('people'))
            elif action == 'calculate':
                made, problems = sc.calculate_contest(contest, request.user)
                if problems:
                    raise ValidationError(f'{made} award(s) calculated. Not priced: ' + '; '.join(problems[:10]))
            elif action == 'approve':
                sc.approve_contest(contest, request.user)
            elif action == 'post':
                if not contest.awards.exists():
                    raise ValidationError('Add at least one award before posting.')
                if sc.post_refusal(contest, request.user):
                    raise ValidationError(sc.post_refusal(contest, request.user))
                try:
                    services_contests.post_to_payroll(contest, _actor(request))
                except ValueError as e:
                    # Nothing was posted (one transaction); say why.
                    raise ValidationError(str(e))
            else:
                raise ValueError
            return redirect(f'/payroll/contests/{contest.pk}/')
        except (ValueError, TypeError, InvalidOperation, Employee.DoesNotExist, RemoteEmployee.DoesNotExist):
            error = 'Pick an employee and enter an amount more than zero.'
        except ValidationError as e:
            error = '; '.join(e.messages)
        except CommissionError as e:
            error = str(e)
    people = ([('inhouse:%d' % e.pk, e.name, e.currency) for e in
               Employee.objects.filter(is_active=True).order_by('name')]
              + [('remote:%d' % e.pk, e.name, e.currency) for e in
                 RemoteEmployee.objects.filter(is_active=True).order_by('name')])
    awards = list(contest.awards.select_related('employee', 'remote_employee'))
    totals = {}
    for a in awards:
        totals[a.currency] = totals.get(a.currency, Decimal('0')) + a.amount
    from . import services_commission as sc
    from .models import PayoutRate
    return render(request, 'payroll/contest_detail.html', {
        'contest': contest, 'awards': awards, 'people': people,
        'totals': sorted(totals.items()), 'error': error,
        'rule_text': sc.contest_rule_text(contest),
        'bases': Contest.BASIS_CHOICES, 'products': PayoutRate.PRODUCT_CHOICES,
        'banks': list(Bank.objects.order_by('name')),
    })
