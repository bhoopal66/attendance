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


@login_required
def check_findings(request):
    """What the checking agents found (13 Dec 2026). Everyone sees the
    findings sent to them; a super admin sees all, can run the agents now
    and can dismiss a finding with a reason."""
    from django.contrib import messages
    from django.shortcuts import get_object_or_404, redirect
    from .. import services_checks as checks
    from ..models import CheckFinding
    from .utils import can_approve, is_super_admin
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'run' and (is_super_admin(request.user) or can_approve(request.user)):
            stats = checks.run()
            messages.success(request, f"Checks run: {stats['new']} new, {stats['closed']} fixed, "
                                      f"{stats['open']} open."
                                      + (f" Failed: {', '.join(stats['failed'])}." if stats['failed'] else ''))
        elif action == 'dismiss':
            f = get_object_or_404(CheckFinding, pk=request.POST.get('id'))
            try:
                checks.dismiss(f, request.user, request.POST.get('reason'))
                messages.success(request, 'Finding dismissed.')
            except (PermissionError, ValueError) as exc:
                messages.error(request, str(exc))
        return redirect('check_findings')
    open_rows = list(checks.visible_to(request.user).order_by('check_code', '-first_seen_at'))
    closed = CheckFinding.objects.exclude(status=CheckFinding.STATUS_OPEN)
    if not is_super_admin(request.user):
        closed = closed.filter(notify_user=request.user.username)
    return render(request, 'attendance/checks.html', {
        'open_rows': open_rows, 'closed_rows': closed.order_by('-closed_at')[:20],
        'labels': checks.CHECK_LABELS,
        'can_run': is_super_admin(request.user) or can_approve(request.user),
        'can_dismiss': is_super_admin(request.user),
    })


@login_required
def held_changes(request):
    """Settings changes waiting for a second person (bhoopal, 13 Dec 2026).

    Everyone signed in sees what is waiting and the recent decisions, with the
    who/when trail; only an approver who did not ask may decide.
    """
    from django.contrib import messages
    from django.core.exceptions import ValidationError
    from django.shortcuts import get_object_or_404, redirect
    from .. import services_held_changes as held
    from ..models import HeldChange
    if request.method == 'POST':
        change = get_object_or_404(HeldChange, pk=request.POST.get('id'))
        approve = request.POST.get('action') == 'approve'
        try:
            held.decide(change, request.user, approve, request.POST.get('note', ''))
            messages.success(request, ('Approved and applied: ' if approve else 'Rejected: ') + change.summary)
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        return redirect('held_changes')
    waiting = list(held.pending())
    for c in waiting:
        c.refusal = held.refusal(c, request.user)
        c.label = held.LABELS.get(c.kind, c.kind)
    recent = list(HeldChange.objects.exclude(status=HeldChange.STATUS_PENDING).order_by('-requested_at')[:50])
    for c in recent:
        c.label = held.LABELS.get(c.kind, c.kind)
    return render(request, 'attendance/held_changes.html', {'waiting': waiting, 'recent': recent})
