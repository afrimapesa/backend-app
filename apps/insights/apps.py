from django.apps import AppConfig


class InsightsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.insights"
    verbose_name = "News & insights"

    def ready(self) -> None:
        from . import headlines, signals  # noqa: F401  (feed adapter; cache invalidation)
