"""Payroll by department: org chart with country and pay-type filters (read-only)."""
from django.contrib.auth.decorators import login_required, user_passes_test
from django.shortcuts import render

from attendance.models import Employee
from attendance.views.utils import MONTH_NAMES, get_selected_month_year, section_required

from .services_payroll_by_department import PAY_TYPE_LABELS, payroll_by_department


@login_required
@user_passes_test(section_required('payroll'), login_url='/report/')
def payroll_by_department_view(request):
    month, year = get_selected_month_year(request)
    country_names = dict(Employee.COUNTRY_CHOICES)
    # None = all countries; '' = people whose country is not recorded yet.
    country = request.GET.get('country', '__all')
    if country == '__all' or (country and country not in country_names):
        country = None
    ptype = request.GET.get('pay_type') or None
    if ptype not in PAY_TYPE_LABELS:
        ptype = None

    data = payroll_by_department(year, month, country=country, ptype=ptype)
    label = lambda c: country_names.get(c, 'Not recorded') if c else 'Not recorded'
    for d in data['departments']:
        d['country_list'] = sorted(((label(c), n) for c, n in d['countries'].items()))
        d['pay_type_list'] = [(PAY_TYPE_LABELS[k], n) for k, n in d['pay_types'].items() if n]
        for p in d['people']:
            p['country_label'] = label(p['country'])
            p['pay_type_label'] = PAY_TYPE_LABELS[p['pay_type']]
    for m in data['matrix']:
        m['label'] = label(m['country'])

    return render(request, 'payroll/payroll_by_department.html', {
        'data': data, 'year': year, 'month': month,
        'month_name': MONTH_NAMES[month],
        'months': [(i, MONTH_NAMES[i]) for i in range(1, 13)],
        'country': country, 'pay_type': ptype,
        'country_options': [(c, label(c)) for c in data['countries']],
        'pay_type_options': list(PAY_TYPE_LABELS.items()),
        'pay_type_headers': list(PAY_TYPE_LABELS.values()),
    })
