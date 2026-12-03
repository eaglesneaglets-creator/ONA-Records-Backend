"""Helpers for httpOnly refresh-token cookies and CSRF origin checks."""

from urllib.parse import urlparse

from django.conf import settings
from rest_framework.exceptions import PermissionDenied


def set_refresh_cookie(response, refresh_token: str) -> None:
    max_age = int(settings.SIMPLE_JWT['REFRESH_TOKEN_LIFETIME'].total_seconds())
    response.set_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=max_age,
        httponly=True,
        secure=settings.REFRESH_COOKIE_SECURE,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
        path=settings.REFRESH_COOKIE_PATH,
        domain=settings.REFRESH_COOKIE_DOMAIN,
    )


def clear_refresh_cookie(response) -> None:
    response.delete_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        path=settings.REFRESH_COOKIE_PATH,
        domain=settings.REFRESH_COOKIE_DOMAIN,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
    )


def _allowed_origins(request) -> set[str]:
    origins = set()
    for raw in (settings.FRONTEND_URL, *settings.CORS_ALLOWED_ORIGINS, *settings.CSRF_TRUSTED_ORIGINS):
        if raw:
            parsed = urlparse(raw)
            if parsed.scheme and parsed.netloc:
                origins.add(f'{parsed.scheme}://{parsed.netloc}'.lower())
    host = request.get_host()
    if host:
        origins.add(f'{request.scheme}://{host}'.lower())
    return origins


def verify_cookie_origin(request) -> None:
    """
    Guard cookie-authenticated auth endpoints against cross-site requests.

    Requires an explicit custom header (`X-Requested-With`) when an Origin is
    present and verifies that Origin is in the configured allow-list.
    """
    origin = request.headers.get('Origin', '').strip().lower()
    if origin and origin not in _allowed_origins(request):
        raise PermissionDenied('Cross-origin cookie request rejected.')
    if not request.headers.get('X-Requested-With'):
        raise PermissionDenied('Missing X-Requested-With header for cookie auth.')
