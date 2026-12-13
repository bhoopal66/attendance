# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Django-based HR platform ("Taamul People") for TCR with dual employee tracking:
- **In-house employees**: Tracked via biometric attendance machines (uploaded as XLS files)
- **Remote employees**: Tracked via phone call statistics (uploaded as CSV files)

The system includes an admin panel for attendance management, an employee portal for viewing attendance and submitting leave requests, and a payroll module.

## Development Commands

```bash
# Activate virtual environment
source venv/bin/activate

# Run development server (SQLite, port 8080)
python manage.py runserver 8080

# Run migrations
python manage.py makemigrations
python manage.py migrate

# Create superuser
python manage.py createsuperuser

# Recalculate monthly summaries
python manage.py recalculate_summaries 2026 3
python manage.py recalculate_summaries 2026 3 --remote
python manage.py recalculate_summaries 2026 3 --employee-id 42

# Re-derive stored remote attendance_status for all remote employees, skipping paid/frozen pay periods (dry-run by default)
python manage.py fix_remote_attendance
python manage.py fix_remote_attendance --apply

# Payroll regression harness: snapshot a month's computed payroll to detect unintended drift
python manage.py payroll_snapshot --year 2026 --month 7 --write   # save baseline (payroll/regression_baselines/)
python manage.py payroll_snapshot --year 2026 --month 7 --check   # compare current calc against baseline

# Explain one employee's payroll month line-by-line, or why leave/attendance reduced their salary
python manage.py explain_payroll_row --tcr TCR1000224 --year 2026 --month 7
python manage.py diagnose_paid_leave --tcr TCR1000224 --year 2026 --month 7

# One-time backfills/seeds for the assignments/approvals/identity/leave-policy engine (dry-run by default, --apply to write)
python manage.py backfill_leave_ledger --apply
python manage.py backfill_timeline --apply
python manage.py backfill_assignments --apply
python manage.py backfill_visas --apply
python manage.py seed_company
python manage.py seed_leave_policy
python manage.py seed_approval_chains

# Payroll diagnostics and reconciliation (read-only unless noted)
python manage.py check_gross_reconciliation --year 2026 --month 7
python manage.py attendance_scaling_audit          # who is exempt from attendance scaling
python manage.py leave_balance_report              # --as-of, --divisor, --days-per-year, --csv
python manage.py reconcile_carryovers              # DeductionCarryover vs locked snapshot; --apply to write
python manage.py people_report --as-of 2026-11-30 --months 12 --out /tmp/people.md  # headcount/attrition/diversity/org health; read-only, aggregates only, groups <5 suppressed

# Seeds (dry-run by default, --apply to write)
python manage.py seed_gratuity_rule --apply        # statutory gratuity rule version (D13)
python manage.py seed_pms --apply                  # PMS KPIs, bands, curve, settings
python manage.py backfill_salary_structure --apply # SalaryStructure for employees with salary but no history
python manage.py set_labour_jurisdiction --apply   # derive from currency + visa provider; --overwrite

# Production commands (MySQL)
DJANGO_SETTINGS_MODULE=attendance_project.settings.production python manage.py migrate
DJANGO_SETTINGS_MODULE=attendance_project.settings.production python manage.py collectstatic --noinput
DJANGO_SETTINGS_MODULE=attendance_project.settings.production gunicorn --bind 0.0.0.0:8000 attendance_project.wsgi:application
```

## Production Server

This is a **production environment** running on Gunicorn managed by systemd. Do **not** use `manage.py runserver`.

> **⚠️ THIS IS THE LIVE APP.** As of **30 Sep 2026** the deployment in this working directory — `/home/ubuntu/attendance`, **`attendance.service`**, **port 8001**, DB **`attendance_db`** — is *the* production application and database. There is no second instance and no second copy of the data: treat every write here as production, because it is real payroll that real people are paid from.
>
> **The old port-8000 deployment is gone as a service.** Its code still sits at `/var/www/attendance`, but it has no systemd unit any more (the `attendance.service` name now belongs to *this* app) and its database is no longer called `attendance_db` — those 35 tables were moved to **`attendance_db_retired_20260930`** on 2026-09-30. Do not deploy to `/var/www/attendance`, run anything from it, or query the retired schema unless the user explicitly asks for that instance by name. Archives: `/home/ubuntu/db_backups/2026-09-30/attendance_db.retired.sql.gz` (data) and `/home/ubuntu/retired_8000/` (its original unit file, the pre-rename `.env`, and the pre-rename live-DB dump).
>
> **The rename happened on 30 Sep 2026**: DB `attendance_db_staging` → `attendance_db`, unit `attendance-staging.service` → `attendance.service`, port unchanged at 8001. Nothing in the codebase referenced either name (the DB comes from `.env`), and all 100 tables moved with row counts verified against a pre-rename dump. The script that did it, with its rollback steps, is kept at `ops/rename_to_production.sh.completed`. **If you find documentation, a script, or a habit still saying `attendance-staging` or `attendance_db_staging`, it is stale — fix it rather than following it.**
>
> **Backups**: `ops/backup_db.sh` runs nightly at 02:17 via `/etc/cron.d/attendance-db-backup`, writing gzipped dumps to `/home/ubuntu/db_backups/nightly/` with 21 days of retention and logging to `/var/log/attendance-backup.log`. It refuses to rotate a dump into place unless mysqldump exits cleanly, gzip verifies, and the dump actually holds ≥50 tables. Check it is still running before trusting any restore plan.

```bash
# Restart the server (required after code changes) — this is the LIVE app
sudo systemctl restart attendance

# Check server status
sudo systemctl status attendance

# View live logs
sudo journalctl -u attendance -f
```

## Testing

Django's runner discovers `test*.py` inside each app, so the `tests_*.py` suites are picked up automatically.

```bash
python manage.py test                                    # everything — 308 tests, all green (SQLite, ~2.5 min)
python manage.py test attendance.tests_half_day_leave    # half-day leave end to end (29 tests)
python manage.py test payroll.tests_eos_lifecycle        # EOS lifecycle (D19/D22)
python manage.py test attendance.tests_deploy_script     # ops/deploy.sh against a scratch repository (21 tests; 2 need root, skipped otherwise)
PYTHONPATH=payroll python tests/eos_rules_test.py        # pure EOS rules, no Django (79 checks)
```

Database-backed tests run. They did not until 8 Oct 2026: two March-2026 branches each generated the same `RenameIndex` pair for `PayrollAdjustment`, `0004_merge_20260323_1523` merged them unreconciled, and a from-scratch `migrate` died with `ValueError: No index named payroll_adj_emp_ym_idx`. The duplicate pair was removed from `0005_rename_payroll_sub_emp_ym_idx_...` (`0003_rename_payroll_adj_...` already performs it on every path). Deployed databases were unaffected — both migrations were already recorded as applied there, and `migrate --plan` showed nothing to run after the edit.

To run the suite against **MySQL** (production's engine) rather than SQLite, point a settings module at a scratch database and grant `attendance_user` rights on its `test_<name>` database — the app user cannot create databases on its own. Never point tests at `attendance_db`.

`payroll/tests.py` is a re-export shim, not a suite: it imports `tests_sunday_entitlement` so that `manage.py test payroll.tests` — which people type out of habit — runs something, instead of reporting zero tests and looking green. `attendance/tests.py` is still an empty placeholder.

`tests/eos_rules_test.py` and `tests/eos_e2e_test.py` are **standalone sandbox scripts, not Django-runner suites** — the `_test.py` suffix is invisible to `manage.py test`. `eos_rules_test.py` imports `eos_rules` directly with no Django and no database; `eos_e2e_test.py` expects a separate `testproj` sandbox project and runs the real EOS models/services against stubbed attendance and payroll models. Neither runs against this project as-is.

Watch for sandbox tests that stub a seam instead of exercising it. A stub typed `deduction_type_meta()` as a dict when it really returns a list of tuples; the test passed against its own stub while the real call 500'd the whole payroll dashboard. See the comment at `payroll/views.py:3660`.

**Regression harness** — not a test suite but a drift detector against real data, and the fastest way to tell whether a payroll change moved a number it shouldn't have:

```bash
python manage.py payroll_snapshot --year 2026 --month 7 --write   # save baseline to payroll/regression_baselines/
python manage.py payroll_snapshot --year 2026 --month 7 --check   # compare current calc against it
```

No linting configuration exists.

## Environment Configuration

Copy `.env.example` to `.env` and configure:
- `SECRET_KEY`: Django secret key
- `ALLOWED_HOSTS`: Comma-separated list of allowed hosts
- `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`: MySQL connection (production only)

## Architecture

### Settings (Package)

Settings are organized as a Python package under `attendance_project/settings/`:
- `base.py` - Shared settings (middleware, apps, templates, logging, session config)
- `development.py` - Development overrides (SQLite, DEBUG=True, console logging)
- `production.py` - Production overrides (MySQL, security hardening, WhiteNoise, file logging)
- `__init__.py` - Defaults to development settings

Production uses `DJANGO_SETTINGS_MODULE=attendance_project.settings.production`.

### Apps

- **attendance/** - Main app: attendance tracking, employee management, leave requests, employee portal
- **payroll/** - Payroll dashboard, adjustments, bank submissions, deductions, payslips, and salary setup
- **attendance_project/** - Django project settings and URL routing

### Views (Modular Structure)

Views are split into modules under `attendance/views/`:
- `utils.py` - Shared utilities, constants, decorators, and helper functions
- `upload.py` - XLS/CSV file upload and processing
- `reports.py` - Attendance reports for in-house and remote employees; remote report also computes `team_summary` (total_employees, total_present, total_half, total_absent) for the KPI bar at the top of the page
- `downloads.py` - Excel report generation (openpyxl) with shared styles
- `employee_portal.py` - Employee portal (login, attendance view, leave/early-leave requests)
- `employee_management.py` - Employee CRUD operations with field allowlists
- `leave_management.py` - Leave request approval workflow
- `annual_leave.py` - Annual leave assignment by admin (paid/unpaid, with `AnnualLeave` model)
- `shift_management.py` - Special shift periods (e.g., Ramadan reduced hours) via `SpecialShiftPeriod`
- `api.py` - JSON API endpoints for frontend interactions
- `employee_profile.py` - Employee 360° profile for **both** employee kinds — `/employees/<person_id>/profile/` (in-house) and `/employees/remote/<extension_id>/profile/` (remote): onboarding checklist, employment/salary/employer-cost history, documents, recoverables, and a 12-month performance trend. Also owns `compliance_reveal` / `remote_compliance_reveal` (the audited "unmask one field" endpoint). See [Employee 360° Profile](#employee-360-profile)
- `compliance.py` - Read-only Compliance Watchlist (`/compliance/`, `/compliance/export/`). See [Compliance Watchlist](#compliance-watchlist)
- `user_management.py` - Django auth `User` account management for IT admins (`/user-management/...`), gated by `it_admin_required` rather than `superuser_required`. See [User Management](#user-management)

All view functions are re-exported from `attendance/views/__init__.py`.

**Key shared utilities in `utils.py`:**
- `MONTH_CHOICES`, `MONTH_NAMES`, `YEAR_RANGE`, `WEEKDAY_HEADERS` - Shared template constants
- `get_selected_month_year()` - Extract/validate month/year from request params
- `build_calendar_grid()` - Build calendar grid data for templates
- `get_holiday_data()` - Get holiday dates/names for a date range
- `count_holidays_in_range()` - Count Sundays and holidays up to a given day
- `get_approved_leave_days()` - Get approved leave day numbers for an employee
- `get_common_report_context()` - Build shared template context for report views
- `superuser_required()` - Single source of truth for the superuser check
- `require_post_json` - Decorator that enforces POST + JSON content-type on API views

**Bulk query helpers** (avoid N+1 in report views that iterate many employees):
- `get_bulk_employee_shifts(employees, date)` → `{employee_id: (shift_start, shift_end)}` — same 3-tier priority as `get_employee_shift_for_date` but in a single DB query
- `get_bulk_approved_leave_days(employees, start, end)` → `{employee_id: set_of_day_ints}`
- `get_bulk_annual_leave_non_working_days(employees, start, end, holiday_dates)` → `{employee_id: int}`

Use these instead of the single-employee variants whenever rendering a full month's report for all employees.

### Data Models

**Employee Tracking:**
- `BaseEmployee` (abstract) - Shared fields for both employee types, with date validation; includes `visa_provider` (choices: Jumbo, OnTime, Taamul; nullable — blank = own-visa employee), `salary_cycle_start_day` (default 21; see [Salary Cycle](#salary-cycle-pay-period)), and the **360° profile block** — `salary`, `designation`, personal details (`date_of_birth`/`gender`/`blood_group`), emergency contact, identity (`national_id`/`passport_*`), bank details, `profile_photo`, employment lifecycle (`employment_status`/`notice_date`/`relieving_date`), `onboarding_checklist`, plus the `profile_completeness` property. These lived on `Employee` alone until remote profiles were built; only `person_id`/`extension_id`, shift times and `reporting_manager` are still per-model (`Employee.reporting_manager` is a self-FK; `RemoteEmployee.reporting_manager` points at `Employee`, since remote staff report to an in-house manager)
- `Employee` - In-house employees with `person_id` from biometric machines
- `RemoteEmployee` - Remote employees with `extension_id` from phone system
- `AttendanceRecord` - Daily attendance for in-house (unique_together: employee+date)
- `RemoteCallRecord` - Daily call stats for remote (unique_together: employee+date). **Its stored `attendance_status` is what the calendar, portal and XLSX downloads show (payroll rescores the figures itself); `save()` always writes it alongside whatever `update_fields` were passed, because Django 5's `update_or_create` (both CSV upload paths) saves only the given fields — before 7 Dec 2026 a re-upload kept the first upload's status, so the calendar showed no-call days Present that payroll deducted. Read it through `RemoteCallRecord.objects.from_joining()`**: extensions are reissued when someone resigns and the phone system's monthly report prints the new name on the whole month, so a new joiner's rows include the previous holder's days. The rows stay stored (uploads and merges use plain `objects`), so correcting `joining_date` brings days back; a blank `joining_date` hides nothing. A day before joining (`RemoteEmployee.predates_joining`) is blank on every calendar, neither present nor absent, and the day editor refuses it. Pinned by `attendance/tests_reused_extension.py`
- `MonthlySummary` / `RemoteMonthlySummary` - Monthly aggregates
- `ShiftHistory` - Records shift type changes over time for in-house employees
- `EmployeeIDAlias` / `RemoteEmployeeIDAlias` - Alternate IDs for employee deduplication/merging

**Request Management:**
- `EarlyLeaveRequest` - On-duty/field visit requests with clean() validation ensuring exactly one employee FK is set; managed via the dedicated `/on-duty-requests/` admin page (`attendance/views/leave_management.py:on_duty_requests`), separate from the `LeaveRequest` workflow below
- `LeaveRequest` - 4 types (sick, medical, annual, casual) with clean() date validation. Dual-FK (`employee`/`remote_employee`, exactly one set) — remote staff raise leave from the employee portal too, and every scoring site (report calendar, portal, XLSX downloads, all three payroll paths incl. Method 2, EOS absence, leave-earnings, paid-leave report) reads both

  **Half-day leave** (`is_half_day` + `half_day_session` first/second half, migration `0077`; one date, `start_date == end_date`, worth 0.5 via `get_effective_days()`). Applied for from the portal's Full Day / Half Day toggle; not allowed on Sundays/holidays or on a date that already has a pending/approved leave. One rule at every scoring site: the leave covers half the day, so **attendance on the date makes it a full day** (no late, after-noon or half-day penalty) and **no attendance makes it a half day** (0.5 deducted), never a full absence and never a full paid-leave day. Remote "attendance" = the day's half-day talk threshold (Method 2: `HALF_DAY_THRESHOLD`, or `FRI_SAT_THRESHOLD/2` on Fri/Sat, regime `half_leave`; fixed-salary: a connected call — `utils.remote_half_leave_worked`). Every full-day leave reader filters `is_half_day=False` — `get_approved_leave_days`, `get_bulk_approved_leave_days`, `get_bridge_sunday_days` (so a half day never triggers the sandwich/bridge-Sunday rules), `payroll.views.approved_leave_dates`, `downloads._get_approved_leave_dates`, `services_leave_earnings.annual_leave_dates` — and the half days come from `utils.get_half_day_leave_dates` / `get_bulk_approved_leave_days(..., half_day=True)` / `payroll.views.half_day_leave_dates`. **A new site that reads `LeaveRequest` without that filter will pay a half-day leave as a whole day.** In `services_summary.compute` an unworked half-leave day also counts into `manual_half_days`, so payroll's fixed-salary exemption doesn't erase it. Payroll credits `0.5 × (half-leave dates − dates already a full day)`, so no date is credited more than one day. Leave balance counts 0.5 (`annual_leave_days_taken`); EOS absence counts 0.5.
- `AnnualLeave` - Admin-assigned annual leave blocks (paid/unpaid) spanning date ranges
- `Holiday` - Custom holidays (Sundays are auto-detected)
- `SpecialShiftPeriod` - Date ranges with modified attendance thresholds (e.g., Ramadan)

**Employee 360° Profile (`attendance/models.py`):**
- `EmploymentHistory` - Auto-diffed log of employment-field changes (designation, department, team, location, employment_status, reporting_manager), written by `employee_profile.py:_save_employment`. Dual-FK (`employee`/`remote_employee`)
- `SalaryStructure` - Approved salary revisions over time; saving a new one supersedes the prior approved row and syncs `salary`/`currency` on the employee. Dual-FK (`employee`/`remote_employee`). Remote employees have **no rows until a human enters a breakdown on the profile's Salary card** — the flat-gross path (`services_salary_structure.sync_salary_from_field_edit`, fired by Employee Management grid edits) stays in-house-only on purpose: it books the whole gross as `basic`, which is a documented approximation in-house but would make a remote employee's basic component look "known" to leave-encashment and gratuity, both of which read `basic`

  **`components_estimated` — the flag that stops a gross being read as a basic.** `sync_salary_from_field_edit` books the whole gross as `basic` because the grid knows one figure; until 30 Sep 2026 that fact lived only in prose inside `revision_reason`, so every consumer took `basic` at face value. Art. 29 leave encashment therefore computed its floor on the gross — about 2.5x the real basic — and a `%`-of-basic `DeductionRule` silently became `%`-of-gross. On this system that was ~AED 10,900 of overstated statutory floor across 8 leavers. The writer now sets `components_estimated=True`, and **`SalaryStructure.known_basic` is the access path for anything that must be TRUE about basic pay** — it returns `None` on such a row, which the statutory consumers already treat as *unevaluated*. `services_leave_earnings.wage_components()` and `services_deduction_rules` read it; EOS gratuity was never exposed (it reads `contract_salary` and refuses to fall back to `basic`). Display surfaces keep reading `basic` — the figures still sum to the gross actually paid — but carry `is_estimated`/`estimated_reason` so the badge on the dashboard and the amber note on the profile Salary card say the split is not on file. The flag is **stored, never inferred from shape**: `basic == gross` is also what a genuine all-basic package looks like, so guessing would overwrite a human's real answer with a doubt. `python manage.py flag_unsplit_salary_revisions` (dry-run by default, `--apply`, `--show-needs-breakdown`) backfilled the 38 pre-existing rows, identifying them by provenance (automated `created_by`, or the writer's own reason text) **and** flat shape — human-entered all-basic revisions are deliberately left alone. Guarded by `payroll/tests_unsplit_basic.py` (11 tests, no database), including one that fails if a future writer forgets the flag.
- `EmployerCostSetup` - Employer-side cost history per employee (used by payroll profitability calculations, see `services_profitability.py`)
- `EmployeeDocument` - Uploaded documents (e.g. visa, ID) per employee
- `Recoverable` - Amounts owed by an employee to the company; can be linked to a `DeductionEntry` for recovery

**Audit & Access Control (`attendance/models.py`):**
- `AuditLog` - Append-only audit trail for financial/role-changing actions. Deliberately decoupled from FKs (`app_label`/`model_name`/`object_id`/`object_repr` as plain fields, not `GenericForeignKey`) so it survives deletion of the audited row. `changes` is a JSONField of `{field: [old, new]}`. See [Audit Logging](#audit-logging)
- `UserProfile` - One-to-one with Django `User`; holds `is_it_admin`, per-user nav-section permissions (`allowed_sections`, `sections_restricted` against `NAV_SECTIONS`/`NAV_SECTION_KEYS` in `attendance/views/utils.py`), and `role` (`hr_admin`/`exec_director`/`manager`/`it`, default none). `role` is a **second, orthogonal** permission axis from `allowed_sections`: sections gate which *pages* a user may open; `role` (checked via `attendance/compliance_access.py`) gates which *compliance fields* (Emirates ID, IBAN, salary, etc.) they may see once there. A user can have the Employees section but no role, and will see zero identity/bank/commission data.

**Org/HR Master Data & Multi-Entity (`attendance/models.py`):**
- `Department`, `Team` (FK→`Department`), `Location`, `DesignationMaster` (FK→`Department`) — simple master lists intended to eventually replace the CharField choices on `BaseEmployee` (`department`, etc.); today they exist as standalone lookup tables managed only via Django Admin and are **not yet FKs from `Employee`/`EmployeeAssignment`** — those still copy the plain string.
- `Company` - A legal entity (e.g. Taamul, NAAS). Deliberately lean — holds only identity fields (`code`, `name`, `legal_name`, `trade_licence_number`, `establishment_number`, `default_labour_jurisdiction`); per-entity rules (leave, payroll, WPS, holidays) attach as `company` FKs on the tables that already own each concept rather than living here. User-addable via the UI with no hard-coded seed list — the system is migrating from an implicit single-tenant assumption to explicit multi-entity support, one phase at a time.

**Employee History, Assignments & Approvals (`attendance/models.py`):**
- `EmployeeAssignment` - Historical "who sat where, reporting to whom" record (dual employee/remote_employee FK + `company`, `effective_from`/`effective_to`, `is_current`, `department`/`team`/`location`/`designation` as copied CharFields, `reporting_manager`/`functional_manager`, `change_type`). Replaces the lossy pattern of overwriting single fields on the employee row directly. The only mutator is `services_assignments.open_assignment()` (closes the current row, opens the next, in one transaction); overlap is enforced in `clean()` rather than a DB constraint because MySQL can't express a partial unique index. Refuses backdating before the current assignment's start or into an already-closed (possibly already-paid-against) period.
- `EmployeeTimelineEvent` - Unified per-employee chronology, deduplicated via `dedupe_key`; written by `services_timeline.record()` (best-effort — never raises).
- `ApprovalChain` / `ApprovalChainStep` - Configurable approval sequence per `request_type` + `company` (role-ordered), with a catch-all fallback when no company-specific chain exists.
- `ApprovalRequest` / `ApprovalStep` - A frozen-payload request moving through its chain. `services_approvals.submit()` refuses to auto-approve when no chain is configured (missing config is a hard error, not a silent bypass); `decide()` enforces in-order, correct-role approval. Approve ≠ apply: once fully approved, a registered "applier" function executes the change and can fail independently (recorded in `apply_error`, not swallowed) — "approved but not yet applied" is a real, visible state.
- `services_transactions.py` (`promote()`, `transfer()`, `change_manager()`, `revise_salary()`, `change_status()`) is the intended replacement for direct field edits: each freezes proposed values into an `ApprovalRequest` instead of touching the employee row immediately. Notably, `revise_salary()` creates no `SalaryStructure` row at submit time — only the approved applier does, since `get_effective_salary_structure()` selects `status='approved'` and a pending row would risk paying an unapproved amount; approving a revision does not mark the prior `SalaryStructure` row superseded (only `effective_from` ordering matters), since that would break historical payslip lookups.
- **Maturity note**: this whole engine (assignments/approvals/transactions) is a built, migration-in-progress backend with only Django Admin (mostly read-only) exposure and idempotent dry-run-by-default backfill commands (`backfill_leave_ledger`, `backfill_timeline`) — there is **no dedicated frontend UI yet** (approvals inbox, assignment history screen). The legacy direct-field-edit path (`employee_management.py`, `employee_profile.py`'s `_save_employment`) is presumably still what's actually used day to day; treat this as additive/parallel, not the enforced path, until a UI exists.

**Identity, Leave Policy & Compliance (`attendance/models.py`):**
- `PersonScopedModel` (abstract) - Dual employee/remote_employee FK with a one-XOR-other `clean()` guard; base for the detailed HR record types below.
- `EmployeeVisa`, `EmployeeDependent`, `EmployeeInsurance`, `EmployeeMedicalFitness`, `EmployeeEducation`, `EmployeeQualification`, `EmployeePreviousEmployment` - Detailed HR records (subclass `PersonScopedModel`), each optionally linked to an `EmployeeDocument`. Managed via `attendance/services_identity.py` (`renew_visa()`/`cancel_visa()` never delete/edit old rows, only flip status — a legal record for government queries). **Not yet wired into the Compliance Watchlist** — `services_compliance.watchlist()` still reads expiries from `EmployeeDocument` only; `services_identity.expiring_identity()` is a separate, additive alerting surface until the two are deliberately merged.
- `LeaveType`, `LeavePolicy` (scoped by jurisdiction/company/category), `LeavePolicyVersion` (effective-dated statutory numbers, never edited in place — new version instead), `LeaveLedgerEntry` (signed-days ledger via `attendance/services_leave_ledger.py`). **Not yet the source of truth**: `payroll.services_leave_earnings.leave_summary()` (computed live from `AnnualLeave`/`LeaveRequest`) remains authoritative; `reconcile()` just reports the gap per employee until the two agree.
- `EmployeeReturnToWork` - Records return-from-leave separately from editing `joining_date`, per a past incident where the two were conflated.

**Payroll (`payroll/models.py`):**
- `PayrollAdjustment` - Monthly incentives/reductions per employee (both in-house and remote). **Legacy and closed to new entries** — a separate table from `DeductionEntry` that the Deductions ledger never reads. See [Payroll Adjustments](#payroll-adjustments-legacy-closed-to-new-entries) before touching anything that sums it.
- `Bank` - Bank with AED and optional INR per-account charge; `charge_for_currency()` returns the right rate
- `BankSubmission` - Per-employee-per-month submission count per bank; unique per (employee, bank, year, month). Every typed or uploaded count, a first count and an approver's own included, is held as a `BankSubmissionChangeRequest` until a second approver decides (`services_submission_approval.py`, 6 Dec 2026, tightened 12 and 13 Dec 2026); tracker imports apply directly. Counts for a **closed month** — the employee's salary marked paid, the month frozen, or its payroll run approved — cannot change at all, from the pop-up, the upload or an approval, and a pending request for one can only be rejected (`month_locked`; pinned by `PaidMonthLockTests`). To correct such a count, reopen the month first. **Exception, 13 Dec 2026 (bhoopal): the bank-count Excel upload** (source `upload`) into a closed month is saved, and what it does to pay is posted to the person's next open month as a `PayCorrection` (`services_corrections.apply_month_with_correction`); a non-approver's upload is still held and corrects when approved. The same holds for fingerprint and call-figure file uploads (`services_corrections.LateUploadBatch`: one correction per person and month, priced after the summaries are recalculated). Pinned by `payroll/tests_late_upload_corrections.py`.
- `DeductionEntry` - Deduction or addition (determined by `entry_type` property); can be split over N months; `installment_amount = total / split_months`; `is_active_in(year, month)` checks if a month falls in the split range
- `DeductionCarryover` - Auto-created when net salary would go negative; `overflow_amount` carries into the following month
- `ExchangeRate` - 1 AED = N units of foreign currency, stored per currency per month; to convert foreign → AED: `amount / rate`
- `GeneratedDocument` - Registry of every payslip/voucher; stable human-readable ref (`PS-XXXXX` / `PV-XXXXX`) via `ref` property
- `FrozenPayrollMonth` - Immutable JSON snapshot of a fully-computed payroll month; once frozen, dashboard serves from this snapshot instead of recalculating — freeze/unfreeze via `/payroll/api/freeze/` and `/payroll/api/unfreeze/`
- `PaidSalaryRecord` - Per-employee immutable payroll snapshot created when salary is marked as paid; stores full snapshot (attendance, deductions, commission, bank submissions, final salary) at the moment of payment — mark/unmark via `/payroll/api/mark-paid/` and `/payroll/api/unmark-paid/`. Supports **partial payment** (`amount_paid`, `payment_method`, `payment_date`, `payment_splits`): `effective_amount_paid` resolves legacy NULL rows (pre-partial-payment) to a full payment rather than misreporting them as unpaid; `is_partial` / `balance_due` are derived. `POST /payroll/api/add-payment/` (`add_partial_payment`) adds a further installment against an already-partial month without touching the locked `snapshot`/`final_salary`.
- `PayrollNote` - Append-only free-text note per employee (dual-FK), created manually via the Notes & Timeline modal
- `CommissionTierSettings` - Per-currency tiered DSA commission rule (`threshold` + `overflow_rate`); referenced by `Bank.charge_for_currency()`
- `PayrollRun` - One row per calendar month driving the lifecycle state machine via forward-only `advance()`. Since 12 Dec 2026 (bhoopal) it is `draft → review (Awaiting HR check) → checked (Awaiting approval) → approved (ready to pay) → paid → posted`: Accounts submits, HR checks, a super admin approves, and nobody signs two of those three steps of one month (super admins included); HR closes it as paid once every payment is confirmed; Accounts posts. `locked` is an old stage kept only so months already in it move on to paid. Rules live in `payroll/services_run_workflow.py`. `send_back()` returns a month to Draft with a reason. Each step now stamps its own field (`prepared_by`, `checked_by`, `approved_by`, `paid_by`, `posted_by`); rows advanced before that stamped the previous step's field, which `views_payroll_run._audit_trail` reads as such (a non-empty `reviewed_by` marks an old row); a control layer above `FrozenPayrollMonth`/`PaidSalaryRecord`, not a replacement for them. `services_payroll_rerun.reopen_run(year, month, actor, reason)` is the one sanctioned way to break the "immutable once locked" invariant — it deletes that month's `PaidSalaryRecord`s and `FrozenPayrollMonth` snapshot and resets the run to Draft, tracked via `reopened_count`/`reopened_by`/`reopened_at`/`reopen_reason` and a full pre-delete summary written to `AuditLog` (since that becomes the only remaining record). Requires a non-empty reason; doesn't touch `DeductionEntry`/`Loan`/carryovers (those are inputs, not outputs).
- `EmployeeTarget` - Monthly funded-accounts target per employee (dual-FK); achievement is derived at read time from `BankSubmission`, not stored
- `DeductionType` - Configurable deduction/addition category (replaces the old hardcoded choice list on `DeductionEntry`). Built-in types (`is_system`) can't be renamed/re-typed; a type with existing `DeductionEntry` history can't switch `entry_type` (would flip the sign of historical money) or be deleted. Managed at `/payroll/deduction-types/`.
- `DeductionRule` - A pre-entry advisory/blocking ceiling on deductions (`max_percent` of basic/gross and/or `max_amount`, scoped to one deduction code, to loans, or to everything; `enforcement` = block or warn). Evaluates to `pass`/`breach`/**`unevaluated`** (e.g. a %-of-basic rule can't evaluate for a remote employee with no `SalaryStructure`) — `unevaluated` is never silently treated as `pass`. This checks proposed/existing entries; it does **not** cap amounts during payroll calculation itself (that's an unbuilt future phase). Managed at `/payroll/deduction-limits/`.
- `Loan` / `LoanInstallment` - Interest-free salary-advance/loan tracker (statuses draft/active/settled/cancelled/on_hold). A `Loan` wraps a `Recoverable` 1:1 (`sync_recoverable()`) — `Recoverable` remains the single source of "what they owe"; `Loan` owns the repayment *schedule*. `split_principal()` rounds every installment down and dumps the remainder on the last one so installments always sum exactly to principal. Activating a loan posts one ordinary `DeductionEntry` per installment (`split_months=1` each, category `loan_repayment`) so individual months are independently waivable/skippable. `refresh_recovery()` marks an installment recovered only once its month's `PaidSalaryRecord` is paid **in full** (not partial). Managed at `/payroll/loans/`.
- `PaidHolidayDeclaration` / `PaidHolidayAward` - Admin declares a month's paid-holiday dates (Sundays auto-excluded); confirming writes one `DeductionEntry`-based award per employee at `(gross/period_days) × day_count` — the same divisor payroll uses for absence deductions, so a paid day and a deducted day are equal size by construction. `withdraw()` only removes entries for months not yet in a `PaidSalaryRecord`. Pure-commission employees are skipped (no fabricated rate). Managed at `/payroll/paid-holidays/`.
- `SundayEntitlementRecord` - Persisted per employee/year/month result of the Sunday-entitlement calculation (see `services_sunday_entitlement.py` below); `system_calculated_count` is immutable once written, HR overrides go in a separate `override_count`, both audited.
- `CommissionPlan` - Lookup table (not a hard-coded tuple) for an employee's commission-plan code; deliberately holds no rates itself, only the picklist — the commission engine owns the numbers.
- `EmployeePartnerBank` - Link table (not M2M) recording which partner banks an employee is assigned to, which is primary, and when — drives RO target-setting and the commission plan link. Dual-FK to support remote (DSA) employees, not just in-house.

### URL Structure

**Admin Panel:** `/` (upload), `/upload/multiday/` (multi-day Daily Report upload), `/upload/remote/`, `/upload/remote/monthly/`, `/report/` (in-house, plus `/report/download/` and `/report/download/employee/<id>/`), `/report/remote/` (remote, plus `/report/remote/download/` and `/report/remote/download/employee/<id>/`), `/employees/`, `/employees/<person_id>/profile/` (360° profile, plus `/employees/<person_id>/profile/compliance/reveal/`), `/employees/remote/<extension_id>/profile/` (the same profile for remote employees, plus `.../compliance/reveal/`; these routes are declared **before** the `<str:person_id>` ones in `attendance/urls.py` so `remote` isn't captured as a person_id), `/compliance/` (Compliance Watchlist, plus `/compliance/export/`), `/on-duty-requests/` (early-leave/on-duty request queue), `/leave-requests/`, `/annual-leave/` (plus `/annual-leave/add/`, `/annual-leave/<id>/delete/`), `/special-shifts/` (plus `/special-shifts/add/`, `/special-shifts/<id>/update/`, `/special-shifts/<id>/delete/`)

**Employee Management:** `/employees/update/`, `/employees/bulk-update/`, `/employees/merge/`, `/employees/delete/`, `/employees/link/`, `/employees/unlink/`

**User Management (IT admin only):** `/user-management/`, `/user-management/create/`, `/user-management/<user_id>/update/`, `/user-management/<user_id>/delete/`

**Employee Portal:** `/portal/` (dashboard), `/portal/login/`, `/portal/logout/`, `/portal/change-password/`, `/portal/early-leave-request/`, `/portal/leave-request/`, `/portal/api/my-requests/`

**APIs:** `/api/attendance/update/`, `/api/remote/attendance/update/`, `/api/pending-count/`, `/api/pending-requests/`, `/request/<id>/data/`, `/request/<id>/approve/`, `/request/<id>/decline/`, `/on-duty-requests/approve-all/`, `/leave/<id>/approve/`, `/leave/<id>/reject/`, `/set-period/`

**Payroll:** `/payroll/` (comprehensive dashboard, `payroll_dashboard` — see below), `/payroll/employees/` (salary setup), `/payroll/banks/` (plus API `/payroll/api/banks/` and `/payroll/api/banks/<id>/`), `/payroll/api/adjustments/`, `/payroll/api/remote-adjustments/`, `/payroll/api/submissions/<emp_type>/<id>/`, `/payroll/api/submissions/save/`, `/payroll/api/upload-submissions/` (bulk XLSX), `/payroll/api/deductions/add/`, `/payroll/api/deductions/autofill/`, `/payroll/api/recalculate/`, `/payroll/api/exchange-rate/save/`, `/payroll/api/commission-tier/save/`, `/payroll/api/freeze/`, `/payroll/api/unfreeze/`, `/payroll/api/mark-paid/`, `/payroll/api/unmark-paid/`, `/payroll/api/add-payment/` (partial payment), `/payroll/api/carryover/<id>/toggle-skip/`, `/payroll/api/employee/<emp_type>/<id>/update/`, `/payroll/payslip/<emp_type>/<id>/`, `/payroll/payslip-history/`, `/payroll/voucher/advance/`

**Payroll — Phase 9–D (each on its own `views_*.py` module, see [Payroll Phase Modules](#payroll-phase-modules)):** `/payroll/run/<year>/<month>/` (Payroll Run lifecycle), `/payroll/performance/<year>/<month>/` (Team Performance), `/payroll/profitability/<year>/<month>/`, `/payroll/management/` and `/payroll/management/<year>/<month>/` (Management Dashboard), `/payroll/audit-log/`, `/payroll/api/notes/<emp_type>/<id>/` and `/payroll/api/notes/add/` (Notes & Timeline), `/payroll/range-report/` (Range/Annual Report)

**Payroll — deduction/loan/holiday/headcount modules** (see [Newer Payroll Modules](#newer-payroll-modules) — these reuse the code-comment label "Phase 2/3/4", a **separate, unrelated numbering scheme** from the "Phase 9–D" modules above): `/payroll/deduction-types/` + `/payroll/api/deduction-types/{save,toggle,delete}/`, `/payroll/loans/` + `/payroll/api/loans/{preview,save,activate,cancel,waive,delete}/`, `/payroll/deduction-limits/` + `/payroll/api/rules/{save,toggle,delete}/`, `/payroll/paid-holidays/` + `/payroll/api/paid-holidays/{preview,confirm,withdraw}/`, `/payroll/api/paid-leave/` (read-only report), `/payroll/headcount/` (supports `?format=csv`)

### Authentication

**Admin Users:** Standard Django authentication (`@login_required`, `@user_passes_test(superuser_required)`). Login at `/login/`, redirects to `/report/`.

**Employee Portal:** Custom authentication using `portal_password` field (hashed with `make_password`). Session-based with `employee_id` stored in session. No Django User objects created.

### Frontend

Server-rendered templates with AJAX for admin approval workflows. No frontend build step.

Key patterns:
- One palette for the whole app since 13 Dec 2026 (bhoopal): charcoal `#1C1917` sidebar, orange `#F97316` accent, warm stone neutrals, and one meaning per colour (paid green, part paid / payment recorded blue, unpaid or draft grey, HR check amber, awaiting approval purple, approved teal, query red; money added green, taken off red; AED charcoal, INR sky, NPR amber). Tokens are on `:root` in `base.css`. The Employee Portal used to be blue; it now inherits the same tokens, and is told apart from the **Administrator Console** by its name and labels only. Use the tokens (`--primary-color`, `rgba(var(--primary-rgb), …)`), never a hardcoded accent, in anything both sides load. The admin login links back to the employee portal, but **the portal must never link to the admin login** (the user's decision, 24 Nov 2026 — security); pinned by `attendance/tests_portal_identity.py`
- Calendar grid components shared between admin and portal views
- AJAX form submissions with CSRF token headers for approval/decline actions
- Real-time polling for pending requests (30s interval)
- CSS versioning in templates via `?v=X` query params for cache busting

### Logging

Structured logging via Python `logging` module, configured in `settings/base.py`:
- Two loggers: `attendance` and `payroll`
- Development: console output only
- Production: console + rotating file (`logs/attendance.log`, 5MB max, 5 backups)
- All views use `logger = logging.getLogger('attendance')` for structured logging
- Key operations logged: uploads, login/logout, approval actions, attendance edits

### Error Pages

Custom error templates at `attendance/templates/`: `400.html`, `403.html`, `404.html`, `500.html`

### Other Components

- `attendance/context_processors.py` - `pending_requests_processor` makes pending on-duty request counts available to all templates for authenticated superusers
- `attendance/templatetags/attendance_extras.py` - Custom template filters: `is_in_list`, `dictsumby` (sums a key across a list of dicts or objects)
- `attendance/audit.py` - `log_audit()` / `diff_fields()` helpers for writing to `AuditLog`. See [Audit Logging](#audit-logging)
- `attendance/management/commands/recalculate_summaries.py` - Management command to rebuild monthly summaries
- `attendance/management/commands/backfill_leave_ledger.py` / `backfill_timeline.py` - Idempotent, dry-run-by-default (`--apply` to write) backfills for `LeaveLedgerEntry` and `EmployeeTimelineEvent` — see [Employee History, Assignments & Approvals](#data-models)
- `payroll/management/commands/convert_frozen_to_paid.py` - One-time migration converting `FrozenPayrollMonth` snapshots into per-employee `PaidSalaryRecord` entries, for the new dashboard's paid-record overlay; supports `--dry-run`

### XLS Upload Format

The biometric machine exports `.xls` files that are actually HTML documents (not binary Excel). `upload.py` detects this automatically via `is_html_excel()` (checks for `<html` in the first 500 bytes) and parses them with BeautifulSoup (`parse_html_excel()`), looking for a `<table class="Punch_Report">` with 11 columns per row. Standard `.xls`/`.xlsx` files are handled with pandas/xlrd. Both paths normalise into the same DataFrame before processing. If a file parses unexpectedly, check which path was taken.

There is also a separate **multi-day** upload path (`upload_file_multiday`, `/upload/multiday/`) for a "Daily Report" HTML export covering many days at once. It's detected via `is_daily_report_excel()` (looks for `Daily_Report` in the content) and parsed by `parse_daily_report_excel()`, which reads a 20-column-per-row `<table class="Daily_Report">` (columns include an embedded `Date` per row, unlike the single-day `Punch_Report` format) and reduces it to `Person ID`/`Name`/`Date`/`First-In`/`Last-Out`.

Employee/person IDs are normalized by `_clean_id()`, which also strips leading zeros from purely numeric IDs (`"00000008"` → `"8"`) so both formats exported by the biometric machine match the same stored employee.

Remote call-stat CSV uploads (`upload_remote_call_stats`) go through `_parse_remote_daily_csv()`, which transparently handles two report formats: an old format with the header on row 1, and a newer format with 4 metadata rows before the header and renamed `Total Ring Time`/`Total Talk Time` columns (normalized back to `Total Ring Duration`/`Total Talk Duration`).

### Employee Lookup Strategy (XLS Upload)

When processing XLS uploads (`upload.py:_lookup_or_create_employee`), the system uses a tiered strategy to prevent duplicate employee creation. Confirmed employees (those with `tcr_id` set) take priority at every tier:

- **Tier 0**: Exact match on `person_id` + `name` (fast path)
- **Tier 1a**: Confirmed employee (`tcr_id` set) matched by name — updates `person_id` if it changed, archives old ID as an alias
- **Tier 1b**: Confirmed employee matched by `person_id` + `name`; if `person_id` matches but name differs, treats it as a reassigned machine slot (creates a new record)
- **Tier 2**: Active employee without `tcr_id` matched by name — updates `person_id` and archives old ID; if multiple match, uses most recently updated
- **Tier 3**: Check `EmployeeIDAlias` history for active employees (name must also match, otherwise treats as reassigned ID)
- **Tier 4**: Create new employee record

This is critical when the same `person_id` is reused (leavers' machine slots reassigned) or employee names have changed.

### Attendance Status Calculation

**In-house employees:**
- Green (Present): On time with full day
- Yellow (Late/Early): Late arrival (before 12:00) OR early departure
- Orange (Half Day): Arrival after 12:00
- Red (Absent): No attendance record + not holiday/Sunday
- Blue (Paid Leave): Approved leave request, or `AttendanceRecord.is_paid_leave=True` set directly on the record (not deducted from salary)
- Purple (Holiday): Sunday or custom holiday
- **WFH override**: `AttendanceRecord.is_work_from_home=True` always counts as full-day Present, regardless of punch times
- **Fixed salary override**: `Employee.is_fixed_salary=True` means punch-in alone counts as Present (no punch-out or duration threshold required)
- **Manual half-day override**: `AttendanceRecord.is_half_day=True` (the calendar day editor's "Half Day" button/checkbox) counts the day as half a day worked whatever the punch times say, and the day is never *also* counted late. It is checked **before** the after-noon rule, the WFH override and the fixed-salary override in all five places that score a day — `services_summary.compute`, `reports._compute_inhouse_calendar`, `downloads.py`'s per-employee sheet, the employee portal calendar, and payroll (`_get_inhouse_payroll_row` on both the calendar-month and cross-month branches, plus the two in-house `_get_sales_payroll_row` branches) — because it is a human overriding the evidence rather than another inference from it. `compute()` returns `manual_half_days` alongside `half_days` for exactly this reason: payroll discards *inferred* half days for fixed-salary employees but must honour marked ones. The flag survives XLS re-uploads (the upload writes only punch times). The editor previously "marked" a half day by writing a fake 12:30 arrival, which rewrote the punch record and could not mark a half day at all on a Saturday or for a fixed-salary employee.
- **Training day**: `AttendanceRecord.is_training_day=True` (the same day editor's "Training" button/checkbox) is the *same* half day of work under a second label — every scoring site treats the two identically, and no summary or payroll figure counts training separately. It exists so the calendar can colour training (violet, `status-training`) apart from an ordinary half day (yellow). Because the two must never diverge, no scoring site tests either flag directly: they ask `AttendanceRecord.is_manual_half_day` (or `MANUAL_HALF_DAY_Q`, its queryset form, both in `attendance/models.py`), and a new site that tested only `is_half_day` would silently pay a training day in full. Half Day, Training Day, WFH and Paid Leave are mutually exclusive in the editor.

**Remote employees:**
Status auto-calculated on save via `calculate_attendance_status()` based on talk duration and weekday:
- Mon-Thu: <45min=Absent, 45-89min=Half, >=90min=Present
- Friday: <30min=Absent, 30-59min=Half, >=60min=Present
- Saturday: <=20min=Absent, 21-44min=Half, >=45min=Present
- **Fixed salary override**: `RemoteEmployee.is_fixed_salary=True` means one **connected** call — at least one answered call or any talk time — counts as Present regardless of talk duration (HR can still mark the day Half Day or Absent — see [Remote Attendance Inline Editing](#remote-attendance-inline-editing)). Unanswered / busy / failed dials alone are **absent** (changed 3 Nov 2026: a day of 2 unanswered dials and 0 minutes was showing Present). The rule is `RemoteCallRecord.has_connected_call`, read by the status-on-save, payroll, EOS absence and half-day-leave sites; pinned by `attendance/tests_fixed_salary_remote_activity.py`. Stored statuses were re-saved only for unpaid months — paid/frozen months keep what was paid

Default thresholds can be overridden per period via `SpecialShiftPeriod` remote threshold fields.

### Bridge Sunday Rule

A Sunday that falls between an approved-leave Saturday and an approved-leave Monday is treated as an **unpaid absent day** in payroll (one `daily_rate` deducted), even though it is normally a holiday. This bridges the gap so employees cannot claim a free Sunday by surrounding it with leave days.

Logic lives in `attendance/views/utils.py:get_bridge_sunday_days()`. It checks both `LeaveRequest` and `AnnualLeave` (both in-house and remote). The two sources are handled differently:
- **`AnnualLeave` spans**: any Sunday that falls anywhere inside the span is excluded from the bridge count (not just Sundays flanked by leave on both sides) because the payroll calculation's `annual_leave_extra_deduction` already charges `(100 − salary_pct)%` for non-working days within the span — counting them again here would be a double deduction.
- **`LeaveRequest` spans**: Sundays within the span are **not** excluded and are still counted as bridge Sundays, because `LeaveRequest` records are not charged by any other mechanism.

### Salary Cycle / Pay Period

Each employee has a `salary_cycle_start_day` (default `21`). This controls the date range used for attendance calculation in payroll:

- **`cycle_start_day = 21`** (default): period is the 21st of the previous month to the 20th of the current month. This is a cross-calendar-month period, so `MonthlySummary` (which is calendar-month only) cannot be used. Attendance is computed directly from `AttendanceRecord` rows for the period.
- **`cycle_start_day = 1`**: period is the 1st to last day of the current month (standard calendar month). `MonthlySummary` is used when available.

Helper: `_get_employee_pay_period(cycle_start_day, year, month)` in `payroll/views.py` returns `(period_start, period_end, days_in_period, total_holidays)`. Both `_get_inhouse_payroll_row` and `_get_sales_payroll_row` accept `period_start`/`period_end` to support custom cycles.

**Effective-dated history (3-tier)**: `Employee.salary_cycle_start_day`/`RemoteEmployee.salary_cycle_start_day` remain a live "current value" field (still what every non-date-aware read site shows), but the actual pay period for a given calendar month is computed by `attendance/services_salary_cycle.py:get_employee_pay_period(employee, year, month)` — the single funnel point consumed by `payroll/services_payroll_engine.py:get_pay_period()` and the other pay-period call sites in `payroll/views.py` (`download_payslip`, `payroll_dashboard`, `mark_paid_salary`). Three tables feed it, each keyed by an exact `effective_date` (not just a month): `SalaryCycleHistory` (one employee's own override), `SalaryCycleGroupDefault` (one payroll group's cycle — see below) and `SalaryCycleDefault` (company-wide, e.g. "from 2026-07-21 use day 21"), with the legacy field as the pre-history fallback. **All three are merged into a single chronological timeline** (`_merge_points()`): the entry with the latest `effective_date` on or before a given day governs that day, regardless of which table it came from — a group entry supersedes an employee's own earlier override, and is superseded by a later one in turn. Tier is only a tie-break between entries sharing one exact date (employee > group > company). With zero rows anywhere, resolution is identical to reading the field directly.

This replaced an earlier "tier masking" rule under which a personal override, once present, permanently stopped the broader tiers from being consulted for that employee — which made a backdated group change silently no-op for anyone previously touched individually, with nothing on screen explaining why.

**Groups**: `SalaryCycleGroupDefault.group` is one of 5 keys matching `payroll/services_payroll_engine.py:SECTION_LABELS` — `admin_inhouse`, `admin_remote`, `sales_fixed_inhouse`, `sales_fixed_remote`, `sales_perf` (`sales_perf_method2` is deliberately excluded: it's the same remote employees as `sales_perf` recalculated for display, not a separate population). Migration `0067` split the former single `sales_fixed` group, **forking** each existing row into both new groups rather than renaming one — a surviving `sales_fixed` row would be looked up under a key nothing resolves to, dropping the group tier out of `_merge_points()` silently. Membership is computed live, never stored, by `classify_employee_section(employee)` / bulk `classify_employees_bulk(employees)` (department / `is_fixed_salary` / `tcr_id` dedup — the same rules `select_employees()` uses to build the dashboard sections).

Day-precision matters: a cycle change is clipped, not just switched, so no calendar day is ever paid twice or skipped. `get_employee_pay_period()` computes each month's period end independently (the natural shape of whichever cycle governs by that month's last day, clipped early if another change starts before that natural end), then sets that month's period start to exactly one day after the *previous* month's computed end — guaranteeing every day belongs to exactly one period regardless of what day of the month `effective_date` falls on. A change that doesn't land on a "clean" boundary (e.g. switching to a 21st-cycle on the 15th) produces one shorter- or longer-than-normal transition month rather than a gap or overlap. `get_employee_pay_periods_bulk()` is the batched variant for a whole payroll run (a fixed small number of queries regardless of employee count).

Mutations go through `set_employee_cycle_override()` / `set_group_cycle()` / `set_default_cycle()` only (upsert by `(person-or-group-or-default, effective_date)`; never blocks on an already-paid/frozen month, just attaches a non-fatal `.warning` to the returned row — a hard block here turned out to constantly trip on ordinary edits in an active system, since almost any past month has *some* paid employee).

**The legacy field must never drift from what resolves.** Every mutation (and every `delete_latest_*`) ends by calling `services_salary_cycle.resync_legacy_cycle_field(s)()`, which points `salary_cycle_start_day` at what the merged timeline resolves *today* — not at the newest row, which a later entry from a broader tier can outrank. This is not tidiness. Every edit screen renders the cycle from that field and resubmits it on save, so once the two disagree, saving an employee for an unrelated reason resubmits a day that no longer resolves, which reads as a deliberate change and writes a dated override nobody asked for — dated that day, credited to whoever pressed Save, with no note. That is what produced a run of phantom "full month from &lt;today&gt;" entries in Sept 2026 (turning a 21st-cycle Admin employee's September into a 41-day period): a group default was added without touching anyone's field, and deleting a personal override used to leave the field on the deleted row's day. Three guards now stand together — the Employee Management popup sends the cycle only when it was actually changed (and sends the effective date and note with it, instead of silently substituting today); `set_employee_cycle_override`'s no-op skip treats a value equal to *either* the resolved day or the displayed field as an echo, never a change (a deliberate same-day pin goes through the dedicated add-entry action, which passes `allow_noop_skip=False`); and the resync above removes the drift that makes an echo look like a change. `python manage.py fix_phantom_pay_cycle_rows` (dry-run by default, `--apply` to write) cleans up rows the bug already wrote: it only deletes a row that has no note, is dated its own creation date, is that employee's latest, touches no locked month, and *contradicts* the group/company-resolved cycle — rows that change no pay period are reported as inert and kept.

**Where it's managed**: the **Pay Cycle Management** page (`/payroll/pay-cycle/`, `payroll/views_salary_cycle.py:pay_cycle_management`, gated `'payroll'` section, linked from the sidebar's Compensation group) has two tabs — **Groups** (all 4 groups, each with its own add/delete timeline) and **Company Default**. Per-employee overrides stay in the Employee Management edit popup's Payroll tab and the Employee Profile → Bank section — both now display a 3-source timeline (Employee override / Group default / Company default) alongside the add form. The legacy `/payroll/employees/` template is dead (that URL redirects to `/employees/`) and was not kept in sync with any of this.

### Remote Attendance Inline Editing

Admins can edit remote call records directly from the remote attendance report. The new API endpoint `POST /api/remote/attendance/update/` (`update_remote_attendance` in `api.py`) accepts `employee_id`, `date`, `talk_minutes`, and `answered_calls`. It upserts a `RemoteCallRecord` and returns the recalculated `attendance_status`. The remote report template renders an edit icon on each day cell and a modal form wired to this endpoint.

The modal also has Present / Half Day / Absent buttons. **Present, Half Day and Absent are all stored marks**: `RemoteCallRecord.manual_status` (`present`/`half_day`/`absent`, blank = score from the call figures, migrations `0078`/`0079_remotecallrecord_manual_present`), the remote counterpart of the in-house hand-marked half day. A mark is a human overriding the evidence, so it outranks every talk-time and connected-call rule at every scoring site: `calculate_attendance_status()` (hence the stored status, both calendars and the XLSX downloads), the fixed-salary and pre-Method-2 branches of `_get_sales_payroll_row`, `compute_sales_performance_v2_days` and its pay loop (a marked Friday/Saturday pays half even though that regime has no half state of its own), EOS absence and `remote_half_leave_worked`. Fixed-salary sites read `RemoteCallRecord.counts_as_worked`, not `has_connected_call`, and any `.only()` feeding them must load `manual_status`. The call figures stay untouched under a mark, and CSV re-uploads write only call fields, so a mark survives them. Before marks existed the buttons faked talk minutes, which could not reach a half day for fixed-salary staff or on a Method 2 Friday/Saturday, and an Absent that zeroed the figures was undone by the next upload. On an approved half-day leave a marked half is a full day (the other half was worked) and a marked absence leaves the leave's half. `update_remote_attendance` refuses marks on Sundays, holidays and full approved leave days, and audits every mark change. Clicking the highlighted button removes the mark. Present became a mark on 7 Dec 2026 (people sometimes work a day without calls): it used to fake talk minutes, which the next CSV upload overwrote, silently turning HR's "worked" back into a deduction. A marked present day is a full day at every site (`counts_as_worked`, both pre-Method-2/fixed payroll branches, Method 2 classification `full`, half-day leave → full). Pinned by `attendance/tests_remote_manual_mark.py` and `attendance/tests_remote_present_mark.py`.

### Hand-Mark Approval

A hand mark (in-house Half Day / Training, remote Present / Half Day / Absent) changes pay, so since 6 Dec 2026 (bhoopal) it is held as a pending `AttendanceMarkRequest` (migration 0080) and the stored mark is left unchanged; since 13 Dec 2026 (standing rule) that includes an approver's own mark (`services_mark_approval.needs_approval` is always true), and nobody approves their own request. The rest of the edit (punch times, call figures) still saves. `update_attendance` and `update_remote_attendance` call `services_mark_approval.request_mark`; a super admin's own mark applies at once and supersedes any pending request for that day. Super admins approve or reject (a reason is required) at `/mark-approvals/`; the sidebar shows a badge and every admin page shows a banner while requests wait. Every step is audited. Pinned by `attendance/tests_mark_approval.py`. Remote **Present** is held the same way since it became a mark on 7 Dec 2026 (`AttendanceMarkRequest.MARK_PRESENT`, migration `0085`); **typed call figures are held too** (13 Dec 2026, migration `0092`: `figures_change` + previous/requested talk minutes and answered calls on the same request): from anyone who can't approve nothing on the day changes, and no record is created, until an approver accepts; approval keeps the seconds of an unchanged figure. An approver's own figures apply at once and are audited ("Remote call figures typed by hand"). CSV uploads stay direct. **Typed punch times and WFH are held too** (phase 4, 12 Dec 2026, migration `0088`): the in-house editor sends a change of `first_in`/`last_out` or the WFH flag through the same request (`MARK_WFH`, `punch_change` + previous/requested times), the stored day stays as the fingerprint upload left it until an approver accepts, and a day with no record gets none until then. An approver's own edit applies at once and is audited ("Attendance edited directly").

**Two `attendance` migrations are numbered 0079.** `0079_remotecallrecord_manual_present` was written on the live server on 7 Dec 2026, a day after GitHub's `main` had gained `0079_org_department_country` to `0083`. `0084_merge_20261207_1157` joins the two branches: the live database has the first applied, a database built from GitHub the second, and `migrate` brings either to the same end. Neither branch touches the other's tables, so the order does not matter. Do not renumber either file.

### Audit Logging

`attendance.AuditLog` is a cross-app audit trail written to by both apps. `log_audit(actor, action, instance, changes=None, note='')` (`attendance/audit.py`) never raises — failures are caught and logged so a broken audit write can never block the real mutation.

Two wiring styles are used, depending on whether the call site has a real `request.user`:
- **Explicit calls** (preferred, real actor attribution): `attendance/views/employee_profile.py` (salary/cost/recoverable saves), `attendance/admin.py` (`save_model`/`delete_model` overrides), `payroll/models.py` (`PayrollRun.advance()`).
- **Signal fallback** (`payroll/signals.py`, wired via `PayrollConfig.ready()`): `pre_save`/`post_save`/`post_delete` on `DeductionEntry` only, logged as `actor='system'`, because that model is edited exclusively from the legacy `payroll/views.py` monolith with no call site that has a real user in scope.

Browse the trail at `/payroll/audit-log/` (`payroll/views_audit.py`, filterable by model/actor/action/date-range).

### Employee 360° Profile

`attendance/views/employee_profile.py` renders a full profile: onboarding checklist, employment/salary/employer-cost history, documents, recoverables sub-ledger, and a 12-month performance trend (lazily imported from `payroll.services_performance.person_trend` inside the function body to avoid an import cycle between the two apps).

**Both employee kinds.** `employee_profile(request, person_id)` and `remote_employee_profile(request, extension_id)` are thin resolvers over one shared `_render_profile(request, person)` — deliberately one body, not two, since a parallel implementation would drift invisibly (nobody opens both pages side by side). Kind-dependence is confined to four helpers at the top of the module: `_is_inhouse` / `_kind` (`'inhouse'|'remote'`, the string the payroll services already take) / `_scope` (dual-FK filter+create kwargs — **every** person-scoped read and write goes through it, because `employee=person` on a remote employee doesn't raise, it just silently matches nothing) / `_profile_url` + `_reveal_url`. The template gets `profile_url`, `reveal_url`, `person_kind`, `is_inhouse` and `identifier` in its context, so all 22 section includes are kind-agnostic and read only `profile_url`.

Genuinely different for remote employees, rather than merely rendered differently:
- **Reporting manager** — the dropdown lists in-house employees for both kinds; self-exclusion is applied in-house only (a `RemoteEmployee` pk is a different table's pk).
- **Salary structure** — see the `SalaryStructure` note in [Data Models](#data-models).

POST with `?section=<name>` dispatches to one of 10 section-specific JSON save handlers (`personal`, `contact`, `identity`, `employment`, `salary`, `bank`, `cost`, `document`, `recoverable`, `onboarding`) via `_handle_section_post`. Notably: `_save_employment` auto-diffs tracked fields into `EmploymentHistory`; `_save_salary` supersedes the prior approved `SalaryStructure`, syncs `Employee.salary`/`currency`, and audits the change.

### User Management

`attendance/views/user_management.py` manages Django auth `User` accounts (create/update/delete + paired `UserProfile`) for IT admins, gated by `it_admin_required` (narrower than the general `superuser_required` used elsewhere — requires `UserProfile.is_it_admin`). Guards against removing/self-deleting the last active superuser. Per-user section access is stored on `UserProfile.allowed_sections`/`sections_restricted` against `NAV_SECTIONS`/`NAV_SECTION_KEYS` (`attendance/views/utils.py`) — this is the nav-based permission system that gates access to sections like `'payroll'`, `'management'`, and `'audit_log'` across both apps. `UserProfile.role` (see [Compliance Watchlist](#compliance-watchlist)) is a separate field-level permission axis and is not managed by the section-grant UI in the same way.

### Compliance Watchlist

`attendance/views/compliance.py` (`/compliance/`, plus CSV export at `/compliance/export/`) is a **read-only** cross-staff dashboard: 90/60/30-day expiry bands for tracked documents, plus compliance-review and probation-review due-dates, gated by the `'employees'` section grant (same as Employee Management).

Visibility is decided entirely server-side by `attendance/compliance_access.py`, keyed off `UserProfile.role` (`hr_admin`/`exec_director`/`manager`/`it`) rather than sections — a value the viewer's role may not see is never put into the template context at all (not hidden with CSS/`{% if %}`, which would still leak it into page source). Three questions are answered independently per field group: `can_view` (may this role know the field exists), `is_masked` (Emirates ID/IBAN are masked for everyone who can see them at all), `can_reveal` (may this role request the full value). Revealing a masked value goes through `POST /employees/<person_id>/profile/compliance/reveal/` (`employee_profile.py:compliance_reveal`, with `remote_compliance_reveal` at the remote path), which writes an `AuditLog` **view** entry on every call — reading an identity number is treated as an event that must be answerable later, not just a display toggle.

`services_compliance.py:watchlist()` currently reads document expiries from `EmployeeDocument` only — it does **not** yet consult the newer `EmployeeVisa`/`EmployeeInsurance`/etc. tables (see [Identity, Leave Policy & Compliance](#data-models)); that's deliberate, temporary duplication pending a reconciliation pass.

### Payroll Phase Modules

Newer payroll functionality (Phases 9–D) is deliberately kept out of the `payroll/views.py` monolith, each phase in its own `views_*.py` + optional `services_*.py` pair. All follow the same pattern: `@login_required` + `@user_passes_test(section_required('<section>'), login_url='/report/')`, deferred imports inside function bodies, and a locally duplicated `MONTH_NAMES` list per file rather than a shared constant.

- **Phase 9 — Payroll Run** (`views_payroll_run.py`, `/payroll/run/<year>/<month>/`): renders the `PayrollRun` lifecycle page with an "exception centre" (`_build_exception_report`: blockers for missing salary structure/bank details/exchange rate; warnings for inactive employees with active deductions, orphaned `Recoverable`s). POST `action=advance` moves the run forward one stage; `action=save_notes` saves free text.
- **Phase 10 — Team Performance** (`services_performance.py` + `views_performance.py`, `/payroll/performance/<year>/<month>/`): aggregates `BankSubmission` vs `EmployeeTarget`. `month_performance()` returns rows + team rollups; `person_trend()` returns a 12-month series (consumed by the Employee 360° Profile); `status_for_pct()` buckets into achieved/near/below/no_target.
- **Phase 11 — Profitability** (`services_profitability.py` + `views_profitability.py`, GET-only, `/payroll/profitability/<year>/<month>/`): Total Cost / Contribution / ROI% / Cost-per-account per agent in AED (Cost = Salary + `EmployerCostSetup` + Commission; revenue from `Bank.revenue_per_account`). Agents whose currency has no `ExchangeRate` for the month are flagged `fx_missing=True` and excluded from AED totals rather than zeroed. Tiered INR/NPR commission is intentionally not modeled here (v1, flat rates only).
- **Phase 12 — Management Dashboard** (`services_management.py` + `views_management.py`, GET-only, `/payroll/management/` redirects to the current month, `/payroll/management/<year>/<month>/`): rolls up Phases 9–11 into one executive snapshot (`management_snapshot()`) — KPIs, top/bottom performers and contributors, an alerts list, and data-health metrics. Gated by a distinct `'management'` section grant. Does not duplicate business math from the other phases.
- **Phase 13 — Audit Log** (`views_audit.py`, GET-only, `/payroll/audit-log/`): see [Audit Logging](#audit-logging).
- **Phase C — Notes & Timeline** (`views_notes.py`, `/payroll/api/notes/...`): builds a merged per-employee timeline from `PayrollNote` rows, `DeductionEntry` audit events (matched via `AuditLog.object_repr` string-prefix — a fragile coupling worth knowing about if audit log formatting ever changes), `PaidSalaryRecord` mark-as-paid events, and `DeductionCarryover` create/skip events.
- **Phase D — Range/Annual Report** (`views_range_report.py`, GET-only, `/payroll/range-report/`): aggregates already-paid `PaidSalaryRecord.snapshot` JSON across a date range/annual/multi-month/since-joining selection. Deliberately reports only on locked snapshots rather than recomputing, so it can never drift from what was actually paid; each row shows "N of M months included" to surface gaps instead of hiding them.
- **`services.py`** (shared, no phase of its own): `get_effective_salary_structure()`, currency conversion helpers (`convert_amount()`, `convert_employee_deduction_currency()`) used by both the profile view and payroll views.

### Newer Payroll Modules

A second, later batch of `views_*.py`/`services_*.py` pairs, none of which replace anything above — all additive, all built on **`services_payroll_engine.py`**, a read-only wrapper around `payroll/views.py`'s private `_get_inhouse_payroll_row`/`_get_sales_payroll_row`/`_attach_gross_breakdown` (`get_pay_period()`, `calculate_employee_payroll()`, `select_employees()`, `build_all_sections()`). New payroll code should import from this module, not reach into `payroll.views` private helpers directly — it's the intended (partial) extraction seam out of the monolith. `select_employees()` also codifies, in one place, the dashboard's 6 sections (`admin_inhouse`, `admin_remote`, `sales_fixed_inhouse`, `sales_fixed_remote`, `sales_perf`, `sales_perf_method2`) and the `tcr_id` in-house-wins dedup rule. Sales (Fixed Salary) was a single combined section until it was split by employee kind to match Admin; `SECTION_SALES_FIXED` ('sales_fixed') survives as a legacy key for reading pre-split data only — nothing classifies into it.

**Note on numbering**: these modules' own code comments label themselves "Phase 2", "Phase 3", "Phase 4" etc. — this is a **separate, unrelated numbering scheme** from "Phase 9–D" above (both exist in the same codebase, numbered independently by whoever wrote each batch).

- **Deduction Master ("Phase 2")** (`views_deduction_types.py`, `/payroll/deduction-types/`): admin CRUD for `DeductionType`, the category picklist the rest of payroll draws from. The one setting most likely to silently break itemized-vs-total consistency: `rolls_up_to_other` determines which dashboard column a type's amounts land in.

  **What the Add Deduction form offers is narrower than what exists** (migrations `0042`/`0044`, on the operator's instruction): `leave_deduction`, `late_deduction`, `paid_holiday`, `loan_repayment` and `visa_status_change` all have `allow_manual_entry=False`, so the form offers only Advance / Clawback / Other Deduction and Previous Month Balance / Paid Leave / Others. Two different reasons are mixed in that set, which is why the rejection message is generic rather than claiming payroll computes them: the first four are written by something else, while nothing writes `visa_status_change` — a visa cost is now raised on the Loans page under purpose "Visa Cost", getting a schedule and a `Recoverable` instead of a lump entry. Payroll derives the first two from attendance and the last two are written by the Paid Holidays and Loans modules; every one is still deducted or added exactly as before, and every historical entry keeps its category. `requires_note=True` on every type, so a hand-entered deduction now needs a note. All of it is editable back on the Deduction Types page without a migration. Note that the automated writers (`services_loans.py:167`, `services_paid_holidays.py:269`) create `DeductionEntry` rows **directly** — `allow_manual_entry`/`requires_note` are enforced only in `views.py:add_deduction`, which is why turning a type off there doesn't break the module that writes it.

  `last_month_balance` displays as **"Previous Month Balance"**; the code is unchanged and is still `last_month_balance` everywhere in data, payroll, payslips and snapshots.
- **Loans ("Phase 3")** (`services_loans.py` + `views_loans.py`, `/payroll/loans/`): see `Loan`/`LoanInstallment` in [Data Models](#data-models) above. `Loan.PURPOSE_CHOICES` is what is **valid**; `Loan.CREATABLE_PURPOSES` is what the new-loan form **offers** — the two are derived from one module-level list so they cannot drift. `advance` is valid but not offered: a salary advance belongs on the Deductions tab as an `advance` `DeductionEntry`, where it has its own summary column, rather than posting as `loan_repayment` into "Other". The 5 existing loans carrying `advance` are untouched and keep their label, and `openEdit` in `loans.html` re-injects a retired purpose so editing such a draft can't silently re-file it.
- **Deduction Rules ("Phase 4")** (`services_deduction_rules.py` + `views_rules.py`, `/payroll/deduction-limits/`): see `DeductionRule` in [Data Models](#data-models) above. `check_proposed()` is the entry point a deduction-creation form should call before saving; `check_month()` drives the pre-payroll breach-check screen.
- **Leave Earnings** (`services_leave_earnings.py`, library only, no URL yet): UAE Art. 29 leave-value calculator (accrual/balance/encashment), separate from payroll's day-to-day deductions. Computes **two** encashment figures side by side — `encashment_policy` (company rule, defaults to matching `AnnualLeave.salary_percentage`) vs `encashment_statutory` (Art. 29 floor: 100% of *basic*, not gross) — and deliberately returns `None`, never `0`, when the basic salary is unknown, since a fabricated basic could become a real termination payout.
- **Paid Leave report** (`services_paid_leave.py`, `POST /payroll/api/paid-leave/`, view in `views_paid_holidays.py:paid_leave`): read-only — computes nothing new, just surfaces what the payroll engine already did for protected-absence deductions and annual-leave compensation as a per-employee report.
- **Sunday Entitlement** (`services_sunday_entitlement.py` + `services_sunday_entitlement_db.py`, library + model only — **no URL/view wired up yet**): a deliberate two-layer split, not competing implementations. `services_sunday_entitlement.py` is a pure, Django-free function (`calculate_sunday_entitlement`) taking dates in and returning a per-Sunday verdict; `services_sunday_entitlement_db.py` is a thin Django wrapper (`entitlement_for`, `save_entitlement`, `apply_override`) persisting into `SundayEntitlementRecord`. Key rule: a Sunday counts only *strictly after* joining/rejoining (`>`, never `>=`).
- **Paid Holidays** (`services_paid_holidays.py` + `views_paid_holidays.py`, `/payroll/paid-holidays/`): see `PaidHolidayDeclaration`/`PaidHolidayAward` in [Data Models](#data-models) above.
- **Sales targets and contests** (`services_target_ramp.py`, `services_contests.py`, `views_targets.py`; `/payroll/targets/`, `/payroll/contests/`): bhoopal's new-joiner target rule (6 Dec 2026) for remote, target-based (foreign-currency, Method 2) staff. It replaces the flat 4-account `CommissionTierSettings.threshold` from `TARGET_RAMP_START` (Jan 2027), or earlier if a `TargetPlan` starts earlier. Month of service counts from the pay period containing `joining_date`. Month 1: approvals + submissions prorated by working days left (rounded up, min 1). Month 2: fixed approvals + submissions. Month 3+: NBF / WIO-or-MASHREQ / RAK **approvals** (`BankSubmission.approved_count`, migration 0045), with `no_nbf_penalty` taken off approvals when NBF has no submission. The month 3+ banks are editable per plan (`TargetPlan.bank_rules`, migration 0047): rows of banks (by id), approvals needed and an optional penalty taken off approvals when nothing was submitted at that row's banks (its own minimum is then waived); rows are added or deleted on `/payroll/targets/`, and at least one is required. With no rules, the fixed NBF / WIO-or-MASHREQ / RAK fields apply, matched by name prefix (`services_target_ramp.bank_key`, so RAKBANK = RAK). Met = full salary, plus each approval above the target at the plan's rate or the currency overflow rate. `TargetPlan` rows are effective-month versions. A `Contest` posts each `ContestAward` as an `other_addition` `DeductionEntry` in the employee's first payroll month whose period ends after the contest end and that isn't paid or frozen. Pinned by `payroll/tests_target_ramp.py`.
- **Headcount** (`services_headcount.py` + `views_headcount.py`, `/payroll/headcount/?format=csv`): pure read-only report comparing "who payroll shows today" (`is_active=True`, same dedup as `select_employees()`) against "who was actually employed in month X" (by `joining_date`/`leaving_date` over each employee's own pay period). Surfaces `paid_but_not_employed` — a `PaidSalaryRecord` existing for someone outside their employment dates — as a genuine payroll-error signal.
- **Payroll Rerun** (`services_payroll_rerun.py`, no dedicated URL — called from `views_payroll_run.py`): see `PayrollRun.reopen_run` note in [Data Models](#data-models) above.

### Payroll Dashboard (`/payroll/`, view `payroll_dashboard`, template `payroll/dashboard.html`)

The only payroll dashboard. It replaced an earlier one that used to live at `/payroll/old/`, and was itself served at `/payroll/test/` during the changeover — both URLs, the legacy view, and its template are gone; `/payroll/` is the single route. Key differences from the removed dashboard:

- **Deductions table**: All `DeductionEntry` records rendered as a matrix of categories (advance, visa_status_change, clawback, leave_deduction, late_deduction, other_deduction, last_month_balance, paid_leave, other_addition) per employee. `leave_deduction` and `late_deduction` are auto-computed for attendance-based employees.
- **Final summary**: Combines payroll net + deductions + additions → `final_salary` per employee; automatically creates `DeductionCarryover` when `final_salary < 0`.
- **Carryovers**: the standalone Carryovers tab was **retired** once the per-employee Deductions ledger absorbed it — carryover now appears as brought-forward and carried lines inside each employee's account. The `carryovers` PDF/print export tab still exists (`views.py:5348`). See [Deductions & Additions Ledger](#deductions--additions-ledger-deductions-tab).
- **Per-employee pay periods**: Each employee's `salary_cycle_start_day` is respected; the `_emp_period(emp)` closure inside the view resolves the correct date range for every row.

### Deductions & Additions Ledger (Deductions tab)

The Deductions tab lists employees; opening one fetches that person's whole month-by-month account from `GET /payroll/api/deduction-ledger/<emp_type>/<emp_id>/` (`views_deduction_ledger.py` → `services_deduction_ledger.employee_ledger()`). Fetched rather than embedded in the dashboard page, because the ledger covers an employee's entire history and almost none of it is ever looked at.

Four decisions govern what it shows:

- **Instalments, not entries.** An entry split over six months is six separate events landing in six months, each valued at `DeductionEntry.installment_amount` — the same figure the payroll engine applies — so a month's ledger total and that month's payroll agree by construction, rounding included.
- **Each month closes with what was applied and what carries.** For a paid month, what payroll actually charged is read from the locked `PaidSalaryRecord.snapshot`, never inferred from the entries: an entry raised *after* a month was marked paid is in this ledger but was never in that payroll, and only the snapshot separates the two. That gap is reported as `unbilled` and carried, not called recovered. A `DeductionCarryover` on an *unpaid* month is deliberately ignored — payroll books one whenever it computes a negative month, but nothing was recovered from a month never paid.
- **Grand totals count instalments only**, never the brought-forward lines.
- **Sign convention**: additions positive, deductions negative, so a negative outstanding balance is money still to come off the employee's pay.

### Payroll Adjustments (legacy, closed to new entries)

`PayrollAdjustment` and `DeductionEntry` are separate tables that never meet. This costs real time to re-derive, so:

- The ledger reads `DeductionEntry`, `DeductionCarryover`, `LoanInstallment` and `PaidSalaryRecord`. It **never queries `PayrollAdjustment`**. An adjustment is therefore money on the payslip that the Deductions tab cannot explain.
- Adjustments still count in pay. `_get_inhouse_payroll_row` / `_get_sales_payroll_row` sum them into `net_payroll` (`views.py:668`, `views.py:717`), which flows into `final_salary` (`views.py:1692`) and onto the payslip inside `incentives_commission`.
- **Writes are closed**: `reduction` retired 27 Aug 2026 (D21), `incentive` 2 Sep 2026. `add_adjustment` / `add_remote_adjustment` return **410**, and the dashboard modal is read-only with no delete. The GET endpoints and every sum still work, so closing writes moved no existing figure. New additions go in as an "Other Addition" `DeductionEntry`, which carries a category, a limit and a month-by-month trail.
- **Blind spots, all consequences of the same split.** A legacy `reduction` is real money off pay that appears in no ledger line, and on the payslip is absorbed into `total_deductions` — derived as `total_earnings − net_salary` (`views.py:2885`) — rather than itemized. `explain_payroll_row` does not account for adjustments either. And because adjustments move `net_payroll`, they change whether a `DeductionCarryover` gets booked (`views.py:1693`), so an adjustment can move a carryover line in the Deductions tab without ever appearing as the reason.

### End-of-Service / Final Settlement (D13–D22)

Two different things share the name:

- **`services_final_settlement.py`** — a read-only **advisory estimate** of what an employee would be owed if employment ended on a given date. Writes nothing: no `DeductionEntry`, no `PaidSalaryRecord`. Every figure depending on data the system does not have comes back as `None` with a note, never a fabricated number — gratuity and the statutory encashment floor need `basic`; notice-period pay is not computed at all, because nothing records a contractual notice *length* (only `notice_date`, when notice started). Art. 44 dismissal-for-cause forfeiture is flagged as a risk note, never applied as a reduction.
- **The EOS module proper** (`models_eos.py`, `eos_rules.py`, `services_eos.py`, `services_eos_adapters.py`, `views_eos.py`, `urls_eos.py`) — the transactional lifecycle at `/payroll/settlements/...`, gated by the `payroll` section: `preview → create_settlement` (draft) `→ add_manual_line → approve` (freezes lines) `→ record_payment` (+ voucher) `→ close`, plus `cancel` and an admin `reopen`. Nothing recomputes after approval; payment never re-runs the arithmetic.

`eos_rules.py` is pure and Django-free, which is why `tests/eos_rules_test.py` needs no database. Statutory numbers live in versioned `GratuityRuleVersion`/`GratuityRuleTier` rows with a mandatory `legal_reference`, never in code (`seed_gratuity_rule`). Regime resolves to `statutory` / `not_applicable` / **`unevaluated`** — an unknown jurisdiction is never silently treated as "no entitlement".

**`services_eos_adapters.py` is the seam to the rest of payroll**, and its exact coverage matters: a missing adapter means money quietly not recovered at exit. It pulls `basic_wage`, `leave_balance_days`, `loan_outstanding` (`LoanInstallment`), `recoverable_outstanding` (`Recoverable`, excluding loan-wrapped rows so they aren't counted twice), `carryover_incoming` (`DeductionCarryover`) and `unpaid_salary_to_last_day`. Adapters return `None` — rendering the line `unevaluated` and setting `Settlement.complete=False` — rather than 0 on schema drift.

Two known gaps in that coverage:

- **No `DeductionEntry` adapter.** An outstanding advance or visa-cost entry reaches a settlement only if it was linked to a `Recoverable` through the optional `DeductionEntry.recoverable` FK.
- **No `PayrollAdjustment` adapter.** Adjustments reach a settlement only via the `unpaid_salary` line, and only for the leaving pay period: `unpaid_salary_to_last_day` → `services_payroll_engine.unpaid_salary_to_date` → `calculate_employee_payroll` → the `views.py` row builders that sum them. That line is `None` unless `leaving_date` is set **and equal to** `resignation_date`, and `Decimal('0')` when a `PaidSalaryRecord` already covers the period. An adjustment in any earlier month is in no settlement line at all.

### Performance Management (PMS)

`services_pms.py` with `views_pms.py` (admin, `/payroll/pms/...`) and `views_pms_portal.py` (manager self-service, `/payroll/pms/my-team/...`), both gated by the `payroll` section. Models are the `Pms*` set in `payroll/models.py`: `PmsTeam`, `PmsProfile`, `PmsKpi`, `PmsRatingBand`, `PmsCalibrationTarget`, `PmsSettings`, `PmsCycle`, `PmsTarget`, `PmsActual`, `PmsScore`, `PmsComplianceFlag`, `PmsConsequenceAction`, `PmsPipCheckpoint`, `PmsOneOnOne`. Seed with `seed_pms --apply`.

Three moments: `freeze(cycle)` locks input and computes every score row; `publish(cycle)` stamps final ratings, ranks, RAG and incentive multiplier **and creates the consequence actions the ratings demand** (coaching at 1 month ≤2, PIP at 2, exit review at 3, recognition at 2 months at 5); `suggest_targets(cycle)` pre-fills next month from trailing actuals. Scores are computed at freeze against data that can no longer change, with the per-KPI working stored on the score row — a scorecard never recomputes.

Every parameter (cap, stretch, bands, curve, weights, grace flag) is read from the config tables at call time; the tests assert this rather than it being a style preference. `INCENTIVE_BY_RATING` is the **one deliberate exception**, named as such in the source.

**Naming collision worth knowing**: PMS's `incentive_multiplier` / `incentive_hold` have nothing to do with `PayrollAdjustment`'s `incentive` type. PMS writes no payroll adjustments — its multiplier is display-only.

### Early Leave Request Workflow

1. Employee submits with destination, customer name, times
2. Admin reviews existing attendance data in modal
3. Admin approves with optional `approved_first_in`/`approved_last_out` times
4. These times are merged with biometric data during next XLS upload

### Leave Request Workflow

1. Employee submits request via portal (document upload required for sick/medical)
2. Admin reviews and can approve with custom `approved_days` (can be less than requested)
3. Approved leaves appear in attendance calendar as Paid Leave (blue)

## Static Files

- Development: Served from `attendance/static/`
- Production: WhiteNoise middleware + `collectstatic` to `staticfiles/`

## Payroll Architecture

The core payroll calculation (dashboards, deductions, commission, freeze/mark-paid, payslips) lives in the `payroll/views.py` monolith, described below. Newer functionality (Phases 9–D: payroll run lifecycle, team performance, profitability, management dashboard, audit log, notes, range report; plus a later, separately-numbered batch covering deduction types/rules, loans, paid holidays, Sunday entitlement, and headcount) is intentionally kept out of that file — see [Payroll Phase Modules](#payroll-phase-modules) and [Newer Payroll Modules](#newer-payroll-modules). Every model (payroll and attendance) uses the dual-FK pattern: `employee` (in-house) and `remote_employee` (remote) — exactly one must be set; `clean()` enforces this.

### Employee Fields That Drive Payroll

These fields on `Employee` / `RemoteEmployee` control how payroll is calculated:

| Field | Values | Effect |
|-------|--------|--------|
| `department` | `'Admin'`, `'Sales'`, `None` | Determines which dashboard section the employee appears in |
| `salary` | Decimal or null | Monthly gross salary |
| `currency` | `'AED'` (default), `'INR'` | Governs commission calculation path and payslip formatting |
| `payroll_type` | `'attendance'`, `'performance'` | Admin section only: `'performance'` skips all late/absent deductions |
| `is_fixed_salary` | bool | Sales section only: attendance-based salary instead of pure commission. Since 13 Dec 2026 set by approving **Pay terms** (Fixed → on, Variable → off) for Sales staff (in-house `department='Sales'`, remote not Admin); Admin staff keep it as it is (`services_pay_terms.sync_salary_kind`) |
| `tcr_id` | string | Cross-links in-house and remote records for the same person; remote employees whose `tcr_id` matches an active in-house employee are excluded from the Sales section to prevent double-counting |
| `location` | string | On `RemoteEmployee`, value `'inhouse'` moves the employee to the in-house column of the Salary Setup page (`/payroll/employees/`) |
| `visa_provider` | `'Jumbo'`, `'OnTime'`, `'Taamul'`, `None` | Manpower visa provider; null = own-visa employee |
| `salary_cycle_start_day` | int, default `21` | Pay period start day — `21` means 21st of previous month to 20th of current; `1` means calendar month (1st to last day) |

### Dashboard Sections (`_get_inhouse_payroll_row` / `_get_sales_payroll_row`)

**Admin section** — in-house employees with `department='Admin'`:
- Salary split: Basic 40%, Housing 40%, Transport 20%
- `daily_rate = salary / days_in_month`
- Deductions: `(absent_days + half_days×0.5 + (late_days÷3)×0.5) × daily_rate`
- `payroll_type='performance'` → zero deductions regardless of attendance

**Sales section** — in-house `department='Sales'` + remote employees (excluding those with matching in-house `tcr_id`):
- Default: pure commission (submission_count × bank rate), no base salary
- `is_fixed_salary=True`: attendance-based salary computed on-the-fly from raw records; bank counts are still recorded but ignored for net payroll
- `is_fixed_salary=False` + salary set + `payroll_type='attendance'`: salary scaled by attendance ratio. Commission is added on top **only above target** — see [Commission for salaried sales employees](#commission-for-salaried-sales-employees)

The **calculation** is unchanged by employee kind, but the **dashboard tabs** split Sales: Fixed into "Sales Fixed: In-House" and "Sales Fixed: Remote" (mirroring Admin, and Sales Performance which was already split). The split is a pure partition of the same computed rows — `sales_fixed_rows` / `sales_fixed_totals` remain in the template context as the combined view, because the deduction matrix, the final-summary table and the cumulative-unpaid report all aggregate across the whole section. The two tabs share one template (`payroll/includes/_sales_fixed_table.html`) rather than duplicating 130 lines of table markup.

### DSA Commission Calculation (`_get_commission`)

- **AED employees**: `commission = Σ (submission_count × bank.per_account_charge)`
- **INR employees**: tiered via `_calc_inr_tiered_commission()`:
  - First `INR_COMMISSION_THRESHOLD` (4) accounts across all banks: bank's `inr_per_account_charge` each
  - Every account beyond threshold: `INR_OVERFLOW_RATE` (3000 INR) each
  - Banks are processed alphabetically; the 4-account cap is a rolling total, not per-bank

### Commission for Salaried Sales Employees

A sales employee with **no** salary is paid pure commission: the whole tiered figure. A sales employee **with** a salary is not, and the two must not be confused — this cost real money to re-derive.

For a salaried remote Sales:Performance employee in a foreign currency (INR/NPR), the **target override** pays full salary for the period once total submissions reach the currency's threshold (4), regardless of attendance. Reaching the target is therefore what buys the salary, so the first 4 accounts earn **no commission on top** — charging the tiered rate on them as well would pay for the same accounts twice. Commission is earned only on accounts achieved **above** the target, at the flat overflow rate, and only if the target was met at all.

`_get_sales_payroll_row` reports this in two separate keys, and the distinction is the point:
- **`commission`** — what is actually paid, and what `net_payroll` includes. This is the key the dashboard, payslip, paid snapshot and PDF exports all read, so none of them can disagree about what the employee received.
- **`commission_earned`** — the full notional tiered figure, for reference only. Never added to pay.

On the paths with no target model — the pre-July-2026 remote calculation and the AED in-house one — nothing can be above target, so `commission` is `0.0`. That is not a behaviour change: `net_payroll` never included commission on those branches. It was reported as the tiered figure anyway, which made the payslip list commission under earnings and then silently cancel it again inside `total_deductions = total_earnings − net_salary` (`views.py:3150`) — an unlabelled deduction exactly equal to the commission. Fixed-salary employees are unaffected; the payslip already zeroed their commission explicitly. **Changed 13 Dec 2026 (bhoopal): from pay month Dec 2026 (`views.FIXED_SALARY_COMMISSION_FROM`) a fixed-salary Sales person who makes a sale is paid that month's commission on top of the salary** (the same per-bank / tiered figure as for salespeople), added to `net_payroll`; the row and paid snapshot carry `fixed_commission_paid`, which the payslip reads instead of zeroing. Earlier months keep the old record-only rule. Commission on a sale is paid only to someone **commission-eligible**: `PayTerms.commission_eligible` (payroll `0057`, ticked on the Pay terms card, approval-gated and effective-dated like the rest of the terms), read through `services_pay_terms.commission_eligible(person, year, month)`; with no pay terms, everyone is eligible except designations containing *coordinator* or *analyst* (the sales operations team). From Dec 2026 the same switch also gates the commission the in-house Admin row has always added. The pay terms also carry a commission start month, an optional last month and a percentage of the normal sales rate (`commission_from_*`, `commission_until_*`, `commission_percent`, payroll `0059`; `PayTerms.commission_share`, read through `services_pay_terms.commission_share`), so management can start, stop and restart commission for admin and operations staff; the fixed row's `fixed_commission_amount` is what was actually added to pay and what the payslip shows. Pinned by `payroll/tests_fixed_salary_commission.py`.

### Annual Leave Compensation (`_annual_leave_day_counts`)

`AnnualLeave` has `is_paid` and `salary_percentage` (0–100%). During payroll:
- **Working days** (Mon–Sat, non-holiday): compensate `salary_pct%` of `daily_rate × working_days` — this offsets the absent-day deduction already applied via `base_payroll`
- **Non-working days** (Sundays + holidays): normally paid at 100%; during leave, only paid at `salary_pct%` — deduct the remaining `(100 − salary_pct)%`

### Deduction Entry Mechanics

`DeductionEntry.split_months > 1` spreads the total over N consecutive months starting from `start_year`/`start_month`. Use `is_active_in(year, month)` to test applicability. When net salary goes negative, `DeductionCarryover` records the overflow to apply it the following month.

**Leavers who still owe a carryover stay on the Deductions/Summary roster.** The roster is normally `services.employed_in_month()` (joining/leaving dates), and the carryover chain only advances for people on it — so someone who left with a balance open used to drop off the month after `leaving_date`, and the last carryover row pointed at a month that never displayed it. `services.leavers_with_open_carryover(queryset, year, month)` adds back anyone with an unskipped carryover landing in that month and **no `FinalSettlement` on file (cancelled ones don't count)**; both `payroll_dashboard` and `freeze_payroll` union it in. Their net is 0, so the row shows the brought-forward figure, recovers nothing and re-books it to the next month (flagged `carry_only`, labelled "Left · balance carried until final settlement" in the Summary table) until a settlement exists — at which point `services_eos_adapters.carryover_incoming` takes the open tail (`overflow − applied`) and the roster hands them over.

### Report Output (PDF + Print)

Payroll reports are **locked PDFs and a browser print view — never spreadsheets**. They are finished, signed-off documents rather than working datasets, so an editable `.xlsx` was the wrong artefact; the payslip's print-based treatment is now the pattern for every report.

`payroll/services_report_pdf.py` is the single renderer. A report is described **once** as a `ReportSpec` (a list of `Block`s, each with `Col` columns and `Row`s of `Cell`s), and both outputs consume that same spec:
- `?format=pdf&tab=<tab>` → `build_pdf(spec)` returns encrypted PDF bytes
- `?format=print&tab=<tab>` → `payroll/templates/payroll/report_print.html` renders the spec with a `window.print()` button, exactly like the payslip

One spec for both outputs is deliberate: two parallel table definitions would drift the first time a column was added, and nobody would notice, because nobody opens both. `Cell.display` formats each value once, in the spec, so the printed page and the PDF are byte-identical in their figures.

**Non-editable** means `_LockedEncryption` (a `StandardEncryption` subclass): a **random** owner password per document (never a constant an operator could look up in source), with modify / copy / annotate denied via ReportLab's flags *and* form-fill (bit 9) plus page-assembly (bit 11) cleared in `permissionBits()` — ReportLab leaves those "higher bits" set, which would otherwise permit inserting, deleting and rotating pages, i.e. editing by another name. Printing and accessibility extraction stay allowed. This is the standard PDF permissions mechanism, honoured by mainstream readers; it stops ordinary editing and casual tampering, but is a permissions flag, not a cryptographic guarantee against a dedicated tool.

Paper is chosen from the widest table (`_page_geometry`): landscape A4 up to 10 columns, landscape A3 beyond, with the type size stepping down for very wide tables. `ReportSpec.portrait=True` forces upright A4 for narrow documents like vouchers. `ReportSpec.signatures` draws a ruled sign-off strip (one separate rule per signatory).

Covered surfaces: the 7 payroll dashboard tabs (`summary`, `admin-inhouse`, `admin-remote`, `sales-fixed[-inhouse|-remote]`, `sales-perf-inhouse`, `deductions`, `carryovers`) and the EOS final-settlement voucher (`views_eos.py:settlement_voucher`, portrait + signatures). **`?format=xlsx` is still accepted and answered with the PDF** so old bookmarks keep working rather than 404ing into the summary tab. The settlement-register and headcount CSV exports are deliberately left as CSV — they are working datasets meant for sorting and pivoting, not finished reports.

### Payslips and Vouchers

- `download_payslip(emp_type, emp_id)` — renders the HTML payslip (`payslip.html`) with a Print / Save as PDF button; registers a `GeneratedDocument` entry
- `advance_voucher_download()` — generates an advance payment voucher for a `DeductionEntry` of type `advance`
- `settlement_voucher(payment_id)` — EOS final-settlement voucher as a locked PDF, or `?format=print` for the print view
- Both documents get stable reference IDs via `GeneratedDocument.ref` (`PS-XXXXX` / `PV-XXXXX`)

### Remote Attendance Thresholds in Payroll

Sales payroll recomputes remote attendance inline (does not rely on stored `RemoteCallRecord.attendance_status`) using `get_active_special_periods_for_month()` and `get_remote_thresholds_from_period()` from `attendance/views/utils.py`. This ensures correctness if `is_fixed_salary` was toggled after records were saved.

### Payroll Freeze / Unfreeze

Once a month's payroll is finalised, it can be frozen via `POST /payroll/api/freeze/`. This serialises the entire computed context into `FrozenPayrollMonth.snapshot` (JSONField). The dashboard then serves from that snapshot for that month — live employee/bank/attendance changes no longer affect the displayed figures. Unfreezing (`POST /payroll/api/unfreeze/`) deletes the snapshot and reverts to live recalculation. The payslip download still works against live data even when a month is frozen.

### Mark as Paid / Unmark

`POST /payroll/api/mark-paid/` accepts `{year, month, employees: [{id, type}]}`. It re-computes the full payroll row for each specified employee and writes an immutable `PaidSalaryRecord` (using `update_or_create`). The snapshot stores all line items at the moment of payment — attendance, deductions breakdown, commission, bank submissions, final salary — and is never recalculated. `POST /payroll/api/unmark-paid/` deletes the corresponding records.

**Accounts records, HR confirms** (bhoopal, 12 Dec 2026, migration `payroll 0051`). Mark as Paid and Add Payment need the Accounts role (or a super admin) and a month whose run is Approved (or the old Locked); before that they return 403. A recorded payment carries `payment_reference` and is `payment_state` `recorded` (blue, "Awaiting HR") until HR confirms it via `POST /payroll/api/confirm-payment/` (green) or queries it via `POST /payroll/api/query-payment/` (red, reason required). The recorder can't confirm their own payment. Re-recording or adding a payment clears confirmation and any query; a confirmed payment can't be re-recorded, and only a super admin can unmark it. Every record, re-record, confirm and query writes an `AuditLog` entry. Records that existed before 0051 were marked confirmed by `'paid before HR confirmation existed'`.

**Approval seals the month** (phase 2, 12 Dec 2026, migration `payroll 0052`). Advancing a run to Approved stores every rostered person's final salary in `PayrollRun.sealed_figures` (`services_run_workflow.compute_seal`, which runs Mark as Paid's own calculation, `views._paid_salary_engine(seal_only=True)`). Mark as Paid then refuses a person whose figure differs from the sealed one by more than 0.01, or who isn't in it; reopen clears the seal. Runs approved before 0052 have no seal and aren't checked. In a month that is approved, frozen or paid for that person, no deduction/addition can be added or deleted and no carried balance waived (`services_run_workflow.closed_month_for`); a waiver needs a reason; deletes and waivers are audited. An approved month can't be unfrozen (reopen instead), and unfreezing any month needs a reason and is audited. `PaidSalaryRecord` FKs are `PROTECT`: a paid employee can't be deleted (deactivate), and a merge moves the dropped record's payments, refusing if both were paid for one month.

**Access** (phase 7, 12 Dec 2026, migration `attendance 0091`). `UserProfile.employee` / `remote_employee` link a login to the employee it belongs to (User Management, "Linked employee"); `services_run_workflow.own_record` then stops that person approving, confirming or paying their own items: hand-mark/annual-leave/bank-count approvals, HR's check of entries and waivers, loan activation, payment confirmation, Mark as Paid (skipped) and Add Payment. In User Management only a super admin may grant or remove super admin, a role, IT admin, or the Payroll/Approvals sections; nobody changes their own access; every access change is audited ("User access created/changed"). In Django Admin every payroll model and the attendance/employee models that move pay (`attendance/admin_guard.py`) are read-only for anyone but a super admin. The payroll run's exception centre now blocks approval while hand entries, waivers or bank counts for the month await their check, and warns about pending attendance changes, pending bank-detail changes and bank payments without a reference.

**Hand entries count only after HR's check** (phase 6, bhoopal 12 Dec 2026, migration `payroll 0053`, `services_deduction_confirm.py`). Add Deduction needs the Accounts role (or a super admin) and creates the entry `status='pending'` with `created_by`; it counts in pay once HR (or a super admin who didn't enter it) confirms it at `/payroll/deductions/awaiting/` (a banner on the Deductions tab links there); rejecting needs a reason; confirming is refused for a closed month. **`DeductionEntry.objects` returns confirmed entries only** (`ConfirmedDeductionManager`), so every payroll read ignores pending and rejected ones; `DeductionEntry.all_objects` (the default manager) sees all, and the confirmation page, delete and the audit signal use it. Entries written by the app's own modules (loans, paid holidays, contests, carried balances) default to confirmed. A confirmed hand entry can be deleted only by a super admin. Waiving a carried balance is two steps (`DeductionCarryover.waiver_requested_*`): the first call records the request, HR's toggle (or the HR check page) applies it. Loans: raising one needs Accounts, activating it is HR's check and can't be done by whoever raised it; waiving an instalment is two steps (13 Dec 2026, migration `payroll 0054`, `LoanInstallment.waiver_requested_*`): Accounts asks with a reason (`POST /payroll/api/loans/waive/` `action=request`), HR, not the asker and not on their own loan, confirms or rejects (reason required) on the loans page or the HR check page; refused in a closed month; a pending request blocks the month's run approval.

**Payment evidence** (phase 5, 12 Dec 2026, migration `attendance 0090`). Mark as Paid and Add Payment refuse a WPS or bank-transfer payment without its bank/WPS reference (400); cash needs none. `/payroll/payments/<year>/<month>/` (Payment check, linked from the payroll run page; `services_payment_recon.py`) lists every payment with its evidence and flags a bank payment with no reference, a payment above the salary, a salary that differs from the sealed figure or isn't in it, an unconfirmed or queried payment, and the same user recording and confirming. It totals bank money per reference, and a bank statement (the bank's Excel export, .xlsx/.xls/HTML-as-.xls, or CSV; the header row is found below the account details and columns such as Reference/Narration/Description and Amount/Debit/Withdrawal are matched loosely) can be matched against those totals (Matched / Amounts differ / Not on the statement / Only on the statement); each check is written to the upload register with which references matched, and every statement line is saved as a `BankStatementLine` (line number, reference, amount, the result its reference got, the app's total for that reference, who checked and when; migration `payroll 0057`, `services_payment_recon.save_statement_lines`) and listed per check on the same page under "Statement checks saved for this month". The file itself is not stored. Pinned by `payroll/tests_statement_lines.py`.

**WPS salary file** (13 Dec 2026, `services_wps_sif.py`, `/payroll/wps/<year>/<month>/`). Built only from `PayrollRun.sealed_figures` of an approved month: one SIF per establishment (employee's `establishment_number`, else their company's, else `WPS_EMPLOYER_ID`), EDR per in-house AED employee (MOHRE person ID, `bank_routing_code`, account/IBAN, pay period, fixed = contract salary capped at the sealed figure, variable = the rest, leave days 0) and an SCR line using `WPS_EMPLOYER_BANK_ROUTING`. Manpower-provider visas (Jumbo/OnTime) get a separate file per provider (see [WPS salary file](#wps-salary-file)); remote contractors are listed as left out. Any missing ID or bank detail is listed and refuses that file's download; only Accounts downloads, and each download is audited.

**Pay terms, the monthly check and the cutoff** (bhoopal, 13 Dec 2026, migration `payroll 0055`, `services_pay_terms.py`, `views_pay_terms.py`). `PayTerms` (effective-dated, never edited) records UAE / outside UAE, fixed / variable salary, office / remote, and for UAE remote staff 50% of `regular_salary` or an `agreed_amount`; `monthly_salary` is what the profile salary should be. Changed on the profile's Pay terms card (`POST /payroll/api/pay-terms/save/`, starting this or next month, reason required). A non-approver's change is pending until an admin with the Approvals section or a super admin (not the asker, not their own record) approves it at `/payroll/pay-terms/`; approving writes `monthly_salary` to the profile salary (audited, plus a `SalaryStructure` row in-house), so the payroll calculation itself is unchanged. Before Accounts can submit a run (draft → review) the month needs a `PayTermsReview`: Accounts confirms the month's changes on `/payroll/pay-terms/` (refused while any change for it is pending) and the list is emailed to `PAYROLL_CHANGES_EMAIL_TO` via the `EMAIL_*` settings (off until `EMAIL_HOST` is set; the outcome is stored in `email_status`). Payroll month M closes for changes on day `PAYROLL_CUTOFF_DAY` (7) of M+1 (`cutoff_date`): after that, adding a hand entry, HR's confirm of an entry or a waiver, and the monthly check for M need an approver (`cutoff_refusal`). The exception centre blocks approval while pay-term changes for the month wait, and warns past the cutoff and for people with no pay terms. Pinned by `payroll/tests_pay_terms.py`.

**Source data is traceable** (phase 4, 12 Dec 2026, migrations `attendance 0088`/`0089`). Every fingerprint, call-statistics and bank-count upload writes an `UploadRecord` (`attendance/services_upload_register.py`: who, file name, size, SHA-256, period, rows saved/held, failures too); the very same file uploaded again is flagged on screen and in the register. The register is read-only at `/uploads/register/` (Upload Data or Audit Log section). Bank counts can also come straight from the Submission Tracker API (`payroll/services_tracker_import.py`): `POST /payroll/api/tracker-import/` (approvers only; "Import from Submission Tracker" in the bank-count upload modal) or `python manage.py import_tracker_counts --year --month [--apply]` (dry run by default). An import applies at once (it is the source), skips closed months, supersedes pending requests for the same count, audits every change and writes the register. It is off until `SUBMISSION_TRACKER_URL` and `SUBMISSION_TRACKER_API_KEY` are in the server `.env`; the response shape is assumed (`[{tcr_id, agent, bank, submitted, approved}]`) until the real API is confirmed. Typed punch times and WFH are held for approval, see [Hand-Mark Approval](#hand-mark-approval).

**Master data that moves pay** (phase 3, 12 Dec 2026, no migration). Profile bank details (`bank_name`, `bank_account_number`, `bank_routing_code`) changed by anyone but a super admin become a `bank_details` `ApprovalRequest` (HR, then Director; `services_transactions.change_bank_details`, shown on `/hr-requests/`); a super admin's change applies at once; both are audited with the account number masked to its last 4 digits. Pay fields (`attendance.audit.PAY_FIELDS`) edited in Employee Management (single, linked, bulk) or the payroll employee API are audited via `audit_pay_fields`. A month's exchange rate can't change once the month is approved or frozen; exchange-rate, commission-tier and bank-rate edits are audited.

**Difference from `FrozenPayrollMonth`**: Freeze is a whole-month dashboard lock; Mark-as-Paid is per-employee and persists the computed row independently of the freeze state.

**Partial payment**: Mark-as-Paid is no longer strictly all-or-nothing. `PaidSalaryRecord` carries `amount_paid`/`payment_method`/`payment_date`/`payment_splits` alongside the locked `final_salary`/`snapshot` — the two never change once written; only the disbursement fields do. `POST /payroll/api/add-payment/` records an additional installment against a still-partial month (appends to `payment_splits`, bumps `amount_paid`) without touching the locked figures.

**A part-paid month's balance moves to the next month's pay** (bhoopal, 12 Dec 2026). When Mark as Paid records less than `final_salary`, `services_balance_carry.sync` adds the rest as a `last_month_balance` ("Previous Month Balance") `DeductionEntry`, tagged `[os-carry:YYYY-MM]`, in the person's next payroll month that is not paid for them, frozen or approved, and stores it on the source record (`balance_carried`, `carried_to`, migration `0050`), whose `balance_due` then drops to 0, so the money is owed in one place only. Add Payment on a carried month is refused (409, pay it in the later month); unmark removes the carried line, or is refused once that month is paid; re-marking with a new amount updates the line; the line can't be deleted by hand. A month never marked paid is not carried, and a leaver with no open month keeps the balance for the final settlement. `python manage.py carry_open_balances` (dry-run, `--apply`) carries part-paid records made before this existed. Pinned by `payroll/tests_balance_carry.py`.

**UAE staff are paid at least the MOHRE salary** (bhoopal, 13 Dec 2026, payroll `0058`, `services_mohre_floor.py`). `PayTerms.mohre_salary` (UAE only, approval-gated like the rest of the terms) is a floor: when a month's final salary comes out below it (variable pay, or deductions), the floor is paid and the difference is booked as a `DeductionCarryover` of kind `mohre_floor`, recovered from later months without paying below the floor again, until it is gone; a leaver's open balance goes to the final settlement through `carryover_incoming`. The floor is prorated for the days employed in the pay period, and is none outside them. Dashboard, freeze, the approval seal and Mark as Paid all go through `services_mohre_floor.settle`; Mark as Paid also books the carryover. Pinned by `payroll/tests_mohre_floor.py`.

**A short WPS payment is a balance due, never an advance.** WPS can only disburse the registered salary, so an incentive/addition on top leaves a gap. Until 30 Sep 2026 `_sync_wps_shortfall_advance` booked that gap as an `advance` `DeductionEntry` in the next month — deducting money the business *owed*, so the employee lost it twice (Abdul Rahman's 625 Aug incentive → 625 Sep deduction; Roshni 275 → Oct; both removed). It now only deletes legacy `[wps-shortfall:YYYY-MM]` advances whose recovery month isn't paid yet; the gap stays as `balance_due` and is settled via Add Payment, same as cash/bank transfer. Guarded by `payroll/tests_wps_shortfall.py` (6 tests, no database). See `Loan.refresh_recovery()` in [Data Models](#data-models) for one consumer of `is_partial`: a loan installment is only marked recovered once its month is paid in full.

## Checking agents, inbox and late corrections (13 Dec 2026)

- **Inbox** (`/inbox/`, `services_inbox.py`): lists every check waiting for the signed-in user and links to the page that decides it; it decides nothing itself.
- **Checking agents** (`attendance/services_checks.py`, `CheckFinding`, migration `attendance 0093`, page `/checks/`): six agents (payroll figures vs seal, hand entries, attendance, bank counts, pay terms, payments) only report. A finding goes to the maker when the entry is wrong, to the checker/approver when what they approved doesn't hold, and to super admins when neither is known. It is keyed so re-runs find the same row, closes itself when the problem is gone, and can be dismissed only by a super admin with a reason. Runs: cheap agents after a save (`signals_checks.py`, that person's month, on commit), all agents nightly via `python manage.py run_checks` (add a cron line on the server), and "Run all checks now". Email goes out only when `EMAIL_HOST` is set.
- **Late corrections** (`payroll/services_corrections.py`, `PayCorrection`, migration `payroll 0056`): a change approved for a day in a month that is approved, frozen or paid keeps that month's figure; the difference is posted to the next open month as a pending entry for HR's check, and `moved_out_of` takes it off the source month in the dashboard, freeze and Mark as Paid. File uploads into a closed month are covered too (`LateUploadBatch`, see `BankSubmission` in [Data Models](#data-models)).
- **Salary is set on the Pay terms card only** (bhoopal, 13 Dec 2026); approving pay terms also sets the pay cycle (UAE 21st, outside UAE 1st). The profile Salary card only splits the salary on file.

### Commission engine and Business Rules (bhoopal, 13 Dec 2026)

`/payroll/business-rules/` (`views_business_rules.py`, `services_commission.py`, payroll `0060`) holds every commission rule in one place: per-bank `PayoutRate`s (account opening = fixed amount per account in AED/INR/NPR; loan = % of the AED amount disbursed, paid when approved or when funded; effective-dated, history kept), sales targets (`TargetPlan`), contests/awards/incentives with calculation rules (`Contest.rule_*`: fixed, per case, % of loans, % of commission; from-to dates, banks, product, minimum cases), cases (`CommissionCase`, from the Submission Tracker or a CSV/XLSX file, in `CaseUpload` batches) and monthly `CommissionStatement`s.

- **Maker-checker everywhere.** Accounts proposes a rate, target or contest and imports cases; an admin with the Approvals section or a super admin who is **not the maker** approves (even a super admin's own change waits). A changed target is a new pending row; the approved one stays in force until the new one is approved (then `superseded`). A change to a case that already counts is staged on its batch (`pending_changes`) and applied on acceptance. Statements: Accounts prepares, HR checks (not the preparer), a super admin who signed neither approves; closed months refuse every step. Contest awards: approved by someone who neither created nor last changed the contest, posted by Accounts who did not approve. Control matrix: `views_business_rules.CONTROL_MATRIX` (also on the page).
- **Pricing mirrors payroll's sections** (`commission_kind`): in-house Admin and fixed-salary Sales get every case times the pay-terms share (`_commission_share`, from Dec 2026); remote salaried foreign-currency (Method 2) staff get only the cases above target, at each bank's rate (bhoopal: not the flat INR 3,000); other salaried staff none; commission-only staff every case (foreign currency: first `threshold` account openings bank A to Z at the bank rate, the rest at the overflow rate; loans never enter the tier).
- **Everything is entered on the page itself** (bhoopal, 13 Dec 2026): Payout rates tab adds a bank (Accounts; legacy per-account charges 0, it pays only through approved payout rates) and proposes rates; Sales targets tab proposes a plan (`views_targets.save_target_from_post`; `/payroll/targets/` and `/payroll/contests/` now redirect here); Contests tab creates a contest/award/incentive with its rule in one form (`create_contest`), including eligible staff (`Contest.rule_people`, `inhouse:<pk>`/`remote:<pk>`, empty = everyone), with Calculate / Approve / Post buttons per row; Cases tab (bhoopal, 13 Dec 2026): cases come from the Submission Tracker (a CSV/XLSX upload is offered only until the tracker is connected, `services_commission.file_upload_allowed`, or when `COMMISSION_CASE_FILE_UPLOAD=1`); it lists the month's cases (`month_cases`: S.No., date, RO, customer/company, bank, product, approval or funded, inside each person's pay period) filterable by RO and bank, plus an RO x bank count summary with totals (`ro_bank_summary`). Each person's case date is set on the Pay terms card: `PayTerms.commission_basis` approved / funded (blank = approval; a payout rate's `pay_on` is no longer read), read by `services_pay_terms.commission_basis` and used by `compute`, contests and the case list (`case_date(case, rate, basis)`).
- **Who did each step, and when** (bhoopal, 13 Dec 2026, payroll `0061`): `PayoutRate`, `TargetPlan`, `CaseUpload`, `CommissionStatement` and `Contest` carry `history` (abstract `StepHistory`: append-only `{step, by, at, note}`), written only through `services_commission.stamp()`, which re-reads the stored trail so a stale copy never drops a step. Every create, change, approve, reject, import, calculate, check, send back, seal and post is stamped; the page shows it as "Who and when" in Dubai time. `ContestAward` has `created_by`/`created_at`, `Contest.prepared_at` the last change. The migration seeds trails for older rows from their existing stamps.
- **Target watch and variable pay** (bhoopal, 13 Dec 2026, `services_target_watch.py`): for remote target staff, 3 missed targets in a row = warning in the 4th month (attendance pay as usual); 4 in a row = from the 5th month **variable pay**: no salary, no attendance pay, INR 3,000 per approved case (NPR via the month's INR/NPR exchange rates; none without them), plus a termination review for HR. A met month (the warning month included) breaks the run, so salary returns the next month. Worked out live from bank counts through `services_target_ramp.result_for` (the Method 2 row and the watch share it); `commission_kind` returns `variable`. Shown on Business Rules > Sales targets and in the payroll run's exception centre. Pinned by `TargetWatchTests` / `VariablePayTests` in `payroll/tests_target_ramp.py`.
- **Payroll reads only approved statements** (`views._engine_commission` → `approved_commission`) in the existing Commission columns (admin row, fixed row, Method 2 row, commission-only row). With no approved statement, today's count-based figure stands. The payroll run's exception centre blocks approval while a month's statements are unapproved. Contest awards post as `other_addition` entries (Additions). Pinned by `payroll/tests_commission_engine.py`.

### One place per input (bhoopal, 13 Dec 2026)

Every input that moves pay or commission has one home, and every input and edit there needs a second person's approval, a check and a dated audit entry (bhoopal's standing rule). Elsewhere a changed value is refused and an unchanged echo from an open page is ignored.

- **Pay terms card** (approval by someone else, an approver's own change included): salary, fixed/variable (`is_fixed_salary` for Sales), currency (outstanding deductions converted on approval), payroll type (`PayTerms.payroll_type`, payroll `0063`), MOHRE floor, contract basic for gratuity (`PayTerms.contract_basic`, `0064`, read by `services_eos_adapters.basic_wage` via `services_pay_terms.contract_basic`, falling back to an older revision's `contract_salary`), commission basis, and the pay cycle (the profile, the old delete endpoint and the Pay Cycle bulk tab are retired; group/company defaults stay on the Pay Cycle page).
- **Deactivate** sets the leaving date; the Employees pop-up and payroll employee API refuse it (`_refuse_single_place_fields`).
- **Business Rules > Payout rates**: banks and per-account rates. The Banks page can't add a bank or change charges; `Bank.*per_account_charge` is copied from the approved account rate in force (`services_commission.sync_bank_charges`, on approval and nightly in `run_checks`).
- **Business Rules > Sales targets**: target plans, and per currency the account threshold, rate per extra case and variable-pay rate (`CommissionTierSettings` pending fields, `0065`, `propose_tier` / `decide_tier`; `services_target_watch.variable_rate` reads it, default INR 3,000). Team Performance shows the plan's target for remote target staff and refuses a typed one.
- **Approved counts** come from accepted tracker cases (`sync_approved_counts` on acceptance); where a month has accepted cases a typed or uploaded approved count is not applied (`FROM_CASES`).

### Held changes: settings that wait for a second person (13 Dec 2026)

bhoopal's standing rule: every input and every edit to an input needs a second person's approval, a check and a dated audit entry. Inputs with their own request model keep it (hand marks, bank counts, pay terms, HR requests, entries, rates on Business Rules). The rest go through `attendance.HeldChange` (migration `attendance 0094`) and `attendance/services_held_changes.py`: a view calls `request(kind, target, payload, actor, summary)` and writes nothing else; `decide()` lets an approver (`can_approve`) who did not ask approve or reject (reason required), runs the applier registered with `register(kind, label)` in one transaction (a `ValidationError` leaves it `failed`), audits every step and stamps `history`. A newer request for the same target supersedes a pending one. Decided at `/held-changes/`, listed in the Inbox. Kinds: exchange rates, Pay Cycle group/company defaults, Team Performance targets, banks (rename, activate/deactivate, add; `payroll/services_held_settings.py`), deactivate/reactivate and profile dates + visa provider (`attendance/services_held_people.py`). Profile salary split, bank details and job fields go to HR requests for everyone, super admins included. Tests use `attendance/helpers_for_tests.second_person_approves()` to stand in for the second person.

### WPS salary file

`/payroll/wps/<year>/<month>/` (`views_wps.py`, `services_wps_sif.py`) builds the SIF only from `PayrollRun.sealed_figures`. In-house AED staff on Taamul's visa go in Taamul's file (one per establishment); staff on a **Jumbo or OnTime visa go in a separate file per provider** (bhoopal, 13 Dec 2026), under the provider's establishment ID and sending bank from `.env` (`WPS_JUMBO_EMPLOYER_ID`/`WPS_JUMBO_BANK_ROUTING`, `WPS_ONTIME_...`) or the employee's own establishment number — never Taamul's. A problem blocks only its own group's file. Remote staff are offshore contractors and are never in a WPS file. Pinned by `payroll/tests_wps_sif.py`.

## Git Workflow

Main branch: `main`
Remote: `https://github.com/bhoopal66/attendance.git`

## Production Deployment

Deployed on Ubuntu 24.04 with Gunicorn, MySQL, systemd, and WhiteNoise. See `DEPLOYMENT.md` for complete setup guide (written for the original `/var/www/attendance` layout — the paths and unit name there are the retired instance's, the procedure is otherwise the same).

**Deploy target: this directory, port 8001** — the live app since 30 Sep 2026. See the warning under [Production Server](#production-server).

```bash
cd /home/ubuntu/attendance
source venv/bin/activate
git pull origin main
DJANGO_SETTINGS_MODULE=attendance_project.settings.production python manage.py migrate
DJANGO_SETTINGS_MODULE=attendance_project.settings.production python manage.py collectstatic --noinput
sudo systemctl restart attendance
```

### Automatic deploy from GitHub (built, switched off)

`.github/workflows/deploy.yml` runs the test suite on every push to `main` and every pull request. Its second job would deploy `main` to this server by running `ops/deploy.sh` on a self-hosted runner. **It has never run and it is off**: no runner is installed, the `DEPLOY_ENABLED` repository variable is unset, and the job refuses to run while the repository is public. Before turning it on:

- **Make the repository private first.** A self-hosted runner on a public repository runs what a stranger's pull request tells it to run, on the server that holds the payroll. On 7 Dec 2026 the repository was public.
- **Turning it on is the switch.** From then on every push to `main` migrates the live database and restarts the live app. Do it only after the version on `main` has been checked by hand on the verification copy.
- Run `bash ops/deploy.sh --check` as `ubuntu`. It changes nothing and names what is missing. On 7 Dec 2026 that was three things: 17,000 root-owned files in the app folder (sessions here run as root; `chown -R ubuntu: /home/ubuntu/attendance`), no password-free sudo for the backup and the restart, and two commits on the server that `main` lacked. A private repository also needs a read-only deploy key for the live folder.

`ops/deploy.sh` checks all of that before it touches anything, because nothing is rolled back: a deploy that stops between the pull and the restart leaves new code on disk under the old running app. It deploys the commit the tests ran on (`GITHUB_SHA`), never a later `main`. `DEPLOY_APP` / `DEPLOY_SERVICE` / `DEPLOY_HEALTH_URL` / `DEPLOY_SETTINGS` point it at another copy; `attendance/tests_deploy_script.py` uses them to run the real script against a scratch repository, with `sudo`, `systemctl`, `pip`, `python` and `curl` replaced by recording stand-ins, and `git` by one that refuses to work outside that scratch folder. **Unset, they mean the live app**, so never run the script without `--check` unless a deploy is what you mean.

The sudo rule it asks for lets `ubuntu` run, as root, a script that `ubuntu` can also edit; the nightly backup cron has the same property. Acceptable while `ubuntu` is the only administrator; move `backup_db.sh` out of the app folder if that changes.

The old port-8000 deployment at `/var/www/attendance` is **retired** — no systemd unit, and its data parked in `attendance_db_retired_20260930`; not to be deployed to or queried (see the same warning). `DEPLOYMENT.md` is kept as the reference for how this stack was originally built, and carries a banner saying so.

