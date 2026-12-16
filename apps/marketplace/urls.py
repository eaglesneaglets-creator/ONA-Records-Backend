"""/api/v1/pro/ — a professional's own endpoints (v0.2). Staff routes live in config/admin_api.py."""

from django.urls import path

from .views import ProMeView

urlpatterns = [
    path('me/', ProMeView.as_view(), name='pro-me'),
]
