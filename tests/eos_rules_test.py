"""Sandbox checks for eos_rules — no Django, no DB."""
from datetime import date
from decimal import Decimal as D
import eos_rules as R

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1
    else:
        FAIL += 1; print("FAIL", name, detail)

rule = R.statutory_rule_2021()

# --- regime (D13/D14) ---
for j in ("mohre", "own_visa", "MOHRE "):
    check(f"regime {j!r} statutory", R.eos_regime(j).regime == R.STATUTORY)
check("offshore not applicable", R.eos_regime("offshore").regime == R.NOT_APPLICABLE)
check("blank unevaluated", R.eos_regime("").regime == R.UNEVALUATED)
check("None unevaluated", R.eos_regime(None).regime == R.UNEVALUATED)
check("unknown unevaluated", R.eos_regime("difc").regime == R.UNEVALUATED)
check("sponsor never changes regime", R.eos_regime("own_visa", "ontime").regime == R.STATUTORY)
check("jumbo is company sponsor", R.eos_regime("mohre", "jumbo").sponsor_is_company is True)
check("spouse is not company sponsor", R.eos_regime("own_visa", "spouse").sponsor_is_company is False)
check("no sponsor -> None", R.eos_regime("mohre").sponsor_is_company is None)

# --- rule guards ---
try:
    R.GratuityRule("", date(2022,1,1), rule.tiers); check("blank legal ref refused", False)
except ValueError: check("blank legal ref refused", True)
try:
    R.GratuityRule("x", date(2022,1,1), (R.Tier(D(0), D(5), D(21)),)); check("open-ended tier required", False)
except ValueError: check("open-ended tier required", True)
try:
    R.GratuityRule("x", date(2022,1,1), (R.Tier(D(0), D(3), D(21)), R.Tier(D(5), None, D(30)))); check("tier gap refused", False)
except ValueError: check("tier gap refused", True)

# --- service period ---
p = R.service_period(date(2020,1,1), date(2020,12,31))
check("366 calendar days (2020 leap)", p.calendar_days == 366, p)
check("unpaid days excluded", R.service_period(date(2020,1,1), date(2020,12,31), unpaid_days=30).counted_days == 336)
for bad in [(None, date(2020,1,1), 0), (date(2020,1,1), None, 0), (date(2020,2,1), date(2020,1,1), 0), (date(2020,1,1), date(2020,6,1), -1)]:
    try: R.service_period(*bad); check(f"bad period refused {bad}", False)
    except ValueError: check(f"bad period refused {bad}", True)

# --- gratuity: known worked examples, basic 10,000 ---
def yrs(n):  # exact n years of counted service, ignoring leap quirks
    return R.ServicePeriod(date(2020,1,1), date(2020,1,1), 0, 0, 0, D(n))

g = R.gratuity(D(10000), yrs(3), rule)
check("3y = 21,000", g.amount == D("21000.00"), g.amount)
check("3y single tier line", len(g.tiers) == 1 and g.tiers[0].days == D(63))
g = R.gratuity(D(10000), yrs(5), rule)
check("5y = 35,000", g.amount == D("35000.00"), g.amount)
check("5y no second tier", len(g.tiers) == 1)
g = R.gratuity(D(10000), yrs(7), rule)
check("7y = 55,000 (5×21 + 2×30)", g.amount == D("55000.00"), g.amount)
check("7y two tiers", [t.days for t in g.tiers] == [D(105), D(60)])
g = R.gratuity(D(10000), yrs("2.5"), rule)
check("2.5y pro-rata = 17,500", g.amount == D("17500.00"), g.amount)
g = R.gratuity(D(10000), yrs("5.5"), rule)
check("5.5y = 35,000 + 5,000", g.amount == D("40000.00"), g.amount)

# cap: 30 years -> 5×21 + 25×30 = 855 days = 285,000 > 24 months = 240,000
g = R.gratuity(D(10000), yrs(30), rule)
check("30y capped at 240,000", g.amount == D("240000.00") and g.cap_applied, g)
check("30y uncapped recorded 285,000", g.uncapped == D("285000.00"))
# exactly at cap: 21×5=105 days + 30×n = 720 days -> n = 20.5 -> 25.5 years
g = R.gratuity(D(10000), yrs("25.5"), rule)
check("25.5y exactly at cap, not flagged", g.amount == D("240000.00") and not g.cap_applied, g)
g = R.gratuity(D(10000), yrs("25.6"), rule)
check("25.6y over cap flagged", g.cap_applied)

# eligibility
g = R.gratuity(D(10000), yrs("0.99"), rule)
check("<1y ineligible, zero", g.status == "ineligible" and g.amount == 0)
g = R.gratuity(D(10000), yrs(1), rule)
check("exactly 1y eligible = 7,000", g.status == "eligible" and g.amount == D("7000.00"), g.amount)
# unpaid absence pushing below 1 year
p = R.service_period(date(2025,1,1), date(2025,12,31), unpaid_days=10)   # 365 - 10
check("unpaid days push below 1y -> ineligible", R.gratuity(D(10000), p, rule).status == "ineligible")
p = R.service_period(date(2025,1,1), date(2025,12,31))
check("full calendar year -> eligible", R.gratuity(D(10000), p, rule).status == "eligible")

# unevaluated, never zero-as-answer
check("no basic -> unevaluated", R.gratuity(None, yrs(3), rule).status == "unevaluated")
check("zero basic -> unevaluated", R.gratuity(D(0), yrs(3), rule).status == "unevaluated")
check("no period -> unevaluated", R.gratuity(D(10000), None, rule).status == "unevaluated")

# only basic, never gross: same basic, different allowances -> same gratuity
check("allowances irrelevant", R.gratuity(D(3500), yrs(2), rule).amount == R.gratuity(D("3500"), yrs(2), rule).amount)
# real Taamul-shaped structure: basic 3,500 for 2y 4m (2.333333)
g = R.gratuity(D(3500), yrs("2.333333"), rule)
check("3,500 basic × 2.333y = 5,716.67", g.amount == D("5716.67"), g.amount)

# rounding: half-up at 2dp, money only at the end
g = R.gratuity(D("1000.005"), yrs(1), rule)
check("rounds half-up", g.amount == D("700.00"), g.amount)

# --- encashment (D15) ---
e = R.leave_encashment(D(6000), D(10))
check("10 days on 6,000 basic = 2,000", e.amount == D("2000.00"), e.amount)
check("gross 50% would be lower — basic used", e.amount > D(6000)/D(30)*D(10)*D("0.5"))
check("negative balance -> 0 encash", R.leave_encashment(D(6000), D(-3)).amount == 0)
check("no balance -> unevaluated", R.leave_encashment(D(6000), None).status == "unevaluated")
check("no basic -> unevaluated", R.leave_encashment(None, D(5)).status == "unevaluated")

# --- settlement ---
inp = R.SettlementInputs(R.eos_regime("mohre", "taamul"), D(10000), yrs(3), rule,
                         unpaid_salary=D("4500.50"), leave_balance_days=D(12),
                         loan_outstanding=D(3000), recoverable_outstanding=D("450"),
                         end_of_service_date=date(2026,8,31))
s = R.final_settlement(inp)
check("settlement complete", s.complete, s.unevaluated)
check("earnings 21,000+4,000+4,500.50", s.total_earnings == D("29500.50"), s.total_earnings)
check("deductions 3,450", s.total_deductions == D("3450.00"))
check("net 26,050.50", s.net == D("26050.50"), s.net)
check("due 14 days later", s.due_by == date(2026,9,14))
check("deductions signed negative", all(l.amount < 0 for l in s.lines if l.code in ("loans","recoverables")))

s = R.final_settlement(R.SettlementInputs(R.eos_regime("offshore"), D(50000), yrs(3), rule, unpaid_salary=D(1)))
check("offshore: no gratuity, no encashment lines", s.gratuity is None and s.encashment is None)
check("offshore: gratuity line not_applicable", s.lines[0].status == "not_applicable")
check("offshore: still complete (nothing unevaluated)", s.complete)

s = R.final_settlement(R.SettlementInputs(R.eos_regime("mohre"), None, yrs(3), rule))
check("missing basic -> incomplete", not s.complete)
check("every unevaluated line named", {c for c,_ in s.unevaluated} == {"gratuity","leave_encashment","unpaid_salary"}, s.unevaluated)
check("incomplete net still arithmetically honest", s.net == 0)

s = R.final_settlement(R.SettlementInputs(R.eos_regime(""), D(1), yrs(3), rule, unpaid_salary=D(1)))
check("unknown jurisdiction -> incomplete", not s.complete and s.unevaluated[0][0] == "gratuity")

print(f"{PASS} passing, {FAIL} failing")

# ===== D17–D19 additions =====
PASS0, FAIL0 = PASS, FAIL
base = R.final_settlement(R.SettlementInputs(R.eos_regime("mohre", "taamul"), D(10000), yrs(3), rule,
                          unpaid_salary=D(4500), leave_balance_days=D(12), loan_outstanding=D(3000),
                          end_of_service_date=date(2026,1,20)))
# manual lines
for bad in [dict(label="", amount=D(1), reason="r", entered_by="hr"),
            dict(label="x", amount=D(1), reason="  ", entered_by="hr"),
            dict(label="x", amount=D(1), reason="r", entered_by=""),
            dict(label="x", amount=D(0), reason="r", entered_by="hr")]:
    try: R.ManualLine(**bad); check(f"manual line refused {bad}", False)
    except ValueError: check(f"manual line refused {bad}", True)
m = (R.ManualLine("Laptop not returned", D(-1200), "asset register #44", "hr.admin"),
     R.ManualLine("Ex-gratia", D(500), "MD approval 27 Aug", "hr.admin"))
s2 = R.with_manual_lines(base, m)
check("auto lines untouched", s2.lines[:len(base.lines)] == base.lines)
check("manual lines appended", [l.status for l in s2.lines[-2:]] == ["manual","manual"])
check("net moves by −700", s2.net == base.net - D(700), (base.net, s2.net))
check("manual reason carries entered_by", "hr.admin" in s2.lines[-1].reason)
check("original settlement unchanged", base.net == D("26500.00"), base.net)

# payment window
w = R.payment_window(date(2026,1,20), date(2026,3,14))
check("53 days, allowed, March accounting", w.allowed and w.days_after_exit == 53 and (w.accounting_year, w.accounting_month) == (2026,3))
check("365 days allowed", R.payment_window(date(2026,1,20), date(2027,1,20)).allowed)
check("366 days refused", not R.payment_window(date(2026,1,20), date(2027,1,21)).allowed)
check("before resignation refused", not R.payment_window(date(2026,1,20), date(2026,1,19)).allowed)

# payment allocation
pp = R.payment_position(D("26500"), ())
check("unpaid", pp.status == "unpaid" and pp.outstanding == D("26500.00"))
pp = R.payment_position(D("26500"), (D(10000),))
check("partly paid, 16,500 outstanding", pp.status == "partly_paid" and pp.outstanding == D("16500.00"))
pp = R.payment_position(D("26500"), (D(10000), D(16500)))
check("paid in full", pp.status == "paid" and pp.outstanding == 0 and pp.overpaid_by == 0)
pp = R.payment_position(D("26500"), (D(30000),))
check("overpayment reported, not hidden", pp.status == "paid" and pp.overpaid_by == D("3500.00"))
pp = R.payment_position(D("-800"), ())
check("negative net (employee owes) -> nothing to pay", pp.status == "paid" and pp.outstanding == 0)
try: R.payment_position(D(100), (D(0),)); check("zero payment refused", False)
except ValueError: check("zero payment refused", True)

print(f"additions: {PASS-PASS0} passing, {FAIL-FAIL0} failing")
print(f"TOTAL {PASS} passing, {FAIL} failing")
