from django.urls import path

from . import views

app_name = "results"

urlpatterns = [
    path("results/", views.board, name="board"),
    path("results/waiting/", views.waiting, name="waiting"),
    path("results/requests/<int:pk>/enter/", views.enter, name="enter"),
    path("results/requests/<int:pk>/not-done/", views.not_done, name="not_done"),
    path("results/patients/<int:pk>/", views.patient_results, name="patient"),
    path("results/patients/<int:pk>/enter/", views.enter_free, name="enter_free"),
    path("results/patients/<int:pk>/review/", views.review_patient, name="review_patient"),
    path("results/<int:pk>/review/", views.review, name="review"),
    path("results/<int:pk>/remove/", views.remove, name="remove"),
]
