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
from .models import Contest, ContestAward, TargetPlan

logger = logging.getLogger('payroll')

PLAN_FIELDS = ('m1_approvals', 'm1_submissions', 'm2_approvals', 'm2_submissions',
               'steady_nbf', 'steady_wio_mashreq', 'steady_rak', 'no_nbf_penalty')


def _actor(request):
    return request.user.get_username()


def _month_input(value):
    """'2027-01' -> (2027, 1)."""
    y, m = (int(x) for x in (value or '').split('-'))
    if not (2000 <= y <= 2099 and 1 <= m <= 12):
        raise ValueError
    return y, m


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
@require_http_methods(['GET', 'POST'])
def target_plans(request):
    error = ''
    if request.method == 'POST':
        try:
            y, m = _month_input(request.POST.get('effective'))
            values = {f: int(request.POST.get(f, '')) for f in PLAN_FIELDS}
            if any(v < 0 for v in values.values()):
                raise ValueError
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
            plan, created = TargetPlan.objects.update_or_create(
                effective_year=y, effective_month=m,
                defaults=dict(values, extra_account_rate=rate,
                              note=(request.POST.get('note') or '')[:255],
                              created_by=_actor(request)))
            log_audit(_actor(request), AuditLog.ACTION_CREATE if created else AuditLog.ACTION_UPDATE,
                      plan, changes={k: [None, str(v)] for k, v in values.items()},
                      note=f'Target plan from {m:02d}/{y}')
            return redirect('/payroll/targets/?ok=1')
        except (ValueError, TypeError, InvalidOperation):
            error = 'Check the fields: pick a month and enter whole numbers of 0 or more.'
        except ValidationError as e:
            error = '; '.join(e.messages)
    plans = list(TargetPlan.objects.all())
    today = datetime.date.today()
    current = services_target_ramp.plan_for(today.year, today.month)
    return render(request, 'payroll/targets.html', {
        'plans': plans,
        'current': current,
        'defaults': services_target_ramp.DEFAULTS,
        'ramp_start': '%02d/%d' % (services_target_ramp.TARGET_RAMP_START[1],
                                   services_target_ramp.TARGET_RAMP_START[0]),
        'error': error,
        'ok': request.GET.get('ok'),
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
            if action == 'add':
                person, is_inhouse = _find_person(request.POST.get('person'))
                amount = Decimal(request.POST.get('amount') or '')
                award = services_contests.add_award(
                    contest, person, is_inhouse, amount, (request.POST.get('reason') or '')[:255])
                log_audit(_actor(request), AuditLog.ACTION_CREATE, award,
                          note=f'Award {award.amount} {award.currency} to {person.name} in {contest.name}'[:255])
            elif action == 'remove':
                award = get_object_or_404(ContestAward, pk=request.POST.get('award_id'), contest=contest)
                log_audit(_actor(request), AuditLog.ACTION_DELETE, award,
                          note=f'Award removed from {contest.name}'[:255])
                award.delete()
            elif action == 'post':
                if not contest.awards.exists():
                    raise ValidationError('Add at least one award before posting.')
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
    people = ([('inhouse:%d' % e.pk, e.name, e.currency) for e in
               Employee.objects.filter(is_active=True).order_by('name')]
              + [('remote:%d' % e.pk, e.name, e.currency) for e in
                 RemoteEmployee.objects.filter(is_active=True).order_by('name')])
    awards = list(contest.awards.select_related('employee', 'remote_employee'))
    totals = {}
    for a in awards:
        totals[a.currency] = totals.get(a.currency, Decimal('0')) + a.amount
    return render(request, 'payroll/contest_detail.html', {
        'contest': contest, 'awards': awards, 'people': people,
        'totals': sorted(totals.items()), 'error': error,
    })
