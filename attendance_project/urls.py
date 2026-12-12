from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

# Customize Django Admin
admin.site.site_header = "Taamul People Admin"
admin.site.site_title = "Taamul People"
admin.site.index_title = "Administration"

# Phase 7: payroll models are read-only in Django Admin except for a super admin.
from attendance import admin_guard  # noqa: E402
admin_guard.apply()

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('attendance.urls')),
    path('payroll/', include('payroll.urls')),
]

# Serve media files in development
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
