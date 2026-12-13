from django.urls import path
from django.contrib.auth import views as auth_views
from . import views

urlpatterns = [
    path('', views.upload_file, name='upload'),
    path('upload/multiday/', views.upload_file_multiday, name='upload_multiday'),
    path('upload/remote/', views.upload_remote_call_stats, name='upload_remote'),
    path('upload/remote/monthly/', views.upload_remote_monthly, name='upload_remote_monthly'),
    path('upload/remote/monthly/single/', views.upload_remote_monthly_single, name='upload_remote_monthly_single'),
    path('report/', views.attendance_report, name='report'),
    path('report/download/', views.download_report, name='download_report'),
    path('report/download/employee/<int:employee_id>/', views.download_employee_report, name='download_employee_report'),
    path('report/remote/', views.remote_attendance_report, name='remote_report'),
    path('report/remote/download/', views.download_remote_report, name='download_remote_report'),
    path('report/remote/download/employee/<int:employee_id>/', views.download_remote_employee_report, name='download_remote_employee_report'),
    path('report/remote/download/employee/<int:employee_id>/talktime/', views.download_remote_talktime_report, name='download_remote_talktime_report'),
    path('api/attendance/update/', views.update_attendance, name='update_attendance'),
    path('api/remote/attendance/update/', views.update_remote_attendance, name='update_remote_attendance'),
    path('login/', auth_views.LoginView.as_view(redirect_authenticated_user=True), name='login'),
    path('logout/', auth_views.LogoutView.as_view(), name='logout'),
    # Employee Portal
    path('portal/', views.employee_portal, name='employee_portal'),
    path('portal/login/', views.employee_login, name='employee_login'),
    path('portal/logout/', views.employee_logout, name='employee_logout'),
    path('portal/early-leave-request/', views.submit_early_leave_request, name='submit_early_leave'),
    path('portal/leave-request/', views.submit_leave_request, name='submit_leave_request'),
    path('portal/api/my-requests/', views.get_my_requests, name='get_my_requests'),
    path('portal/change-password/', views.employee_change_password, name='employee_change_password'),
    # Request Approval Endpoints (Admin)
    path('request/<int:request_id>/data/', views.get_request_attendance_data, name='get_request_data'),
    path('request/<int:request_id>/approve/', views.approve_early_leave, name='approve_request'),
    path('request/<int:request_id>/decline/', views.decline_early_leave, name='decline_request'),
    path('api/pending-count/', views.get_pending_count, name='get_pending_count'),
    path('api/pending-requests/', views.get_pending_requests, name='get_pending_requests'),
    path('set-period/', views.set_period, name='set_period'),
    # Employee Management (Admin)
    path('employees/', views.employee_management, name='employee_management'),
    path('employees/create/', views.create_employee, name='create_employee'),
    path('employees/update/', views.update_employee, name='update_employee'),
    path('employees/bulk-update/', views.bulk_update_employees, name='bulk_update_employees'),
    path('employees/merge/', views.merge_employees, name='merge_employees'),
    path('employees/delete/', views.delete_employee, name='delete_employee'),
    path('employees/deactivate/', views.deactivate_employee, name='deactivate_employee'),
    path('employees/reactivate/', views.reactivate_employee, name='reactivate_employee'),
    path('employees/link/', views.link_employees, name='link_employees'),
    path('employees/unlink/', views.unlink_employees, name='unlink_employees'),
    # Salary cycle history — effective-dated pay cycle per employee
    path('employees/<str:emp_type>/<int:employee_id>/salary-cycle/',
         views.employee_salary_cycle_history, name='employee_salary_cycle_history'),
    path('employees/<str:emp_type>/<int:employee_id>/salary-cycle/add/',
         views.employee_salary_cycle_history_add, name='employee_salary_cycle_history_add'),
    path('employees/<str:emp_type>/<int:employee_id>/salary-cycle/<int:history_id>/delete/',
         views.employee_salary_cycle_history_delete, name='employee_salary_cycle_history_delete'),
    # Employee Profile — 360° view (Phase 3)
    # The remote routes are declared FIRST: 'remote' would otherwise be
    # captured by <str:person_id> and looked up as an in-house person_id.
    path('employees/remote/<str:extension_id>/profile/',
         views.remote_employee_profile, name='remote_employee_profile'),
    path('employees/remote/<str:extension_id>/profile/compliance/reveal/',
         views.remote_compliance_reveal, name='remote_compliance_reveal'),
    path('employees/<str:person_id>/profile/', views.employee_profile, name='employee_profile'),
    # Reveal one masked compliance value. POST only, role-checked server-side,
    # and every call writes an AuditLog 'view' row.
    path('employees/<str:person_id>/profile/compliance/reveal/',
         views.compliance_reveal, name='compliance_reveal'),
    # Compliance Watchlist — 90/60/30 expiry bands across all staff
    path('compliance/', views.compliance_watchlist, name='compliance_watchlist'),
    path('compliance/export/', views.compliance_watchlist_csv,
         name='compliance_watchlist_csv'),
    # Leave Management (Admin)
    path('on-duty-requests/', views.on_duty_requests, name='on_duty_requests'),
    path('mark-approvals/', views.mark_approvals, name='mark_approvals'),
    path('employees/record-requests/', views.record_requests, name='record_requests'),
    path('inbox/', views.approvals_inbox, name='approvals_inbox'),
    path('held-changes/', views.held_changes, name='held_changes'),
    path('checks/', views.check_findings, name='check_findings'),
    path('uploads/register/', views.upload_register, name='upload_register'),
    path('hr-requests/', views.hr_requests, name='hr_requests'),
    path('on-duty-requests/approve-all/', views.approve_all_on_duty, name='approve_all_on_duty'),
    path('leave-requests/', views.leave_management, name='leave_management'),
    path('leave/<int:leave_id>/approve/', views.approve_leave_request, name='approve_leave'),
    path('leave/<int:leave_id>/reject/', views.reject_leave_request, name='reject_leave'),
    # Annual Leave Management (Admin)
    path('annual-leave/', views.annual_leave_management, name='annual_leave_management'),
    path('annual-leave/add/', views.add_annual_leave, name='add_annual_leave'),
    path('annual-leave/<int:leave_id>/delete/', views.delete_annual_leave, name='delete_annual_leave'),
    # Special Shift Periods (Admin)
    path('special-shifts/', views.special_shift_periods, name='special_shift_periods'),
    path('special-shifts/add/', views.add_special_shift_period, name='add_special_shift_period'),
    path('special-shifts/<int:period_id>/update/', views.update_special_shift_period, name='update_special_shift_period'),
    path('special-shifts/<int:period_id>/delete/', views.delete_special_shift_period, name='delete_special_shift_period'),
    # User Management (IT Admin only)
    path('user-management/', views.user_management, name='user_management'),
    path('user-management/create/', views.create_user, name='create_user'),
    path('user-management/<int:user_id>/update/', views.update_user, name='update_user'),
    path('user-management/<int:user_id>/delete/', views.delete_user, name='delete_user'),
]
