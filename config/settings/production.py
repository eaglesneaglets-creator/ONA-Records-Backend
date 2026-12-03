"""
ONA Records — production settings.

Security hardened. staging.py inherits from this file and relaxes only what
must differ, so anything added here reaches staging too.

Run with: DJANGO_SETTINGS_MODULE=config.settings.production
"""

from .base import *  # noqa: F401,F403
from decouple import config, Csv
from django.core.exceptions import ImproperlyConfigured
import dj_database_url

DEBUG = False

SECRET_KEY = config('SECRET_KEY', default='') or config('DJANGO_SECRET_KEY', default='')
if not SECRET_KEY:
    raise ImproperlyConfigured('SECRET_KEY must be set.')

ALLOWED_HOSTS = [h for h in config('ALLOWED_HOSTS', cast=Csv(), default='') if h]

# Railway injects its own domain per environment.
_railway_domain = config('RAILWAY_PUBLIC_DOMAIN', default='')
if _railway_domain:
    ALLOWED_HOSTS.append(_railway_domain)

# Railway's health prober sends Host: healthcheck.railway.app over the private
# network. Without it here the probe 400s and every deploy is marked unhealthy.
ALLOWED_HOSTS.append('healthcheck.railway.app')

# ---------------------------------------------------------------------------
# Database — Railway provides DATABASE_URL; never set it by hand there.
# ---------------------------------------------------------------------------
_database_url = config('DATABASE_URL', default='')
if not _database_url:
    raise ImproperlyConfigured('DATABASE_URL must be set.')

DATABASES = {
    'default': dj_database_url.parse(
        _database_url,
        conn_max_age=config('DB_CONN_MAX_AGE', default=600, cast=int),
        conn_health_checks=True,
        ssl_require=config('DB_SSL_REQUIRE', default=True, cast=bool),
    )
}

# ---------------------------------------------------------------------------
# Cache / Celery
# ---------------------------------------------------------------------------
REDIS_URL = config('REDIS_URL', default='')

if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
        }
    }
    SESSION_ENGINE = 'django.contrib.sessions.backends.cache'

CELERY_BROKER_URL = config('CELERY_BROKER_URL', default=REDIS_URL)
CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default=REDIS_URL)
CELERY_TASK_ALWAYS_EAGER = False
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

# ---------------------------------------------------------------------------
# Transport security
# ---------------------------------------------------------------------------
SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_REDIRECT_EXEMPT = [r'^api/v1/health/$']
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
REFRESH_COOKIE_SECURE = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'

# Must be the STORAGES dict, not the legacy STATICFILES_STORAGE setting.
# Django only back-fills STORAGES from STATICFILES_STORAGE in narrow cases; here
# it silently fell through to plain StaticFilesStorage, dropping WhiteNoise's
# manifest hashing and precompression. STATICFILES_STORAGE is removed in Django 6.0.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------
EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = config('EMAIL_HOST', default='')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
# Seconds. Without it a stalled SMTP server holds a worker indefinitely.
EMAIL_TIMEOUT = config('EMAIL_TIMEOUT', default=20, cast=int)
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='ONA Records <no-reply@onarecords.com>')

# ---------------------------------------------------------------------------
# Behind Railway's proxy: exactly one hop appends to X-Forwarded-For. Without
# this DRF keys throttles on the whole header, which the client controls, so a
# random header per request bypassed every rate limit.
REST_FRAMEWORK = {  # noqa: F405
    **REST_FRAMEWORK,  # noqa: F405
    'NUM_PROXIES': config('NUM_PROXIES', default=1, cast=int),
}

# ---------------------------------------------------------------------------
# Sentry — optional
# ---------------------------------------------------------------------------
# core/sentry.py holds the options and the scrubbing: this platform holds
# personal, identity and payment data, and none of it may reach Sentry.
SENTRY_DSN = config('SENTRY_DSN', default='')
if SENTRY_DSN:
    from core.sentry import default_environment, default_release, init_sentry

    init_sentry(
        SENTRY_DSN,
        # staging.py imports this file, so it cannot set this afterwards.
        environment=config('SENTRY_ENVIRONMENT', default=default_environment()),
        release=default_release(),
        traces_sample_rate=config('SENTRY_TRACES_SAMPLE_RATE', default=0.1, cast=float),
    )

# Payments must only ever talk to Paystack over TLS (PAYSTACK_API_BASE is a
# local-simulation hook, never a production knob).
if not PAYSTACK_API_BASE.startswith('https://'):  # noqa: F405
    raise ImproperlyConfigured('PAYSTACK_API_BASE must be https in production.')  # noqa: F405

# Every email link (verify, reset, bookings) and Paystack's return address are
# built from FRONTEND_URL. Its default is http://localhost:3000, so a deploy
# that forgets it emails customers links to nowhere. Refuse to start instead.
if not FRONTEND_URL.startswith('https://') or 'localhost' in FRONTEND_URL or '127.0.0.1' in FRONTEND_URL:  # noqa: F405
    raise ImproperlyConfigured(
        'FRONTEND_URL must be the public https address of the website (it is used in every '
        f'email link and the Paystack return address), not {FRONTEND_URL!r}.')  # noqa: F405
FRONTEND_URL = FRONTEND_URL.rstrip('/')  # noqa: F405
