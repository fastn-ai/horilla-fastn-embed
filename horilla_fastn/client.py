"""
Talks to fastn over its REST API. Server side only: the API key never reaches
the browser.

Everything here is optional. With FASTN_API_KEY empty, nothing is called.
"""

import logging
from urllib.parse import quote

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10
CONNECTION_NAME = "Horilla"
# The admin is waiting on the token; fastn creates the customer on first use.
TOKEN_TIMEOUT_SECONDS = 15


class FastnNotConfigured(Exception):
    """FASTN_API_KEY is empty."""


class FastnError(Exception):
    """fastn answered with an error; the body is logged, never shown."""


def is_configured():
    return bool(getattr(settings, "FASTN_API_KEY", ""))


def can_connect_horilla():
    """Whether fastn can be given a connection back to this Horilla."""
    return is_configured() and all(
        getattr(settings, name, "")
        for name in ("FASTN_CONNECTOR_ID", "FASTN_AUTH_METHOD_ID", "FASTN_HORILLA_URL")
    )


def _base_url():
    return (getattr(settings, "FASTN_BASE_URL", "") or "https://api.fastn.dev").rstrip(
        "/"
    )


def mint_token(customer_id, customer_name, user):
    """
    Mint a short-lived embed token for the hub iframe, creating the fastn
    customer on first use. Returns {"token", "baseUrl", "expiresIn"}.
    """
    if not is_configured():
        raise FastnNotConfigured()
    body = {
        "endOrgId": customer_id,
        "createIfMissing": True,
        "customerName": customer_name,
        "userId": f"horilla-user-{user.pk}",
        "userEmail": user.email or "",
        "userName": user.get_full_name() or user.get_username(),
    }
    try:
        response = requests.post(
            f"{_base_url()}/v1/embed/token",
            json=body,
            headers={"Authorization": f"Bearer {settings.FASTN_API_KEY}"},
            timeout=TOKEN_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning("fastn: token request failed: %s", exc)
        raise FastnError("unreachable") from exc
    if response.status_code != 200:
        logger.warning(
            "fastn: token request answered %s: %s",
            response.status_code,
            response.text[:500],
        )
        raise FastnError(str(response.status_code))
    data = (response.json() or {}).get("data") or {}
    if not data.get("token"):
        logger.warning("fastn: token response had no data.token")
        raise FastnError("no token")
    return {
        "token": data["token"],
        "baseUrl": _base_url(),
        "expiresIn": data.get("expiresIn"),
    }


def _request(method, path, body):
    """Call the fastn platform API with the workspace key. Returns (status, json)."""
    try:
        response = requests.request(
            method,
            f"{_base_url()}{path}",
            json=body,
            headers={"Authorization": f"Bearer {settings.FASTN_API_KEY}"},
            timeout=TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning("fastn: %s %s failed: %s", method, path, exc)
        raise FastnError("unreachable") from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code >= 400 and response.status_code != 409:
        logger.warning(
            "fastn: %s %s answered %s: %s",
            method,
            path,
            response.status_code,
            response.text[:500],
        )
        raise FastnError(str(response.status_code))
    return response.status_code, data


def ensure_customer(customer_id, customer_name):
    """Create the fastn customer for a company; an existing one is fine."""
    _request("POST", "/api/v1/orgs", {"name": customer_name, "orgId": customer_id})


def save_horilla_connection(customer_id, horilla_url, api_key):
    """
    Give the customer a connection to the Horilla connector, so fastn can call
    this Horilla's integration API for that company. Nobody has to connect it
    in the hub. A second call replaces the credentials.
    """
    body = {
        "connectorId": settings.FASTN_CONNECTOR_ID,
        "authMethodId": settings.FASTN_AUTH_METHOD_ID,
        "credentials": {"baseUrl": horilla_url.rstrip("/"), "apiKey": api_key},
        "orgId": customer_id,
        "name": CONNECTION_NAME,
    }
    status, data = _request("POST", "/api/v1/connections", body)
    if status != 409:
        return
    # Already there (an earlier key): point it at the new key.
    _status, listing = _request(
        "GET",
        f"/api/v1/connections?connectorId={settings.FASTN_CONNECTOR_ID}"
        f"&orgId={quote(customer_id)}",
        None,
    )
    for connection in listing.get("data") or []:
        if connection.get("name") == CONNECTION_NAME:
            _request(
                "PUT",
                f"/api/v1/connections/{quote(connection['id'], safe='')}",
                {"credentials": body["credentials"]},
            )
            return
    raise FastnError("connection exists but was not found")
