from django.urls import path

from . import views

app_name = "claims"

urlpatterns = [
    path("claims/", views.home, name="home"),
    path("claims/new/", views.batch_new, name="new"),
    path("claims/<int:pk>/", views.batch_detail, name="batch"),
    path("claims/<int:pk>/refresh/", views.batch_refresh, name="refresh"),
    path("claims/<int:pk>/submit/", views.batch_submit, name="submit"),
    path("claims/<int:pk>/cancel/", views.batch_cancel, name="cancel"),
    path("claims/<int:pk>/approve-rest/", views.approve_rest, name="approve_rest"),
    path("claims/<int:pk>/receive/", views.batch_receive, name="receive"),
    path("claims/<int:pk>/close/", views.batch_close, name="close"),
    path("claims/items/<int:pk>/remove/", views.item_remove, name="item_remove"),
    path("claims/items/<int:pk>/preauth/", views.item_preauth, name="item_preauth"),
    path("claims/items/<int:pk>/answer/", views.item_answer, name="item_answer"),
    path("claims/items/<int:pk>/undo/", views.item_undo, name="item_undo"),
    path("claims/authorizations/", views.auths, name="auths"),
    path("claims/authorizations/new/", views.auth_edit, name="auth_new"),
    path("claims/authorizations/<int:pk>/", views.auth_edit, name="auth_edit"),
]
