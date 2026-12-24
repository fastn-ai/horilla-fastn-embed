"""
Webhook delivery: Standard Webhooks signing, retries, URL safety.

Each event is tried right after the commit that recorded it, on a background
thread. Anything that fails is picked up by ``deliver_due`` on the scheduler
until it succeeds or runs out of attempts.
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import threading
import time
from datetime import timedelta
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10
# Seconds to wait before each retry: 8 attempts over about 25 hours.
RETRY_DELAYS = [60, 300, 1800, 7200, 18000, 28800, 36000]
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
# An endpoint is switched off after this many failures in a row, provided it
# has not succeeded for DISABLE_AFTER.
DISABLE_AFTER_FAILURES = 8
DISABLE_AFTER = timedelta(hours=24)


class UnsafeURL(ValueError):
    pass


def _allow_private():
    return getattr(settings, "INTEGRATIONS_ALLOW_PRIVATE_URLS", False)


def check_url(url):
    """
    Refuse URLs that resolve to private, loopback, link-local or reserved
    addresses, so a webhook cannot be aimed at the server's own network.
    Checked when an endpoint is saved and again before every delivery.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise UnsafeURL("The URL must start with https://")
    if parsed.scheme == "http" and not _allow_private():
        raise UnsafeURL("The URL must start with https://")
    if not parsed.hostname:
        raise UnsafeURL("The URL has no host.")
    if _allow_private():
        return
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443)
    except socket.gaierror as exc:
        raise UnsafeURL("The host could not be resolved.") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        ):
            raise UnsafeURL("The URL points to a private or local address.")


def sign(secret, msg_id, timestamp, body):
    """The ``webhook-signature`` value, per the Standard Webhooks spec."""
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{msg_id}.{timestamp}.{body}".encode()
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def verify(secret, headers, body, tolerance=300, now=None):
    """
    Check a delivery the way a receiver should: a valid signature and a
    timestamp within ``tolerance`` seconds, which defeats replays.
    """
    msg_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    try:
        sent = int(timestamp)
    except ValueError:
        return False
    if abs((now or int(time.time())) - sent) > tolerance:
        return False
    expected = sign(secret, msg_id, timestamp, body).split(",", 1)[1]
    for candidate in headers.get("webhook-signature", "").split():
        version, _, signature = candidate.partition(",")
        if version == "v1" and hmac.compare_digest(signature, expected):
            return True
    return False


def build_request(endpoint, event):
    from horilla_integrations.events import envelope

    body = json.dumps(envelope(event), separators=(",", ":"), sort_keys=True)
    timestamp = str(int(time.time()))
    msg_id = str(event.id)
    headers = {
        **{str(k): str(v) for k, v in (endpoint.headers or {}).items()},
        "content-type": "application/json",
        "user-agent": "Horilla-Webhooks/1",
        "webhook-id": msg_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": sign(endpoint.secret, msg_id, timestamp, body),
    }
    return headers, body


def attempt(delivery):
    """Send one delivery once, and record the outcome."""
    endpoint = delivery.endpoint
    now = timezone.now()
    delivery.attempts += 1
    status_code, error = None, ""
    try:
        check_url(endpoint.url)
        headers, body = build_request(endpoint, delivery.event)
        response = requests.post(
            endpoint.url,
            data=body.encode(),
            headers=headers,
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        status_code = response.status_code
        ok = 200 <= status_code < 300
        if not ok:
            error = f"HTTP {status_code}"
    except (UnsafeURL, requests.RequestException) as exc:
        ok = False
        error = str(exc)[:300]

    delivery.last_status_code = status_code
    delivery.last_error = error
    if ok:
        delivery.status = delivery.SUCCEEDED
        endpoint.failure_count = 0
        endpoint.last_success_at = now
        endpoint.save(update_fields=["failure_count", "last_success_at"])
    else:
        if delivery.attempts >= MAX_ATTEMPTS:
            delivery.status = delivery.FAILED
        else:
            delivery.next_attempt_at = now + timedelta(
                seconds=RETRY_DELAYS[delivery.attempts - 1]
            )
        endpoint.failure_count += 1
        healthy_since = endpoint.last_success_at or endpoint.created_at or now
        if (
            endpoint.failure_count >= DISABLE_AFTER_FAILURES
            and now - healthy_since >= DISABLE_AFTER
        ):
            endpoint.disabled_at = now
            endpoint.disabled_reason = f"Failing since {healthy_since:%Y-%m-%d %H:%M}"
            logger.warning("Disabled webhook endpoint %s", endpoint.pk)
        endpoint.save(update_fields=["failure_count", "disabled_at", "disabled_reason"])
    delivery.save()
    return ok


def fan_out(event):
    """Create a pending delivery for every endpoint that wants ``event``."""
    from horilla_integrations.models import WebhookDelivery, WebhookEndpoint

    endpoints = WebhookEndpoint._base_manager.filter(
        company_id=event.company_id_id, is_active=True, disabled_at__isnull=True
    )
    created = []
    for endpoint in endpoints:
        if not endpoint.wants(event.event_type):
            continue
        delivery, is_new = WebhookDelivery.objects.get_or_create(
            event=event, endpoint=endpoint
        )
        if is_new:
            created.append(delivery)
    return created


def dispatch(event_id):
    """Fan an event out and try each new delivery once."""
    from horilla_integrations.models import OutboundEvent

    event = (
        OutboundEvent._base_manager.select_related("company_id")
        .filter(pk=event_id)
        .first()
    )
    if event is None:
        return
    for delivery in fan_out(event):
        try:
            attempt(delivery)
        except Exception:
            logger.exception("Webhook delivery %s crashed", delivery.pk)


def dispatch_in_background(event_id):
    if not getattr(settings, "INTEGRATIONS_DELIVERY_THREADS", True):
        dispatch(event_id)
        return

    def run():
        try:
            dispatch(event_id)
        except Exception:
            logger.exception("Webhook dispatch for event %s failed", event_id)
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()


def deliver_due(limit=200):
    """Scheduler job: retry deliveries whose next attempt is due."""
    from horilla_integrations.models import WebhookDelivery

    due = (
        WebhookDelivery.objects.select_related("endpoint", "event__company_id")
        .filter(
            status=WebhookDelivery.PENDING,
            next_attempt_at__lte=timezone.now(),
            endpoint__is_active=True,
            endpoint__disabled_at__isnull=True,
        )
        .order_by("next_attempt_at")[:limit]
    )
    for delivery in due:
        try:
            with transaction.atomic():
                attempt(delivery)
        except Exception:
            logger.exception("Webhook delivery %s crashed", delivery.pk)
