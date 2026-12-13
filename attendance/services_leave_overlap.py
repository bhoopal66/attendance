"""One leave per day (13 Dec 2026, "Build 1 to 9" item 5).

A day off reaches pay by three routes: a Paid Leave mark on the in-house
calendar, a portal LeaveRequest, and annual leave from the Annual Leave page.
Each was checked only against itself, so one day could be annual leave and a
calendar paid-leave day at once, and be counted twice. `clash()` checks a
range against all three; every route asks it before leave starts to count.
"""


def _fmt(a, b):
    return f'{a:%d %b %Y}' if a == b else f'{a:%d %b} to {b:%d %b %Y}'


def clash(person, is_inhouse, start, end, ignore_leave_request=None, ignore_annual=None):
    """A sentence naming the first leave already on any day of start..end,
    or None when the days are free. Pending requests don't count: only
    leave that already counts in pay."""
    from .models import AnnualLeave, AttendanceRecord, LeaveRequest
    fk = {'employee': person} if is_inhouse else {'remote_employee': person}
    al = AnnualLeave.objects.filter(start_date__lte=end, end_date__gte=start, **fk)
    if ignore_annual is not None:
        al = al.exclude(pk=ignore_annual)
    al = al.order_by('start_date').first()
    if al:
        return f'{person.name} already has annual leave on {_fmt(al.start_date, al.end_date)}.'
    lr = LeaveRequest.objects.filter(status='approved', start_date__lte=end, end_date__gte=start, **fk)
    if ignore_leave_request is not None:
        lr = lr.exclude(pk=ignore_leave_request)
    lr = lr.order_by('start_date').first()
    if lr:
        return (f'{person.name} already has approved {lr.get_leave_type_display().lower()} '
                f'on {_fmt(lr.start_date, lr.end_date)}.')
    if is_inhouse:
        rec = (AttendanceRecord.objects.filter(employee=person, is_paid_leave=True,
                                               date__gte=start, date__lte=end)
               .order_by('date').first())
        if rec:
            return f'{person.name} already has a Paid Leave mark on the calendar on {_fmt(rec.date, rec.date)}.'
    return None
