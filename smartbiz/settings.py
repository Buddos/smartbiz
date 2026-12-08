import os
import shutil
import socket
import sys
import urllib.parse
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.environ.get("SECRET_KEY", "django-insecure-change-this-in-production")
DEBUG = os.environ.get("DEBUG", "True").lower() in ("true", "1", "t")

ALLOWED_HOSTS = [
    "127.0.0.1",
    "localhost",
    ".vercel.app",
    ".now.sh",
]

if allowed_hosts_env := os.environ.get("ALLOWED_HOSTS"):
    ALLOWED_HOSTS.extend(
        [host.strip() for host in allowed_hosts_env.split(",") if host.strip() and host.strip() not in ALLOWED_HOSTS]
    )

CSRF_TRUSTED_ORIGINS = [
    "https://*.vercel.app",
    "https://*.now.sh",
]

if csrf_origins_env := os.environ.get("CSRF_TRUSTED_ORIGINS"):
    CSRF_TRUSTED_ORIGINS.extend(
        [origin.strip() for origin in csrf_origins_env.split(",") if origin.strip() and origin.strip() not in CSRF_TRUSTED_ORIGINS]
    )

# Required behind Vercel reverse proxy for HTTPS detection
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
PRODUCT_IDENTIFICATION_VISION_ENABLED = (
    os.environ.get("PRODUCT_IDENTIFICATION_VISION_ENABLED", "true").lower()
    in {"true", "1", "t", "yes"}
)
PRODUCT_IDENTIFICATION_VISION_MODEL = os.environ.get(
    "PRODUCT_IDENTIFICATION_VISION_MODEL", ""
)
PRODUCT_IDENTIFICATION_EXTERNAL_ENABLED = (
    os.environ.get("PRODUCT_IDENTIFICATION_EXTERNAL_ENABLED", "false").lower()
    in {"true", "1", "t", "yes"}
)
PAYHERO_API_USERNAME = os.environ.get("PAYHERO_API_USERNAME", "").strip()
PAYHERO_API_PASSWORD = os.environ.get("PAYHERO_API_PASSWORD", "").strip()
PAYHERO_CHANNEL_ID = os.environ.get("PAYHERO_CHANNEL_ID", "").strip()
PAYHERO_CALLBACK_URL = os.environ.get("PAYHERO_CALLBACK_URL", "").strip()
PAYHERO_CALLBACK_SECRET = os.environ.get("PAYHERO_CALLBACK_SECRET", "").strip()


INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "daphne",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "rest_framework",
    "channels",
    "accounts.apps.AccountsConfig",
    "businesses.apps.BusinessesConfig",
    "products.apps.ProductsConfig",
    "customers.apps.CustomersConfig",
    "sales.apps.SalesConfig",
    "expenses.apps.ExpensesConfig",
    "inventory.apps.InventoryConfig",
    "analytics.apps.AnalyticsConfig",
    "ai_engine.apps.AiEngineConfig",
    "reports.apps.ReportsConfig",
    "retail.apps.RetailConfig",
    "realtime.apps.RealtimeConfig",
]

if __import__("importlib.util").util.find_spec("django_extensions") is not None:
    INSTALLED_APPS.append("django_extensions")

MIDDLEWARE = [
    "django.middleware.gzip.GZipMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "accounts.middleware.BusinessMiddleware",
]

ROOT_URLCONF = "smartbiz.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "libraries": {
                "dashboard_notifications": "analytics.templatetags.dashboard_notifications",
            },
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "smartbiz.context_processors.business_context",
            ],
        },
    },
]

WSGI_APPLICATION = "smartbiz.wsgi.application"
ASGI_APPLICATION = "smartbiz.asgi.application"

redis_url = os.environ.get("REDIS_URL", "").strip()
if redis_url:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {"hosts": [redis_url]},
        }
    }
else:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        }
    }

WEBSOCKET_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("WEBSOCKET_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]

database_url = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
if database_url.startswith("DATABASE_URL="):
    database_url = database_url[len("DATABASE_URL="):].strip()

use_sqlite_override = os.environ.get("USE_SQLITE", "").lower() in ("true", "1", "t")
running_tests = len(sys.argv) > 1 and sys.argv[1] == "test"

if database_url and not use_sqlite_override and not running_tests:
    # Handle unescaped '@' in passwords by splitting authority on the last '@'
    scheme, _, rest = database_url.partition("://")
    authority, _, path_and_query = rest.partition("/")
    if "@" in authority:
        userinfo, hostport = authority.rsplit("@", 1)
        user_part, _, pass_part = userinfo.partition(":")
        db_user = urllib.parse.unquote(user_part)
        db_password = urllib.parse.unquote(pass_part)
        host, _, port_str = hostport.partition(":")
    else:
        url = urllib.parse.urlparse(database_url)
        db_user = url.username or ""
        db_password = url.password or ""
        host = url.hostname or ""
        port_str = str(url.port or 5432)

    path_part, _, query_str = path_and_query.partition("?")
    query_params = urllib.parse.parse_qs(query_str)
    options = {}
    if "sslmode" in query_params:
        options["sslmode"] = query_params["sslmode"][0]
    elif "supabase." in host:
        options["sslmode"] = "require"

    port = int(port_str) if port_str else 5432
    use_postgres = True
    if DEBUG and not os.environ.get("VERCEL"):
        try:
            socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            use_postgres = False

    if use_postgres:
        DATABASES = {
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": path_part.lstrip("/") or "postgres",
                "USER": db_user,
                "PASSWORD": db_password,
                "HOST": host,
                "PORT": str(port),
                "CONN_MAX_AGE": 60,
                "CONN_HEALTH_CHECKS": True,
                "DISABLE_SERVER_SIDE_CURSORS": port == 6543,
                "OPTIONS": options,
            }
        }
    else:
        DATABASES = {
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": BASE_DIR / "db.sqlite3",
            }
        }
else:
    # SQLite configuration:
    # On Vercel serverless functions, the deployment directory (/var/task) is read-only.
    # SQLite needs a writable location (/tmp) to open connections and write lock/journal files.
    sqlite_db_path = BASE_DIR / "db.sqlite3"
    is_vercel = bool(os.environ.get("VERCEL")) or str(BASE_DIR).startswith("/var/task")

    if is_vercel:
        tmp_db_path = Path("/tmp/db.sqlite3")
        if sqlite_db_path.exists() and not tmp_db_path.exists():
            try:
                shutil.copy2(sqlite_db_path, tmp_db_path)
            except Exception:
                pass
        sqlite_db_path = tmp_db_path

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": sqlite_db_path,
        }
    }


AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
    {"NAME": "accounts.validators.PasswordComplexityValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Nairobi"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.smtp.EmailBackend"
    if os.environ.get("EMAIL_HOST")
    else "django.core.mail.backends.console.EmailBackend",
)
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "True").lower() in ("true", "1", "t")
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "False").lower() in ("true", "1", "t")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER or "webmaster@localhost")
AI_ENGINE_EVENT_PIPELINE = True
AI_ENGINE_MODEL_DIR = Path(os.environ.get(
    "AI_ENGINE_MODEL_DIR",
    BASE_DIR / "ai_engine" / "artifacts",
))

LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "accounts:login"

REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
        "rest_framework.authentication.BasicAuthentication",
    ],
}
