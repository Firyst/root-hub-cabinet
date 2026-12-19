import json
import os
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
TASK_VOLUME_RELIABLE_ROOT = Path(os.environ.get(
    "TASK_VOLUME_RELIABLE_ROOT", BASE_DIR / "task-volumes" / "reliable",
))
TASK_VOLUME_BULK_ROOT = Path(os.environ.get(
    "TASK_VOLUME_BULK_ROOT", BASE_DIR / "task-volumes" / "bulk",
))
TASKS_WORKER_TOKEN = os.environ.get("TASKS_WORKER_TOKEN", "")
PROXMOX_STATUS_NODE = os.environ.get("PROXMOX_STATUS_NODE", "server01")
PROXMOX_STATUS_STORAGE = os.environ.get("PROXMOX_STATUS_STORAGE", "local-zfs")
PROXMOX_API_ENV = Path(os.environ.get("PROXMOX_API_ENV", BASE_DIR / ".secrets/proxmox-api.env"))
PROXMOX_CONSOLE_ENV = Path(os.environ.get(
    "PROXMOX_CONSOLE_ENV", BASE_DIR / ".secrets/proxmox-console.env"
))

# These settings are for the loopback development server.
DEBUG = True
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "django-insecure-root-hub-local-dev")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "accounts",
    "cabinet",
    "landing",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("PGDATABASE", "root_hub_cabinet"),
        "USER": os.environ.get("PGUSER", "root_hub_cabinet"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "127.0.0.1"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
}
if os.environ.get("DJANGO_USE_SQLITE") == "1":
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "cabinet.sqlite3",
        # Reserve the SQLite write lock before checking quota in a transaction.
        "OPTIONS": {"transaction_mode": "IMMEDIATE"},
    }

AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "cabinet:login"
LOGIN_REDIRECT_URL = "cabinet:home"
LOGOUT_REDIRECT_URL = "cabinet:login"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{validator}"}
    for validator in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]

LANGUAGE_CODE = "ru"
TIME_ZONE = "Europe/Moscow"
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Per-node SHA-256 digests. The raw credential stays on the compute host.
COMPUTE_TOKENS = json.loads(os.environ.get("COMPUTE_TOKENS", "{}"))
if not isinstance(COMPUTE_TOKENS, dict) or any(
    not re.fullmatch("[a-z0-9-]{1,48}", name)
    or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
    for name, digest in COMPUTE_TOKENS.items()
):
    raise ValueError("Invalid COMPUTE_TOKENS node name or SHA-256 digest")

HOST_ROUTES_DIGEST = os.environ.get("HOST_ROUTES_DIGEST", "")
HOST_STORAGE_DIGEST = os.environ.get("HOST_STORAGE_DIGEST", "")

# Empty until the restricted SSH key is installed.
VOLUME_COMPUTE_HOST = os.environ.get("VOLUME_COMPUTE_HOST", "")

# Pin the reverse proxy to VM101 even if Proxmox reuses the VMID.
TASK_COMPUTE_UUID = os.environ.get("TASK_COMPUTE_UUID", "").lower()
if not re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}){3}-[a-f0-9]{12}", TASK_COMPUTE_UUID):
    TASK_COMPUTE_UUID = ""

# SHA-256 of the token in /etc/root-hub/model-gateway.env on Compute. Empty disables the wake API.
MODEL_WAKE_DIGEST = os.environ.get("MODEL_WAKE_DIGEST", "")

# Model name -> parameters of its standing task. The entries are checked by cabinet.model_service.
MODEL_SERVICES = json.loads(os.environ.get("MODEL_SERVICES", "{}"))
if not isinstance(MODEL_SERVICES, dict):
    raise ValueError("Invalid MODEL_SERVICES: expected an object of model names")

# Where the model API answers for clients, e.g. https://ai.root-hub.ru/v1. The chat page prints it in its
# instructions for OpenCode; empty leaves the instructions out.
MODEL_API_URL = os.environ.get("MODEL_API_URL", "").rstrip("/")
