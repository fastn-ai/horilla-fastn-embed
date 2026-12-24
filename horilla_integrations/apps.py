from django.apps import AppConfig
from django.conf import settings


class HorillaIntegrationsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "horilla_integrations"
    verbose_name = "Integrations"

    def ready(self):
        from django.urls import include, path

        from horilla.urls import urlpatterns

        settings.APPS.append("horilla_integrations")
        urlpatterns.append(path("", include("horilla_integrations.urls")))
        # Under /api/v1/ next to the rest of the API, so the drf-yasg schema
        # at /api/v1/swagger.json documents these endpoints too.
        urlpatterns.append(
            path(
                "api/v1/integrations/",
                include("horilla_integrations.urls_api"),
            )
        )
        from horilla_integrations import scheduler  # noqa: F401
        from horilla_integrations import signals

        signals.connect_optional()
        super().ready()
