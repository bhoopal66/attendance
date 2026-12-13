"""PMS screens — cycle control, targets, monthly input. Phase B.

New file, per the standing rule: the payroll/views.py monolith is never edited
for new features. Wired into payroll/urls.py and the sidebar in the SAME
deploy (the Phase 13.5 lesson: a view without its URL and nav link is a page
that exists only in a commit message).

WHO MAY DO WHAT (Phase B honesty note)
--------------------------------------
Cycle control and target approval: superuser, HR Admin, Executive Director.
Everything else here: anyone with the 'payroll' section grant.

The brief's per-TL row scoping ("own team only") needs a link from auth users
to PmsProfile that does not exist yet — HRMS users are back-office staff, not
the 150 salespeople. Pretending to scope by TL without that link would be
security theatre. It arrives with the staff portal in Phase C; until then this
is a back-office tool behind the payroll grant, and the grid records
`entered_by` on every cell so who typed what is never in doubt.
"""
import datetime
import json
import logging
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from attendance.views.utils import section_required

logger = logging.getLogger('payroll')

_gate = user_passes_test(section_required('payroll'), login_url='/report/')


def _may_manage(user):
    """Cycle transitions and target approval: Admin or Director only."""
    prof = getattr(user, 'profile', None)
    return user.is_superuser or bool(prof and prof.role in ('hr_admin', 'exec_director'))


def _audit_target(request, target, old_value, new_value=None, note_prefix='PMS target'):
    """Audit a target typed or suggested before approval (bhoopal, 14 Dec 2026)."""
    try:
        from attendance.audit import log_audit
        new = target.target_value if new_value is None else new_value
        log_audit(actor=request.user.username,
                  action='create' if old_value is None else 'update', instance=target,
                  changes={'target_value': [None if old_value is None else str(old_value), str(new)]},
                  note='%s %s / %s' % (note_prefix, target.profile.display_name, target.kpi.label))
    except Exception:                                           # noqa: BLE001
        logger.exception('pms target audit failed')


def _cycles_ctx():
    from payroll.models import PmsCycle
    return list(PmsCycle.objects.order_by('-month')[:24])


# ─────────────────────────────────────────────────────────── cycle control ──

@login_required
@_gate
def pms_cycles(request):
    from payroll.models import PmsCycle, PmsKpi, PmsProfile, PmsScore

    cycles = _cycles_ctx()
    flow = ['open', 'input', 'frozen', 'calibration', 'published', 'closed']
    rows = []
    for c in cycles:
        rows.append({
            'cycle': c,
            'done_idx': flow.index(c.status),
            'targets': c.targets.count(),
            'actuals': c.actuals.count(),
            'scores': PmsScore.objects.filter(cycle=c).count(),
        })
    return render(request, 'payroll/pms_cycles.html', {
        'rows': rows,
        'may_manage': _may_manage(request.user),
        'profiles_count': PmsProfile.objects.filter(active=True).count(),
        'kpis_configured': PmsKpi.objects.filter(is_active=True).count(),
        'status_flow': ['open', 'input', 'frozen', 'calibration', 'published', 'closed'],
        'tl_profiles': PmsProfile.objects.filter(active=True, role_code='TL')
                       .select_related('team', 'portal_user',
                                       'employee', 'remote_employee')
                       .order_by('team__name'),
    })


@login_required
@_gate
@require_http_methods(['POST'])
def pms_cycle_create(request):
    from payroll.models import PmsCycle
    if not _may_manage(request.user):
        return JsonResponse({'ok': False, 'error': 'Only Admin or Director can create a cycle.'}, status=403)
    raw = (request.POST.get('month') or '').strip()          # YYYY-MM
    try:
        month = datetime.datetime.strptime(raw + '-01', '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Month must look like 2026-09.'}, status=400)
    if PmsCycle.objects.filter(month=month).exists():
        return JsonResponse({'ok': False, 'error': 'That month already has a cycle.'}, status=400)
    PmsCycle.objects.create(month=month, created_by=request.user.username)
    return JsonResponse({'ok': True})


@login_required
@_gate
@require_http_methods(['POST'])
def pms_cycle_advance(request, cycle_id):
    """One forward step. Freeze and publish run the engine; the rest just move.

    The action is derived from the CURRENT status server-side — the button
    label the client saw is not trusted to decide what happens."""
    from payroll import services_pms as eng
    from payroll.models import PmsCycle

    if not _may_manage(request.user):
        return JsonResponse({'ok': False, 'error': 'Only Admin or Director can advance a cycle.'}, status=403)
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    if cycle.status == 'open':
        # Targets lock when input opens, so they must be the Director's
        # approved sheet by then (HRMS workflow, Flow 3 step 2).
        from payroll.models import PmsTarget
        targets = PmsTarget.objects.filter(cycle=cycle)
        if not targets.exists():
            return JsonResponse({'ok': False, 'error': 'Set the targets before opening input.'},
                                status=409)
        unapproved = targets.filter(approved_at__isnull=True).count()
        if unapproved:
            return JsonResponse({'ok': False, 'error': (
                '%d target(s) are not approved yet. Approve all targets before '
                'opening input.' % unapproved)}, status=409)
    try:
        if cycle.status == 'input':
            n = eng.freeze(cycle, actor=request.user.username)
            msg = 'Frozen — %d people scored.' % n
        elif cycle.status == 'calibration':
            created = eng.publish(cycle, actor=request.user.username)
            msg = 'Published — %d consequence action(s) created.' % len(created)
        else:
            cycle.advance(actor=request.user.username)
            msg = 'Now %s.' % cycle.status
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=400)
    return JsonResponse({'ok': True, 'status': cycle.status, 'message': msg})


# ────────────────────────────────────────────────────────────────── targets ──

def _grid(cycle, role_code):
    """rows of {profile, cells:[{kpi, target, suggested, actual, ...}]}."""
    from payroll.models import PmsActual, PmsKpi, PmsProfile, PmsTarget

    kpis = list(PmsKpi.objects.filter(role_code=role_code, is_active=True))
    profiles = [p for p in PmsProfile.objects.filter(active=True, role_code=role_code)
                .select_related('team', 'employee', 'remote_employee')]
    profiles.sort(key=lambda p: (p.team.name if p.team else '~', p.display_name))
    targets = {(t.profile_id, t.kpi_id): t for t in PmsTarget.objects.filter(cycle=cycle)}
    actuals = {(a.profile_id, a.kpi_id): a for a in PmsActual.objects.filter(cycle=cycle)}

    rows = []
    for p in profiles:
        cells = []
        for k in kpis:
            t = targets.get((p.pk, k.pk))
            a = actuals.get((p.pk, k.pk))
            variance = None
            if t and t.suggested_value not in (None, 0) and t.target_value is not None:
                variance = float((t.target_value - t.suggested_value)
                                 / t.suggested_value * 100)
            cells.append({'kpi': k, 'target': t, 'actual': a, 'variance': variance,
                          'derived': bool(k.derived_metric)})
        rows.append({'profile': p, 'cells': cells})
    return kpis, rows


@login_required
@_gate
def pms_targets(request, cycle_id):
    from payroll.models import PmsCycle, PmsTarget
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    role = request.GET.get('role', 'TC')
    if role not in ('TC', 'RO', 'TL'):
        role = 'TC'
    kpis, rows = _grid(cycle, role)
    total = sum(len(r['cells']) for r in rows)
    filled = PmsTarget.objects.filter(cycle=cycle, profile__role_code=role).count()
    return render(request, 'payroll/pms_targets.html', {
        'cycle': cycle, 'role': role, 'kpis': kpis, 'rows': rows,
        'editable': cycle.status == 'open',
        'may_manage': _may_manage(request.user),
        'filled': filled, 'total': total,
    })


@login_required
@_gate
@require_http_methods(['POST'])
def pms_target_save(request, cycle_id):
    """Autosave one target cell. Only while the cycle is open."""
    from payroll.models import PmsCycle, PmsKpi, PmsProfile, PmsTarget
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    if cycle.status != 'open':
        return JsonResponse({'ok': False,
                             'error': 'Targets lock when input opens — the cycle is %s.' % cycle.status},
                            status=409)
    try:
        payload = json.loads(request.body)
        profile = PmsProfile.objects.get(pk=payload['profile_id'])
        kpi = PmsKpi.objects.get(pk=payload['kpi_id'])
        value = Decimal(str(payload['value']))
    except (KeyError, ValueError, InvalidOperation, json.JSONDecodeError,
            PmsProfile.DoesNotExist, PmsKpi.DoesNotExist):
        return JsonResponse({'ok': False, 'error': 'Bad cell payload.'}, status=400)
    if value < 0:
        return JsonResponse({'ok': False, 'error': 'A target cannot be negative.'}, status=400)
    obj = PmsTarget.objects.filter(cycle=cycle, profile=profile, kpi=kpi).first()
    old_value = obj.target_value if obj else None
    if obj is None:
        obj = PmsTarget.objects.create(cycle=cycle, profile=profile, kpi=kpi,
                                       target_value=value)
        _audit_target(request, obj, old_value)
    elif obj.target_value != value:
        _audit_target(request, obj, old_value, value)
        # A figure changed after approval is not the figure that was approved.
        obj.target_value = value
        obj.approved_by = ''
        obj.approved_at = None
        obj.save(update_fields=['target_value', 'approved_by', 'approved_at'])
    return JsonResponse({'ok': True, 'value': str(obj.target_value)})


@login_required
@_gate
@require_http_methods(['POST'])
def pms_targets_suggest(request, cycle_id):
    """Prefill from trailing actuals x stretch. Blank cells only — a TL's typed
    figure is never overwritten by a robot's."""
    from payroll import services_pms as eng
    from payroll.models import PmsCycle, PmsKpi, PmsProfile, PmsTarget
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    if cycle.status != 'open':
        return JsonResponse({'ok': False, 'error': 'The cycle is %s.' % cycle.status}, status=409)
    sug = eng.suggest_targets(cycle)
    existing = {(t.profile_id, t.kpi_id) for t in PmsTarget.objects.filter(cycle=cycle)}
    made = 0
    profiles = {p.pk: p for p in PmsProfile.objects.filter(active=True)}
    kpis = {k.pk: k for k in PmsKpi.objects.filter(is_active=True)}
    for (pid, kid), value in sug.items():
        if (pid, kid) in existing or pid not in profiles or kid not in kpis:
            continue
        t = PmsTarget.objects.create(cycle=cycle, profile=profiles[pid], kpi=kpis[kid],
                                     target_value=value, suggested_value=value)
        _audit_target(request, t, None, note_prefix='Suggested PMS target')
        made += 1
    return JsonResponse({'ok': True, 'created': made})


@login_required
@_gate
@require_http_methods(['POST'])
def pms_targets_approve(request, cycle_id):
    """Director stamps every target for the cycle. All or nothing on purpose:
    a half-approved target sheet is two arguments, not one decision."""
    from payroll.models import PmsCycle, PmsTarget
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    if not _may_manage(request.user):
        return JsonResponse({'ok': False, 'error': 'Only Admin or Director approves targets.'}, status=403)
    if cycle.status != 'open':
        return JsonResponse({'ok': False, 'error': 'The cycle is %s.' % cycle.status}, status=409)
    n = PmsTarget.objects.filter(cycle=cycle).update(
        approved_by=request.user.username, approved_at=timezone.now())
    try:
        from attendance.audit import log_audit
        log_audit(actor=request.user.username, action='pms.targets.approve',
                  instance=cycle, note='%d targets approved' % n)
    except Exception:                                           # noqa: BLE001
        logger.exception('target approval audit failed')
    return JsonResponse({'ok': True, 'approved': n})


# ─────────────────────────────────────────────────────────── monthly input ──

@login_required
@_gate
def pms_input(request, cycle_id):
    from payroll.models import PmsActual, PmsCycle
    from payroll.services_pms import waiting_checks
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    role = request.GET.get('role', 'TC')
    if role not in ('TC', 'RO', 'TL'):
        role = 'TC'
    kpis, rows = _grid(cycle, role)
    # Completeness counts only the cells a human is expected to fill —
    # derived cells belong to the engine and would make 100% unreachable.
    fillable = sum(1 for r in rows for c in r['cells'] if not c['derived'])
    filled = sum(1 for r in rows for c in r['cells'] if not c['derived'] and c['actual'])
    return render(request, 'payroll/pms_input.html', {
        'cycle': cycle, 'role': role, 'kpis': kpis, 'rows': rows,
        'editable': cycle.status in ('open', 'input'),
        'waiting': waiting_checks(cycle), 'may_manage': _may_manage(request.user),
        'fillable': fillable, 'filled': filled,
        'pct': int(filled * 100 / fillable) if fillable else 0,
    })


@login_required
@_gate
@require_http_methods(['POST'])
def pms_actual_save(request, cycle_id):
    """Autosave one actual. Refused after freeze, and refused for derived
    cells at any time — the engine owns those."""
    from payroll.models import PmsActual, PmsCycle, PmsKpi, PmsProfile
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
    if kpi.derived_metric:
        return JsonResponse({'ok': False,
                             'error': '"%s" is computed by the engine at freeze and '
                                      'cannot be typed in.' % kpi.label}, status=400)
    if value < 0:
        return JsonResponse({'ok': False, 'error': 'An actual cannot be negative.'}, status=400)
    from payroll.services_pms import record_actual
    obj = record_actual(cycle, profile, kpi, value, 'manual', request.user.username)
    return JsonResponse({'ok': True, 'value': str(obj.actual_value)})


@login_required
@_gate
@require_http_methods(['POST'])
def pms_actuals_check(request, cycle_id):
    """HR Admin or Director checks the month's typed and imported actuals.
    Their own entries are left for someone else."""
    from django.core.exceptions import ValidationError
    from payroll.models import PmsCycle
    from payroll.services_pms import check_actuals
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    if not _may_manage(request.user):
        return JsonResponse({'ok': False, 'error': 'Only Admin or Director checks actuals.'}, status=403)
    try:
        n, own = check_actuals(cycle, request.user.username)
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=409)
    return JsonResponse({'ok': True, 'checked': n, 'left_own': own})


# ════════════════════════════════════════════════════════════════ Phase C ══
# Scorecards, calibration, dashboard, CSV import, consequence tracking, and
# the TL portal link control. Portal views themselves live in
# views_pms_portal.py — they run under a DIFFERENT gate (the portal_user link,
# not the payroll section grant) and mixing the two gates in one file is how
# a back-office URL quietly ends up reachable by a salesperson.


def _eff_rating(score):
    """The rating currently standing: final if calibration touched it."""
    return score.final_rating if score.final_rating is not None else score.system_rating


def scorecard_ctx(cycle, profile):
    """Everything one person's scorecard shows. Shared with the TL portal —
    the portal restricts WHO, not WHAT."""
    from payroll.models import (PmsActual, PmsComplianceFlag,
                                PmsConsequenceAction, PmsKpi, PmsScore,
                                PmsTarget)
    score = PmsScore.objects.filter(cycle=cycle, profile=profile).first()

    # Live grid (pre-freeze there is no score row; show the working sheet)
    kpis = list(PmsKpi.objects.filter(role_code=profile.role_code, is_active=True))
    targets = {t.kpi_id: t for t in PmsTarget.objects.filter(cycle=cycle, profile=profile)}
    actuals = {a.kpi_id: a for a in PmsActual.objects.filter(cycle=cycle, profile=profile)}
    live = [{'kpi': k,
             'target': targets.get(k.pk),
             'actual': actuals.get(k.pk),
             'derived': bool(k.derived_metric)} for k in kpis]

    history = list(PmsScore.objects.filter(profile=profile)
                   .select_related('cycle').order_by('-cycle__month')[:6])
    return {
        'cycle': cycle,
        'profile': profile,
        'score': score,
        'eff_rating': _eff_rating(score) if score else None,
        'kpi_detail': (score.kpi_detail if score else []),
        'live': live,
        'published': cycle.status in ('published', 'closed'),
        'history': history,
        'open_flags': PmsComplianceFlag.objects.filter(
            profile=profile, status__in=('open', 'confirmed'))
            .order_by('-id'),
        'actions': PmsConsequenceAction.objects.filter(profile=profile)
            .select_related('cycle').prefetch_related('checkpoints')[:10],
    }


@login_required
@_gate
def pms_scorecard(request, cycle_id, profile_id):
    from payroll.models import PmsCycle, PmsProfile
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    profile = get_object_or_404(PmsProfile, pk=profile_id)
    ctx = scorecard_ctx(cycle, profile)
    ctx['portal'] = False
    return render(request, 'payroll/pms_scorecard.html', ctx)


# ────────────────────────────────────────────────────────────── calibration ──

@login_required
@_gate
def pms_calibration(request, cycle_id):
    """Band columns with everyone in them, live distribution vs the curve.

    Readable in any status ≥ frozen (an argument about a move needs the board
    it happened on); movable only during calibration and only by Admin or
    Director — and the server, not the disabled button, is what enforces it."""
    from payroll import services_pms as eng
    from payroll.models import PmsCycle, PmsRatingBand, PmsScore

    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    scores = list(PmsScore.objects.filter(cycle=cycle)
                  .select_related('profile', 'profile__team')
                  .order_by('-weighted_score'))
    bands = list(PmsRatingBand.objects.order_by('-rating'))
    columns = [{'band': b,
                'people': [s for s in scores if _eff_rating(s) == b.rating]}
               for b in bands]
    return render(request, 'payroll/pms_calibration.html', {
        'cycle': cycle,
        'columns': columns,
        'gaps': eng.calibration_gaps(cycle) if scores else None,
        'movable': cycle.status == 'calibration' and _may_manage(request.user),
        'may_manage': _may_manage(request.user),
        'scored': len(scores),
    })


@login_required
@_gate
@require_http_methods(['POST'])
def pms_calibrate_move(request, cycle_id):
    """One person, one band, one reason. eng.calibrate is the only writer."""
    from payroll import services_pms as eng
    from payroll.models import PmsCycle, PmsScore

    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    if not _may_manage(request.user):
        return JsonResponse({'ok': False, 'error': 'Only Admin or Director moves people between bands.'}, status=403)
    try:
        payload = json.loads(request.body)
        score = PmsScore.objects.select_related('profile').get(
            pk=payload['score_id'], cycle=cycle)
        new_rating = int(payload['rating'])
        reason = (payload.get('reason') or '').strip()
    except (KeyError, ValueError, TypeError, json.JSONDecodeError, PmsScore.DoesNotExist):
        return JsonResponse({'ok': False, 'error': 'Bad move payload.'}, status=400)
    if not reason:
        return JsonResponse({'ok': False,
                             'error': 'A calibration move needs a reason — it goes to the audit log.'},
                            status=400)
    try:
        eng.calibrate(score, new_rating, actor=request.user.username, reason=reason)
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=409)
    from payroll import services_pms as _e
    return JsonResponse({'ok': True, 'gaps': _decimal_safe(_e.calibration_gaps(cycle))})


def _decimal_safe(obj):
    """JSON-encodable copy of a gaps dict (Decimals -> str)."""
    if isinstance(obj, dict):
        return {k: _decimal_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decimal_safe(v) for v in obj]
    if isinstance(obj, Decimal):
        return str(obj)
    return obj


# ──────────────────────────────────────────────────────────────── dashboard ──

@login_required
@_gate
def pms_dashboard(request, cycle_id):
    from payroll.models import (PmsCalibrationTarget, PmsConsequenceAction,
                                PmsCycle, PmsScore)
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    scores = list(PmsScore.objects.filter(cycle=cycle)
                  .select_related('profile', 'profile__team')
                  .order_by('-weighted_score'))

    curve = {c.rating: c.target_pct for c in PmsCalibrationTarget.objects.all()}
    dist = []
    for rating in sorted(curve, reverse=True):
        n = sum(1 for s in scores if _eff_rating(s) == rating)
        dist.append({'rating': rating, 'n': n,
                     'pct': (100 * n // len(scores)) if scores else 0,
                     'target_pct': curve[rating]})

    teams = {}
    for s in scores:
        t = s.profile.team.name if s.profile.team else '— no team —'
        row = teams.setdefault(t, {'team': t, 'n': 0, 'sum': Decimal('0'),
                                   'green': 0, 'amber': 0, 'red': 0, 'holds': 0})
        row['n'] += 1
        row['sum'] += s.weighted_score
        if s.rag in ('green', 'amber', 'red'):
            row[s.rag] += 1
        row['holds'] += 1 if s.incentive_hold else 0
    team_rows = sorted(({**r, 'avg': (r['sum'] / r['n']).quantize(Decimal('0.001'))}
                        for r in teams.values()), key=lambda r: -r['avg'])

    open_actions = (PmsConsequenceAction.objects
                    .filter(status__in=('open', 'in_progress'))
                    .select_related('profile', 'cycle').order_by('due_date'))

    trend = []
    from payroll.models import PmsCycle as _C
    for c in _C.objects.filter(month__lte=cycle.month).order_by('-month')[:6]:
        ss = list(PmsScore.objects.filter(cycle=c))
        if ss:
            avg = (sum(s.weighted_score for s in ss) / len(ss)).quantize(Decimal('0.001'))
            trend.append({'cycle': c, 'n': len(ss), 'avg': avg,
                          'greens': sum(1 for s in ss if s.rag == 'green'),
                          'reds': sum(1 for s in ss if s.rag == 'red')})
    trend.reverse()

    return render(request, 'payroll/pms_dashboard.html', {
        'cycle': cycle, 'scores': scores, 'dist': dist,
        'team_rows': team_rows,
        'top': scores[:5], 'bottom': scores[-5:][::-1] if len(scores) > 5 else [],
        'open_actions': open_actions,
        'holds': sum(1 for s in scores if s.incentive_hold),
        'rag_counts': {rag: sum(1 for s in scores if s.rag == rag)
                       for rag in ('green', 'amber', 'red')},
        'trend': trend,
        'published': cycle.status in ('published', 'closed'),
    })


# ─────────────────────────────────────────────────────────────── CSV import ──
#
# Format (header required, extra columns ignored):
#     person,kpi,value
# `person` is the TCR id for remote staff (TCR1121224) or the exact display
# name; `kpi` is the KPI label, case-insensitive, within that person's role.
# Report-first like every backfill in this codebase: preview classifies every
# row and writes nothing; apply writes the clean rows and returns the skipped
# ones with reasons. Derived cells and negative values are refused per row.

def _parse_import(cycle, text, role_kpis):
    import csv as _csv
    import io as _io
    from payroll.models import PmsActual, PmsProfile

    profiles = list(PmsProfile.objects.filter(active=True)
                    .select_related('employee', 'remote_employee'))
    by_tcr = {}
    by_name = {}
    for p in profiles:
        if p.remote_employee and p.remote_employee.tcr_id:
            by_tcr[p.remote_employee.tcr_id.strip().upper()] = p
        by_name.setdefault(p.display_name.strip().lower(), []).append(p)

    existing = {(a.profile_id, a.kpi_id): a
                for a in PmsActual.objects.filter(cycle=cycle)}

    rows = []
    reader = _csv.reader(_io.StringIO(text))
    header = next(reader, None)
    if not header or [h.strip().lower() for h in header[:3]] != ['person', 'kpi', 'value']:
        return None, 'First line must be the header: person,kpi,value'
    for lineno, raw in enumerate(reader, start=2):
        if not raw or not ''.join(raw).strip():
            continue
        cells = [c.strip() for c in raw] + ['', '', '']
        who, kpi_label, val = cells[0], cells[1], cells[2]
        row = {'line': lineno, 'person': who, 'kpi': kpi_label, 'value': val,
               'status': '', 'note': '', 'profile': None, 'kpi_obj': None}
        p = by_tcr.get(who.upper())
        if p is None:
            named = by_name.get(who.lower(), [])
            if len(named) == 1:
                p = named[0]
            elif len(named) > 1:
                row.update(status='error', note='name matches %d people — use the TCR id' % len(named))
                rows.append(row); continue
        if p is None:
            row.update(status='error', note='nobody active matches this TCR id or name')
            rows.append(row); continue
        k = role_kpis.get((p.role_code, kpi_label.lower()))
        if k is None:
            row.update(status='error',
                       note='no active KPI "%s" for role %s' % (kpi_label, p.role_code))
            rows.append(row); continue
        if k.derived_metric:
            row.update(status='error', note='derived KPI — computed by the engine at freeze')
            rows.append(row); continue
        try:
            value = Decimal(val)
        except InvalidOperation:
            row.update(status='error', note='value is not a number')
            rows.append(row); continue
        if value < 0:
            row.update(status='error', note='value is negative')
            rows.append(row); continue
        prev = existing.get((p.pk, k.pk))
        if prev is not None and prev.actual_value == value:
            row.update(status='unchanged', note='already %s' % prev.actual_value)
        elif prev is not None:
            row.update(status='update', note='%s -> %s' % (prev.actual_value, value))
        else:
            row.update(status='create', note='new')
        row['profile'], row['kpi_obj'], row['decimal'] = p, k, value
        rows.append(row)
    return rows, None


def _import_guard(cycle):
    if cycle.status not in ('open', 'input'):
        return JsonResponse({'ok': False,
                             'error': 'Actuals are locked — the cycle is %s.' % cycle.status},
                            status=409)
    return None


@login_required
@_gate
def pms_import(request, cycle_id):
    from payroll.models import PmsCycle
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    return render(request, 'payroll/pms_import.html', {
        'cycle': cycle,
        'editable': cycle.status in ('open', 'input'),
    })


def _role_kpi_map():
    from payroll.models import PmsKpi
    return {(k.role_code, k.label.lower()): k
            for k in PmsKpi.objects.filter(is_active=True)}


@login_required
@_gate
@require_http_methods(['POST'])
def pms_import_preview(request, cycle_id):
    from payroll.models import PmsCycle
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    locked = _import_guard(cycle)
    if locked:
        return locked
    text = request.POST.get('csv', '')
    if request.FILES.get('file'):
        text = request.FILES['file'].read().decode('utf-8-sig', errors='replace')
    rows, err = _parse_import(cycle, text, _role_kpi_map())
    if err:
        return JsonResponse({'ok': False, 'error': err}, status=400)
    counts = {}
    for r in rows:
        counts[r['status']] = counts.get(r['status'], 0) + 1
    return JsonResponse({'ok': True, 'counts': counts,
                         'rows': [{k: r[k] for k in
                                   ('line', 'person', 'kpi', 'value', 'status', 'note')}
                                  for r in rows]})


@login_required
@_gate
@require_http_methods(['POST'])
def pms_import_apply(request, cycle_id):
    """Writes the clean rows, reports the skipped ones. Same parse as preview
    — the CSV is re-sent and re-validated, because applying a stale preview
    against data that moved in between is a silent overwrite."""
    from payroll.models import PmsCycle
    from payroll.services_pms import record_actual
    cycle = get_object_or_404(PmsCycle, pk=cycle_id)
    locked = _import_guard(cycle)
    if locked:
        return locked
    text = request.POST.get('csv', '')
    if request.FILES.get('file'):
        text = request.FILES['file'].read().decode('utf-8-sig', errors='replace')
    rows, err = _parse_import(cycle, text, _role_kpi_map())
    if err:
        return JsonResponse({'ok': False, 'error': err}, status=400)
    written = 0
    for r in rows:
        if r['status'] not in ('create', 'update'):
            continue
        record_actual(cycle, r['profile'], r['kpi_obj'], r['decimal'], 'import',
                      request.user.username)
        written += 1
    skipped = [{k: r[k] for k in ('line', 'person', 'kpi', 'value', 'note')}
               for r in rows if r['status'] == 'error']
    try:
        from attendance.audit import log_audit
        log_audit(actor=request.user.username, action='pms.import',
                  instance=cycle, note='%d actuals written, %d rows skipped'
                  % (written, len(skipped)))
    except Exception:                                           # noqa: BLE001
        logger.exception('import audit failed')
    return JsonResponse({'ok': True, 'written': written, 'skipped': skipped})


# ─────────────────────────────────────────────── consequences and PIP work ──

@login_required
@_gate
def pms_actions(request):
    """Every consequence the engine (or a person) created, and where it stands.

    Recognition to exit review in one list on purpose: the brief's rule is
    'no rating without a consequence', and a page that only showed the
    pleasant half would hide exactly the follow-through this exists to force."""
    from payroll.models import PmsConsequenceAction
    show = request.GET.get('show', 'live')
    qs = (PmsConsequenceAction.objects
          .select_related('profile', 'cycle')
          .prefetch_related('checkpoints'))
    if show == 'live':
        qs = qs.filter(status__in=('open', 'in_progress'))
    return render(request, 'payroll/pms_actions.html', {
        'actions': qs[:200],
        'show': show,
        'may_manage': _may_manage(request.user),
        'today': timezone.localdate(),
    })


@login_required
@_gate
@require_http_methods(['POST'])
def pms_action_update(request, action_id):
    """Move one action along. Closing states are Admin/Director only —
    a coaching that 'just got marked done' by whoever typed fastest is the
    exact dispute an audit trail exists to prevent."""
    from payroll.models import PmsConsequenceAction
    action = get_object_or_404(PmsConsequenceAction, pk=action_id)
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Bad payload.'}, status=400)

    new_status = payload.get('status')
    notes = payload.get('evidence_notes')

    if new_status is not None:
        allowed = {'open': {'in_progress', 'done', 'failed', 'waived'},
                   'in_progress': {'done', 'failed', 'waived'}}
        if new_status not in allowed.get(action.status, set()):
            return JsonResponse({'ok': False,
                                 'error': 'Cannot move a %s action to %s.' % (action.status, new_status)},
                                status=409)
        if new_status in ('done', 'failed', 'waived') and not _may_manage(request.user):
            return JsonResponse({'ok': False,
                                 'error': 'Only Admin or Director closes an action.'}, status=403)
        if new_status == 'waived' and not (notes or action.evidence_notes):
            return JsonResponse({'ok': False,
                                 'error': 'A waiver needs a written reason in the evidence notes.'},
                                status=400)
        action.status = new_status
        if new_status in ('done', 'failed', 'waived'):
            action.signed_off_by = request.user.username
    if notes is not None:
        action.evidence_notes = notes
    if 'pip_plan' in payload:
        action.pip_plan = payload['pip_plan'] or ''
    action.save()
    try:
        from attendance.audit import log_audit
        log_audit(actor=request.user.username, action='pms.action.update',
                  instance=action, note='status=%s' % action.status)
    except Exception:                                           # noqa: BLE001
        logger.exception('action audit failed')
    return JsonResponse({'ok': True, 'status': action.status})


@login_required
@_gate
@require_http_methods(['POST'])
def pms_checkpoint_save(request, checkpoint_id):
    """Record one weekly PIP checkpoint: held when, on track or not, notes."""
    from payroll.models import PmsPipCheckpoint
    cp = get_object_or_404(PmsPipCheckpoint.objects.select_related('action'),
                           pk=checkpoint_id)
    if cp.action.status not in ('open', 'in_progress'):
        return JsonResponse({'ok': False,
                             'error': 'The PIP is %s — its checkpoints are read-only.' % cp.action.status},
                            status=409)
    try:
        payload = json.loads(request.body)
        if payload.get('held_at'):
            cp.held_at = datetime.datetime.strptime(payload['held_at'], '%Y-%m-%d').date()
        if 'on_track' in payload:
            cp.on_track = payload['on_track']    # True / False / None
        if 'notes' in payload:
            cp.notes = payload['notes'] or ''
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': 'Bad checkpoint payload.'}, status=400)
    cp.save()
    return JsonResponse({'ok': True})


# ─────────────────────────────────────────────────────── portal link admin ──

@login_required
@_gate
@require_http_methods(['POST'])
def pms_link_user(request):
    """Attach or detach a login for a Team Leader. Admin/Director only.

    The link IS the portal permission — everything a portal request may see
    or write is resolved through it — so granting one is treated with the
    same weight as a role change: audited, and refused for anyone but a TL
    this phase (bhoopal's decision, 29 Aug 2026: TL logins only)."""
    from django.contrib.auth.models import User
    from payroll.models import PmsProfile
    if not _may_manage(request.user):
        return JsonResponse({'ok': False, 'error': 'Only Admin or Director grants portal access.'}, status=403)
    try:
        payload = json.loads(request.body)
        profile = PmsProfile.objects.get(pk=payload['profile_id'])
        username = (payload.get('username') or '').strip()
    except (KeyError, ValueError, json.JSONDecodeError, PmsProfile.DoesNotExist):
        return JsonResponse({'ok': False, 'error': 'Bad payload.'}, status=400)

    if not username:                                            # detach
        old = profile.portal_user
        profile.portal_user = None
        profile.save(update_fields=['portal_user'])
        note = 'portal access removed (was %s)' % (old.username if old else '—')
    else:
        if profile.role_code != 'TL':
            return JsonResponse({'ok': False,
                                 'error': 'Portal logins are Team Leaders only this phase.'}, status=400)
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            return JsonResponse({'ok': False,
                                 'error': 'No user "%s" — create the account in User Management first.' % username},
                                status=400)
        if user.is_superuser:
            return JsonResponse({'ok': False,
                                 'error': 'That account is a back-office superuser — it does not need the portal, '
                                          'and linking it would blur which door it came through.'}, status=400)
        clash = PmsProfile.objects.filter(portal_user=user).exclude(pk=profile.pk).first()
        if clash:
            return JsonResponse({'ok': False,
                                 'error': 'That login already belongs to %s.' % clash.display_name}, status=400)
        profile.portal_user = user
        profile.save(update_fields=['portal_user'])
        note = 'portal access granted to %s' % username
    try:
        from attendance.audit import log_audit
        log_audit(actor=request.user.username, action='pms.portal.link',
                  instance=profile, note=note)
    except Exception:                                           # noqa: BLE001
        logger.exception('portal link audit failed')
    return JsonResponse({'ok': True})
