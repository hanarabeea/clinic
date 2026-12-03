from django.contrib import admin
from django.urls import include, path

from apps.core import views as core_views
from apps.core.health import healthz

urlpatterns = [
    path("healthz/", healthz, name="healthz"),
    path("manifest.webmanifest", core_views.manifest, name="manifest"),
    path("sw.js", core_views.service_worker, name="service_worker"),
    path("", include("apps.dashboard.urls")),
    path("accounts/", include("apps.accounts.urls")),
    path("org/", include("apps.organizations.urls")),
    path("", include("apps.messaging.urls")),
    path("", include("apps.doctors.urls")),
    path("", include("apps.patients.urls")),
    path("", include("apps.scheduling.urls")),
    path("", include("apps.notifications.urls")),
    path("", include("apps.reception.urls")),
    path("", include("apps.billing.urls")),
    path("", include("apps.clinical.urls")),
    path("", include("apps.prescriptions.urls")),
    path("", include("apps.obstetrics.urls")),
    path("", include("apps.center.urls")),
    path("", include("apps.results.urls")),
    path("", include("apps.online.urls")),
    path("", include("apps.recalls.urls")),
    path("", include("apps.children.urls")),
    path("", include("apps.ledger.urls")),
    path("", include("apps.treasury.urls")),
    path("", include("apps.theatre.urls")),
    path("", include("apps.invoicing.urls")),
    path("", include("apps.purchasing.urls")),
    path("", include("apps.inventory.urls")),
    path("", include("apps.assets.urls")),
    path("", include("apps.claims.urls")),
    path("activity/", include("apps.audit.urls")),
    path("django-admin/", admin.site.urls),
]

handler403 = "apps.core.views.permission_denied"
