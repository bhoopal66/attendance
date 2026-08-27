# End of Service & Final Settlement — 27 Aug 2026

Repo: `C:\Users\Lenovo\Documents\GitHub\attendance` (branch `main`)
Status: **installed in the repo 27 Aug (evening) — adapters verified against the real models, D22 added — NOT committed, NOT deployed.**
Sandbox: real `models_eos` / services / views against *stub* attendance & payroll models
shaped from the 12–17 Aug notes. **The five adapters must be re-verified against the real
models before deploy** (see §4). Test position: **180 passing, 0 failing** (79 pure + 101 e2e).

## 1. Decisions (settled by bhoopal, 27 Aug)

| # | Decision | Where it lives |
|---|---|---|
| D13 | Every UAE visa holder gets Art. 51 — company visa and own/spouse alike. Regime by `labour_jurisdiction` only. | `eos_rules.eos_regime` |
| D14 | OnTime / Jumbo holders are outsourced staff, still UAE law. Sponsor recorded, never consulted. | `FinalSettlement.visa_sponsor`, `adapters.visa_sponsor` |
| D15 | Leave encashment at exit on **basic** (Art. 29). D7's 50%-of-gross stays in-service only. | `eos_rules.leave_encashment` |
| D16 | Remote employees have **no annual leave**. Offshore never reaches the leave adapter; no encashment line at all. | `services_eos._inputs` |
| D17 | Settlement date **=** resignation date. Computed as of it, frozen at approval, never re-run. | `FinalSettlement.resignation_date`, `calculation` JSON |
| D18 | Deductions permitted but not yet made are recovered (loans, recoverables, carryover). Manual lines allowed, reason mandatory, audited. | `add_manual_line`, `FinalSettlementLine.clean` |
| D19 | Payment accounted in the **month paid**; up to **365 days** after exit; day 366 refused. | `eos_rules.payment_window`, `SettlementPayment.accounting_*` |
| D20 | Voucher `SV-00001…` per payment, registered in `GeneratedDocument`; permanent register page with timestamps. | `record_payment`, `settlement_register` |
| D21 | "Reduction" retired → other deduction. **Not in this build** — it is a `payroll/views.py` monolith edit and needs the real file. | pending |
| D22 | **Close & re-open.** A fully paid settlement is closed by **HR** (`UserProfile.role` hr_admin / exec_director) once **183 days** have passed since the **last payment** (nil-net: since approval). Closed = immutable. An **admin** (`UserProfile.is_it_admin`) may re-open it with a mandatory, audited reason; status `reopened` accepts correction lines and payments, then HR closes again (six months counted from the new last payment). | `services_eos.close / reopen`, `FinalSettlement.close_eligible_from / can_close`, migration 0038 |
| B2 | Voucher register = `SettlementPayment.voucher_number` (SV-) + the register page. `GeneratedDocument` is **not** used (no `doc_number` column; its unique key is one doc per person-month). `adapters.register_voucher` is a deliberate no-op. | `services_eos_adapters.register_voucher` |

Statutory numbers are **not in code**. `seed_gratuity_rule` creates one `GratuityRuleVersion`
(21 / 30 days, 2-year cap, 12-month minimum, /30 daily, /365 yearly) with the legal reference on
the row. With no active version the statutory regime reports *unevaluated* and refuses to
approve — it never falls back to a constant.

## 2. What is delivered

```
payroll/eos_rules.py                         pure arithmetic, no Django (79 checks)
payroll/models_eos.py                        GratuityRuleVersion, GratuityRuleTier, FinalSettlement,
                                             FinalSettlementLine, SettlementPayment
payroll/services_eos.py                      preview / create / resolve / manual line / approve / cancel /
                                             record_payment / payments_for_month / register / accrued_gratuity
payroll/services_eos_adapters.py             EVERY read of a pre-existing model — the only file to correct
payroll/views_eos.py  + urls_eos.py          register (+CSV), new (preview→create), detail, actions, voucher xlsx,
                                             profile-card JSON
payroll/management/commands/seed_gratuity_rule.py   report-first, --apply, idempotent
payroll/migrations/00XX_eos_final_settlement.py     5 × CreateModel, additive; rename + set dependencies
payroll/templates/payroll/_eos_style.html, settlement_register.html, settlement_form.html,
                                             settlement_detail.html, profile_section_eos.html
2026-08-27_apply_eos_wiring.py               appends the models.py import and the urls.py include
tests/eos_rules_test.py, tests/eos_e2e_test.py
```

Three things the sandbox found that reading would not have:
- resolving the same unevaluated line twice raised a bare `DoesNotExist` — now a clear refusal;
- `makemigrations` loads the URLconf through the system checks, so `views_eos` pulled
  `models_eos` into the registry even with the `models.py` line absent — the migration was
  generated with `--skip-checks` so it contains only the five new tables;
- the harness's section stub checked an in-memory attribute the view never sees (harness bug,
  fixed; the `section_required('payroll')` gate itself 302s a restricted user and passes an
  authorised one).

## 3. Behaviour worth knowing before someone "fixes" it

- **Three outcomes.** A line is computed, *not applicable*, or *unevaluated* with a reason.
  A draft with unevaluated lines can be saved but not approved; each is resolved in draft
  with a figure **and a reason**, recorded as a manual override on the same line.
- **`unpaid_salary` is unevaluated on purpose** until `services_payroll_engine.unpaid_salary_to_date`
  exists (the Phase 1 seam). Today it is resolved by hand from the dashboard figure. A guessed
  pro-rata here would be the "not scaled by whether he was employed" bug in a new coat.
- **Double-pay guard.** If a `PaidSalaryRecord` exists for the resignation month the salary line
  is excluded and the form says so; override is explicit (`include_unpaid_salary`).
- **Post-approval corrections are new lines**, badged *post-approval* on the detail page and
  the register, never edits. Nothing after `paid`.
- **Net ≤ 0 at approval → `paid`** immediately: nothing to pay out (employee owes or nets to zero).
- **Overpayment is recorded and flagged**, not blocked (open item: say the word to block).
- **One open settlement per person** — enforced in `clean()`, not by index (MySQL, no partial index).
- **`contract_type` is not consulted.** Under the 2021 law all contracts are limited and
  resignation vs termination no longer changes the figure. Displayed as context only.

## 4. Adapters — verified against the real models 27 Aug

Corrections made in the repo: `uae_own_visa` mapped to `own_visa`; `leave_balance_days` now calls
`services_leave_earnings.leave_summary(person, as_of)['balance_days']`; `loan_outstanding` sums
`LoanInstallment.due_amount − amount_recovered` over `scheduled`/`posted` instalments (the delivered
`Sum('amount')` would have raised — no such column); `audit` passes the **instance** to
`attendance.audit.log_audit` and maps approve/cancel/pay/close/reopen to `transition`;
`views_eos` imports `section_required` from `attendance.views.utils`. Original assumptions below for history.

`payroll/services_eos_adapters.py`, one function each. Every one returns `None` (never 0)
when it cannot answer, and the line reads *unevaluated*.

| Adapter | Assumes | Check in |
|---|---|---|
| `labour_jurisdiction` | choice keys map to `mohre / own_visa / offshore` via `_JURISDICTION_MAP` | `attendance/models.py` (0055) — add the real keys to the map |
| `visa_sponsor` | reads `BaseEmployee.visa_provider` free text, normalises by substring | same — or constrain the field's choices to Taamul/OnTime/Jumbo/Own/Spouse |
| `basic_wage` | `payroll.services.get_effective_salary_structure(employee, date).basic` | `payroll/services.py` (13.6) |
| `leave_balance_days` | a function in `services_leave_earnings` named `leave_balance_days` / `balance_days` / `leave_balance` / `accrued_balance` | `payroll/services_leave_earnings.py` — rename in the adapter |
| `loan_outstanding` | `LoanInstallment.amount`, `.is_recovered` (or `.status`), `Loan.status` | `payroll/models.py` (Phase 3) |
| `recoverable_outstanding` | `Recoverable.principal` (or `.amount` / `.total_amount`), `.amount_recovered`, `.status == 'active'`; skips loan-wrapped rows | `attendance/models.py` (Phase 8) |
| `carryover_incoming` | `DeductionCarryover.overflow_amount − applied_amount`, `is_skipped=False` | `payroll/models.py` |
| `leaving_month_already_paid` | `PaidSalaryRecord(year, month)` by calendar month — swap for `_get_employee_pay_period` if the 21st cycle matters | `payroll/views.py` seam |
| `register_voucher` | `GeneratedDocument(doc_type, year, month, doc_number, dual FK)`; swallows a constraint error | `payroll/models.py` |
| `audit` | `attendance.audit.log_audit(actor, action, model, object_id, changes, note)` | `attendance/audit.py` |

## 5. Deploy (ordered; each step safe to stop after)

**Laptop, repo root**
1. Copy the tree from the zip over the repo (only new files; nothing is overwritten).
2. Rename `payroll/migrations/00XX_eos_final_settlement.py` to the next payroll number; replace
   the two `REPLACE_WITH_*` placeholders with the heads from `showmigrations attendance|payroll | tail -1`.
3. `python 2026-08-27_apply_eos_wiring.py` → read → `--apply`.
4. Correct the adapters per §4. Then in a shell:
   `python -c "import django,os;os.environ['DJANGO_SETTINGS_MODULE']='attendance_project.settings';django.setup();from payroll import services_eos_adapters as A;from attendance.models import Employee;e=Employee.objects.filter(is_active=True).first();print(A.labour_jurisdiction(e),A.visa_sponsor(e),A.basic_wage(e,__import__('datetime').date.today()),A.leave_balance_days(e,None),A.loan_outstanding(e),A.recoverable_outstanding(e),A.carryover_incoming(e))"`
   — none of the money figures should be `None` for an employee you know has a structure and a balance.
5. `python manage.py makemigrations --check --dry-run payroll` → **No changes detected** (done 27 Aug on Django 5.2.17; both 0037 and 0038 are in the repo).
   Lifecycle tests: `python manage.py test payroll.tests_eos_lifecycle` — needs a test settings module with
   `MIGRATION_MODULES` disabled, because the pre-existing `0036_align_index_names` RenameIndex does not
   replay from scratch on SQLite (repo issue, not EOS).
6. UI wiring — **done 27 Aug**: `Settlements` sidebar item under Compensation (`base.html`, after Loans);
   End of Service card on the in-house profile after Recoverables (`employee_profile.html`).
   There is no remote-employee profile template in the repo — remote settlements start from the register.
7. Commit: `git add payroll claude_2026-08-27_end-of-service-settlement.md 2026-08-27_apply_eos_wiring.py tests && git commit -m "EOS: gratuity rule version, final settlement, payments, vouchers, register (D13-D20)" && git push`

**Server** — migrate before restart, as always:
```
cd /home/ubuntu/attendance && source venv/bin/activate && git pull \
 && DJANGO_SETTINGS_MODULE=attendance_project.settings.production python3 manage.py migrate payroll \
 && DJANGO_SETTINGS_MODULE=attendance_project.settings.production python3 manage.py seed_gratuity_rule \
 && DJANGO_SETTINGS_MODULE=attendance_project.settings.production python3 manage.py seed_gratuity_rule --apply \
 && python3 manage.py collectstatic --noinput && sudo systemctl restart attendance-staging
```
Use `deploy.sh` if that is the house path — a bare `manage.py migrate` targets the dev database.

**After deploy.** Open `/payroll/settlements/new/inhouse/<id>/` for one exited employee you know
the numbers for, press **Preview**, and compare gratuity against your own calculation before
creating anything. Preview writes nothing.

## 6. Not in this build

- ~~D21 reduction retirement~~ **done 27 Aug (minimal)**: the Add Adjustment form no longer offers Reduction and the API refuses `type='reduction'`; history untouched. Re-tagging old rows into DeductionEntry is a separate data-migration task if ever wanted.
- Remote profile: Emirates ID slot → National ID — needs `employee_profile.html` / `compliance_access.py`.
- ~~`unpaid_salary` from the engine~~ **done 27 Aug**: `services_payroll_engine.unpaid_salary_to_date` — engine row for the pay period containing the exit; None until `leaving_date` = resignation date; 0 if that period is already paid.
- ~~Post-resignation block on the payroll dashboard~~ **done 27 Aug** (Deductions tab, `dashboard.html`; uncommitted with `views.py`).
- ~~Admin registration for `GratuityRuleVersion`~~ **done 27 Aug** (`payroll/admin_eos.py`).
- Unpaid absence days (Art. 51(4)) are typed on the form; deriving them from the attendance
  calendar needs the engine's absent-day list.

## 7. Open for bhoopal

1. Day 366: hard refusal (as built) or warn-and-allow with reason?
0. `_eos_incoming/` (transfer zip) can be deleted; `payroll/tests_eos_lifecycle.py` is the real-model test file (5 cases).
2. Overpayment: record-and-flag (as built) or block at entry?
3. Send `base.html`, `employee_profile.html`, `compliance_access.py`, `payroll/views.py`,
   `test_dashboard.html` for the wiring and D21 patch scripts.
