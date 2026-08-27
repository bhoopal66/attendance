from django.apps import AppConfig


class AttendanceConfig(AppConfig):
    name = 'attendance'

    def ready(self):
        # Keep MonthlySummary in step with the data it summarises.
        # Imported inside ready() per Django convention (AppRegistryNotReady).
        from . import signals
        signals.register()
