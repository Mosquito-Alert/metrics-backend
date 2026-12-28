import os

from .base import *  # noqa
from .base import DATABASES  # noqa: F401

# * GENERAL
# ------------------------------------------------------------------------------
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "metrics.mosquitoalert.com").split(",")  # noqa: F405
DEBUG = False

# * DATABASES
# ------------------------------------------------------------------------------
DATABASES['default']['USER'] = os.environ.get('POSTGRES_USER')  # noqa: F405
DATABASES['default']['PASSWORD'] = os.environ.get('POSTGRES_PASSWORD')  # noqa: F405

# * SECURITY
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-secure
SESSION_COOKIE_SECURE = True
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-secure
CSRF_COOKIE_SECURE = True
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
# The proxies in front of the app (the Nginx of the host, then the one of the compose), which both append to
# X-Forwarded-For. The client's IP, for the request rates, is the one before them: a client that sends its own
# X-Forwarded-For can't change it.
REST_FRAMEWORK['NUM_PROXIES'] = int(os.getenv('NUM_PROXIES', '2'))  # noqa: F405

# * CORS & HOSTS
# ------------------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = os.environ.get(
    "CORS_ALLOWED_ORIGINS",
    "https://metrics.mosquitoalert.com"
).split(",")

# * STATIC
# ------------------------------------------------------------------------------
STATIC_URL = '/api/v2/static/'
STATIC_ROOT = '/usr/app/static'   # matches the volume mount

# * LOGGING
# ------------------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"require_debug_false": {"()": "django.utils.log.RequireDebugFalse"}},
    "formatters": {
        "verbose": {
            "format": "%(levelname)s %(asctime)s %(module)s %(process)d %(thread)d %(message)s",
        },
    },
    "handlers": {
        "mail_admins": {
            "level": "ERROR",
            "filters": ["require_debug_false"],
            "class": "django.utils.log.AdminEmailHandler",
        },
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {"level": "INFO", "handlers": ["console"]},
    "loggers": {
        "django.request": {
            "handlers": ["mail_admins"],
            "level": "ERROR",
            "propagate": True,
        },
        "django.security.DisallowedHost": {
            "level": "ERROR",
            "handlers": ["console", "mail_admins"],
            "propagate": True,
        },
    },
}


# * API Settings
# -------------------------------------------------------------------------------

# Spectacular settings
SPECTACULAR_SETTINGS["SERVERS"] = [  # noqa: F405
    {"url": "https://metrics.mosquitoalert.com/api/v2", "description": "Production server"}
]
