"""
Seed the statutory gratuity rule version. Report-first: prints what it would
create and writes nothing without --apply. Idempotent — a second run reports
"already present".

    python manage.py seed_gratuity_rule
    python manage.py seed_gratuity_rule --apply
"""
from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand

from payroll.models_eos import GratuityRuleVersion, GratuityRuleTier

NAME = "UAE Labour Law 2021 — Art. 51 gratuity"
LEGAL = "Federal Decree-Law No. 33 of 2021, Art. 51 (21/30 days on basic wage, pro-rata, 2-year cap); Art. 29 (leave encashment on basic); Art. 53 (14-day payment); Cabinet Resolution No. 1 of 2022"
TIERS = [(Decimal("0"), Decimal("5"), Decimal("21")), (Decimal("5"), None, Decimal("30"))]


class Command(BaseCommand):
    help = "Seed the statutory gratuity rule version (D13: mohre + own_visa)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **opts):
        existing = GratuityRuleVersion.objects.filter(name=NAME).first()
        if existing:
            self.stdout.write(f"already present: #{existing.pk} active={existing.is_active} "
                              f"tiers={[str(t) for t in existing.tiers.all()]}")
            return
        self.stdout.write("would create:")
        self.stdout.write(f"  {NAME}")
        self.stdout.write(f"  legal_reference: {LEGAL}")
        self.stdout.write("  effective_from 2022-02-02, jurisdictions ['mohre','own_visa'], cap 2 yrs, min 12 months, /30 daily, /365 yearly")
        for lo, hi, d in TIERS:
            self.stdout.write(f"  tier {lo}–{hi if hi is not None else 'open'} yrs: {d} days/yr")
        if not opts["apply"]:
            self.stdout.write(self.style.WARNING("dry run — re-run with --apply"))
            return
        row = GratuityRuleVersion(name=NAME, legal_reference=LEGAL, effective_from=date(2022, 2, 2),
                                  jurisdictions=["mohre", "own_visa"], is_active=True, created_by="seed")
        row.full_clean()
        row.save()
        for lo, hi, d in TIERS:
            GratuityRuleTier.objects.create(rule=row, from_years=lo, to_years=hi, days_per_year=d)
        row.to_rule()   # validates tier contiguity via eos_rules
        self.stdout.write(self.style.SUCCESS(f"created #{row.pk}"))
