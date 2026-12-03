from django.contrib import admin
from django.urls import include, path

from competitions import views as comp_views

admin.site.site_header = "CourtFlow admin"
admin.site.site_title = "CourtFlow admin"

urlpatterns = [
    path("", comp_views.landing, name="landing"),
    path("healthz", comp_views.healthz, name="healthz"),
    path("django-admin/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("", include("competitions.urls")),
]

handler403 = "competitions.views.error_403"
handler404 = "competitions.views.error_404"
handler500 = "competitions.views.error_500"
