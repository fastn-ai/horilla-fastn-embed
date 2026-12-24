from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from horilla.decorators import login_required, superuser_required
from horilla_fastn import client, provision
from horilla_fastn.events import (
    company_for_request,
    customer_for_company,
    default_company,
)


@login_required
@superuser_required
def integrations_view(request):
    response = render(
        request,
        "horilla_fastn/settings.html",
        {
            "fastn_enabled": client.is_configured(),
            "fastn_config_id": getattr(settings, "FASTN_IFRAME_CONFIG_ID", ""),
        },
    )
    # Connecting an app opens the app's sign-in window from the hub iframe.
    # Horilla's default "same-origin" policy cuts that window off, so this
    # page alone allows popups (SecurityMiddleware keeps a header already set).
    response["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
    return response


def _error(message, status):
    response = JsonResponse({"error": message}, status=status)
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def token_view(request):
    """Mint an embed token for the hub iframe, for the signed-in admin's company."""
    if not request.user.is_authenticated:
        return _error(_("Please sign in."), 401)
    if not request.user.is_superuser:
        return _error(_("You do not have permission to manage integrations."), 403)
    if not client.is_configured():
        return _error(_("Integrations are not set up on this Horilla server."), 503)
    company = company_for_request(request) or default_company()
    customer_id, customer_name = customer_for_company(company)
    try:
        data = client.mint_token(customer_id, customer_name, request.user)
    except client.FastnError:
        return _error(_("Could not open integrations. Please try again."), 502)
    # The customer exists in fastn now; wire the company's events and its
    # connection back to Horilla (only does work the first time).
    provision.ensure_company(company, request.user)
    response = JsonResponse(data)
    response["Cache-Control"] = "no-store"
    return response
