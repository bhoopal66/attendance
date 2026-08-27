"""Django-admin registration for the statutory gratuity rule (D13–D20).
Tiers are edited inline on the rule version. Settlements themselves are NOT
registered here on purpose — they must go through the audited workflow views."""
from django.contrib import admin

from .models_eos import GratuityRuleVersion, GratuityRuleTier


class GratuityRuleTierInline(admin.TabularInline):
    model = GratuityRuleTier
    extra = 0
    fields = ("from_years", "to_years", "days_per_year")


@admin.register(GratuityRuleVersion)
class GratuityRuleVersionAdmin(admin.ModelAdmin):
    list_display = ("name", "effective_from", "effective_to", "is_active", "cap_years",
                    "min_service_months", "daily_divisor", "year_divisor")
    list_filter = ("is_active",)
    search_fields = ("name", "legal_reference")
    inlines = [GratuityRuleTierInline]
    readonly_fields = ("created_by",)
