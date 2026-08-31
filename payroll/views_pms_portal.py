"""TL portal — the first screens in this HRMS for non-superuser logins.

Phase C, TL logins only (bhoopal, 29 Aug 2026). A Team Leader signs in with a
normal Django account that an Admin has LINKED to their PmsProfile
(PmsProfile.portal_user). That link is the entire permission model here:

  * no link (or an inactive profile)  -> 403 on every portal URL
  * linked                            -> exactly one team is visible — the
                                         team of the linked profile

Deliberately NOT behind the payroll section gate: `section_required` requires
is_superuser, and portal users are the opposite of that. The two gates never
mix in one view, and this file imports nothing from the back-office views
except the read-only grid/scorecard builders, so a refactor there cannot
silently widen access here.

Every write re-checks team membership server-side. The role tabs, the grid,
the scorecard links — all of it is scoped in the queryset, not the template.
"""
import json
import logging
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render

logger = logging.getLogger('payroll')

_DENIED = ('This login has no PMS portal access. Ask HR to link your account '
           'to your Team Leader profile.')


def _portal_profile(user):
    """The active TL profile this login is linked to, or None."""
    prof = getattr(user, 'pms_profile', None)
    if prof is None or not prof.active:
        return None
    return prof


def _team_ids(me):
    """PKs of every profile this TL may see: their team, plus themselves."""
    from payroll.models import PmsProfile
    ids = {me.pk}
    if me.team_id:
        ids |= set(PmsProfile.objects.filter(team_id=me.team_id, active=True)
                   .values_list('pk', flat=True))
    return ids


@login_required
def portal_home(request):
    from payroll.models import PmsCycle, PmsProfile, PmsScore
    me = _portal_profile(request.user)
    if me is None:
        return HttpResponseForbidden(_DENIED)
    cycles = list(PmsCycle.objects.order_by('-month')[:6])
    ids = _team_ids(me)
    members = list(PmsProfile.objects.filter(pk__in=ids)
                   .select_related('team', 'employee', 'remote_employee'))
    members.sort(key=lambda p: (p.role_code, p.display_name))
    rows = []
    for c in cycles:
        scores = {s.profile_id: s for s in
                  PmsScore.objects.filter(cycle=c, profile_id__in=ids)}
        rows.append({'cycle': c,
                     'editable': c.status in ('open', 'input'),
                     'published': c.status in ('published', 'closed'),
                     'scored': len(scores)})
    return render(request, 'payroll/portal_home.html', {
        'me': me, 'members': members, 'rows': rows,
    })


@login_required
def portal_input(request, cycle_id):
    from payroll.models import PmsActual, PmsCycle, PmsKpi, PmsTarget
    me = _portal_profile(request.user)
    if me is None:
        return HttpResponseForbidden(_DENIED)
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    ids = _team_ids(me)

    from payroll.models import PmsProfile
    profiles = list(PmsProfile.objects.filter(pk__in=ids)
                    .select_related('team', 'employee', 'remote_employee'))
    profiles.sort(key=lambda p: (p.role_code, p.display_name))
    kpis_by_role = {}
    for k in PmsKpi.objects.filter(is_active=True).order_by('role_code', 'seq'):
        kpis_by_role.setdefault(k.role_code, []).append(k)
    targets = {(t.profile_id, t.kpi_id): t
               for t in PmsTarget.objects.filter(cycle=cycle, profile_id__in=ids)}
    actuals = {(a.profile_id, a.kpi_id): a
               for a in PmsActual.objects.filter(cycle=cycle, profile_id__in=ids)}

    rows, fillable, filled = [], 0, 0
    for p in profiles:
        cells = []
        for k in kpis_by_role.get(p.role_code, []):
            derived = bool(k.derived_metric)
            a = actuals.get((p.pk, k.pk))
            if not derived:
                fillable += 1
                filled += 1 if a else 0
            cells.append({'kpi': k, 'target': targets.get((p.pk, k.pk)),
                          'actual': a, 'derived': derived})
        rows.append({'profile': p, 'cells': cells})
    return render(request, 'payroll/portal_input.html', {
        'me': me, 'cycle': cycle, 'rows': rows,
        'editable': cycle.status in ('open', 'input'),
        'fillable': fillable, 'filled': filled,
        'pct': int(filled * 100 / fillable) if fillable else 0,
    })


@login_required
def portal_actual_save(request, cycle_id):
    """Same validation as the back-office save, PLUS: the cell must belong to
    this TL's team. The membership check is not a courtesy — it is the fence."""
    from payroll.models import PmsActual, PmsCycle, PmsKpi, PmsProfile
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST only.'}, status=405)
    me = _portal_profile(request.user)
    if me is None:
        return JsonResponse({'ok': False, 'error': _DENIED}, status=403)
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    if cycle.status not in ('open', 'input'):
        return JsonResponse({'ok': False,
                             'error': 'Actuals are locked — the cycle is %s.' % cycle.status},
                            status=409)
    try:
        payload = json.loads(request.body)
        profile = PmsProfile.objects.get(pk=payload['profile_id'])
        kpi = PmsKpi.objects.get(pk=payload['kpi_id'])
        value = Decimal(str(payload['value']))
    except (KeyError, ValueError, InvalidOperation, json.JSONDecodeError,
            PmsProfile.DoesNotExist, PmsKpi.DoesNotExist):
        return JsonResponse({'ok': False, 'error': 'Bad cell payload.'}, status=400)
    if profile.pk not in _team_ids(me):
        return JsonResponse({'ok': False,
                             'error': 'That person is not on your team.'}, status=403)
    if kpi.derived_metric:
        return JsonResponse({'ok': False,
                             'error': '"%s" is computed by the engine at freeze and '
                                      'cannot be typed in.' % kpi.label}, status=400)
    if value < 0:
        return JsonResponse({'ok': False, 'error': 'An actual cannot be negative.'}, status=400)
    obj, _ = PmsActual.objects.update_or_create(
        cycle=cycle, profile=profile, kpi=kpi,
        defaults={'actual_value': value, 'source': 'manual',
                  'entered_by': request.user.username})
    return JsonResponse({'ok': True, 'value': str(obj.actual_value)})


@login_required
def portal_scorecard(request, cycle_id, profile_id):
    """A team member's scorecard — same template as the back-office one,
    scoped to the TL's team and honest about provisional numbers: the final
    rating only shows once the cycle is published."""
    from payroll.models import PmsCycle, PmsProfile
    from payroll.views_pms import scorecard_ctx
    me = _portal_profile(request.user)
    if me is None:
        return HttpResponseForbidden(_DENIED)
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    profile = get_object_or_404(PmsProfile, pk=profile_id)
    if profile.pk not in _team_ids(me):
        return HttpResponseForbidden('That person is not on your team.')
    ctx = scorecard_ctx(cycle, profile)
    ctx['portal'] = True
    ctx['me'] = me
    if not ctx['published']:
        # Provisional shield: pre-publish, a TL sees the working sheet and the
        # weighted score, but not ratings/rank — those are still moving in
        # calibration and showing them would publish them informally.
        ctx['score'] = None
        ctx['eff_rating'] = None
        ctx['kpi_detail'] = []
    return render(request, 'payroll/pms_scorecard.html', ctx)
