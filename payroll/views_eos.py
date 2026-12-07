"""
Final settlement views. Section gate follows the standing rule:
    @user_passes_test(section_required('payroll'), login_url='/report/')
Wire into payroll/urls.py AND base.html in the same deploy.
"""
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from attendance.models import Employee, RemoteEmployee
from attendance.views.utils import section_required

from . import services_eos as S
from . import services_eos_absence as ABS
from . import services_settlement_approval as SA
from .models_eos import FinalSettlement, SettlementPayment, EXIT_TYPES, SETTLEMENT_PAYMENT_METHODS

_gate = user_passes_test(section_required("payroll"), login_url="/report/")


def is_hr(user):
    """D22: HR closes. UserProfile.role hr_admin or exec_director (verified 27 Aug)."""
    p = getattr(user, "profile", None)
    return bool(user.is_authenticated and user.is_superuser and p is not None
                and p.role in ("hr_admin", "exec_director"))


def is_admin(user):
    """D22: admin re-opens. UserProfile.is_it_admin — the system's admin flag."""
    p = getattr(user, "profile", None)
    return bool(user.is_authenticated and user.is_superuser and p is not None and p.is_it_admin)


_hr_gate = user_passes_test(is_hr, login_url="/report/")
_admin_gate = user_passes_test(is_admin, login_url="/report/")


def _person(kind, pk):
    model = RemoteEmployee if kind == "remote" else Employee
    return get_object_or_404(model, pk=pk)


def _parse_date(s):
    try:
        return date.fromisoformat((s or "").strip())
    except ValueError:
        return None


def _parse_money(s):
    try:
        return Decimal(str(s).replace(",", "").strip())
    except (InvalidOperation, AttributeError):
        return None


# ---------------------------------------------------------------- register

@login_required
@_gate
def settlement_register(request):
    status = request.GET.get("status") or None
    year = request.GET.get("year") or None
    etype = request.GET.get("type") or None
    overdue = request.GET.get("overdue")
    rows = S.register(status=status, year=int(year) if year and year.isdigit() else None,
                      employee_type=etype, overdue_days=int(overdue) if overdue and overdue.isdigit() else None)
    if request.GET.get("format") == "csv":
        import csv
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="final_settlement_register.csv"'
        w = csv.writer(resp)
        w.writerow(["ID", "Employee", "TCR", "Type", "Resignation/Settlement date", "Approved at", "Status",
                    "Net", "Paid", "Outstanding", "Last payment", "Days to last payment", "Days open",
                    "Vouchers", "Window closes", "Overpaid by"])
        for r in rows:
            w.writerow([r["settlement"].pk, r["person"], getattr(r["person"], "tcr_id", ""),
                        "Remote" if r["is_remote"] else "In-house", r["resignation_date"],
                        r["approved_at"].strftime("%Y-%m-%d %H:%M") if r["approved_at"] else "",
                        r["status"], r["net"], r["paid"], r["outstanding"], r["last_payment_date"] or "",
                        r["days_to_last_payment"] if r["days_to_last_payment"] is not None else "",
                        r["days_open"] if r["days_open"] is not None else "",
                        " ".join(v for v in r["vouchers"] if v), r["window_closes"], r["overpaid_by"]])
        return resp
    years = sorted({fs.resignation_date.year for fs in FinalSettlement.objects.only("resignation_date")}, reverse=True)
    return render(request, "payroll/settlement_register.html",
                  {"rows": rows, "status": status, "year": year, "etype": etype, "years": years,
                   "statuses": FinalSettlement._meta.get_field("status").choices})


# ---------------------------------------------------------------- create

def ABS_BASIC(person, on_date):
    """Contract basic effective on `on_date`, or None. Same source the
    settlement itself uses, so the form cannot promise what the calculation
    will not deliver."""
    from . import services_eos_adapters as _A
    return _A.basic_wage(person, on_date)


def _profile_url(person, kind):
    """Where to go and fill the contract basic in."""
    from django.urls import reverse, NoReverseMatch
    try:
        if kind == "remote":
            return reverse("remote_employee_profile", args=[person.extension_id])
        return reverse("employee_profile", args=[person.person_id])
    except (NoReverseMatch, AttributeError):
        return None


@login_required
@_gate
def settlement_new(request, kind, pk):
    person = _person(kind, pk)
    default_date = person.leaving_date or date.today()
    ctx = {"person": person, "kind": kind, "exit_types": EXIT_TYPES,
           "default_date": default_date}
    # Art. 51(4) days are derived from attendance rather than typed from memory
    # (services_eos_absence). Computed on GET too, so the form opens showing the
    # figure and the window it could not reach, instead of an empty box.
    ctx["absence"] = ABS.unpaid_absence(person, kind, default_date)
    # The contract basic drives gratuity and encashment and is required before
    # approval. Surfaced here, on the page where the settlement is started,
    # rather than left to be discovered as an "unevaluated" line further in.
    ctx["contract_basic"] = ABS_BASIC(person, default_date)
    ctx["profile_url"] = _profile_url(person, kind)
    if request.method == "POST":
        rdate = _parse_date(request.POST.get("resignation_date"))
        if rdate is None:
            messages.error(request, "Resignation date is required.")
            return render(request, "payroll/settlement_form.html", ctx)
        # `unpaid_days_before` covers only the stretch that predates the
        # attendance data; everything inside it is counted. Adding the two is
        # what reaches the total, so a preparer can never be asked to re-key
        # days the system already knows about.
        try:
            manual = max(0, int(request.POST.get("unpaid_days_before") or 0))
        except ValueError:
            manual = 0
        absence = ABS.unpaid_absence(person, kind, rdate, manual_days=manual)
        ctx["absence"] = absence
        unpaid = absence.total_days
        inc = request.POST.get("include_unpaid_salary")
        inc = None if inc in (None, "", "auto") else inc == "yes"
        action = request.POST.get("action", "preview")
        if action == "preview":
            calc, rule_row, regime, jur, period, inc_eff = S.preview(person, rdate, unpaid, inc)
            ctx.update(preview=calc, rule_row=rule_row, regime=regime, jurisdiction=jur, period=period,
                       include_unpaid_salary=inc_eff, resignation_date=rdate, unpaid_days=unpaid,
                       exit_type=request.POST.get("exit_type", "resignation"))
            return render(request, "payroll/settlement_form.html", ctx)
        try:
            SA.require_preparer(request.user)
            fs = S.create_settlement(person, rdate, request.user.get_username(),
                                     exit_type=request.POST.get("exit_type", "resignation"),
                                     unpaid_days=unpaid, include_unpaid_salary=inc,
                                     notes=request.POST.get("notes", ""))
        except Exception as e:  # ValidationError from clean(): open settlement exists, date before joining
            messages.error(request, f"Could not create settlement: {getattr(e, 'message', None) or e}")
            return render(request, "payroll/settlement_form.html", ctx)
        messages.success(request, f"Settlement #{fs.pk} drafted as of {fs.resignation_date}.")
        return redirect("settlement_detail", pk=fs.pk)
    return render(request, "payroll/settlement_form.html", ctx)



# ---------------------------------------------------------------- workflow

WORKFLOW_STEPS = ("Draft", "Approved", "Paid", "Closed")
_STEP_OF_STATUS = {"draft": 0, "approved": 1, "partly_paid": 1, "paid": 2,
                   "reopened": 2, "closed": 3}


def settlement_workflow(fs, unevaluated, user_is_hr=False, approval=None):
    """The step bar on the settlement page: where it stands and what to do next.

    Reads only the settlement's own state and repeats the same checks the
    actions enforce (services_eos.approve / close), so the bar never promises
    a step the button will refuse."""
    from .eos_rules import UNEVALUATED as REGIME_UNEVALUATED
    cur = _STEP_OF_STATUS.get(fs.status)
    steps = [{"label": label,
              "state": ("done" if cur is not None and (i < cur or fs.status == "closed")
                        else "current" if i == cur else "todo")}
             for i, label in enumerate(WORKFLOW_STEPS)]
    blocked = False
    money = f"{fs.currency} {fs.outstanding:,.2f}"
    pending = approval is not None and approval.status == "pending" and fs.status == "draft"
    if pending:
        step = approval.pending_step
        who = (step.label or step.role_required) if step else "an approver"
        nxt = f"Waiting for {who} to approve."
    elif fs.status == "draft":
        if unevaluated:
            blocked = True
            nxt = ("Fill in the missing amounts below (" +
                   ", ".join(l.label or l.code for l in unevaluated) + "), then approve.")
        elif fs.regime == REGIME_UNEVALUATED:
            blocked = True
            nxt = (f"Cannot approve yet: {fs.regime_reason}. Set the employee's labour jurisdiction, "
                   "then cancel this draft and start a new one.")
        else:
            nxt = "Accounts checks the lines, then presses Send for approval (HR check, then Admin)."
            if approval is not None and approval.status == "rejected":
                rej = approval.steps.filter(decision="rejected").first()
                if rej:
                    nxt = (f"Rejected by {rej.decided_by}: {rej.comments} "
                           "Make the changes, then send it for approval again.")
    elif fs.status in ("approved", "partly_paid"):
        nxt = f"Record the payment of {money} below. Each payment makes a voucher."
    elif fs.status in ("paid", "reopened"):
        if fs.status == "reopened" and fs.outstanding > 0:
            nxt = f"Correct the settlement and record the remaining {money}."
        elif fs.can_close:
            nxt = "Press Close settlement." if user_is_hr else "HR can close this settlement now."
        elif fs.close_eligible_from:
            nxt = f"Nothing to do now. HR can close it from {fs.close_eligible_from:%d %b %Y}."
        else:
            nxt = "Nothing to do now."
    elif fs.status == "closed":
        nxt = "Finished. Only an admin can re-open it for correction."
    else:  # cancelled
        nxt = "Cancelled. Start a new settlement from the employee if one is still needed."
    return {"steps": steps, "next": nxt, "blocked": blocked, "cancelled": fs.status == "cancelled"}

# ---------------------------------------------------------------- detail & actions

@login_required
@_gate
def settlement_detail(request, pk):
    fs = get_object_or_404(FinalSettlement.objects.select_related("employee", "remote_employee", "rule_version"), pk=pk)
    lines = list(fs.lines.all())
    payments = list(fs.payments.all())
    paid = sum((p.amount for p in payments), Decimal("0"))
    from .eos_rules import payment_position, PAYMENT_WINDOW_DAYS
    from datetime import timedelta
    pos = payment_position(fs.net_amount, tuple(p.amount for p in payments))
    approval = SA.latest_request(fs)
    can_decide = False
    if approval is not None and approval.status == "pending":
        step = approval.pending_step
        can_decide = (SA.can_decide_step(request.user, step)
                      and request.user.get_username() != approval.submitted_by)
    return render(request, "payroll/settlement_detail.html", {
        "fs": fs, "lines": lines, "payments": payments, "paid": paid, "position": pos,
        "unevaluated": [l for l in lines if l.status == "unevaluated"],
        "window_closes": fs.resignation_date + timedelta(days=PAYMENT_WINDOW_DAYS),
        "methods": SETTLEMENT_PAYMENT_METHODS, "today": date.today(),
        "calc": fs.calculation,
        "close_eligible_from": fs.close_eligible_from, "can_close": fs.can_close,
        "user_is_hr": is_hr(request.user), "user_is_admin": is_admin(request.user),
        "approval": approval, "approval_steps": list(approval.steps.all()) if approval else [],
        "can_decide": can_decide, "can_prepare": SA.can_prepare(request.user),
        "workflow": settlement_workflow(fs, [l for l in lines if l.status == "unevaluated"], is_hr(request.user),
                                        approval=approval),
    })


@login_required
@_gate
@require_POST
def settlement_add_line(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    amount = _parse_money(request.POST.get("amount"))
    if request.POST.get("direction") == "deduction" and amount is not None:
        amount = -abs(amount)
    try:
        if amount is None:
            raise S.SettlementError("Amount is required.")
        SA.require_preparer(request.user)
        SA.guard_editable(fs)
        S.add_manual_line(fs, request.POST.get("label", ""), amount, request.POST.get("reason", ""),
                          request.user.get_username())
        messages.success(request, "Line added.")
    except (S.SettlementError, ValueError) as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@require_POST
def settlement_resolve_line(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    amount = _parse_money(request.POST.get("amount"))
    try:
        if amount is None:
            raise S.SettlementError("Amount is required.")
        SA.require_preparer(request.user)
        SA.guard_editable(fs)
        S.resolve_unevaluated(fs, request.POST.get("code", ""), amount, request.POST.get("reason", ""),
                              request.user.get_username())
        messages.success(request, "Line resolved.")
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@require_POST
def settlement_approve(request, pk):
    """Accounts sends the draft for approval (HR check, then Admin). The settlement itself is
    approved by the applier once the last step says yes (services_settlement_approval)."""
    fs = get_object_or_404(FinalSettlement, pk=pk)
    try:
        SA.require_preparer(request.user)
        req = SA.submit(fs, request.user.get_username())
        step = req.pending_step
        messages.success(request, f"Settlement #{fs.pk} sent for approval. "
                                  f"Waiting for {step.label or step.role_required}.")
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@require_POST
def settlement_approval_decide(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    approved = request.POST.get("decision") == "approve"
    try:
        req = SA.decide(fs, request.user, approved, request.POST.get("comments", ""))
        fs.refresh_from_db()
        if not approved:
            messages.success(request, "Rejected. The settlement is back in draft.")
        elif fs.status == "draft":
            step = req.pending_step
            messages.success(request, f"Approved your step. Now waiting for {step.label or step.role_required}.")
        else:
            messages.success(request, f"Settlement #{fs.pk} approved. Net {fs.currency} {fs.net_amount:,.2f}.")
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@require_POST
def settlement_approval_withdraw(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    try:
        SA.require_preparer(request.user)
        SA.withdraw(fs, request.user.get_username(), request.POST.get("reason", ""))
        messages.success(request, "Approval request withdrawn. You can change the settlement and send it again.")
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@require_POST
def settlement_cancel(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    try:
        SA.require_preparer(request.user)
        S.cancel(fs, request.user.get_username(), request.POST.get("reason", ""))
        if SA.pending_request(fs) is not None:
            SA.withdraw(fs, request.user.get_username(), "settlement cancelled")
        messages.success(request, "Settlement cancelled.")
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@require_POST
def settlement_pay(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    pdate = _parse_date(request.POST.get("payment_date"))
    amount = _parse_money(request.POST.get("amount"))
    try:
        if pdate is None:
            raise S.SettlementError("Payment date is required.")
        if amount is None:
            raise S.SettlementError("Amount is required.")
        pay, pos = S.record_payment(fs, pdate, amount, request.user.get_username(),
                                    method=request.POST.get("method", "bank"),
                                    reference=request.POST.get("reference", ""),
                                    note=request.POST.get("note", ""))
        msg = f"Payment {pay.voucher_number} recorded — accounted in {pay.accounting_year}-{pay.accounting_month:02d}, {pay.days_after_exit} days after exit."
        if pos.overpaid_by:
            msg += f" WARNING: overpaid by {pos.overpaid_by:,.2f}."
            messages.warning(request, msg)
        else:
            messages.success(request, msg)
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@_hr_gate
@require_POST
def settlement_close(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    try:
        S.close(fs, request.user.get_username(), request.POST.get("note", ""))
        messages.success(request, f"Settlement #{fs.pk} closed.")
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


@login_required
@_gate
@_admin_gate
@require_POST
def settlement_reopen(request, pk):
    fs = get_object_or_404(FinalSettlement, pk=pk)
    try:
        S.reopen(fs, request.user.get_username(), request.POST.get("reason", ""))
        messages.warning(request, f"Settlement #{fs.pk} re-opened for correction. HR must close it again when done.")
    except S.SettlementError as e:
        messages.error(request, str(e))
    return redirect("settlement_detail", pk=pk)


# ---------------------------------------------------------------- voucher (PDF / print)

@login_required
@_gate
def settlement_voucher(request, payment_id):
    """Final-settlement payment voucher as a locked PDF, or a print view.

    ``?format=print`` renders it in the browser with a print button (the same
    treatment as the payslip); anything else downloads the permission-locked
    PDF. Both come from one ReportSpec, so the signed paper copy and the filed
    PDF are the same document.
    """
    from django.utils import timezone
    from .services_report_pdf import (
        Block, Col, ReportSpec, Row, build_pdf, num, text,
    )

    pay = get_object_or_404(SettlementPayment.objects.select_related("settlement"), pk=payment_id)
    fs = pay.settlement
    person = fs.person

    paid_to_date = sum((p.amount for p in fs.payments.filter(id__lte=pay.id)), Decimal("0"))
    outstanding = max(Decimal("0"), fs.net_amount - paid_to_date)

    detail_rows = [
        ("Employee", str(person)),
        ("TCR ID", getattr(person, "tcr_id", "") or "—"),
        ("Employee type", "Remote" if fs.is_remote else "In-house"),
        ("Visa sponsor", fs.visa_sponsor or "—"),
        ("Labour jurisdiction", fs.labour_jurisdiction or "—"),
        ("Exit type", fs.get_exit_type_display()),
        ("Resignation date (settlement date)", fs.resignation_date.isoformat()),
        ("Approved by / at",
         f"{fs.approved_by} / {fs.approved_at:%Y-%m-%d %H:%M}" if fs.approved_at else "—"),
        ("Payment date", pay.payment_date.isoformat()),
        ("Accounted in payroll month", f"{pay.accounting_year}-{pay.accounting_month:02d}"),
        ("Days after exit", str(pay.days_after_exit)),
        ("Method", pay.get_method_display()),
        ("Reference", pay.reference or "—"),
        ("Paid by / at", f"{pay.paid_by} / {pay.paid_at:%Y-%m-%d %H:%M}"),
        ("Currency", fs.currency),
    ]

    blocks = [
        Block(
            heading="Settlement details",
            accent="purple",
            columns=[Col("Field", weight=1.6), Col("Value", weight=2.6)],
            rows=[Row([text(k), text(v)]) for k, v in detail_rows],
        ),
        Block(
            heading="Settlement lines",
            accent="blue",
            columns=[
                Col("Line", weight=2.2), Col("Kind", weight=1.3),
                Col("Amount", "num", 1.2), Col("Note", weight=2.4),
            ],
            rows=[
                Row([
                    text(l.label),
                    text(l.get_kind_display() if l.kind == "manual" else l.status),
                    num(l.amount),
                    text(l.reason),
                ])
                for l in fs.lines.all()
            ],
        ),
        Block(
            heading="Totals",
            accent="green",
            columns=[Col("Item", weight=2.6), Col(f"Amount ({fs.currency})", "num", 1.4)],
            rows=[
                Row([text("Total earnings"), num(fs.total_earnings)]),
                Row([text("Total deductions"), num(fs.total_deductions, neg=True)]),
                Row([text("NET SETTLEMENT"), num(fs.net_amount)]),
                Row([text("This payment"), num(pay.amount)]),
                Row([text("Paid to date (incl. this)"), num(paid_to_date)]),
                Row([text("Outstanding after this payment"), num(outstanding, neg=True)]),
            ],
        ),
    ]

    spec = ReportSpec(
        title="Final Settlement Payment Voucher",
        subtitle=f"{pay.voucher_number}  ·  {person}  ·  Currency {fs.currency}",
        blocks=blocks,
        generated_by=request.user.get_full_name() or request.user.get_username(),
        generated_at=timezone.localtime().strftime("%d %b %Y, %H:%M"),
        signatures=["Prepared by", "Approved by", "Received by"],
        portrait=True,
    )

    if request.GET.get("format") == "print":
        return render(request, "payroll/report_print.html", {
            "spec": spec,
            "pdf_url": "?",
        })

    resp = HttpResponse(build_pdf(spec), content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="{pay.voucher_number}.pdf"'
    return resp


# ---------------------------------------------------------------- profile card (JSON for the profile section)

@login_required
@_gate
def eos_profile_card(request, kind, pk):
    person = _person(kind, pk)
    info = S.accrued_gratuity(person)
    g = info.get("gratuity")
    open_fs = FinalSettlement.objects.filter(status__in=("draft", "approved", "partly_paid"),
                                           **({"remote_employee": person} if kind == "remote" else {"employee": person})).first()
    return JsonResponse({
        "regime": info["regime"], "reason": info["reason"], "jurisdiction": info["jurisdiction"],
        "sponsor": info["sponsor"], "as_of": info["as_of"].isoformat(),
        "service_years": str(info.get("service_years")) if info.get("service_years") is not None else None,
        "gratuity": None if g is None else {"status": g.status, "reason": g.reason, "amount": str(g.amount),
                                            "basic": str(g.basic_monthly) if g.basic_monthly is not None else None,
                                            "cap_applied": g.cap_applied},
        "rule": str(info["rule"]) if info.get("rule") else None,
        "open_settlement_id": open_fs.pk if open_fs else None,
        "open_settlement_status": open_fs.status if open_fs else None,
    })
