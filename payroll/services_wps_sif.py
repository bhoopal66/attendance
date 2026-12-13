"""WPS Salary Information File (SIF) from the sealed figures (bhoopal, 13 Dec 2026).

The SIF is the file the employer's bank (or exchange house) sends to the UAE
Wages Protection System. It is built only from `PayrollRun.sealed_figures`,
the final salaries stored when a super admin approved the month, so the
amount sent to WPS can't drift from what was approved.

Layout (UAE WPS standard, as published by the banks, e.g. Mashreq's "WPS File
Format" and DIB's "WPS File Format Reference Guide"): comma-separated, one EDR
line per employee and one SCR control line at the end; file name
<employer id><YYMMDD><HHMMSS>.SIF.

  EDR, employee MOHRE person ID (14), agent routing code (9), account/IBAN,
       pay start, pay end (YYYY-MM-DD), days in period, fixed income,
       variable income (AED, 2 decimals), days on unpaid leave
  SCR, employer establishment ID (13), employer bank routing code (9),
       creation date (YYYY-MM-DD), creation time (HHMM), salary month (MMYYYY),
       EDR count, total salary, AED, employer reference

Who is in it: in-house employees paid in AED. Staff on Taamul's own visa go
in Taamul's file (one per establishment). Staff whose visa is held by a
manpower provider go in a separate file per provider (bhoopal, 13 Dec 2026:
"separate file per provider"), under that provider's establishment ID and
the routing code of the bank that sends it, from the server .env
(WPS_JUMBO_EMPLOYER_ID / WPS_JUMBO_BANK_ROUTING, WPS_ONTIME_...) or the
employee's own establishment number. Taamul's IDs are never used for a
provider's file. Remote staff are offshore contractors and are never in a
WPS file. Fixed income is the
contract salary capped at the sealed figure; anything above it (incentives,
additions) is variable. Unpaid-leave days are reported as 0: the sealed
figure already has every absence deducted.

Nothing is guessed: a missing employer ID, employer routing code, person ID,
routing code or account is listed as a problem and the file is refused until
it is fixed.
"""
import re
from collections import OrderedDict
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.utils import timezone

PROVIDER_VISAS = {'Jumbo', 'OnTime'}
SEALED_STATES = ('approved', 'locked', 'paid', 'posted')


def _money(v):
    return Decimal(str(v)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _digits(v):
    return re.sub(r'\s+', '', str(v or ''))


def employer_routing_code():
    return _digits(getattr(settings, 'WPS_EMPLOYER_BANK_ROUTING', ''))


TAAMUL = 'Taamul'


def _provider_setting(provider, what):
    return _digits(getattr(settings, f'WPS_{provider.upper()}_{what}', ''))


def establishment_for(emp):
    if emp.visa_provider in PROVIDER_VISAS:
        return _digits(emp.establishment_number) or _provider_setting(emp.visa_provider, 'EMPLOYER_ID')
    return _digits(emp.establishment_number
                   or (emp.company.establishment_number if emp.company_id else '')
                   or getattr(settings, 'WPS_EMPLOYER_ID', ''))


def group_for(emp):
    """Whose WPS file the person goes in: Taamul's, or their visa provider's."""
    return emp.visa_provider if emp.visa_provider in PROVIDER_VISAS else TAAMUL


def routing_for(group):
    return employer_routing_code() if group == TAAMUL else _provider_setting(group, 'BANK_ROUTING')


def file_key(group, est):
    return est if group == TAAMUL else f'{group}-{est}'


def build(run, now=None):
    """{'files': {key: {...}}, 'problems': [...], 'blocked_groups': set,
    'left_out': [...], 'errors': [...]} for one sealed month. The key is the
    establishment ID for Taamul's files, '<provider>-<establishment>' for a
    provider's. A problem blocks only the files of its group. Writes nothing."""
    from attendance.models import Employee
    from attendance.services_salary_cycle import get_employee_pay_period

    now = now or timezone.localtime()
    errors, problems, left_out = [], [], []
    blocked = set()
    if run is None or run.status not in SEALED_STATES:
        errors.append('The month must be approved before a WPS file can be made.')
    elif not run.sealed_figures:
        errors.append('This month was approved before figures were sealed, so there is nothing '
                      'approved to pay from. Reopen and approve it again.')
    bank_rc = employer_routing_code()
    if not re.fullmatch(r'\d{9}', bank_rc):
        errors.append('The employer bank routing code (9 digits) is not set. Add '
                      'WPS_EMPLOYER_BANK_ROUTING=... to the server .env.')
    files = OrderedDict()
    if errors:
        return {'files': files, 'problems': problems, 'left_out': left_out, 'errors': errors,
                'blocked_groups': blocked}

    ids = {int(k.split(':')[1]): v for k, v in run.sealed_figures.items() if k.startswith('inhouse:')}
    remote = sum(1 for k in run.sealed_figures if k.startswith('remote:'))
    if remote:
        left_out.append(f'{remote} remote staff (offshore contractors, not on WPS)')
    for emp in Employee.objects.filter(pk__in=ids).select_related('company').order_by('name'):
        amount = _money(ids[emp.pk])
        if (emp.currency or 'AED') != 'AED':
            left_out.append(f'{emp.name}: paid in {emp.currency}')
            continue
        if amount <= 0:
            left_out.append(f'{emp.name}: nothing to pay ({amount})')
            continue
        group = group_for(emp)
        est = establishment_for(emp)
        person = _digits(emp.mohre_person_number)
        routing = _digits(emp.bank_routing_code)
        account = _digits(emp.bank_account_number)
        missing = []
        if not re.fullmatch(r'\d{13}', est):
            missing.append('establishment ID (13 digits)')
        if not re.fullmatch(r'\d{14}', person):
            missing.append('MOHRE person ID (14 digits)')
        if not re.fullmatch(r'\d{9}', routing):
            missing.append('bank routing code (9 digits)')
        if not account or len(account) > 23:
            missing.append('account / IBAN (up to 23 characters)')
        if missing:
            where = '' if group == TAAMUL else f' ({group} visa file)'
            problems.append(f'{emp.name}{where}: missing or invalid ' + ', '.join(missing))
            blocked.add(group)
            continue
        start, end, days, _ = get_employee_pay_period(emp, run.year, run.month)
        contract = _money(emp.salary or 0)
        fixed = min(contract, amount) if contract > 0 else amount
        variable = amount - fixed
        f = files.setdefault(file_key(group, est), {'establishment': est, 'group': group,
                                                     'lines': [], 'total': Decimal('0.00')})
        f['lines'].append(','.join([
            'EDR', person, routing, account, start.isoformat(), end.isoformat(), str(days),
            f'{fixed:.2f}', f'{variable:.2f}', '0']))
        f['total'] += amount
    for group in sorted({f['group'] for f in files.values()} - {TAAMUL}):
        if not re.fullmatch(r'\d{9}', routing_for(group)):
            problems.append(f'The {group} visa file needs the routing code (9 digits) of the bank '
                            f'that sends it. Add WPS_{group.upper()}_BANK_ROUTING=... to the server .env.')
            blocked.add(group)
    for f in files.values():
        est = f['establishment']
        f['count'] = len(f['lines'])
        f['blocked'] = bool(errors) or f['group'] in blocked
        f['scr'] = ','.join([
            'SCR', est, routing_for(f['group']), now.date().isoformat(), now.strftime('%H%M'),
            f'{run.month:02d}{run.year}', str(f['count']), f"{f['total']:.2f}", 'AED',
            f'PAYROLL {run.year}-{run.month:02d}'])
        f['filename'] = f"{est}{now.strftime('%y%m%d%H%M%S')}.SIF"
        f['content'] = '\r\n'.join(f['lines'] + [f['scr']]) + '\r\n'
    return {'files': files, 'problems': problems, 'left_out': left_out, 'errors': errors,
            'blocked_groups': blocked}
