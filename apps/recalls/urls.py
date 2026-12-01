from django.urls import path

from . import views

app_name = "recalls"

urlpatterns = [
    path("recalls/", views.home, name="home"),
    path("recalls/<slug:kind>/", views.kind_view, name="kind"),
]
