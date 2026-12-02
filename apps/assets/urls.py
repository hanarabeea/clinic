from django.urls import path

from . import views

app_name = "assets"

urlpatterns = [
    path("assets/", views.asset_list, name="list"),
    path("assets/new/", views.asset_new, name="new"),
    path("assets/from-purchase/<int:line_pk>/", views.from_purchase, name="from_purchase"),
    path("assets/<int:pk>/", views.asset_detail, name="asset"),
    path("assets/<int:pk>/edit/", views.asset_edit, name="edit"),
    path("assets/<int:pk>/dispose/", views.asset_dispose, name="dispose"),
    path("assets/<int:pk>/undo-disposal/", views.asset_undo_disposal, name="undo_disposal"),
    path("assets/<int:pk>/cancel/", views.asset_cancel, name="cancel"),
    path("assets/depreciation/", views.runs, name="runs"),
    path("assets/depreciation/post/", views.run_post, name="run_post"),
    path("assets/depreciation/settings/", views.run_settings, name="run_settings"),
    path("assets/depreciation/<int:pk>/", views.run_detail, name="run"),
    path("assets/depreciation/<int:pk>/reverse/", views.run_reverse, name="run_reverse"),
]
