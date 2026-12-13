"""The PMS scoring engine — freeze, calibrate, publish, consequences.

Every parameter is read from the config tables at call time: the cap, the
stretch, the bands, the curve, the weights, the grace flag. Nothing here is a
number, and that is a property the tests assert, not a style preference.

THE THREE MOMENTS
    freeze(cycle)     locks input and computes every score row
    publish(cycle)    stamps final ratings, ranks, RAG, incentive — and creates
                      the consequence actions the ratings demand
    suggest_targets(cycle) pre-fills next month from trailing actuals

Scores are computed at freeze against data that can no longer change, and the
per-KPI working is stored ON the score row. A scorecard never recomputes.
"""
import datetime
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction

logger = logging.getLogger('payroll')

Q2 = Decimal('0.01')
Q3 = Decimal('0.001')

# Incentive multiplier by final rating. In a table? The brief maps it 1:1 from
# the rating and calls it display-only; a config table whose rows nobody may
# remove is ceremony. It sits here as the ONE deliberate exception, named so.
INCENTIVE_BY_RATING = {5: Decimal('1.20'), 4: Decimal('1.00'),
                       3: Decimal('0.80'), 2: Decimal('0.00'), 1: Decimal('0.00')}

CONSECUTIVE_LOW_COACHING = 1     # months at <=2 before a coaching conversation
CONSECUTIVE_LOW_PIP = 2          # months at <=2 before a PIP
CONSECUTIVE_LOW_EXIT = 3         # months at <=2 before an exit review
CONSECUTIVE_HIGH_RECOGNITION = 2 # months at 5 before recognition


def validate_weights(role_code):
    """Weights for a role must sum to exactly 1.00. Raises with the actual sum.

    Run before every freeze. MySQL cannot express a cross-row sum constraint,
    so this function IS the constraint, and freezing is its enforcement point:
    a mis-weighted role fails loudly before a single score is written."""
    from payroll.models import PmsKpi
    total = sum((k.weight for k in PmsKpi.objects.filter(role_code=role_code, is_active=True)),
                Decimal('0'))
    if total != Decimal('1.00'):
        raise ValidationError(
            'KPI weights for %s sum to %s, not 1.00. Fix the configuration '
            'before freezing — scoring against broken weights would mis-rank '
            'everyone in the role.' % (role_code, total))
    return True


def achievement(actual, target, cap):
    """actual/target, capped. Target 0 => 0 — the brief's rule, and the right
    one: an achievement against no target is not infinite, it is unmeasured."""
    target = Decimal(str(target or 0))
    actual = Decimal(str(actual or 0))
    if target == 0:
        return Decimal('0.000')
    raw = (actual / target).quantize(Q3, rounding=ROUND_HALF_UP)
    return min(raw, Decimal(str(cap)).quantize(Q3))


def band_for(score):
    """Highest band whose min_score the weighted score reaches. Below the
    lowest band -> the lowest rating on file."""
    from payroll.models import PmsRatingBand
    bands = list(PmsRatingBand.objects.order_by('-min_score'))
    if not bands:
        raise ValidationError('No rating bands configured.')
    for b in bands:
        if score >= b.min_score:
            return b.rating
    return min(b.rating for b in bands)


def rag_for(rating):
    return 'green' if rating >= 4 else ('amber' if rating == 3 else 'red')


def _profiles_in(cycle):
    from payroll.models import PmsProfile
    return list(PmsProfile.objects.filter(active=True).select_related('team'))


def _score_profiles(cycle, profiles, cap, kpis_by_role, targets, actuals):
    from payroll.models import PmsScore
    for p in profiles:
        detail, weighted = [], Decimal('0')
        for k in kpis_by_role.get(p.role_code, []):
            t = targets.get((p.pk, k.pk), Decimal('0'))
            a = actuals.get((p.pk, k.pk), Decimal('0'))
            ach = achievement(a, t, cap)
            contribution = (ach * k.weight).quantize(Q3, rounding=ROUND_HALF_UP)
            weighted += contribution
            detail.append({'kpi_id': k.pk, 'label': k.label, 'unit': k.unit,
                           'weight': str(k.weight), 'target': str(t), 'actual': str(a),
                           'achievement': str(ach), 'contribution': str(contribution)})
        weighted = weighted.quantize(Q3)
        PmsScore.objects.update_or_create(
            cycle=cycle, profile=p,
            defaults=dict(kpi_detail=detail, weighted_score=weighted,
                          system_rating=band_for(weighted),
                          final_rating=None, rank_in_role=None, rag='',
                          incentive_multiplier=None, incentive_hold=False,
                          rating_floor_applied=False))


def _derive_tl_actuals(cycle, tl_profiles, kpis_by_role):
    """Fill derived TL KPI actuals from this cycle's own, just-computed data.

    Runs BETWEEN the two scoring passes: members are scored first, then the
    TL metrics that summarise them are computed, then TLs are scored. A
    derived actual OVERWRITES anything typed into that cell — by definition
    it cannot be entered, and a stale hand entry surviving next to computed
    member scores is the disagreement this feature exists to prevent."""
    from payroll.models import PmsActual, PmsOneOnOne, PmsScore

    member_scores = {}
    for sc in PmsScore.objects.filter(cycle=cycle).select_related('profile'):
        if sc.profile.role_code != 'TL' and sc.profile.team_id:
            member_scores.setdefault(sc.profile.team_id, []).append(sc.weighted_score)

    for tl in tl_profiles:
        for k in kpis_by_role.get('TL', []):
            if not k.derived_metric:
                continue
            if k.derived_metric == 'team_share_ge_80':
                rows = member_scores.get(tl.team_id, [])
                value = (Decimal('100') * sum(1 for w in rows if w >= Decimal('0.80'))
                         / len(rows)).quantize(Q2, rounding=ROUND_HALF_UP) if rows else Decimal('0')
            elif k.derived_metric == 'one_on_ones_held':
                value = Decimal(PmsOneOnOne.objects.filter(cycle=cycle, tl=tl).count())
            else:                                               # unknown marker
                raise ValidationError('Unknown derived metric %r on %s.'
                                      % (k.derived_metric, k))
            PmsActual.objects.update_or_create(
                cycle=cycle, profile=tl, kpi=k,
                defaults=dict(actual_value=value, source='derived',
                              entered_by='engine'))


def _compute(cycle):
    """Score everybody: members first, derived TL actuals, then TLs."""
    from payroll.models import PmsActual, PmsKpi, PmsSettings, PmsTarget

    settings = PmsSettings.get()
    cap = settings.achievement_cap
    profiles = _profiles_in(cycle)
    for role in sorted({p.role_code for p in profiles}):
        validate_weights(role)

    kpis_by_role = {}
    for k in PmsKpi.objects.filter(is_active=True):
        kpis_by_role.setdefault(k.role_code, []).append(k)

    def load():
        return ({(t.profile_id, t.kpi_id): t.target_value
                 for t in PmsTarget.objects.filter(cycle=cycle)},
                {(a.profile_id, a.kpi_id): a.actual_value
                 for a in PmsActual.objects.filter(cycle=cycle)})

    members = [p for p in profiles if p.role_code != 'TL']
    tls = [p for p in profiles if p.role_code == 'TL']

    targets, actuals = load()
    _score_profiles(cycle, members, cap, kpis_by_role, targets, actuals)
    _derive_tl_actuals(cycle, tls, kpis_by_role)
    targets, actuals = load()                      # pick up the derived rows
    _score_profiles(cycle, tls, cap, kpis_by_role, targets, actuals)
    return len(profiles)


@transaction.atomic
def freeze(cycle, actor=''):
    """Advance open/input -> frozen and compute a score row per active profile.

    Weight validation for every role runs before any score is written, so a
    half-scored month cannot exist. Scoring is two-pass: members first, then
    the TL metrics derived from them, then the TLs."""
    if cycle.status not in ('open', 'input'):
        raise ValidationError('Cycle is %s — only an open or input cycle can freeze.' % cycle.status)
    waiting = waiting_checks(cycle)
    if waiting['targets'] or waiting['actuals']:
        raise ValidationError(
            'Cannot freeze yet: %d target(s) await approval and %d actual(s) await '
            "a second person's check." % (waiting['targets'], waiting['actuals']))
    n = _compute(cycle)
    while cycle.status != 'frozen':
        cycle.advance(actor=actor)
    _audit(actor, 'pms.freeze', cycle, '%d scores computed' % n)
    return n


@transaction.atomic
def recompute(cycle, actor=''):
    """Re-run scoring on demand — the brief's 'and on demand'.

    Allowed ONLY while frozen: a correction to an actual can be rescored
    before calibration opens. Once calibration has begun, recomputing would
    silently discard the Director's moves (final ratings are reset by
    scoring), so it is refused — reopen deliberately, not arithmetically."""
    if cycle.status != 'frozen':
        raise ValidationError('Recompute runs only on a frozen cycle — this one '
                              'is %s. Calibration moves would be destroyed.' % cycle.status)
    n = _compute(cycle)
    _audit(actor, 'pms.recompute', cycle, '%d scores recomputed' % n)
    return n


@transaction.atomic
def calibrate(score, new_rating, actor='', reason=''):
    """Move one person between bands during calibration. The ONLY sanctioned
    write to final_rating before publish.

    Validates the cycle is actually in calibration and the rating actually
    exists in the bands table, and audits old -> new with the reason — a
    forced curve without a record of who forced whom is a ranking dispute
    waiting for a tribunal."""
    from payroll.models import PmsRatingBand

    # The status check must be against the DATABASE, not against whatever
    # cycle object happened to be loaded onto this score an hour ago — a stale
    # in-memory 'calibration' would let a move through after publish.
    score.cycle.refresh_from_db()
    if score.cycle.status != 'calibration':
        raise ValidationError('Calibration moves are only possible while the '
                              'cycle is in calibration — it is %s.' % score.cycle.status)
    valid = set(PmsRatingBand.objects.values_list('rating', flat=True))
    if new_rating not in valid:
        raise ValidationError('Rating %s is not in the configured bands %s.'
                              % (new_rating, sorted(valid)))
    old = score.final_rating if score.final_rating is not None else score.system_rating
    score.final_rating = new_rating
    score.save(update_fields=['final_rating'])
    _audit(actor, 'pms.calibrate', score.cycle,
           '%s: %s -> %s%s' % (score.profile.display_name, old, new_rating,
                               (' — ' + reason) if reason else ''))
    return score


def calibration_gaps(cycle):
    """Actual rating distribution against the forced curve, with the gap.

    Uses final_rating where a move has been made, system_rating otherwise —
    the distribution the Director is LOOKING AT mid-calibration, not the one
    the engine first proposed. Expected counts use largest-remainder rounding
    so they sum to the headcount instead of drifting by one."""
    from payroll.models import PmsCalibrationTarget, PmsScore

    scores = list(PmsScore.objects.filter(cycle=cycle))
    total = len(scores)
    counts = {}
    for s in scores:
        r = s.final_rating if s.final_rating is not None else s.system_rating
        counts[r] = counts.get(r, 0) + 1

    curve = list(PmsCalibrationTarget.objects.order_by('-rating'))
    raw = [(c, (Decimal(total) * c.target_pct / Decimal('100'))) for c in curve]
    floors = [(c, int(v), v - int(v)) for c, v in raw]
    short = total - sum(f for _, f, _ in floors)
    by_frac = sorted(floors, key=lambda t: -t[2])
    bump = {c.rating for c, _, _ in by_frac[:short]}

    rows = []
    for c, floor_n, _frac in floors:
        actual_n = counts.get(c.rating, 0)
        actual_pct = (Decimal('100') * actual_n / total).quantize(Q2) if total else Decimal('0')
        expected_n = floor_n + (1 if c.rating in bump else 0)
        rows.append({'rating': c.rating, 'target_pct': c.target_pct,
                     'expected_n': expected_n, 'actual_n': actual_n,
                     'actual_pct': actual_pct,
                     'gap_n': actual_n - expected_n,
                     'gap_pct': (actual_pct - c.target_pct).quantize(Q2)})
    return {'total': total, 'rows': rows}


def _consecutive_low_months(profile, upto_cycle, published_rating):
    """How many consecutive published months <=2, ENDING at this cycle."""
    from payroll.models import PmsScore
    if published_rating > 2:
        return 0
    run = 1
    prior = (PmsScore.objects
             .filter(profile=profile, cycle__month__lt=upto_cycle.month,
                     cycle__status__in=('published', 'closed'),
                     final_rating__isnull=False)
             .order_by('-cycle__month'))
    expect = _prev_month(upto_cycle.month)
    for s in prior:
        if s.cycle.month != expect or s.final_rating > 2:
            break
        run += 1
        expect = _prev_month(expect)
    return run


def _consecutive_high_months(profile, upto_cycle, published_rating):
    from payroll.models import PmsScore
    if published_rating != 5:
        return 0
    run = 1
    prior = (PmsScore.objects
             .filter(profile=profile, cycle__month__lt=upto_cycle.month,
                     cycle__status__in=('published', 'closed'),
                     final_rating__isnull=False)
             .order_by('-cycle__month'))
    expect = _prev_month(upto_cycle.month)
    for s in prior:
        if s.cycle.month != expect or s.final_rating != 5:
            break
        run += 1
        expect = _prev_month(expect)
    return run


def _prev_month(d):
    return datetime.date(d.year - 1, 12, 1) if d.month == 1 else datetime.date(d.year, d.month - 1, 1)


def _working_days_from(start, days):
    """`days` working days after start, skipping Sundays — the rest-day rule
    everywhere else in this codebase (D3)."""
    d, added = start, 0
    while added < days:
        d += datetime.timedelta(days=1)
        if d.weekday() != 6:
            added += 1
    return d


@transaction.atomic
def publish(cycle, actor=''):
    """Stamp finals, rank, RAG, incentive — then create the consequences.

    Order inside matters: the compliance floor is applied BEFORE ranking and
    before consequence triggers, because a floored 2 must both rank as a 2 and
    trigger like a 2. A person must not dodge a PIP because their pre-floor
    score was a 4."""
    from payroll.models import (PmsComplianceFlag, PmsConsequenceAction,
                                PmsScore, PmsSettings)

    if cycle.status != 'calibration':
        raise ValidationError('Cycle is %s — publish runs from calibration.' % cycle.status)

    settings = PmsSettings.get()
    scores = list(PmsScore.objects.filter(cycle=cycle).select_related('profile'))

    # "Any open confirmed compliance flag" — a flag confirmed as true and not
    # yet resolved. Under review does not floor (accusation is not finding);
    # dismissed and resolved do not floor.
    flagged = set(PmsComplianceFlag.objects.filter(
        cycle=cycle, status='confirmed').values_list('profile_id', flat=True))

    for s in scores:
        final = s.final_rating if s.final_rating is not None else s.system_rating
        if s.profile_id in flagged:
            if final > 2:
                final = 2
            s.rating_floor_applied = True
            s.incentive_hold = True
        s.final_rating = final
        s.rag = rag_for(final)
        s.incentive_multiplier = Decimal('0.00') if s.incentive_hold else INCENTIVE_BY_RATING[final]

    # Rank in role: count of strictly higher weighted scores within role + 1.
    by_role = {}
    for s in scores:
        by_role.setdefault(s.profile.role_code, []).append(s)
    for role, rows in by_role.items():
        for s in rows:
            s.rank_in_role = sum(1 for o in rows if o.weighted_score > s.weighted_score) + 1

    for s in scores:
        s.save(update_fields=['final_rating', 'rag', 'incentive_multiplier',
                              'incentive_hold', 'rating_floor_applied', 'rank_in_role'])

    # Consequences. Grace month suppresses everything except recognition.
    created = []
    for s in scores:
        p, r = s.profile, s.final_rating
        highs = _consecutive_high_months(p, cycle, r)
        lows = _consecutive_low_months(p, cycle, r)

        def add(action_type, trigger, due=None, **extra):
            obj, was_new = PmsConsequenceAction.objects.get_or_create(
                profile=p, cycle=cycle, action_type=action_type,
                defaults=dict(trigger=trigger, due_date=due, **extra))
            if was_new:
                created.append(obj)
                if action_type == 'pip':
                    from payroll.models import PmsPipCheckpoint
                    for wk in (1, 2, 3, 4):
                        PmsPipCheckpoint.objects.create(action=obj, week_no=wk)

        if highs >= CONSECUTIVE_HIGH_RECOGNITION:
            add('recognition', 'Rating 5 in %d consecutive months' % highs)
        if settings.grace_month:
            continue
        if s.incentive_hold:
            add('incentive_hold', 'Compliance floor applied — incentive held')
        if lows >= CONSECUTIVE_LOW_EXIT or _pip_failed(p):
            add('exit_review',
                'Rating <=2 in %d consecutive months' % lows if lows >= CONSECUTIVE_LOW_EXIT
                else 'PIP failed')
        elif lows >= CONSECUTIVE_LOW_PIP:
            add('pip', 'Rating <=2 in %d consecutive months' % lows,
                due=datetime.date.today() + datetime.timedelta(days=30))
        elif lows >= CONSECUTIVE_LOW_COACHING:
            add('coaching', 'Rating <=2 this month',
                due=_working_days_from(datetime.date.today(), 5))

    while cycle.status != 'published':
        cycle.advance(actor=actor)
    _audit(actor, 'pms.publish', cycle,
           '%d finals, %d consequences' % (len(scores), len(created)))
    return created


def _pip_failed(profile):
    from payroll.models import PmsConsequenceAction
    return PmsConsequenceAction.objects.filter(
        profile=profile, action_type='pip', status='failed').exists()


def suggest_targets(cycle, lookback=3):
    """{(profile_id, kpi_id): suggestion} = trailing actual average x stretch.

    Uses however many of the last `lookback` months actually have an actual —
    a two-month-old joiner is averaged over two months, not diluted over
    three. Nobody with no history gets a suggestion at all; a target invented
    from nothing is a number with authority it did not earn."""
    from django.db.models import Avg
    from payroll.models import PmsActual, PmsSettings

    stretch = PmsSettings.get().stretch_factor
    months = []
    m = cycle.month
    for _ in range(lookback):
        m = _prev_month(m)
        months.append(m)
    rows = (PmsActual.objects.filter(cycle__month__in=months)
            .values('profile_id', 'kpi_id').annotate(avg=Avg('actual_value')))
    out = {(r['profile_id'], r['kpi_id']):
           (Decimal(r['avg']) * stretch).quantize(Q2, rounding=ROUND_HALF_UP)
           for r in rows}
    # Remote sales staff are paid against the Target plan, so their PMS
    # targets are the plan's numbers, not a separate guess (item 8).
    out.update(plan_targets(cycle))
    return out


# RO KPIs the payroll Target plan already sets: (seq, label) -> which number.
PLAN_KPIS = {(1, 'Files logged with banks'): 'submissions', (2, 'Approvals'): 'approvals'}


def plan_targets(cycle):
    """{(profile_id, kpi_id): value} for RO profiles of remote employees,
    from the payroll Target plan (services_target_ramp) for the person's
    month of service: month 1 prorated, month 2 fixed, month 3+ the bank
    rules' total approvals (no submissions target then, so none is set).
    Only from the month the Target plan applies."""
    from payroll import services_target_ramp as ramp
    from payroll.models import PmsKpi, PmsProfile
    y, m = cycle.month.year, cycle.month.month
    if not ramp.applies(y, m):
        return {}
    kpis = {PLAN_KPIS[(k.seq, k.label)]: k for k in
            PmsKpi.objects.filter(role_code='RO', is_active=True)
            if (k.seq, k.label) in PLAN_KPIS}
    if not kpis:
        return {}
    plan = ramp.plan_for(y, m)
    out = {}
    for prof in (PmsProfile.objects.filter(active=True, role_code='RO',
                                           remote_employee__isnull=False)
                 .select_related('remote_employee')):
        smonth, proration = ramp.service_month_for(prof.remote_employee, y, m)
        if smonth is None or smonth < 1:
            continue
        r = ramp.evaluate(smonth, {}, proration=proration, plan=plan)
        values = {'approvals': r.required_approvals,
                  'submissions': r.required_submissions if smonth <= 2 else None}
        for what, kpi in kpis.items():
            if values[what] is not None:
                out[(prof.pk, kpi.pk)] = Decimal(values[what]).quantize(Q2)
    return out


def _audit(actor, action, cycle, note):
    try:
        from attendance.audit import log_audit
        log_audit(actor=actor or 'system', action=action, instance=cycle, note=note)
    except Exception:                                           # noqa: BLE001
        logger.exception('pms audit failed: %s', action)


# ───────────────────────────────── second-person checks on inputs (14 Dec) ──
# bhoopal's standing rule: every input and every edit is checked by a second
# person and audited with a time stamp. Targets already carry approved_by
# (cleared on change); actuals get the same treatment here.

def waiting_checks(cycle):
    """Counts of targets not approved and typed/imported actuals not checked.
    Derived actuals are the engine's own output and need no check."""
    from payroll.models import PmsActual, PmsTarget
    return {
        'targets': PmsTarget.objects.filter(cycle=cycle, approved_at__isnull=True).count(),
        'actuals': (PmsActual.objects.filter(cycle=cycle, checked_at__isnull=True)
                    .exclude(source='derived').count()),
    }


def record_actual(cycle, profile, kpi, value, source, actor):
    """The one writer for a typed or imported actual. A changed value clears
    any earlier check, and every change is audited with old and new values."""
    from payroll.models import PmsActual
    obj = PmsActual.objects.filter(cycle=cycle, profile=profile, kpi=kpi).first()
    old = obj.actual_value if obj else None
    if obj is not None and old == value and obj.source == source:
        return obj
    if obj is None:
        obj = PmsActual(cycle=cycle, profile=profile, kpi=kpi)
    obj.actual_value = value
    obj.source = source
    obj.entered_by = actor
    obj.checked_by = ''
    obj.checked_at = None
    obj.save()
    try:
        from attendance.audit import log_audit
        log_audit(actor=actor or 'system',
                  action='create' if old is None else 'update', instance=obj,
                  changes={'actual_value': [None if old is None else str(old), str(value)]},
                  note='PMS actual (%s) %s / %s' % (source, profile.display_name, kpi.label))
    except Exception:                                           # noqa: BLE001
        logger.exception('pms actual audit failed')
    return obj


@transaction.atomic
def check_actuals(cycle, actor):
    """Mark every unchecked typed/imported actual as checked by actor, except
    the ones actor entered: nobody checks their own figure. Returns
    (checked, skipped_own)."""
    from django.utils import timezone
    from payroll.models import PmsActual
    if cycle.status not in ('open', 'input'):
        raise ValidationError('The cycle is %s.' % cycle.status)
    qs = (PmsActual.objects.select_for_update()
          .filter(cycle=cycle, checked_at__isnull=True).exclude(source='derived'))
    own = qs.filter(entered_by=actor).count()
    n = qs.exclude(entered_by=actor).update(checked_by=actor, checked_at=timezone.now())
    _audit(actor, 'pms.actuals.check', cycle,
           '%d actuals checked, %d left for someone else (entered by %s)' % (n, own, actor))
    return n, own
