"""One balance account per person (13 Dec 2026, "Build 1 to 9" item 4).

What a person owes the company, and what the company owes them outside the
salary itself, read from the same adapters the final settlement uses, so the
profile and the settlement can never disagree. Each line is (code, label,
amount, note); deductions negative, money owed to the person positive.
A line whose figure can't be worked out is shown as None, never as 0.
"""
from decimal import Decimal


def account(person):
    from . import services_eos_adapters as A
    lines = [
        ('loans', 'Loan instalments not yet recovered', A.loan_outstanding(person),
         'Loans page'),
        ('recoverables', 'Recoverables not yet recovered', A.recoverable_outstanding(person),
         'Recoverables card'),
        ('deduction_entries', 'Advances and other deductions not yet recovered',
         A.deduction_entries_outstanding(person), 'Deductions tab, months not yet paid'),
        ('carryover', 'Negative pay carried forward', A.carryover_incoming(person),
         'Carried from a month whose deductions were more than the pay'),
    ]
    out = []
    total = Decimal('0')
    complete = True
    for code, label, amount, note in lines:
        if amount is None:
            complete = False
            out.append({'code': code, 'label': label, 'amount': None, 'note': note})
            continue
        signed = -abs(Decimal(amount))
        total += signed
        out.append({'code': code, 'label': label, 'amount': signed, 'note': note})
    return {'lines': out, 'total': total, 'complete': complete,
            'currency': getattr(person, 'currency', None) or 'AED'}
