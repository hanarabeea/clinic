from django.urls import path

from . import settings_views, views

app_name = "patients"

urlpatterns = [
    path("org/settings/patient-fields/", settings_views.fields_settings, name="fields_settings"),
    path("org/settings/patient-fields/<int:pk>/toggle/", settings_views.field_toggle, name="field_toggle"),
    path("patients/", views.patient_list, name="list"),
    path("patients/duplicates/", views.duplicates_check, name="duplicates_check"),
    path("patients/add/", views.patient_add, name="add"),
    path("patients/<int:pk>/", views.patient_detail, name="detail"),
    path("patients/<int:pk>/edit/", views.patient_edit, name="edit"),
    path("patients/<int:pk>/intake/", views.intake, name="intake"),
    path("patients/<int:pk>/allergies/add/", views.allergy_add, name="allergy_add"),
    path("patients/<int:pk>/allergies/<int:allergy_pk>/delete/", views.allergy_delete, name="allergy_delete"),
    path("patients/<int:pk>/conditions/add/", views.condition_add, name="condition_add"),
    path("patients/<int:pk>/conditions/<int:condition_pk>/delete/", views.condition_delete, name="condition_delete"),
    path("patients/<int:pk>/medications/", views.medications, name="medications"),
    path("patients/<int:pk>/medications/add/", views.medication_add, name="medication_add"),
    path("patients/<int:pk>/medications/drugs/", views.medication_drugs, name="medication_drugs"),
    path("patients/<int:pk>/medications/<int:med_pk>/stop/", views.medication_stop, name="medication_stop"),
    path("patients/<int:pk>/past-history/", views.past_history, name="past_history"),
    path("patients/<int:pk>/past-history/add/", views.past_history_add, name="past_history_add"),
    path("patients/<int:pk>/past-history/<int:item_pk>/remove/", views.past_history_remove, name="past_history_remove"),
    path("patients/<int:pk>/merge/", views.merge_search, name="merge_search"),
    path("patients/<int:pk>/merge/<int:duplicate_pk>/", views.merge_confirm, name="merge_confirm"),
]
