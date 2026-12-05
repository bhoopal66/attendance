"""People report: headcount, attrition, diversity and org health.

Read-only. Works on a plain snapshot of each person (`Person`) so the maths is
testable without the ORM; `load_people()` is the one place that reads the
database.

Rules that matter:

* Who counts as employed on a date comes from `joining_date` / `leaving_date`,
  not from `is_active`. Someone with no joining date cannot be placed in time
  and is counted as `undated`, never assumed present. Someone marked inactive
  with no leaving date is also left out and listed under data quality.
* The same person on both rosters (shared `tcr_id`) is counted once, in-house
  wins - the same rule payroll uses.
* Exit type comes from the reason recorded by the Deactivate dialog (kept in
  the audit log). A leaver without one is "not recorded", never guessed.
* Every breakdown that could identify a person is suppressed below
  `MIN_GROUP` people: the cell shows "<5" instead of a count.
* Output holds aggregates only - no names.
"""
import calendar
import datetime
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from statistics import median

MIN_GROUP = 5

# Deactivate dialog reasons (attendance/views/employee_management.py) -> exit type.
EXIT_TYPE_BY_LABEL = {
    'Resigned': 'voluntary',
    'Ended with notice': 'involuntary',
    'Dismissed under Art. 44': 'involuntary',
    'Contract ended': 'involuntary',
    'Absence report filed with MOHRE': 'involuntary',
    'Other': 'other',
}

TENURE_BANDS = [
    (0, 3, 'Under 3 months'),
    (3, 6, '3 to 6 months'),
    (6, 12, '6 to 12 months'),
    (12, 24, '1 to 2 years'),
    (24, 60, '2 to 5 years'),
    (60, 10_000, '5 years or more'),
]
AGE_BANDS = [(0, 25, 'Under 25'), (25, 35, '25 to 34'), (35, 45, '35 to 44'),
             (45, 55, '45 to 54'), (55, 200, '55 and over')]

NOT_RECORDED = 'Not recorded'


@dataclass
class Person:
    key: str                      # 'inhouse:12' / 'remote:7'
    kind: str                     # 'Office' / 'Remote'
    joining_date: datetime.date = None
    leaving_date: datetime.date = None
    is_active: bool = True
    employment_status: str = 'active'
    org_department: str = ''
    country: str = ''
    payroll_department: str = ''
    gender: str = ''
    date_of_birth: datetime.date = None
    manager_key: str = None       # key of the in-house manager, if any
    exit_label: str = ''          # Deactivate reason label, if recorded
    extra: dict = field(default_factory=dict)


def months_between(start, end):
    """Whole months from start to end (end >= start)."""
    m = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        m -= 1
    return max(m, 0)


def employed_on(p, day):
    if not p.joining_date or p.joining_date > day:
        return False
    if p.leaving_date:
        return p.leaving_date >= day
    return p.is_active


def exit_type(p):
    if p.exit_label in EXIT_TYPE_BY_LABEL:
        return EXIT_TYPE_BY_LABEL[p.exit_label]
    if p.employment_status == 'absconded':
        return 'involuntary'
    return 'not_recorded'


def _band(value, bands):
    for lo, hi, label in bands:
        if lo <= value < hi:
            return label
    return bands[-1][2]


def _suppress(counter):
    """Counts as display strings, small groups shown as '<5'."""
    return {k: (str(v) if v >= MIN_GROUP else f'<{MIN_GROUP}') for k, v in counter.items()}


def _pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else None


def build_report(people, as_of, months=12):
    """All four reports as one dict. `people` is a list of `Person`."""
    window_start = _months_back(as_of, months)
    current = [p for p in people if employed_on(p, as_of)]
    at_start = [p for p in people if employed_on(p, window_start)]
    undated = [p for p in people if not p.joining_date]

    # ---- Headcount
    def by(attr_fn):
        return Counter(attr_fn(p) or NOT_RECORDED for p in current)

    tenure = Counter(_band(months_between(p.joining_date, as_of), TENURE_BANDS) for p in current)
    tenure_months = [months_between(p.joining_date, as_of) for p in current]
    headcount = {
        'total': len(current),
        'at_window_start': len(at_start),
        'by_kind': dict(by(lambda p: p.kind)),
        'by_org_department': dict(by(lambda p: p.org_department)),
        'by_country': dict(by(lambda p: p.country)),
        'by_payroll_department': dict(by(lambda p: p.payroll_department)),
        'by_tenure': {label: tenure.get(label, 0) for _, _, label in TENURE_BANDS},
        'median_tenure_months': median(tenure_months) if tenure_months else None,
        'undated': len(undated),
    }

    # ---- Attrition (leavers in the window)
    leavers = [p for p in people
               if p.leaving_date and window_start < p.leaving_date <= as_of and p.joining_date]
    joiners = [p for p in people if p.joining_date and window_start < p.joining_date <= as_of]
    avg_hc = (len(at_start) + len(current)) / 2.0
    types = Counter(exit_type(p) for p in leavers)
    early = [p for p in leavers if months_between(p.joining_date, p.leaving_date) < 6]
    monthly = []
    for i in range(months - 1, -1, -1):
        m_end = _months_back(as_of, i)
        m_start = _months_back(as_of, i + 1)
        monthly.append({
            'month': m_end.strftime('%b %Y'),
            'joiners': sum(1 for p in joiners if m_start < p.joining_date <= m_end),
            'leavers': sum(1 for p in leavers if m_start < p.leaving_date <= m_end),
        })
    dept_leavers = Counter(p.org_department or NOT_RECORDED for p in leavers)
    dept_avg = Counter()
    for p in at_start:
        dept_avg[p.org_department or NOT_RECORDED] += 0.5
    for p in current:
        dept_avg[p.org_department or NOT_RECORDED] += 0.5
    attrition = {
        'window_start': window_start,
        'leavers': len(leavers),
        'joiners': len(joiners),
        'average_headcount': avg_hc,
        'rate_pct': _pct(len(leavers), avg_hc),
        'voluntary': types.get('voluntary', 0),
        'involuntary': types.get('involuntary', 0),
        'other': types.get('other', 0),
        'type_not_recorded': types.get('not_recorded', 0),
        'voluntary_rate_pct': _pct(types.get('voluntary', 0), avg_hc),
        'early_leavers': len(early),
        'early_leaver_share_pct': _pct(len(early), len(leavers)),
        'by_kind': dict(Counter(p.kind for p in leavers)),
        'by_org_department': {
            d: {'leavers': n, 'rate_pct': _pct(n, dept_avg.get(d, 0))}
            for d, n in dept_leavers.items()
        },
        'monthly': monthly,
    }

    # ---- Diversity (suppressed)
    gender_names = {'M': 'Male', 'F': 'Female', 'O': 'Other'}
    gender = Counter(gender_names.get(p.gender, NOT_RECORDED) for p in current)
    ages = Counter(_band(months_between(p.date_of_birth, as_of) // 12, AGE_BANDS)
                   if p.date_of_birth else NOT_RECORDED for p in current)
    gender_by_dept = defaultdict(Counter)
    for p in current:
        gender_by_dept[p.org_department or NOT_RECORDED][gender_names.get(p.gender, NOT_RECORDED)] += 1
    diversity = {
        'gender': _suppress(gender),
        'gender_recorded_pct': _pct(sum(v for k, v in gender.items() if k != NOT_RECORDED), len(current)),
        'age': _suppress(ages),
        'gender_by_org_department': {d: _suppress(c) for d, c in gender_by_dept.items()},
        'country': _suppress(Counter(p.country or NOT_RECORDED for p in current)),
    }

    # ---- Org health
    current_keys = {p.key for p in current}
    reports = Counter(p.manager_key for p in current if p.manager_key in current_keys)
    spans = list(reports.values())
    no_manager = [p for p in current if not p.manager_key]
    dangling = [p for p in current if p.manager_key and p.manager_key not in current_keys]
    org = {
        'managers': len(spans),
        'median_span': median(spans) if spans else None,
        'max_span': max(spans) if spans else None,
        'managers_over_10': sum(1 for s in spans if s > 10),
        'managers_with_1': sum(1 for s in spans if s == 1),
        'no_manager': len(no_manager),
        'manager_not_current': len(dangling),
        'layers': _layers(current),
        'team_sizes': dict(Counter(p.org_department or NOT_RECORDED for p in current)),
    }

    # ---- Data quality
    inactive_undated = [p for p in people
                        if not p.is_active and not p.leaving_date and p.joining_date]
    quality = {
        'no_joining_date': len(undated),
        'inactive_without_leaving_date': len(inactive_undated),
        'no_org_department': sum(1 for p in current if not p.org_department),
        'no_country': sum(1 for p in current if not p.country),
        'no_gender': sum(1 for p in current if not p.gender),
        'no_date_of_birth': sum(1 for p in current if not p.date_of_birth),
        'no_manager': len(no_manager),
        'leavers_without_exit_reason': types.get('not_recorded', 0),
    }

    return {'as_of': as_of, 'months': months, 'headcount': headcount,
            'attrition': attrition, 'diversity': diversity, 'org': org,
            'quality': quality}


def _months_back(day, n):
    y, m = day.year, day.month - n
    while m <= 0:
        m += 12
        y -= 1
    return datetime.date(y, m, min(day.day, calendar.monthrange(y, m)[1]))


def _layers(current):
    """Deepest reporting chain among current staff (1 = nobody reports to anyone)."""
    by_key = {p.key: p for p in current}
    deepest = 0
    for p in current:
        depth, seen, node = 1, {p.key}, p
        while node.manager_key in by_key and node.manager_key not in seen:
            seen.add(node.manager_key)
            node = by_key[node.manager_key]
            depth += 1
        deepest = max(deepest, depth)
    return deepest


# --------------------------------------------------------------------- loading

def load_people():
    """Snapshot both rosters from the database (read-only)."""
    from attendance.models import AuditLog, Employee, RemoteEmployee

    exit_labels = {}
    notes = (AuditLog.objects
             .filter(action=AuditLog.ACTION_TRANSITION, note__startswith='Deactivated: ')
             .order_by('timestamp')
             .values_list('model_name', 'object_id', 'note'))
    for model_name, object_id, note in notes:
        label = note[len('Deactivated: '):].split(' - ')[0].strip()
        exit_labels[(model_name.lower(), str(object_id))] = label  # latest wins

    people = []
    inhouse_tcr = set()
    for e in Employee.objects.select_related('org_department'):
        if e.tcr_id:
            inhouse_tcr.add(e.tcr_id)
        people.append(_person(e, 'inhouse', 'Office', e.reporting_manager_id,
                              exit_labels.get(('employee', str(e.pk)), '')))
    for r in RemoteEmployee.objects.select_related('org_department'):
        if r.tcr_id and r.tcr_id in inhouse_tcr:
            continue
        people.append(_person(r, 'remote', 'Remote', r.reporting_manager_id,
                              exit_labels.get(('remoteemployee', str(r.pk)), '')))
    return people


def _person(emp, kind_key, kind, manager_id, exit_label):
    return Person(
        key=f'{kind_key}:{emp.pk}',
        kind=kind,
        joining_date=emp.joining_date,
        leaving_date=emp.leaving_date,
        is_active=emp.is_active,
        employment_status=emp.employment_status or 'active',
        org_department=emp.org_department.name if emp.org_department_id else '',
        country=emp.get_country_of_work_display() if emp.country_of_work else '',
        payroll_department=emp.department or '',
        gender=emp.gender or '',
        date_of_birth=emp.date_of_birth,
        manager_key=f'inhouse:{manager_id}' if manager_id else None,
        exit_label=exit_label,
    )


# --------------------------------------------------------------------- output

def _table(title, mapping, total=None, order=None):
    keys = order or sorted(mapping, key=lambda k: (k == NOT_RECORDED, str(k)))
    lines = [f'| {title} | People |' + (' Share |' if total else ''),
             '|---|---|' + ('---|' if total else '')]
    for k in keys:
        v = mapping.get(k, 0)
        row = f'| {k} | {v} |'
        if total:
            row += f' {_pct(v, total)}% |' if isinstance(v, int) else ' - |'
        lines.append(row)
    return '\n'.join(lines)


def to_markdown(r):
    h, a, d, o, q = r['headcount'], r['attrition'], r['diversity'], r['org'], r['quality']
    fmt = lambda v, suf='': '-' if v is None else f'{v}{suf}'
    out = [
        f'# People report, as of {r["as_of"]:%d %b %Y}',
        '',
        'Aggregates only. Groups under 5 people show as "<5". '
        f'Attrition covers the {r["months"]} months from {a["window_start"]:%d %b %Y}.',
        '',
        '## Key metrics',
        '',
        '| Metric | Value |', '|---|---|',
        f'| Headcount | {h["total"]} (was {h["at_window_start"]} at window start) |',
        f'| Joiners / leavers | {a["joiners"]} / {a["leavers"]} |',
        f'| Attrition rate | {fmt(a["rate_pct"], "%")} (voluntary {fmt(a["voluntary_rate_pct"], "%")}) |',
        f'| Leavers within 6 months of joining | {a["early_leavers"]} ({fmt(a["early_leaver_share_pct"], "%")} of leavers) |',
        f'| Median tenure | {fmt(h["median_tenure_months"], " months")} |',
        f'| Managers / median span / widest span | {o["managers"]} / {fmt(o["median_span"])} / {fmt(o["max_span"])} |',
        f'| Reporting layers | {o["layers"]} |',
        '',
        '## Headcount',
        '',
        _table('Office or remote', h['by_kind'], h['total']), '',
        _table('Org department', h['by_org_department'], h['total']), '',
        _table('Country of work', h['by_country'], h['total']), '',
        _table('Payroll department', h['by_payroll_department'], h['total']), '',
        _table('Tenure', h['by_tenure'], h['total'], order=[b[2] for b in TENURE_BANDS]), '',
        '## Attrition',
        '',
        '| Exit type | Leavers |', '|---|---|',
        f'| Voluntary (resigned) | {a["voluntary"]} |',
        f'| Involuntary | {a["involuntary"]} |',
        f'| Other | {a["other"]} |',
        f'| Not recorded | {a["type_not_recorded"]} |',
        '',
        '| Org department | Leavers | Rate |', '|---|---|---|',
    ]
    for dept, v in sorted(a['by_org_department'].items()):
        out.append(f'| {dept} | {v["leavers"]} | {fmt(v["rate_pct"], "%")} |')
    if not a['by_org_department']:
        out.append('| No leavers | 0 | - |')
    out += ['', '| Month | Joiners | Leavers |', '|---|---|---|']
    out += [f'| {m["month"]} | {m["joiners"]} | {m["leavers"]} |' for m in a['monthly']]
    out += [
        '', '## Diversity', '',
        f'Gender is recorded for {fmt(d["gender_recorded_pct"], "%")} of current staff.', '',
        _table('Gender', d['gender']), '',
        _table('Age', d['age'], order=[b[2] for b in AGE_BANDS] + [NOT_RECORDED]), '',
        '## Org health', '',
        '| Measure | Value |', '|---|---|',
        f'| Managers with more than 10 direct reports | {o["managers_over_10"]} |',
        f'| Managers with only 1 direct report | {o["managers_with_1"]} |',
        f'| Staff with no reporting manager | {o["no_manager"]} |',
        f'| Staff whose manager has left | {o["manager_not_current"]} |',
        '', '## Data quality', '',
        '| Gap | People |', '|---|---|',
        f'| No joining date (left out of every count) | {q["no_joining_date"]} |',
        f'| Inactive but no leaving date (left out) | {q["inactive_without_leaving_date"]} |',
        f'| Current staff with no org department | {q["no_org_department"]} |',
        f'| Current staff with no country of work | {q["no_country"]} |',
        f'| Current staff with no gender | {q["no_gender"]} |',
        f'| Current staff with no date of birth | {q["no_date_of_birth"]} |',
        f'| Leavers with no exit reason | {q["leavers_without_exit_reason"]} |',
    ]
    return '\n'.join(out) + '\n'
