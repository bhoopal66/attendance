"""Settlement workflow: Accounts prepares, HR checks, Admin approves (bhoopal, 7 Dec 2026).

Built on the app's approval engine (attendance.services_approvals) rather than a
second one. Pressing Approve on a draft settlement now *submits* it; each step's
approver decides on the settlement page; only when the last step approves does
the registered applier call services_eos.approve(), which is unchanged.

Who prepares (start, add/resolve lines, send, withdraw, cancel): a user with
the Accounts role, or a super admin.
Who may decide a step: a user whose UserProfile.role matches the step's role,
except the special role "super_admin", which means an unrestricted superuser
(views.utils.is_super_admin). Default chain: hr_admin ("HR check"), then
super_admin ("Admin"); editable in Django admin as ApprovalChain
"final_settlement". The preparer cannot decide any step, and one person cannot
decide two steps, so it is always three different people.

While a request is pending the settlement's figures are frozen: adding or
resolving lines is refused until the request is withdrawn, and the applier
re-checks that the net still matches what the approvers saw.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from attendance import services_approvals as AP

from . import services_eos as S

REQUEST_TYPE = "final_settlement"

SUPER_ADMIN = "super_admin"
DEFAULT_CHAIN = [(1, "hr_admin", "HR check"), (2, SUPER_ADMIN, "Admin")]


class ApprovalError(S.SettlementError):
    pass


def _requests(fs):
    from attendance.models import ApprovalRequest
    return ApprovalRequest.objects.filter(request_type=REQUEST_TYPE,
                                          payload__settlement_id=fs.pk)


def pending_request(fs):
    from attendance.models import ApprovalRequest
    return _requests(fs).filter(status=ApprovalRequest.STATUS_PENDING).first()


def latest_request(fs):
    return _requests(fs).order_by("-submitted_at", "-pk").first()


def user_role(user):
    p = getattr(user, "profile", None)
    return (getattr(p, "role", "") or "") if p is not None else ""


def can_prepare(user):
    from attendance.views.utils import is_super_admin
    return user_role(user) == "accounts" or is_super_admin(user)


def require_preparer(user):
    if not can_prepare(user):
        raise ApprovalError("Only Accounts (or a super admin) prepares settlements.")


def can_decide_step(user, step):
    if step is None:
        return False
    if step.role_required == SUPER_ADMIN:
        from attendance.views.utils import is_super_admin
        return is_super_admin(user)
    return user_role(user) == step.role_required


def check_approvable(fs):
    """The same refusals services_eos.approve makes, asked before submitting so a
    request never collects sign-offs for a settlement that cannot be approved."""
    if fs.status != "draft":
        raise ApprovalError(f"Only a draft can be sent for approval (status: {fs.status}).")
    if not fs.is_complete:
        pending = [l.label or l.code for l in fs.lines.filter(status="unevaluated")]
        raise ApprovalError(f"Fill in the missing amounts first: {', '.join(pending)}.")
    from .eos_rules import UNEVALUATED
    if fs.regime == UNEVALUATED:
        raise ApprovalError(f"Cannot approve: {fs.regime_reason}")


def ensure_chain():
    """Create the default HR -> Director chain if none exists. Never edits one
    that does, so a chain changed in admin is kept."""
    from attendance.models import ApprovalChain, ApprovalChainStep
    if AP.chain_for(REQUEST_TYPE) is not None:
        return
    chain = ApprovalChain.objects.create(request_type=REQUEST_TYPE,
                                         description="Final settlement (end of service)")
    for seq, role, label in DEFAULT_CHAIN:
        ApprovalChainStep.objects.create(chain=chain, sequence=seq, role_required=role, label=label)


@transaction.atomic
def submit(fs, actor):
    check_approvable(fs)
    if pending_request(fs) is not None:
        raise ApprovalError("This settlement is already waiting for approval.")
    ensure_chain()
    try:
        req = AP.submit(REQUEST_TYPE, fs.person,
                        {"settlement_id": fs.pk, "net_amount": str(fs.net_amount),
                         "currency": fs.currency},
                        actor=str(actor),
                        summary=f"Final settlement #{fs.pk}: {fs.currency} {fs.net_amount:,.2f}")
    except ValidationError as e:
        raise ApprovalError(" ".join(e.messages))
    S.A.audit(actor, "update", fs, changes={"approval_request": req.pk},
              note="Sent for approval (HR check, then Admin)")
    return req


@transaction.atomic
def decide(fs, user, approved, comments=""):
    from attendance.models import ApprovalStep
    req = pending_request(fs)
    if req is None:
        raise ApprovalError("Nothing is waiting for approval on this settlement.")
    step = req.pending_step
    if not can_decide_step(user, step):
        raise ApprovalError(f"This step is waiting for {step.label or step.role_required}. "
                            "Your user does not have that role.")
    name = user.get_username()
    if name == req.submitted_by:
        raise ApprovalError("You prepared this settlement. A different person must check and approve it.")
    if req.steps.filter(decided_by=name).exclude(decision=ApprovalStep.DECISION_PENDING).exists():
        raise ApprovalError("You already approved an earlier step. A different person must approve this one.")
    if not approved and not (comments or "").strip():
        raise ApprovalError("Give a reason for rejecting.")
    try:
        AP.decide(req, name, approved, comments=comments)
    except ValidationError as e:
        raise ApprovalError(" ".join(e.messages))
    req.refresh_from_db()
    S.A.audit(name, "update", fs, changes={"approval_step": step.label or step.role_required,
                                           "decision": "approved" if approved else "rejected"},
              note=comments or "")
    if req.apply_error:
        raise ApprovalError(f"Approved, but the settlement could not be approved: {req.apply_error}")
    return req


@transaction.atomic
def withdraw(fs, actor, reason=""):
    req = pending_request(fs)
    if req is None:
        raise ApprovalError("Nothing is waiting for approval on this settlement.")
    AP.cancel(req, actor=str(actor), reason=reason or "withdrawn")
    S.A.audit(actor, "update", fs, changes={"approval_request": req.pk}, note="Approval request withdrawn")
    return req


def guard_editable(fs):
    """Called before any line change: figures under approval must not move."""
    if pending_request(fs) is not None:
        raise ApprovalError("This settlement is waiting for approval. Withdraw the request "
                            "before changing it, then send it again.")


@AP.register_applier(REQUEST_TYPE)
def _apply(request, actor=""):
    from .models_eos import FinalSettlement
    fs = FinalSettlement.objects.get(pk=request.payload["settlement_id"])
    if Decimal(request.payload["net_amount"]) != fs.net_amount:
        raise ApprovalError("The net amount changed after it was sent for approval.")
    S.approve(fs, actor)
