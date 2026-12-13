"""One inbox for every check by a second person (bhoopal, 13 Dec 2026).

Lists what is waiting for the signed-in user across all kinds of check; each
group links to the page where the decision is made. See services_inbox.
"""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from .. import services_inbox


@login_required
def approvals_inbox(request):
    groups = services_inbox.groups_for(request.user)
    return render(request, 'attendance/inbox.html', {
        'groups': groups,
        'total': sum(g['count'] for g in groups),
    })
