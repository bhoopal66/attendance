"""Sandbox end-to-end: real models_eos/services/views against stub attendance & payroll models.
Run from testproj:  python eos_e2e_test.py"""
import os, sys, io
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "testproj.settings")
import django; django.setup()
from datetime import date, timedelta
from decimal import Decimal as D
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client
from django.contrib.auth.models import User
from django.db import connection

from attendance.models import Employee, RemoteEmployee, Recoverable, AuditLog
from payroll.models import PaidSalaryRecord, DeductionCarryover, Loan, LoanInstallment, GeneratedDocument
from payroll.models_eos import GratuityRuleVersion, GratuityRuleTier, FinalSettlement, FinalSettlementLine, SettlementPayment
from payroll import services_eos as S, services as PS, services_leave_earnings as LE
from payroll import eos_rules as R

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1
    else: FAIL += 1; print("FAIL", name, detail)

# fresh tables each run
for m in (SettlementPayment, FinalSettlementLine, FinalSettlement, GratuityRuleTier, GratuityRuleVersion,
          LoanInstallment, Loan, DeductionCarryover, PaidSalaryRecord, Recoverable, GeneratedDocument, AuditLog,
          Employee, RemoteEmployee, User):
    m.objects.all().delete()

# ---------------- seed command: report-first, idempotent ----------------
out = io.StringIO(); call_command("seed_gratuity_rule", stdout=out)
check("seed dry-run writes nothing", GratuityRuleVersion.objects.count() == 0 and "dry run" in out.getvalue())
out = io.StringIO(); call_command("seed_gratuity_rule", "--apply", stdout=out)
check("seed creates rule", GratuityRuleVersion.objects.count() == 1 and GratuityRuleTier.objects.count() == 2)
out = io.StringIO(); call_command("seed_gratuity_rule", "--apply", stdout=out)
check("seed idempotent", GratuityRuleVersion.objects.count() == 1 and "already present" in out.getvalue())
rule_row = GratuityRuleVersion.objects.get()
check("seed active with legal ref", rule_row.is_active and "Art. 51" in rule_row.legal_reference)
check("to_rule matches pure statutory", rule_row.to_rule().tiers == R.statutory_rule_2021().tiers)
check("effective_on mohre", GratuityRuleVersion.effective_on(date(2026,8,27), "mohre") == rule_row)
check("effective_on own_visa", GratuityRuleVersion.effective_on(date(2026,8,27), "own_visa") == rule_row)
check("effective_on offshore -> None", GratuityRuleVersion.effective_on(date(2026,8,27), "offshore") is None)
check("effective_on before start -> None", GratuityRuleVersion.effective_on(date(2021,1,1), "mohre") is None)
try:
    GratuityRuleVersion(name="x", legal_reference="", effective_from=date(2022,1,1), jurisdictions=["mohre"], is_active=True).full_clean()
    check("active rule w/o legal ref refused", False)
except ValidationError: check("active rule w/o legal ref refused", True)

# ---------------- people ----------------
ali = Employee.objects.create(name="Ali", tcr_id="TCR1000201", joining_date=date(2023,1,20), currency="AED",
                              visa_provider="Taamul", labour_jurisdiction="mohre", salary=8000)
sara = Employee.objects.create(name="Sara", tcr_id="TCR1000202", joining_date=date(2025,11,1), currency="AED",
                               visa_provider="Spouse visa", labour_jurisdiction="own_spouse")
ravi = RemoteEmployee.objects.create(name="Ravi", tcr_id="TCR1000301", joining_date=date(2021,3,1), currency="INR",
                                     labour_jurisdiction="non_uae", national_id="IN-99887766")
noj = Employee.objects.create(name="NoJurisdiction", tcr_id="TCR1000203", joining_date=date(2024,1,1))
PS._BASIC[("Employee", ali.pk)] = "6000"; LE._BAL[("Employee", ali.pk)] = "12.5"
PS._BASIC[("Employee", sara.pk)] = "4000"; LE._BAL[("Employee", sara.pk)] = "3"
LE._BAL[("RemoteEmployee", ravi.pk)] = "30"     # D16: must never be read for offshore
PS._BASIC[("Employee", noj.pk)] = "5000"

# ledgers for Ali
loan = Loan.objects.create(employee=ali, status="active")
LoanInstallment.objects.create(loan=loan, amount=D("500"), is_recovered=True)
LoanInstallment.objects.create(loan=loan, amount=D("500"), is_recovered=False)
LoanInstallment.objects.create(loan=loan, amount=D("500"), is_recovered=False)
Loan.objects.create(employee=ali, status="cancelled").installments.create(amount=D("9999"), is_recovered=False)
Recoverable.objects.create(employee=ali, principal=D("1200"), amount_recovered=D("450"), status="active")
Recoverable.objects.create(employee=ali, principal=D("800"), amount_recovered=D("800"), status="settled")
DeductionCarryover.objects.create(employee=ali, overflow_amount=D("300"), applied_amount=D("100"))
DeductionCarryover.objects.create(employee=ali, overflow_amount=D("999"), applied_amount=D("0"), is_skipped=True)

# ---------------- preview: Ali, resigns 20 Jan 2026 ----------------
rdate = date(2026,1,20)
calc, rr, regime, jur, period, inc = S.preview(ali, rdate)
check("Ali regime statutory (mohre, taamul)", regime.regime == "statutory" and regime.sponsor_is_company is True)
check("Ali service 1097 days", period.counted_days == 1097, period)
g = calc.gratuity
# 6000/30 = 200/day; 1097/365 = 3.005479 yrs × 21 = 63.115068 days → 12,623.01
check("Ali gratuity 12,623.01", g.amount == D("12623.01"), g.amount)
enc = calc.encashment
check("Ali encashment 12.5 × 200 = 2,500 (D15 basic)", enc.amount == D("2500.00"), enc.amount)
codes = {l.code: l for l in calc.lines}
check("loans: only active, unrecovered = 1,000", codes["loans"].amount == D("-1000.00"), codes["loans"].amount)
check("recoverables: 1200−450 = 750, settled excluded", codes["recoverables"].amount == D("-750.00"))
check("carryover: 300−100 = 200, skipped excluded", codes["carryover"].amount == D("-200.00"))
check("unpaid salary unevaluated (seam not wired)", codes["unpaid_salary"].status == "unevaluated")
check("preview incomplete", not calc.complete)
check("preview wrote nothing", FinalSettlement.objects.count() == 0)
check("due_by 3 Feb", calc.due_by == date(2026,2,3))

# ---------------- create draft ----------------
fs = S.create_settlement(ali, rdate, "hr.admin", unpaid_days=0)
check("draft created", fs.status == "draft" and fs.lines.count() == len(calc.lines))
check("frozen calculation stored", fs.calculation["net"] == str(calc.net) and fs.rule_version == rule_row)
check("net stored 12623.01+2500−1950 = 13,173.01", fs.net_amount == D("13173.01"), fs.net_amount)
check("audit create", AuditLog.objects.filter(action="create", model="FinalSettlement").exists())
# second open settlement refused
try:
    S.create_settlement(ali, rdate, "hr.admin"); check("second open settlement refused", False)
except ValidationError: check("second open settlement refused", True)
# resignation before joining refused
try:
    S.create_settlement(sara, date(2025,1,1), "hr.admin"); check("resign before joining refused", False)
except ValidationError: check("resign before joining refused", True)

# ---------------- approval blocked while unevaluated ----------------
try:
    S.approve(fs, "finance"); check("approve blocked while unevaluated", False)
except S.SettlementError as e: check("approve blocked while unevaluated", "unpaid_salary" in str(e))

# resolve needs reason
try:
    S.resolve_unevaluated(fs, "unpaid_salary", D("4500"), "  ", "hr.admin"); check("resolve w/o reason refused", False)
except S.SettlementError: check("resolve w/o reason refused", True)
S.resolve_unevaluated(fs, "unpaid_salary", D("4500"), "1–20 Jan pro-rata from payroll dashboard", "hr.admin")
fs.refresh_from_db()
check("resolved -> complete, net 17,673.01", fs.is_complete and fs.net_amount == D("17673.01"), fs.net_amount)
check("resolved line keeps history", "was unevaluated" in fs.lines.get(code="unpaid_salary").reason)
try:
    S.resolve_unevaluated(fs, "unpaid_salary", D("1"), "again", "x"); check("resolve twice refused", False)
except S.SettlementError: check("resolve twice refused", True)

# ---------------- manual lines (D18) ----------------
for bad in [("", D(-100), "r"), ("x", D(-100), ""), ("x", D(0), "r")]:
    try: S.add_manual_line(fs, bad[0], bad[1], bad[2], "hr"); check(f"manual refused {bad}", False)
    except ValueError: check(f"manual refused {bad}", True)
S.add_manual_line(fs, "Laptop not returned", D("-1200"), "asset register #44", "hr.admin")
fs.refresh_from_db()
check("manual deduction moves net to 16,473.01", fs.net_amount == D("16473.01"), fs.net_amount)
check("auto lines untouched", fs.lines.filter(kind="auto").count() == len(calc.lines) - 1)   # unpaid_salary became manual

# ---------------- payment refused before approval ----------------
try:
    S.record_payment(fs, date(2026,2,1), D("100"), "fin"); check("pay before approval refused", False)
except S.SettlementError: check("pay before approval refused", True)

# ---------------- approve (D17: figures frozen) ----------------
S.approve(fs, "finance.mgr"); fs.refresh_from_db()
check("approved", fs.status == "approved" and fs.approved_by == "finance.mgr" and fs.approved_at)
try:
    FinalSettlementLine(settlement=fs, kind="auto", code="x", label="x", amount=D(1)).save(); check("auto line after approval refused", False)
except ValidationError: check("auto line after approval refused", True)
try:
    S.approve(fs, "x"); check("approve twice refused", False)
except S.SettlementError: check("approve twice refused", True)
# post-approval manual correction allowed and audited
S.add_manual_line(fs, "Ex-gratia", D("500"), "MD approval 27 Aug", "hr.admin"); fs.refresh_from_db()
check("post-approval manual line, net 16,973.01", fs.net_amount == D("16973.01"), fs.net_amount)
check("post-approval audited", AuditLog.objects.filter(note__contains="post-approval").exists())

# ---------------- payments (D19/D20) ----------------
try:
    S.record_payment(fs, date(2026,1,19), D("1"), "fin"); check("payment before resignation refused", False)
except S.SettlementError: check("payment before resignation refused", True)
try:
    S.record_payment(fs, date(2027,1,21), D("1"), "fin"); check("payment day 366 refused", False)
except S.SettlementError as e: check("payment day 366 refused", "366 days" in str(e))
pay1, pos = S.record_payment(fs, date(2026,3,14), D("10000"), "finance.mgr", method="bank", reference="TRF-1")
fs.refresh_from_db()
check("partly paid", fs.status == "partly_paid" and pos.outstanding == D("6973.01"))
check("voucher SV-00001", pay1.voucher_number == "SV-00001")
check("accounted March 2026, +53 days", (pay1.accounting_year, pay1.accounting_month, pay1.days_after_exit) == (2026, 3, 53))
check("registered in GeneratedDocument", GeneratedDocument.objects.filter(doc_type="settlement_voucher", doc_number="SV-00001", employee=ali).exists())
check("pay audit stamps months and days", AuditLog.objects.filter(action="pay", changes__accounting_month="2026-03").exists())
pay2, pos = S.record_payment(fs, date(2026,5,2), D("6973.01"), "finance.mgr")
fs.refresh_from_db()
check("paid in full", fs.status == "paid" and pos.outstanding == 0 and pay2.voucher_number == "SV-00002")
check("dashboard block: March has pay1 only", list(S.payments_for_month(2026,3)) == [pay1])
try:
    S.add_manual_line(fs, "late", D("-1"), "r", "x"); check("no lines after paid", False)
except S.SettlementError: check("no lines after paid", True)
try:
    S.cancel(fs, "x", "r"); check("cannot cancel with payments", False)
except S.SettlementError: check("cannot cancel with payments", True)

# overpayment reported (new settlement for Sara after she completes a year)
PS._BASIC[("Employee", sara.pk)] = "4000"
fs2 = S.create_settlement(sara, date(2026,11,30), "hr.admin", include_unpaid_salary=False)
check("Sara own_spouse maps to own_visa -> statutory (D13)", fs2.regime == "statutory" and fs2.labour_jurisdiction == "own_visa")
check("Sara excludes unpaid salary (paid via payroll)", fs2.lines.get(code="unpaid_salary").amount == 0 and fs2.is_complete)
S.approve(fs2, "fin"); fs2.refresh_from_db()
_, pos = S.record_payment(fs2, date(2026,12,5), fs2.net_amount + D("100"), "fin")
check("overpayment reported not hidden", pos.overpaid_by == D("100.00") and fs2.status == "paid")

# ---------------- offshore (D16) & unevaluated jurisdiction ----------------
fs3 = S.create_settlement(ravi, date(2026,6,30), "hr.admin", include_unpaid_salary=False)
check("Ravi not applicable", fs3.regime == "not_applicable")
check("Ravi: no encashment line at all (D16)", not fs3.lines.filter(code="leave_encashment").exists())
check("Ravi: complete, net 0", fs3.is_complete and fs3.net_amount == 0)
S.approve(fs3, "fin"); fs3.refresh_from_db()
check("Ravi: net 0 -> paid on approval, nothing to pay", fs3.status == "paid")
fs4 = S.create_settlement(noj, date(2026,6,30), "hr.admin", include_unpaid_salary=False)
check("blank jurisdiction -> unevaluated regime", fs4.regime == "unevaluated")
try:
    S.approve(fs4, "fin"); check("unevaluated regime cannot be approved", False)
except S.SettlementError: check("unevaluated regime cannot be approved", True)
S.cancel(fs4, "hr.admin", "jurisdiction to be recorded first"); fs4.refresh_from_db()
check("cancelled with reason", fs4.status == "cancelled" and fs4.cancel_reason)

# no active rule -> statutory regime refuses rather than falling back to code
rule_row.is_active = False; rule_row.save()
calc5, *_ = S.preview(ali, date(2026,8,1))
check("no active rule -> unevaluated, not code constants", calc5.regime.regime == "unevaluated" and "no active gratuity rule" in calc5.regime.reason)
rule_row.is_active = True; rule_row.save()

# ---------------- accrued gratuity (profile card) ----------------
info = S.accrued_gratuity(ali, date(2026,8,27))
check("profile card accrued", info["regime"] == "statutory" and info["gratuity"].status == "eligible" and info["gratuity"].amount > 0)
check("profile card offshore", S.accrued_gratuity(ravi)["regime"] == "not_applicable")
PS._BASIC.pop(("Employee", noj.pk)); noj.labour_jurisdiction = "mohre"; noj.save()
check("profile card no basic -> unevaluated, not zero", S.accrued_gratuity(noj)["gratuity"].status == "unevaluated")

# ---------------- register ----------------
rows = S.register()
check("register lists all 4", len(rows) == 4)
ali_row = next(r for r in rows if r["settlement"].pk == fs.pk)
check("register vouchers & timing", ali_row["vouchers"] == ["SV-00001", "SV-00002"] and ali_row["days_to_last_payment"] == 102)
check("register filter paid", {r["status"] for r in S.register(status="paid")} == {"paid"})
check("register filter remote", all(r["is_remote"] for r in S.register(employee_type="remote")))

# ---------------- views ----------------
su = User.objects.create_superuser("su", "s@x", "pw")
restricted = User.objects.create_user("r", "r@x", "pw")
from attendance.utils import RESTRICTED_USERS; RESTRICTED_USERS["r"] = set()
c = Client(); c.force_login(su)
check("register 200", c.get("/payroll/settlements/").status_code == 200)
r = c.get("/payroll/settlements/?format=csv"); check("register csv", r.status_code == 200 and b"SV-00001" in r.content)
r = c.get(f"/payroll/settlements/{fs.pk}/"); check("detail 200 with voucher", r.status_code == 200 and b"SV-00001" in r.content and b"post-approval" in r.content)
r = c.get(f"/payroll/settlements/new/inhouse/{noj.pk}/"); check("new form 200", r.status_code == 200)
r = c.post(f"/payroll/settlements/new/inhouse/{noj.pk}/", {"resignation_date": "2026-09-30", "action": "preview", "unpaid_days": "3", "exit_type": "resignation"})
check("preview via view 200, nothing written", r.status_code == 200 and b"Preview as of" in r.content and FinalSettlement.objects.filter(employee=noj, status="draft").count() == 0)
r = c.post(f"/payroll/settlements/new/inhouse/{noj.pk}/", {"resignation_date": "2026-09-30", "action": "create", "unpaid_days": "3", "exit_type": "resignation"})
fs5 = FinalSettlement.objects.filter(employee=noj, status="draft").first()
check("create via view redirects to detail", r.status_code == 302 and fs5 is not None and fs5.unpaid_days_excluded == 3)
r = c.post(f"/payroll/settlements/{fs5.pk}/line/", {"label": "Uniform", "direction": "deduction", "amount": "150", "reason": "not returned"})
fs5.refresh_from_db(); check("manual line via view signed negative", fs5.lines.get(label="Uniform").amount == D("-150.00"))
r = c.post(f"/payroll/settlements/{fs5.pk}/approve/", {}); fs5.refresh_from_db()
check("approve via view blocked (unevaluated basic)", fs5.status == "draft")
r = c.get(f"/payroll/settlements/voucher/{pay1.pk}/")
check("voucher xlsx", r.status_code == 200 and r["Content-Disposition"].endswith('"SV-00001.xlsx"') and r.content[:2] == b"PK")
from openpyxl import load_workbook
ws = load_workbook(io.BytesIO(r.content)).active
vals = [str(c.value) for row in ws.iter_rows() for c in row if c.value is not None]
check("voucher carries both dates & days", "2026-01-20" in vals and "2026-03-14" in vals and "53" in vals and "2026-03" in vals)
r = c.get(f"/payroll/api/eos/inhouse/{ali.pk}/"); j = r.json()
check("profile card json", r.status_code == 200 and j["regime"] == "statutory" and j["gratuity"]["status"] == "eligible")
r = c.get(f"/payroll/api/eos/remote/{ravi.pk}/"); check("profile card remote json", r.json()["regime"] == "not_applicable")
c2 = Client(); c2.force_login(restricted)
r = c2.get("/payroll/settlements/"); check("restricted user 302 to /report/", r.status_code == 302 and r["Location"].startswith("/report/"))
r = Client().get("/payroll/settlements/"); check("anonymous 302", r.status_code == 302)

# template hygiene: tag balance / div balance / no {% in comments
import re, glob
for f in glob.glob("payroll/templates/payroll/*.html"):
    t = open(f).read()
    opens = len(re.findall(r"{%\s*(if|for|block)\b", t)); closes = len(re.findall(r"{%\s*end(if|for|block)\b", t))
    check(f"tag balance {os.path.basename(f)}", opens == closes, (opens, closes))
    check(f"div balance {os.path.basename(f)}", t.count("<div") == t.count("</div>"), (t.count("<div"), t.count("</div>")))
    check(f"no tag in html comment {os.path.basename(f)}", not re.search(r"<!--[^>]*{%", t))

print(f"{PASS} passing, {FAIL} failing")
sys.exit(1 if FAIL else 0)
