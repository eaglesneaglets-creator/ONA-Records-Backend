"""/api/v1/pro/ — a professional's own endpoints (v0.2). Staff routes live in config/admin_api.py."""

from django.urls import path

from .profile import (PortfolioItemView, PortfolioView, ProfilePhotoView, ProfileView, ProMediaView,
                      SubmitView)
from .views import ProMeView

urlpatterns = [
    path('me/', ProMeView.as_view(), name='pro-me'),
    path('profile/', ProfileView.as_view(), name='pro-profile'),
    path('profile/photo/', ProfilePhotoView.as_view(), name='pro-profile-photo'),
    path('profile/submit/', SubmitView.as_view(), name='pro-profile-submit'),
    path('portfolio/', PortfolioView.as_view(), name='pro-portfolio'),
    path('portfolio/<uuid:pk>/', PortfolioItemView.as_view(), name='pro-portfolio-item'),
    path('media/<str:token>/', ProMediaView.as_view(), name='pro-media'),
]
