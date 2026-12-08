"""
Final settlement routes. In payroll/urls.py add ONE line at the end:

    from .urls_eos import urlpatterns as _eos_urls; urlpatterns += _eos_urls
"""
from django.urls import path
from . import views_eos as v

urlpatterns = [
    path("settlements/", v.settlement_register, name="settlement_register"),
    path("settlements/new/<str:kind>/<int:pk>/", v.settlement_new, name="settlement_new"),
    path("settlements/<int:pk>/", v.settlement_detail, name="settlement_detail"),
    path("settlements/<int:pk>/line/", v.settlement_add_line, name="settlement_add_line"),
    path("settlements/<int:pk>/resolve/", v.settlement_resolve_line, name="settlement_resolve_line"),
    path("settlements/<int:pk>/approve/", v.settlement_approve, name="settlement_approve"),
    path("settlements/<int:pk>/approval/decide/", v.settlement_approval_decide, name="settlement_approval_decide"),
    path("settlements/<int:pk>/approval/withdraw/", v.settlement_approval_withdraw, name="settlement_approval_withdraw"),
    path("settlements/<int:pk>/cancel/", v.settlement_cancel, name="settlement_cancel"),
    path("settlements/<int:pk>/pay/", v.settlement_pay, name="settlement_pay"),
    path("settlements/<int:pk>/close/", v.settlement_close, name="settlement_close"),
    path("settlements/<int:pk>/reopen/", v.settlement_reopen, name="settlement_reopen"),
    path("settlements/voucher/<int:payment_id>/", v.settlement_voucher, name="settlement_voucher"),
    path("api/eos/<str:kind>/<int:pk>/", v.eos_profile_card, name="eos_profile_card"),
]
