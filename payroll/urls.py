from django.urls import path
from . import views
from . import views_tracker
from . import views_payment_recon
from . import views_wps
from . import views_pay_terms
from . import views_deduction_confirm
from . import views_payroll_run
from . import views_performance
from . import views_profitability
from . import views_management
from . import views_audit
from . import views_notes
from . import views_range_report
from . import views_deduction_types
from . import views_targets
from . import views_business_rules
from . import views_deduction_ledger
from . import views_loans
from . import views_rules
from . import views_paid_holidays
from . import views_headcount
from . import views_payroll_by_department
from . import views_salary_cycle
from . import views_pms, views_pms_portal

urlpatterns = [
    path('', views.payroll_dashboard, name='payroll_dashboard'),
    # Bank management
    path('banks/', views.manage_banks, name='manage_banks'),
    path('api/banks/', views.banks_api, name='banks_api'),
    path('api/banks/<int:bank_id>/', views.bank_detail_api, name='bank_detail_api'),
    path('api/commission-tier/save/', views.save_commission_tier, name='save_commission_tier'),
    # Bank submissions
    path('api/submissions/<str:emp_type>/<int:employee_id>/', views.get_submissions, name='get_submissions'),
    path('api/submissions/save/', views.save_submissions, name='save_submissions'),
    # In-house employee adjustments
    path('api/adjustments/<int:employee_id>/', views.get_adjustments, name='get_adjustments'),
    path('api/adjustments/add/', views.add_adjustment, name='add_adjustment'),
    # Remote employee adjustments
    path('api/remote-adjustments/<int:employee_id>/', views.get_remote_adjustments, name='get_remote_adjustments'),
    path('api/remote-adjustments/add/', views.add_remote_adjustment, name='add_remote_adjustment'),
    # Delete (handles both types)
    path('api/adjustments/delete/<int:adjustment_id>/', views.delete_adjustment, name='delete_adjustment'),
    # Recalculate summaries
    path('api/recalculate/', views.recalculate_summaries, name='recalculate_summaries'),
    # Upload submission XLSX
    path('api/upload-submissions/', views.upload_submissions, name='upload_submissions'),
    path('api/tracker-import/', views_tracker.tracker_import, name='tracker_import'),
    # Payroll employee database
    path('employees/', views.payroll_employees, name='payroll_employees'),
    path('api/employee/<str:emp_type>/<int:employee_id>/update/', views.payroll_employee_update, name='payroll_employee_update'),
    # Salary cycle history — effective-dated pay cycle (per-employee + company default)
    path('api/employee/<str:emp_type>/<int:employee_id>/salary-cycle/',
         views_salary_cycle.employee_salary_cycle_history, name='employee_salary_cycle_history_payroll'),
    path('api/employee/<str:emp_type>/<int:employee_id>/salary-cycle/add/',
         views_salary_cycle.employee_salary_cycle_history_add, name='employee_salary_cycle_history_add_payroll'),
    path('api/employee/<str:emp_type>/<int:employee_id>/salary-cycle/<int:history_id>/delete/',
         views_salary_cycle.employee_salary_cycle_history_delete, name='employee_salary_cycle_history_delete_payroll'),
    path('api/salary-cycle-default/', views_salary_cycle.salary_cycle_default_list, name='salary_cycle_default_list'),
    path('api/salary-cycle-default/add/', views_salary_cycle.salary_cycle_default_add, name='salary_cycle_default_add'),
    path('api/salary-cycle-default/<int:default_id>/delete/', views_salary_cycle.salary_cycle_default_delete, name='salary_cycle_default_delete'),
    # Pay Cycle Management page — Groups + Company Default
    path('pay-cycle/', views_salary_cycle.pay_cycle_management, name='pay_cycle_management'),
    path('api/pay-cycle-bulk/', views_salary_cycle.salary_cycle_bulk_set, name='salary_cycle_bulk_set'),
    path('api/pay-cycle-groups/', views_salary_cycle.salary_cycle_groups_list, name='salary_cycle_groups_list'),
    path('api/pay-cycle-groups/<str:group_key>/add/', views_salary_cycle.salary_cycle_group_add, name='salary_cycle_group_add'),
    path('api/pay-cycle-groups/<str:group_key>/<int:entry_id>/delete/', views_salary_cycle.salary_cycle_group_delete, name='salary_cycle_group_delete'),
    # Deductions & Additions
    path('api/deductions/add/', views.add_deduction, name='add_deduction'),
    path('api/deductions/delete/<int:deduction_id>/', views.delete_deduction_entry, name='delete_deduction_entry'),
    path('api/deductions/autofill/', views.autofill_deduction, name='autofill_deduction'),
    # Per-employee deduction/addition ledger (Deductions tab drill-down)
    path('api/deduction-ledger/<str:emp_type>/<int:emp_id>/',
         views_deduction_ledger.deduction_ledger_api, name='deduction_ledger_api'),
    # Carryover skip/unskip
    path('api/carryover/<int:carryover_id>/toggle-skip/', views.toggle_carryover_skip, name='toggle_carryover_skip'),
    # Payslip download
    path('payslip/<str:emp_type>/<int:emp_id>/', views.download_payslip, name='download_payslip'),
    # Payslip history (searchable archive of Mark-as-Paid records)
    path('payslip-history/', views.payslip_history, name='payslip_history'),
    # Advance payment voucher
    path('voucher/advance/', views.advance_voucher_download, name='advance_voucher'),
    # Exchange rate
    path('api/exchange-rate/save/', views.save_exchange_rate, name='save_exchange_rate'),
    # Freeze / unfreeze payroll month
    path('api/freeze/', views.freeze_payroll, name='freeze_payroll'),
    path('api/unfreeze/', views.unfreeze_payroll, name='unfreeze_payroll'),
    # Mark as Paid / Unmark
    path('api/mark-paid/', views.mark_paid_salary, name='mark_paid_salary'),
    path('api/unmark-paid/', views.unmark_paid_salary, name='unmark_paid_salary'),
    path('api/add-payment/', views.add_partial_payment, name='add_partial_payment'),
    path('api/confirm-payment/', views.confirm_payment, name='confirm_payment'),
    path('api/query-payment/', views.query_payment, name='query_payment'),

    # Phase 9 — Payroll Run lifecycle
    path('run/<int:year>/<int:month>/', views_payroll_run.payroll_run_detail, name='payroll_run_detail'),
    path('payments/<int:year>/<int:month>/', views_payment_recon.payment_check, name='payment_check'),
    path('wps/<int:year>/<int:month>/', views_wps.wps_sif, name='wps_sif'),
    path('pay-terms/', views_pay_terms.pay_terms, name='pay_terms'),
    path('api/pay-terms/save/', views_pay_terms.pay_terms_save, name='pay_terms_save'),
    path('deductions/awaiting/', views_deduction_confirm.awaiting_check, name='deductions_awaiting'),
    # Phase 10 — Team Performance
    path('performance/<int:year>/<int:month>/', views_performance.team_performance, name='payroll_team_performance'),
    # Phase 11 — Profitability
    path('profitability/<int:year>/<int:month>/', views_profitability.profitability, name='payroll_profitability'),
    # Phase 12 — Management Dashboard
    path('management/', views_management.management_home, name='payroll_management_home'),
    path('management/<int:year>/<int:month>/', views_management.management_dashboard, name='payroll_management'),
    # Phase 13 — Audit Log
    path('audit-log/', views_audit.audit_log, name='payroll_audit_log'),

    # Phase C — Per-employee Notes & Timeline
    path('api/notes/<str:emp_type>/<int:employee_id>/', views_notes.get_employee_notes, name='get_employee_notes'),
    path('api/notes/add/', views_notes.add_employee_note, name='add_employee_note'),

    # Phase 2 — Deduction Master (configurable deduction/addition types)
    path('deduction-types/', views_deduction_types.deduction_types, name='deduction_types'),
    path('api/deduction-types/save/', views_deduction_types.deduction_type_save, name='deduction_type_save'),
    path('api/deduction-types/toggle/', views_deduction_types.deduction_type_toggle, name='deduction_type_toggle'),
    path('api/deduction-types/delete/', views_deduction_types.deduction_type_delete, name='deduction_type_delete'),

    # Phase 3 — Loans & Salary Advances
    path('loans/', views_loans.loans, name='loans'),
    path('api/loans/preview/', views_loans.loan_preview, name='loan_preview'),
    path('api/loans/save/', views_loans.loan_save, name='loan_save'),
    path('api/loans/activate/', views_loans.loan_activate, name='loan_activate'),
    path('api/loans/cancel/', views_loans.loan_cancel, name='loan_cancel'),
    path('api/loans/waive/', views_loans.loan_waive, name='loan_waive'),
    path('api/loans/delete/', views_loans.loan_delete, name='loan_delete'),

    # Phase 4 — Deduction rules & limits
    path('deduction-limits/', views_rules.deduction_rules, name='deduction_rules'),
    path('api/rules/save/', views_rules.rule_save, name='rule_save'),
    path('api/rules/toggle/', views_rules.rule_toggle, name='rule_toggle'),
    path('api/rules/delete/', views_rules.rule_delete, name='rule_delete'),

    # Paid Holidays — monthly declaration
    path('business-rules/sample-cases.csv', views_business_rules.sample_cases, name='business_rules_sample_cases'),
    path('business-rules/', views_business_rules.business_rules, name='business_rules'),
    path('business-rules/statement/<int:statement_id>/', views_business_rules.statement_detail,
         name='commission_statement'),
    path('targets/', views_targets.target_plans, name='target_plans'),
    path('contests/', views_targets.contests, name='contests'),
    path('contests/<int:contest_id>/', views_targets.contest_detail, name='contest_detail'),
    path('paid-holidays/', views_paid_holidays.paid_holidays, name='paid_holidays'),
    path('api/paid-holidays/preview/', views_paid_holidays.preview, name='paid_holiday_preview'),
    path('api/paid-holidays/confirm/', views_paid_holidays.confirm, name='paid_holiday_confirm'),
    path('api/paid-holidays/withdraw/', views_paid_holidays.withdraw, name='paid_holiday_withdraw'),
    # Paid Leave — read-only mirror of what the engine already applied
    path('api/paid-leave/', views_paid_holidays.paid_leave, name='paid_leave_view'),

    # Workforce headcount by month
    path('headcount/', views_headcount.headcount, name='headcount'),
    path('by-department/', views_payroll_by_department.payroll_by_department_view, name='payroll_by_department'),

    # Phase D — Range / Annual Report
    path('range-report/', views_range_report.range_report, name='payroll_range_report'),
    # PMS — Remote Sales Performance (Phases B + C). Views live in
    # views_pms.py / views_pms_portal.py, never in the views.py monolith
    # (standing rule). Names and paths match the sandbox URLConf the test
    # suites ran against — change one, change both.
    path('pms/', views_pms.pms_cycles, name='pms_cycles'),
    path('pms/create/', views_pms.pms_cycle_create, name='pms_cycle_create'),
    path('pms/<int:cycle_id>/advance/', views_pms.pms_cycle_advance, name='pms_cycle_advance'),
    path('pms/<int:cycle_id>/targets/', views_pms.pms_targets, name='pms_targets'),
    path('pms/<int:cycle_id>/targets/save/', views_pms.pms_target_save, name='pms_target_save'),
    path('pms/<int:cycle_id>/targets/suggest/', views_pms.pms_targets_suggest, name='pms_targets_suggest'),
    path('pms/<int:cycle_id>/targets/approve/', views_pms.pms_targets_approve, name='pms_targets_approve'),
    path('pms/<int:cycle_id>/input/', views_pms.pms_input, name='pms_input'),
    path('pms/<int:cycle_id>/input/save/', views_pms.pms_actual_save, name='pms_actual_save'),
    path('pms/<int:cycle_id>/scorecard/<int:profile_id>/', views_pms.pms_scorecard, name='pms_scorecard'),
    path('pms/<int:cycle_id>/calibration/', views_pms.pms_calibration, name='pms_calibration'),
    path('pms/<int:cycle_id>/calibration/move/', views_pms.pms_calibrate_move, name='pms_calibrate_move'),
    path('pms/<int:cycle_id>/dashboard/', views_pms.pms_dashboard, name='pms_dashboard'),
    path('pms/<int:cycle_id>/import/', views_pms.pms_import, name='pms_import'),
    path('pms/<int:cycle_id>/import/preview/', views_pms.pms_import_preview, name='pms_import_preview'),
    path('pms/<int:cycle_id>/import/apply/', views_pms.pms_import_apply, name='pms_import_apply'),
    path('pms/actions/', views_pms.pms_actions, name='pms_actions'),
    path('pms/actions/<int:action_id>/update/', views_pms.pms_action_update, name='pms_action_update'),
    path('pms/checkpoints/<int:checkpoint_id>/save/', views_pms.pms_checkpoint_save, name='pms_checkpoint_save'),
    path('pms/link-user/', views_pms.pms_link_user, name='pms_link_user'),
    # PMS Phase C — TL portal. DIFFERENT gate on purpose: these views check the
    # portal_user link on PmsProfile, not the payroll section grant. A TL login
    # sees exactly one team — its own.
    path('pms/my-team/', views_pms_portal.portal_home, name='pms_portal_home'),
    path('pms/my-team/<int:cycle_id>/', views_pms_portal.portal_input, name='pms_portal_input'),
    path('pms/my-team/<int:cycle_id>/save/', views_pms_portal.portal_actual_save, name='pms_portal_actual_save'),
    path('pms/my-team/<int:cycle_id>/scorecard/<int:profile_id>/', views_pms_portal.portal_scorecard, name='pms_portal_scorecard'),
]
from .urls_eos import urlpatterns as _eos_urls; urlpatterns += _eos_urls  # final settlement
