from django.urls import path

from horilla_integrations import views

urlpatterns = [
    path(
        "settings/integrations/api/",
        views.integration_settings,
        name="integration-settings",
    ),
    path(
        "settings/integrations/api/keys/",
        views.api_key_create,
        name="integration-api-key-create",
    ),
    path(
        "settings/integrations/api/keys/<int:pk>/revoke/",
        views.api_key_revoke,
        name="integration-api-key-revoke",
    ),
    path(
        "settings/integrations/api/webhooks/",
        views.endpoint_create,
        name="integration-webhook-create",
    ),
    path(
        "settings/integrations/api/webhooks/<int:pk>/delete/",
        views.endpoint_delete,
        name="integration-webhook-delete",
    ),
    path(
        "settings/integrations/api/webhooks/<int:pk>/test/",
        views.endpoint_test,
        name="integration-webhook-test",
    ),
]
