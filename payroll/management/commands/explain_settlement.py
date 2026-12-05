"""
Explain and verify one final settlement, line by line.

Answers three different questions, which are easy to conflate:

  1. INTERNAL CONSISTENCY — do the settlement's own stored lines add up to its
     stored totals, and do the recorded payments match the net? This is exact.
     A failure here is a real bug: the page is showing a number the lines do
     not support.

  2. FROZEN COPY — does the line table agree with `calculation`, the JSON audit
     copy written by the engine at draft time? These can legitimately diverge
     once someone adds a manual line or resolves an unevaluated one, so a
     difference is reported as information, not an error.

  3. RECOMPUTE (--recompute) — what would the engine produce if it ran today?
     This is ADVISORY ONLY. A settlement is deliberately frozen at approval,
     and today's leave balance, loans and recoverables are not the ones that
     were true then, so a difference here is expected and is not evidence of a
     mistake. It is useful for spotting a settlement drafted against data that
     has since been corrected.

Usage:
    python manage.py explain_settlement --name jayakrishnan
    python manage.py explain_settlement --id 12 --recompute
"""
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

CENT = Decimal('0.01')


def money(v):
    if v is None:
        return '        —'
    return f"{Decimal(str(v)):>12,.2f}"


def close(a, b, tol=Decimal('0.01')):
    if a is None or b is None:
        return a is None and b is None
    return abs(Decimal(str(a)) - Decimal(str(b))) <= tol


class Command(BaseCommand):
    help = ("Print a final settlement's stored lines and payments, verify its internal "
            "arithmetic, and optionally recompute it against today's data.")

    def add_arguments(self, parser):
        parser.add_argument('--name', default='',
                            help='Employee name, partial and case-insensitive')
        parser.add_argument('--id', type=int, default=None, dest='settlement_id',
                            help='Settlement primary key')
        parser.add_argument('--recompute', action='store_true',
                            help="Also re-run the engine against today's data (advisory)")

    def handle(self, *args, **opts):
        from payroll.models_eos import FinalSettlement

        qs = FinalSettlement.objects.all().order_by('id')
        if opts['settlement_id']:
            qs = qs.filter(id=opts['settlement_id'])
        elif opts['name']:
            n = opts['name']
            qs = qs.filter(Q(employee__name__icontains=n)
                           | Q(remote_employee__name__icontains=n))
        else:
            raise CommandError('Pass --name or --id.')

        rows = list(qs)
        if not rows:
            raise CommandError('No settlement matched.')
        if len(rows) > 1:
            self.stdout.write(f"{len(rows)} settlements matched — showing all.\n")
        for fs in rows:
            self._one(fs, opts['recompute'])

    # ------------------------------------------------------------------ report
    def _one(self, fs, do_recompute):
        w = self.stdout.write
        person = fs.person
        cur = fs.currency or 'AED'

        w('=' * 78)
        w(f"SETTLEMENT #{fs.id} — {getattr(person, 'name', '?')} "
          f"({'remote' if fs.is_remote else 'in-house'})")
        w('=' * 78)
        w(f"  status            {fs.status}")
        w(f"  settlement date   {fs.resignation_date}")
        w(f"  exit type         {fs.exit_type}")
        w(f"  regime            {fs.regime or '—'}  ({fs.regime_reason or 'no reason recorded'})")
        w(f"  jurisdiction      {fs.labour_jurisdiction or '—'}   visa sponsor: {fs.visa_sponsor or '—'}")
        w(f"  rule version      {fs.rule_version or '—'}")
        w(f"  currency          {cur}")
        w(f"  complete          {fs.is_complete}   (False = at least one line unevaluated)")
        w(f"  unpaid salary in  {fs.include_unpaid_salary}   unpaid days excluded: {fs.unpaid_days_excluded}")
        w(f"  prepared          {fs.prepared_by or '—'} at {fs.prepared_at}")
        w(f"  approved          {fs.approved_by or '—'} at {fs.approved_at or '—'}")
        w(f"  due by            {fs.due_by or '—'}")

        # ---------------------------------------------------------- the lines
        lines = list(fs.lines.all().order_by('sort_order', 'id'))
        w('')
        w('  LINES')
        w('  ' + '-' * 74)
        w(f"  {'code':<20}{'amount':>13}  {'status':<14}{'kind':<8}label")
        w('  ' + '-' * 74)
        earn = Decimal('0')
        ded = Decimal('0')
        unevaluated = []
        for ln in lines:
            amt = Decimal(str(ln.amount))
            if amt > 0:
                earn += amt
            elif amt < 0:
                ded += -amt
            if ln.status == 'unevaluated':
                unevaluated.append(ln)
            w(f"  {ln.code:<20}{money(amt)}  {ln.status:<14}{ln.kind:<8}{ln.label}")
            if ln.reason:
                w(f"  {'':<20}{'':>12}  ↳ {ln.reason}")
        w('  ' + '-' * 74)

        net = earn - ded
        w(f"  {'computed earnings':<20}{money(earn)}")
        w(f"  {'computed deductions':<20}{money(-ded)}")
        w(f"  {'computed net':<20}{money(net)}")

        # ------------------------------------------------- check 1: internal
        w('')
        w('  CHECK 1 — do the lines support the stored totals?  (exact; a failure is a bug)')
        problems = []
        for label, stored, calc in (
            ('total_earnings', fs.total_earnings, earn),
            ('total_deductions', fs.total_deductions, ded),
            ('net_amount', fs.net_amount, net),
        ):
            ok = close(stored, calc)
            if not ok:
                problems.append(label)
            w(f"    {'OK  ' if ok else 'FAIL'} {label:<18} stored {money(stored)}   from lines {money(calc)}")

        if unevaluated and fs.is_complete:
            problems.append('is_complete')
            w(f"    FAIL is_complete       True, but {len(unevaluated)} line(s) are unevaluated")
        elif unevaluated:
            w(f"    OK   is_complete       False, with {len(unevaluated)} unevaluated line(s): "
              f"{', '.join(l.code for l in unevaluated)}")

        # ------------------------------------------------------- the payments
        pays = list(fs.payments.all().order_by('payment_date', 'id'))
        paid = sum((Decimal(str(p.amount)) for p in pays), Decimal('0'))
        w('')
        w('  PAYMENTS')
        if not pays:
            w('    none recorded')
        else:
            for p in pays:
                w(f"    {p.payment_date}  {money(p.amount)}  {p.method:<8}"
                  f"voucher {p.voucher_number or '—':<12}by {p.paid_by or '—'}"
                  + (f"  ref {p.reference}" if p.reference else ''))
            w(f"    {'':<12}{money(paid)}  TOTAL PAID")

        # Position comes from eos_rules.payment_position, never recomputed here:
        # `max(0, paid - net)` assumes a net-positive settlement and misreports a
        # net-negative one (employee owes the company) as fully overpaid.
        from payroll.eos_rules import payment_position
        stored_net = Decimal(str(fs.net_amount))
        try:
            pos = payment_position(stored_net, tuple(p.amount for p in pays))
            outstanding, overpaid = pos.outstanding, pos.overpaid_by
        except ValueError as exc:
            outstanding = overpaid = Decimal('0')
            w(f'    (payment position unavailable: {exc})')
        w('')
        w('  CHECK 2 — payments against the settlement')
        w(f"    net        {money(stored_net)}")
        w(f"    paid       {money(paid)}")
        w(f"    outstanding{money(outstanding)}")
        if stored_net < 0:
            w(f"    This settlement is NET NEGATIVE: the employee owes {money(-stored_net)},")
            w('    and nothing is payable to them. "Outstanding" is money owed TO the')
            w('    employee, so 0.00 here is correct and does not mean the debt is settled —')
            w('    recovering it is a separate, manual step.')
        if overpaid:
            w(f"    OVERPAID   {money(overpaid)}   <-- paid exceeds the net by this much")
            w('    The engine never revises a settlement after approval, so this means either')
            w('    a payment was recorded twice / for the wrong amount, or the settlement was')
            w('    reopened and corrected DOWNWARD after the payment had already gone out.')
            if fs.approved_at and any(p.paid_at and p.paid_at < fs.approved_at for p in pays):
                w('    NOTE: at least one payment predates the current approval timestamp —')
                w('    consistent with a reopen-and-correct after paying.')

        # ------------------------------------------- check 3: frozen JSON copy
        calc_json = fs.calculation or {}
        json_lines = calc_json.get('lines') or []
        if json_lines:
            w('')
            w("  CHECK 3 — line table against `calculation`, the engine's frozen audit copy")
            w('  (differences are legitimate once a manual line is added or one is resolved)')
            by_code = {}
            for jl in json_lines:
                by_code[jl.get('code')] = jl
            seen = set()
            for ln in lines:
                seen.add(ln.code)
                jl = by_code.get(ln.code)
                if jl is None:
                    w(f"    +    {ln.code:<20}{money(ln.amount)}  in table, not in frozen copy"
                      f"{' (manual line)' if ln.kind == 'manual' else ''}")
                elif not close(ln.amount, jl.get('amount')):
                    w(f"    DIFF {ln.code:<20}table {money(ln.amount)}  frozen {money(jl.get('amount'))}")
            for code, jl in by_code.items():
                if code not in seen:
                    w(f"    -    {code:<20}{money(jl.get('amount'))}  in frozen copy, not in table")
            if calc_json.get('net') is not None:
                w(f"    frozen net {money(calc_json.get('net'))}   stored net {money(fs.net_amount)}")

            g = calc_json.get('gratuity')
            if isinstance(g, dict):
                w('')
                w('  GRATUITY WORKING (as frozen at draft time)')
                for k in ('status', 'amount', 'days', 'daily_wage', 'years', 'reason'):
                    if g.get(k) not in (None, ''):
                        w(f"    {k:<12}{g.get(k)}")

        # --------------------------------------------------- optional recompute
        if do_recompute:
            w('')
            w('  RECOMPUTE — what the engine produces from TODAY\'S data (advisory only)')
            w('  A settlement is frozen at approval on purpose. Differences below are')
            w('  expected whenever leave, loans or recoverables have moved since, and are')
            w('  NOT by themselves evidence that the settlement is wrong.')
            try:
                from payroll import services_eos as S
                fresh, _rule_row, _regime, _jur, _period, _inc = S.preview(
                    person, fs.resignation_date,
                    fs.unpaid_days_excluded, fs.include_unpaid_salary)
            except Exception as exc:
                w(f'    could not recompute: {exc.__class__.__name__}: {exc}')
                return
            fresh_by_code = {l.code: l for l in fresh.lines}
            table_by_code = {l.code: l for l in lines}
            for code in sorted(set(fresh_by_code) | set(table_by_code)):
                a = table_by_code.get(code)
                b = fresh_by_code.get(code)
                av = a.amount if a else None
                bv = b.amount if b else None
                flag = '    ' if close(av, bv) else 'DIFF'
                w(f"    {flag} {code:<20}stored {money(av)}   today {money(bv)}"
                  + (f"  [{b.status}]" if b is not None and b.status != 'computed' else ''))
            w(f"    {'':<5}{'net':<20}stored {money(fs.net_amount)}   today {money(fresh.net)}")
            if not fresh.complete:
                w(f"    today's recompute is INCOMPLETE: "
                  f"{', '.join(c for c, _r in fresh.unevaluated)}")

        # ------------------------------------------------------------ verdict
        w('')
        if problems:
            w(f"  VERDICT: the stored totals do NOT follow from the lines ({', '.join(problems)}).")
            w('  Treat the displayed figures as unreliable until this is resolved.')
        elif overpaid:
            w('  VERDICT: the settlement itself adds up correctly — earnings, deductions and')
            w('  net all follow from its lines. The problem is on the payment side: more')
            w('  money has been recorded as paid than the settlement approved.')
        elif stored_net < 0:
            w('  VERDICT: internally consistent, and net negative — nothing is payable to')
            w(f"  the employee; they owe {money(-stored_net)}. Nothing has been paid out.")
        else:
            w('  VERDICT: internally consistent. Lines support the totals, and payments do')
            w('  not exceed the net.')
        w('')
