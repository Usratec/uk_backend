from django.urls import path

from apps.core import views

urlpatterns = [
    path("app/version/", views.AppVersionView.as_view(), name="app-version"),
]
