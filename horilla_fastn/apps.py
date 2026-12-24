from django.apps import AppConfig
from django.conf import settings


class HorillaFastnConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "horilla_fastn"
    verbose_name = "Integrations (fastn)"

    def ready(self):
        from django.urls import include, path

        from horilla.urls import urlpatterns

        settings.APPS.append("horilla_fastn")
        urlpatterns.append(
            path("", include("horilla_fastn.urls")),
        )
        super().ready()
