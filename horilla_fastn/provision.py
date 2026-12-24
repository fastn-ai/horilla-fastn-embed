"""
Wire a company to fastn using the integration surface (horilla_integrations).

When an admin opens Settings > Integrations, the company gets, once:

- a webhook endpoint that sends its events to the fastn webhook trigger, with
  the company's fastn customer id in ``x-end-org-id``;
- an API key, handed straight to fastn as the company's connection to the
  Horilla connector, so fastn workflows can read and update Horilla.

Nothing here raises: a fastn outage must not break the settings page.
"""

import logging

from django.conf import settings

from horilla_fastn import client
from horilla_fastn.events import customer_for_company
from horilla_integrations.api import create_endpoint
from horilla_integrations.keys import SCOPES, issue_key
from horilla_integrations.models import IntegrationApiKey, WebhookEndpoint

logger = logging.getLogger(__name__)

KEY_NAME = "fastn"
ENDPOINT_DESCRIPTION = "fastn"


def _fastn_headers(customer_id):
    return {"x-api-key": settings.FASTN_API_KEY, "x-end-org-id": customer_id}


def ensure_webhook(company):
    """The company's fastn webhook endpoint, created or brought up to date."""
    url = getattr(settings, "FASTN_WEBHOOK_URL", "")
    if not client.is_configured() or not url or company is None:
        return None
    customer_id, _name = customer_for_company(company)
    headers = _fastn_headers(customer_id)
    endpoint = WebhookEndpoint.objects.filter(
        company_id=company, description=ENDPOINT_DESCRIPTION, is_active=True
    ).first()
    if endpoint is None:
        endpoint, _secret = create_endpoint(
            company,
            {"url": url, "description": ENDPOINT_DESCRIPTION, "headers": headers},
        )
        return endpoint
    changed = []
    if endpoint.url != url:
        endpoint.url = url
        changed.append("url")
    if endpoint.headers != headers:
        # The workspace key was rotated, for example.
        endpoint.headers = headers
        changed.append("headers")
    if endpoint.disabled_at is not None:
        endpoint.disabled_at = None
        endpoint.disabled_reason = ""
        endpoint.failure_count = 0
        changed += ["disabled_at", "disabled_reason", "failure_count"]
    if changed:
        endpoint.save(update_fields=changed)
    return endpoint


def ensure_connection(company, user=None):
    """
    Make sure fastn holds a working key for this company. A key is issued only
    when the company has none, and revoked again if fastn could not store it.
    """
    if not client.can_connect_horilla() or company is None:
        return False
    if IntegrationApiKey.objects.filter(
        company_id=company, name=KEY_NAME, revoked_at__isnull=True, is_active=True
    ).exists():
        return True
    customer_id, customer_name = customer_for_company(company)
    api_key, raw = issue_key(company, KEY_NAME, list(SCOPES), user)
    try:
        client.ensure_customer(customer_id, customer_name)
        client.save_horilla_connection(customer_id, settings.FASTN_HORILLA_URL, raw)
    except client.FastnError:
        api_key.revoke()
        return False
    return True


def ensure_company(company, user=None):
    """Both of the above; returns whether the company is fully wired."""
    try:
        webhook = ensure_webhook(company)
    except Exception:
        logger.exception("fastn: could not set up the webhook for %s", company)
        webhook = None
    try:
        connected = ensure_connection(company, user)
    except Exception:
        logger.exception("fastn: could not connect %s to fastn", company)
        connected = False
    return webhook is not None and connected
