from django.urls import path

from . import views

app_name = "prescriptions"

urlpatterns = [
    path("desk/visits/<int:visit_pk>/rx/", views.builder, name="builder"),
    path("rx/<int:pk>/drugs/", views.drug_search, name="drug_search"),
    path("rx/<int:pk>/items/add/", views.item_add, name="item_add"),
    path("rx/<int:pk>/fields/", views.rx_fields, name="fields"),
    path("rx/<int:pk>/pdf/", views.rx_pdf, name="pdf"),
    path("rx/<int:pk>/dictate/", views.dictate, name="dictate"),
    path("rx/<int:pk>/suggestions/", views.suggestions, name="suggestions"),
    path("rx/<int:pk>/suggestions/add/", views.suggestion_add, name="suggestion_add"),
    path("rx/<int:pk>/suggestions/add-all/", views.suggestion_add_all, name="suggestion_add_all"),
    path("rx/<int:pk>/suggestions/hide/", views.suggestion_hide, name="suggestion_hide"),
    path("prescriptions/suggestions/", views.learned, name="learned"),
    path("rx/<int:pk>/schedule/send/", views.send_schedule, name="send_schedule"),
    path("v/<str:token>/", views.verify, name="verify"),
    path("speech/transcribe/", views.transcribe, name="transcribe"),
    path("rx/<int:pk>/dictate/add/", views.dictate_add, name="dictate_add"),
    path("rx/<int:pk>/<str:action>/", views.rx_action, name="action"),
    path("rx/items/<int:item_pk>/", views.item_update, name="item_update"),
    path("rx/items/<int:item_pk>/to-catalog/", views.item_to_catalog, name="item_to_catalog"),
    path("rx/items/<int:item_pk>/alternatives/", views.item_alternatives, name="item_alternatives"),
    path("rx/items/<int:item_pk>/substitute/", views.item_substitute, name="item_substitute"),
    path("rx/items/<int:item_pk>/<str:action>/", views.item_action, name="item_action"),
    path("rx/<int:pk>/requests/add/", views.request_add, name="request_add"),
    path("rx/<int:pk>/requests/dictate/", views.request_dictate, name="request_dictate"),
    path("rx/<int:pk>/requests/add-many/", views.request_add_many, name="request_add_many"),
    path("rx/requests/<int:req_pk>/", views.request_update, name="request_update"),
    path("rx/requests/<int:req_pk>/remove/", views.request_remove, name="request_remove"),
    path("patients/<int:patient_pk>/prescriptions/", views.patient_prescriptions, name="patient_list"),
    path("org/settings/prescription/", views.settings_prescription, name="settings"),
    path("org/settings/prescription/calibration.pdf", views.calibration_pdf, name="calibration"),
    path("prescriptions/drugs/", views.drug_catalog, name="drugs"),
    path("prescriptions/drugs/<int:pk>/toggle/", views.drug_toggle, name="drug_toggle"),
    path("prescriptions/drugs/<int:pk>/", views.drug_edit, name="drug_edit"),
    path("prescriptions/categories/", views.categories_settings, name="categories"),
    path("prescriptions/phrases/", views.phrases_settings, name="phrases"),
    path("prescriptions/templates/", views.template_list, name="templates"),
    path("prescriptions/templates/<int:pk>/delete/", views.template_delete, name="template_delete"),
]
