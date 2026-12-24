import socket
from unittest import mock

from rest_framework.test import APIClient

from horilla.testkit import clear_selected_company
from horilla_integrations.keys import SCOPES, issue_key

PUBLIC_ADDRESS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


def public_dns():
    """Make every host resolve to a public address."""
    return mock.patch(
        "horilla_integrations.delivery.socket.getaddrinfo",
        return_value=PUBLIC_ADDRESS,
    )


def client_for(company, scopes=None):
    _api_key, raw = issue_key(company, "test", scopes or list(SCOPES))
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return client


def fake_response(status_code):
    response = mock.Mock()
    response.status_code = status_code
    return response


class ScopeResetMixin:
    def tearDown(self):
        clear_selected_company()
        super().tearDown()
