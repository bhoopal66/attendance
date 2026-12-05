"""Payroll test entry point.

Django's default runner discovers `test*.py` inside the app, so the suites
below are picked up by `manage.py test payroll` without this file. The import
is here so that `manage.py test payroll.tests` — which people type out of
habit — runs them too rather than reporting zero tests and looking green.

    python manage.py test payroll                       # everything
    python manage.py test payroll.tests_sunday_entitlement   # just the Sunday engine
    python manage.py test payroll.tests_unsplit_basic        # gross-as-basic guards

Both suites below are `SimpleTestCase` with `databases = []` — one engine is a
pure function, the other patches its single lookup — so they need no database
and run in milliseconds. That matters more than tidiness here: the payroll
migration graph currently cannot build a test database at all (see CLAUDE.md >
Testing), so a suite that needs one cannot run, and these still do.
"""

from .tests_sunday_entitlement import *  # noqa: F401,F403
from .tests_unsplit_basic import *  # noqa: F401,F403
