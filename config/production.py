"""Django settings for Uvicorn behind the hypervisor's HTTPS reverse proxy."""

import os

from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F403


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"Set {name} in .secrets/cabinet.env.")
    return value


DEBUG = False
SECRET_KEY = required("DJANGO_SECRET_KEY")
if len(SECRET_KEY) < 50 or len(set(SECRET_KEY)) < 6 or SECRET_KEY.startswith("django-insecure-"):
    raise ImproperlyConfigured("Generate DJANGO_SECRET_KEY with openssl rand -hex 32.")

ALLOWED_HOSTS = [host.strip() for host in required("ROOT_HUB_HOSTS").split(",") if host.strip()]
if not ALLOWED_HOSTS or any(host[0] in "*." or "/" in host or ":" in host for host in ALLOWED_HOSTS):
    raise ImproperlyConfigured("ROOT_HUB_HOSTS must list explicit DNS names.")
CSRF_TRUSTED_ORIGINS = [f"https://{host}" for host in ALLOWED_HOSTS]

if os.environ.get("DJANGO_USE_SQLITE") == "1":
    raise ImproperlyConfigured("Production requires PostgreSQL.")
for name in ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD"):
    required(name)

# Uvicorn validates the proxy IP before setting the HTTPS scheme in the ASGI scope.
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 3600

MIDDLEWARE = [
    MIDDLEWARE[0],  # noqa: F405
    "whitenoise.middleware.WhiteNoiseMiddleware",
    *MIDDLEWARE[1:],  # noqa: F405
]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

# Sibling sites must not be able to set cabinet cookies via Domain=root-hub.ru.
SESSION_COOKIE_NAME = "__Host-sessionid"
CSRF_COOKIE_NAME = "__Host-csrftoken"
SESSION_COOKIE_DOMAIN = None
CSRF_COOKIE_DOMAIN = None
