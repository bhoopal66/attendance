"""What each role can do (13 Dec 2026, "Build 1 to 9" item 7).

One written list, shown on User Management, of the rules the code enforces.
Each line names where the rule lives, so the list can be checked against the
code; `attendance/tests_role_can_do.py` checks the role keys stay real.
Two rules hold for everyone: nobody signs two of a month's payroll steps,
and nobody approves, confirms or pays their own record.
"""

ROLE_CAN_DO = [
    ('super_admin', 'Super admin', 'Superuser with no section limits', [
        'Approves the payroll run after HR has checked it, which seals the figures (services_run_workflow)',
        'Own hand marks, profile changes and pay terms apply at once; approves everyone else\'s (services_mark_approval, services_pay_terms)',
        'Reopens a month, deletes records, unmarks a confirmed payment (services_payroll_rerun, views)',
        'Gives or removes super admin, roles, IT admin and the Payroll / Approvals sections (user_management)',
        'Signs the Admin step of a final settlement (services_settlement_approval)',
        'Approves commission statements after HR\'s check; payroll then uses that figure (services_commission.approve)',
        'Can also do every step below, except two steps of the same month',
    ]),
    ('accounts', 'Accounts', 'Prepares and pays', [
        'Submits the payroll run for HR\'s check, after the monthly pay-terms check',
        'Adds deductions and additions by hand (they count after HR\'s check)',
        'Raises loans and asks for loan or carried-balance waivers',
        'Records payments (Mark as Paid, Add Payment) once the month is approved',
        'Downloads the WPS salary file; posts the paid month to finance',
        'Prepares final settlements',
        'Business Rules: proposes payout rates, targets and contest rules; imports cases; calculates commission statements; posts approved awards (services_commission)',
    ]),
    ('hr_admin', 'HR Admin', 'Checks', [
        'Checks the payroll run Accounts submitted',
        'Confirms or rejects hand entries, waivers and loan activations',
        'Confirms or queries each recorded payment, then closes the month as paid',
        'First step of profile salary, job and bank-detail changes (HR Requests)',
        'HR check of a final settlement; runs PMS cycles and approves PMS targets',
        'Checks commission statements Accounts calculated (services_commission.check)',
    ]),
    ('exec_director', 'Executive Director', 'Approves people changes', [
        'Second step of profile salary, job and bank-detail changes (HR Requests)',
        'Runs PMS cycles and approves PMS targets; closes settlements',
        'Sees compliance fields its role allows (compliance_access)',
    ]),
    ('approvals_section', 'Admin with the Approvals section', 'Approves day-to-day changes', [
        'Approves hand marks, typed punch times and call figures, annual leave, bank counts and pay terms',
        'Approves changes after the 7th-of-month payroll cutoff',
        'Approves payout rates, targets, contest awards and case imports someone else made (Business Rules)',
    ]),
    ('manager', 'Manager', 'Views', [
        'Sees the compliance fields the Manager role allows; nothing in payroll by role alone',
    ]),
    ('it', 'IT', 'Manages logins', [
        'With IT admin ticked: creates and edits user accounts, but cannot grant super admin, roles or the Payroll / Approvals sections',
    ]),
]
