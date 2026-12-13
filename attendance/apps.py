from django.apps import AppConfig


class AttendanceConfig(AppConfig):
    name = 'attendance'

    def ready(self):
        # Keep MonthlySummary in step with the data it summarises.
        # Imported inside ready() per Django convention (AppRegistryNotReady).
        from . import signals
        signals.register()
        # Checking agents re-check a person's month after a change (13 Dec 2026).
        from . import signals_checks
        signals_checks.register()
        # Settings held for a second person (13 Dec 2026).
        from . import services_held_people  # noqa: F401
        from . import services_held_controls  # noqa: F401
