"""Payroll by org department, country and pay type (read-only).

Groups the month's payroll rows (services_payroll_engine.build_all_sections,
the same rows the dashboard shows) by the employee's org department
(BaseEmployee.org_department), country of work and pay type. Nothing is
recomputed or written.

Figures are each row's `net_payroll`: pay after attendance, before the
Deductions-tab entries and carryovers, and per currency (no FX conversion),
so no exchange rate is needed and no figure is converted silently.
"""
from collections import OrderedDict
from decimal import Decimal

from .services_payroll_engine import (
    SECTION_SALES_PERF, SECTION_SALES_PERF_METHOD2, build_all_sections,
)

FIXED, VARIABLE, BOTH = 'fixed', 'variable', 'both'
PAY_TYPE_LABELS = OrderedDict([(FIXED, 'Fixed salary'), (VARIABLE, 'Variable (commission)'),
                               (BOTH, 'Fixed + variable')])
UNASSIGNED = 'No org department'


def pay_type(section, row):
    """Fixed, variable or both, from what the row was actually paid on."""
    has_salary = bool(row.get('salary')) and float(row.get('salary') or 0) > 0
    has_commission = float(row.get('commission') or 0) > 0
    if section == SECTION_SALES_PERF:
        return BOTH if has_salary else VARIABLE
    return BOTH if has_commission else FIXED


def _money(d):
    return {cur: float(v) for cur, v in sorted(d.items())}


def _blank(name):
    return {'name': name, 'headcount': 0, 'net': {},
            'pay_types': OrderedDict((k, 0) for k in PAY_TYPE_LABELS),
            'countries': {}, 'people': []}


def payroll_by_department(year, month, country=None, ptype=None, sections=None):
    from attendance.models import Department
    sections = sections if sections is not None else build_all_sections(year, month)
    # Every active department appears on the chart, even with nobody in it yet.
    depts = OrderedDict((d.name, _blank(d.name))
                        for d in Department.objects.filter(is_active=True).order_by('name'))
    matrix = OrderedDict()           # country -> pay type -> headcount
    countries_seen = set()
    total = {'headcount': 0, 'net': {}}

    for section, rows in sections.items():
        if section == SECTION_SALES_PERF_METHOD2:
            continue  # same people as sales_perf, recalculated for display only
        for row in rows:
            emp = row['employee']
            c = emp.country_of_work or ''
            countries_seen.add(c)
            pt = pay_type(section, row)
            if country is not None and c != country:
                continue
            if ptype and pt != ptype:
                continue
            name = emp.org_department.name if emp.org_department_id else UNASSIGNED
            cur = row.get('currency') or getattr(emp, 'currency', 'AED') or 'AED'
            net = Decimal(str(row.get('net_payroll') or 0))

            d = depts.setdefault(name, _blank(name))
            d['headcount'] += 1
            d['net'][cur] = d['net'].get(cur, Decimal('0')) + net
            d['pay_types'][pt] += 1
            d['countries'][c] = d['countries'].get(c, 0) + 1
            d['people'].append({'name': emp.name, 'country': c, 'pay_type': pt,
                                'currency': cur, 'net': float(net),
                                'kind': row.get('employee_type', '')})
            m = matrix.setdefault(c, OrderedDict((k, 0) for k in PAY_TYPE_LABELS))
            m[pt] += 1
            total['headcount'] += 1
            total['net'][cur] = total['net'].get(cur, Decimal('0')) + net

    ordered = sorted(depts.values(), key=lambda d: (d['name'] == UNASSIGNED, d['name']))
    for d in ordered:
        d['net'] = _money(d['net'])
        d['people'].sort(key=lambda p: p['name'])
    return {
        'departments': ordered,
        'matrix': [{'country': c, 'counts': list(v.values()), 'total': sum(v.values())}
                   for c, v in sorted(matrix.items(), key=lambda kv: (kv[0] == '', kv[0]))],
        'countries': sorted(countries_seen, key=lambda c: (c == '', c)),
        'total': {'headcount': total['headcount'], 'net': _money(total['net'])},
        'unassigned': sum(d['headcount'] for d in ordered if d['name'] == UNASSIGNED),
    }
