from .base import *  # noqa
from .base import DATABASES  # noqa: F401
import os


# * GENERAL
# ------------------------------------------------------------------------------
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "*").split(",")

# * DATABASES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#databases
DATABASES['default']['USER'] = os.environ.get('POSTGRES_USER', 'metrics_user')  # noqa: F405
DATABASES['default']['PASSWORD'] = os.environ.get(
    'POSTGRES_PASSWORD',
    'insecure_password_for_local_development')  # noqa: F405

# Make ClickHouse mutations (ALTER ... UPDATE/DELETE) finish before returning, so tests see their result at once
DATABASES['clickhouse']['OPTIONS']['settings']['mutation_sync'] = 1  # noqa: F405

# * CACHES
# ------------------------------------------------------------------------------
# In memory, so the tests don't share the request counts with the Redis of local development (cleared before each
# test in src/metrics/tests/conftest.py)
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# * CORS & HOSTS
# ------------------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = os.environ.get(
    "CORS_ALLOWED_ORIGINS",
    "http://localhost:8000,https://localhost:8000"
).split(",")
