from django.urls import path

from . import views

app_name = "children"

urlpatterns = [
    path("children/", views.overdue, name="overdue"),
    path("children/patients/<int:pk>/", views.child_file, name="file"),
    path("children/patients/<int:pk>/panel/", views.panel, name="panel"),
    path("children/patients/<int:pk>/measure/", views.measure, name="measure"),
    path("children/patients/<int:pk>/vaccinate/", views.vaccinate, name="vaccinate"),
    path("children/patients/<int:pk>/card/", views.card_pdf, name="card"),
    path("children/measurements/<int:pk>/remove/", views.measurement_remove, name="measurement_remove"),
    path("children/vaccinations/<int:pk>/remove/", views.vaccination_remove, name="vaccination_remove"),
    path("org/settings/vaccines/", views.settings_view, name="settings"),
    path("org/settings/vaccines/new/", views.vaccine_edit, name="vaccine_new"),
    path("org/settings/vaccines/<int:pk>/", views.vaccine_edit, name="vaccine_edit"),
    path("org/settings/vaccines/<int:pk>/toggle/", views.vaccine_toggle, name="vaccine_toggle"),
]
