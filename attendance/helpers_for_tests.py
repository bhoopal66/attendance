"""Shared test helper (not a test module).

bhoopal's standing rule (13 Dec 2026): every typed change waits for a second
person, an approver's own included. Tests that used an approver's change as
direct set-up call `second_person_approves()` to stand in for that person.
"""
from django.contrib.auth.models import User

CHECKER = 'second_checker'


def checker():
    return User.objects.get_or_create(username=CHECKER, defaults={
        'is_superuser': True, 'is_staff': True})[0]


def second_person_approves():
    """Approve every pending hand mark, typed change and bank-count request."""
    from attendance import services_mark_approval as marks
    from attendance.models import AttendanceMarkRequest
    from payroll import services_submission_approval as subs
    from payroll.models import BankSubmissionChangeRequest
    checker()
    n = 0
    for req in AttendanceMarkRequest.objects.filter(status=AttendanceMarkRequest.STATUS_PENDING).order_by('pk'):
        marks.approve(req, CHECKER)
        n += 1
    for req in BankSubmissionChangeRequest.objects.filter(
            status=BankSubmissionChangeRequest.STATUS_PENDING).order_by('pk'):
        subs.approve(req, CHECKER)
        n += 1
    return n
