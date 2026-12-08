from django.apps import AppConfig


class PayrollConfig(AppConfig):
    name = 'payroll'

    def ready(self):
        # Phase 13 — register DeductionEntry audit signal fallback.
        # Import inside ready() per Django convention (avoids AppRegistryNotReady).
        from . import signals  # noqa: F401
        # Registers the final-settlement applier with the approval engine.
        from . import services_settlement_approval  # noqa: F401
