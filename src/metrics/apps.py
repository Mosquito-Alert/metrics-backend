from django.apps import AppConfig


class MetricsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'src.metrics'

    def ready(self):
        from src.metrics import signals  # noqa: F401
