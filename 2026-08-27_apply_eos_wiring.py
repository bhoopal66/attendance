"""
Wire the final-settlement module into payroll/models.py and payroll/urls.py.
Run from the repo root. Prints what it will do; writes nothing without --apply.
Refuses if a file is not as expected. Reports "already applied" on a second run.

    python 2026-08-27_apply_eos_wiring.py
    python 2026-08-27_apply_eos_wiring.py --apply

base.html (sidebar link) and employee_profile.html (End of Service section) are
NOT patched here — they need the current file text. See the runbook.
"""
import sys, os

APPLY = "--apply" in sys.argv
MODELS = os.path.join("payroll", "models.py")
URLS = os.path.join("payroll", "urls.py")
MODELS_LINE = "from .models_eos import *  # noqa  -- final settlement (D13-D20)\n"
URLS_LINE = "from .urls_eos import urlpatterns as _eos_urls; urlpatterns += _eos_urls  # final settlement\n"

REQUIRED_NEW = ["payroll/eos_rules.py", "payroll/models_eos.py", "payroll/services_eos.py",
                "payroll/services_eos_adapters.py", "payroll/views_eos.py", "payroll/urls_eos.py",
                "payroll/management/commands/seed_gratuity_rule.py",
                "payroll/templates/payroll/_eos_style.html", "payroll/templates/payroll/settlement_register.html",
                "payroll/templates/payroll/settlement_form.html", "payroll/templates/payroll/settlement_detail.html",
                "payroll/templates/payroll/profile_section_eos.html"]

def fail(msg):
    print("REFUSED:", msg); sys.exit(2)

missing = [p for p in REQUIRED_NEW if not os.path.exists(p)]
if missing:
    fail("copy the new files first; missing: " + ", ".join(missing))
migs = [f for f in os.listdir("payroll/migrations") if f.endswith("_eos_final_settlement.py")]
if not migs:
    fail("no *_eos_final_settlement.py in payroll/migrations — rename and copy it first")
mt = open(os.path.join("payroll/migrations", migs[0])).read()
if "REPLACE_WITH" in mt:
    fail(f"{migs[0]} still has REPLACE_WITH_* dependency placeholders")

def plan(path, line, must_contain):
    t = open(path, encoding="utf-8").read()
    if line.strip() in t:
        print(f"{path}: already applied")
        return None
    if must_contain not in t:
        fail(f"{path} does not contain '{must_contain}' — not the file this script expects")
    print(f"{path}: will append -> {line.strip()}")
    return t + ("" if t.endswith("\n") else "\n") + line

new_models = plan(MODELS, MODELS_LINE, "class ")
new_urls = plan(URLS, URLS_LINE, "urlpatterns")

if not APPLY:
    print("dry run — re-run with --apply")
    sys.exit(0)
if new_models is not None:
    open(MODELS, "w", encoding="utf-8").write(new_models)
if new_urls is not None:
    open(URLS, "w", encoding="utf-8").write(new_urls)
print("applied")
