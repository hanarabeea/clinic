from django.urls import path

from . import views

app_name = "online"

urlpatterns = [
    # public: the clinic's booking page (no sign-in; off unless the clinic switched it on)
    path("book/<slug:slug>/", views.book, name="book"),
    path("book/<slug:slug>/days/", views.book_days, name="book_days"),
    path("book/<slug:slug>/times/", views.book_times, name="book_times"),
    path("book/<slug:slug>/details/", views.book_details, name="book_details"),
    path("book/<slug:slug>/verify/", views.book_verify, name="book_verify"),
    path("book/<slug:slug>/logo/", views.clinic_logo, name="logo"),
    # public: the patient's own link
    path("p/<str:token>/", views.portal, name="portal"),
    path("p/<str:token>/bookings/<int:pk>/cancel/", views.portal_cancel, name="portal_cancel"),
    path("p/<str:token>/bookings/<int:pk>/move/", views.portal_move, name="portal_move"),
    path("p/<str:token>/prescriptions/<int:pk>/", views.portal_prescription, name="portal_prescription"),
    path("p/<str:token>/intake/", views.portal_intake, name="portal_intake"),
    # staff
    path("org/settings/online/", views.settings_view, name="settings"),
    path("patients/<int:pk>/link/send/", views.send_link, name="send_link"),
    path("patients/<int:pk>/link/revoke/", views.revoke_link, name="revoke_link"),
]
