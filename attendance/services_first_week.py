"""First-week plan for a new hire, shown on the employee profile.

Two plans, picked by employee kind (never chosen by hand, so the wrong one
can't be shown):
  * in-house  -> Plan A, Dubai office
  * remote    -> Plan B, remote sales on an independent contractor agreement
                 (bhoopal, 6 Dec 2026: remote workers are contractors, so no
                 employee leave, WPS or visa steps appear in it)

Progress lives inside `onboarding_checklist` under the key `first_week`, as
{"d1": {"by": "<username>", "on": "YYYY-MM-DD"}, ...}. A day that is not
ticked has no entry. No schema change.
"""
import datetime

STORE_KEY = 'first_week'
SHOW_FOR_DAYS = 30

PLAN_OFFICE = {
    'title': 'Plan A: Dubai office',
    'days': [
        ('d1', 'Day 1', ['Welcome, ID badge, biometric enrolment, desk and email',
                         'HR induction: who\'s who, working hours, shift times',
                         'Walk through the company policies']),
        ('d2', 'Day 2', ['How attendance is scored: late before 12:00, 3 lates = half a day off, '
                         'after 12:00 = half day, no punch = absent',
                         'Punch in and out every day']),
        ('d3', 'Day 3', ['Employee portal: log in, check the calendar, apply for leave',
                         'On-duty requests for client or bank visits',
                         'Sick and medical leave need a document']),
        ('d4', 'Day 4', ['Pay: 21st to 20th period, paid through WPS by the 1st of the next month, payslip',
                         'Sales: target, partner banks, what counts as a funded account']),
        ('d5', 'Day 5', ['Manager check-in: month-one goals and first KPIs',
                         'Policy acknowledgement; tick the induction and policy items above']),
    ],
}

PLAN_REMOTE = {
    'title': 'Plan B: Remote sales (independent contractor)',
    'days': [
        ('d1', 'Day 1', ['Welcome call, extension tested, first logged call',
                         'Key terms of the contractor agreement: scope, confidentiality, customer data']),
        ('d2', 'Day 2', ['How activity is recorded from the phone system (talk time per day)',
                         'How activity feeds payment under the agreement']),
        ('d3', 'Day 3', ['Employee portal: log in and check the calendar',
                         'How to report days not working, per the agreement (no paid leave)']),
        ('d4', 'Day 4', ['Payment terms per the agreement: rate, target, commission',
                         'Partner banks, funded accounts, who to ask about a missing submission']),
        ('d5', 'Day 5', ['Video check-in: month-one goals and targets',
                         'Confirm the week\'s talk time shows correctly on the calendar']),
    ],
}

DAY_KEYS = [d[0] for d in PLAN_OFFICE['days']]


def plan_for(is_inhouse):
    return PLAN_OFFICE if is_inhouse else PLAN_REMOTE


def progress(checklist):
    return dict((checklist or {}).get(STORE_KEY) or {})


def should_show(joining_date, checklist, today=None, force=False):
    """Shown for 30 days from joining and until every day is ticked."""
    if force:
        return True
    done = progress(checklist)
    if all(k in done for k in DAY_KEYS):
        return False
    if joining_date is None:
        return True
    today = today or datetime.date.today()
    return today <= joining_date + datetime.timedelta(days=SHOW_FOR_DAYS)


def build_rows(is_inhouse, checklist):
    done = progress(checklist)
    rows = []
    for key, label, tasks in plan_for(is_inhouse)['days']:
        tick = done.get(key)
        rows.append({'key': key, 'label': label, 'tasks': tasks,
                     'done': bool(tick), 'by': (tick or {}).get('by', ''),
                     'on': (tick or {}).get('on', '')})
    return rows


def apply_ticks(checklist, ticked_keys, actor, today=None):
    """Return a new checklist dict with first-week ticks updated.

    A day already ticked keeps its original who/when; a newly ticked day is
    stamped with `actor` and today; an unticked day is removed. Every other
    key in the checklist is kept as it was.
    """
    today = today or datetime.date.today()
    out = dict(checklist or {})
    old = progress(out)
    new = {}
    for key in DAY_KEYS:
        if key in ticked_keys:
            new[key] = old.get(key) or {'by': actor, 'on': today.isoformat()}
    out[STORE_KEY] = new
    return out
