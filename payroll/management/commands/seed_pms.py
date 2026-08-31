"""Seed the PMS configuration: KPI sets, bands, curve, settings.

    manage.py seed_pms            # report only
    manage.py seed_pms --apply

Writes the brief's defaults as DATA. Never touches a KPI, band or curve row
that already exists — your edits in the admin win over these defaults, always.

What it does NOT seed: people. PmsProfile rows name who is scored as what
(TC/RO/TL) and in which team — that is an organisational decision per person,
not a default, and it is entered through the admin or a later import screen.
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

KPIS = {
    'TC': [
        (1, 'Connected calls', 'count', 'activity', '0.15'),
        (2, 'Qualified leads', 'count', 'output', '0.25'),
        (3, 'Appointments handed to RO', 'count', 'output', '0.20'),
        (4, 'Lead-to-appointment conversion', 'percent', 'efficiency', '0.10'),
        (5, 'Call quality audit', 'percent', 'quality', '0.10'),
        (6, 'CRM hygiene', 'percent', 'discipline', '0.10'),
        (7, 'Schedule adherence', 'percent', 'discipline', '0.10'),
    ],
    'RO': [
        (1, 'Files logged with banks', 'count', 'output', '0.20'),
        (2, 'Approvals', 'count', 'output', '0.15'),
        (3, 'Disbursals / accounts activated (AED)', 'aed', 'revenue', '0.25'),
        (4, 'Revenue earned (AED)', 'aed', 'revenue', '0.15'),
        (5, 'Lead-to-disbursal conversion', 'percent', 'efficiency', '0.10'),
        (6, 'First-time-right file quality', 'percent', 'quality', '0.10'),
        (7, 'CRM & TAT discipline', 'percent', 'discipline', '0.05'),
    ],
    'TL': [
        # 4th element '' = entered by the TL's manager; a named derived_metric
        # = computed by the engine at freeze from this cycle's own data.
        # Only the two UNAMBIGUOUS ones are derived. Team disbursal/revenue vs
        # target look derivable too, but 'the team's target' is a business
        # definition (sum of member targets? a number set top-down?) that
        # nobody has made yet — deriving it would be deciding it.
        (1, 'Team disbursal vs target', 'percent', 'revenue', '0.25', ''),
        (2, 'Team revenue vs target', 'percent', 'revenue', '0.10', ''),
        (3, 'Share of team at >=80% score', 'percent', 'people', '0.15', 'team_share_ge_80'),
        (4, 'Team funnel conversion', 'percent', 'efficiency', '0.10', ''),
        (5, 'Coaching 1:1s completed', 'count', 'people', '0.10', 'one_on_ones_held'),
        (6, 'Attrition control', 'percent', 'people', '0.10', ''),
        (7, 'Compliance & reporting discipline', 'percent', 'compliance', '0.20', ''),
    ],
}

BANDS = [('1.20', 5, 'Outstanding'), ('1.00', 4, 'Exceeds'),
         ('0.80', 3, 'Meets'), ('0.60', 2, 'Needs Improvement'),
         ('0.00', 1, 'Unsatisfactory')]

CURVE = [(5, '10.00'), (4, '20.00'), (3, '50.00'), (2, '15.00'), (1, '5.00')]


class Command(BaseCommand):
    help = 'Seed PMS KPI sets, rating bands, calibration curve and settings.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **opts):
        from payroll.models import (PmsCalibrationTarget, PmsKpi, PmsRatingBand,
                                    PmsSettings)
        from payroll.services_pms import validate_weights

        w = self.stdout.write
        apply_it = opts['apply']

        plan = {'kpis': [], 'bands': [], 'curve': []}
        for role, rows in KPIS.items():
            existing = PmsKpi.objects.filter(role_code=role).count()
            if existing:
                w(f'  {role}: {existing} KPIs already configured — left alone')
            else:
                plan['kpis'].append(role)
        for min_score, rating, desc in BANDS:
            if not PmsRatingBand.objects.filter(rating=rating).exists():
                plan['bands'].append((min_score, rating, desc))
        for rating, pct in CURVE:
            if not PmsCalibrationTarget.objects.filter(rating=rating).exists():
                plan['curve'].append((rating, pct))

        w('')
        w('TO CREATE')
        w('-' * 60)
        for role in plan['kpis']:
            derived = sum(1 for x in KPIS[role] if len(x) > 5 and x[5])
            w(f'  {role} KPI set — 7 KPIs, weights: '
              + ' + '.join(x[4] for x in KPIS[role])
              + ' = ' + str(sum(Decimal(x[4]) for x in KPIS[role]))
              + (f'   ({derived} derived by the engine)' if derived else ''))
        for ms, r, d in plan['bands']:
            w(f'  band  >= {ms} -> {r} {d}')
        for r, pct in plan['curve']:
            w(f'  curve rating {r}: {pct}%')
        if not any(plan.values()):
            w('  nothing — everything is already configured')
        w('')
        w('  settings: cap 1.50 · stretch 1.10 · grace off (created if absent)')

        if not apply_it:
            w('')
            w(self.style.WARNING('DRY RUN — nothing was written.'))
            return

        with transaction.atomic():
            for role in plan['kpis']:
                for row in KPIS[role]:
                    seq, label, unit, cat, weight = row[:5]
                    derived = row[5] if len(row) > 5 else ''
                    PmsKpi.objects.create(role_code=role, seq=seq, label=label,
                                          unit=unit, category=cat,
                                          weight=Decimal(weight),
                                          derived_metric=derived)
            for ms, r, d in plan['bands']:
                PmsRatingBand.objects.create(min_score=Decimal(ms), rating=r, descriptor=d)
            for r, pct in plan['curve']:
                PmsCalibrationTarget.objects.create(rating=r, target_pct=Decimal(pct))
            PmsSettings.get()

        for role in KPIS:
            if PmsKpi.objects.filter(role_code=role).exists():
                validate_weights(role)
        w(self.style.SUCCESS('SEEDED — and every configured role passes weight validation.'))
