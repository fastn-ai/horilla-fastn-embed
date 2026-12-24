"""Issuing and checking integration API keys and webhook secrets."""

import base64
import hashlib
import secrets

from django.utils.translation import gettext_lazy as _

KEY_PREFIX = "hrk_"

SCOPES = {
    "employees:read": _("Read employees, departments and job positions"),
    "employees:write": _("Create, update and deactivate employees"),
    "leave:read": _("Read leave requests"),
    "leave:write": _("Create, approve and reject leave requests"),
    "recruitment:write": _("Create candidates"),
    "webhooks:manage": _("Manage webhook endpoints"),
}


def hash_key(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def issue_key(company, name, scopes, user=None):
    """Create a key and return ``(api_key, raw)``. ``raw`` is never stored."""
    from horilla_integrations.models import IntegrationApiKey

    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    api_key = IntegrationApiKey(
        company_id=company,
        name=name,
        prefix=raw[:12],
        key_hash=hash_key(raw),
        scopes=[s for s in scopes if s in SCOPES],
    )
    if user is not None and getattr(user, "is_authenticated", False):
        api_key.created_by = user
    api_key.save()
    return api_key, raw


def lookup_key(raw):
    """The usable key for ``raw``, or None."""
    from horilla_integrations.models import IntegrationApiKey

    if not raw or not raw.startswith(KEY_PREFIX):
        return None
    api_key = (
        IntegrationApiKey._base_manager.select_related("company_id")
        .filter(key_hash=hash_key(raw))
        .first()
    )
    if api_key is None or not api_key.is_usable:
        return None
    return api_key


def new_webhook_secret():
    """A Standard Webhooks secret: ``whsec_`` + base64 of 32 random bytes."""
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
