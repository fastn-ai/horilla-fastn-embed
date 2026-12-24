"""Settings > Integrations > API keys & webhooks: the admin page."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from rest_framework.exceptions import ValidationError

from base.models import Company
from horilla.decorators import login_required, superuser_required
from horilla_integrations.api import create_endpoint, send_test
from horilla_integrations.events import CATALOG
from horilla_integrations.keys import SCOPES, issue_key
from horilla_integrations.models import (
    IntegrationApiKey,
    WebhookDelivery,
    WebhookEndpoint,
)


def company_for_request(request):
    """The company picked in the switcher, else the user's own, else None."""
    selected = request.session.get("selected_company")
    if selected and selected != "all":
        company = Company.objects.filter(pk=selected).first()
        if company is not None:
            return company
    employee = getattr(request.user, "employee_get", None)
    work_info = getattr(employee, "employee_work_info", None) if employee else None
    return getattr(work_info, "company_id", None) if work_info else None


def _page(request, company, **extra):
    context = {
        "company": company,
        "scopes": SCOPES.items(),
        "event_types": list(CATALOG),
    }
    if company is not None:
        context.update(
            api_keys=IntegrationApiKey.objects.filter(
                company_id=company, revoked_at__isnull=True
            ),
            endpoints=WebhookEndpoint.objects.filter(
                company_id=company, is_active=True
            ),
            deliveries=WebhookDelivery.objects.select_related("event", "endpoint")
            .filter(endpoint__company_id=company)
            .order_by("-created_at")[:20],
        )
    context.update(extra)
    response = render(request, "horilla_integrations/settings.html", context)
    response["Cache-Control"] = "no-store"
    return response


@login_required
@superuser_required
def integration_settings(request):
    return _page(request, company_for_request(request))


@login_required
@superuser_required
@require_POST
def api_key_create(request):
    company = company_for_request(request)
    if company is None:
        return redirect("integration-settings")
    name = request.POST.get("name", "").strip() or _("Integration key")
    scopes = request.POST.getlist("scopes") or list(SCOPES)
    api_key, raw = issue_key(company, name[:100], scopes, request.user)
    # Shown once: the page is rendered, not redirected, so the key never
    # lands in a URL or the session.
    return _page(request, company, new_key=raw, new_key_name=api_key.name)


@login_required
@superuser_required
@require_POST
def api_key_revoke(request, pk):
    company = company_for_request(request)
    api_key = IntegrationApiKey.objects.filter(pk=pk, company_id=company).first()
    if api_key is not None:
        api_key.revoke()
        messages.success(request, _("API key revoked."))
    return redirect("integration-settings")


@login_required
@superuser_required
@require_POST
def endpoint_create(request):
    company = company_for_request(request)
    if company is None:
        return redirect("integration-settings")
    try:
        endpoint, secret = create_endpoint(
            company,
            {
                "url": request.POST.get("url", ""),
                "description": request.POST.get("description", ""),
                "event_types": request.POST.getlist("event_types"),
            },
            request.user,
        )
    except ValidationError as exc:
        for errors in exc.detail.values():
            for error in errors:
                messages.error(request, str(error))
        return redirect("integration-settings")
    return _page(request, company, new_secret=secret, new_secret_url=endpoint.url)


@login_required
@superuser_required
@require_POST
def endpoint_delete(request, pk):
    company = company_for_request(request)
    endpoint = WebhookEndpoint.objects.filter(pk=pk, company_id=company).first()
    if endpoint is not None:
        endpoint.is_active = False
        endpoint.save(update_fields=["is_active"])
        messages.success(request, _("Webhook endpoint removed."))
    return redirect("integration-settings")


@login_required
@superuser_required
@require_POST
def endpoint_test(request, pk):
    company = company_for_request(request)
    endpoint = WebhookEndpoint.objects.filter(
        pk=pk, company_id=company, is_active=True
    ).first()
    if endpoint is not None:
        result = send_test(endpoint)
        if result["ok"]:
            messages.success(
                request,
                _("Test delivered (HTTP %(code)s).") % {"code": result["status_code"]},
            )
        else:
            messages.error(
                request,
                _("Test failed: %(reason)s")
                % {
                    "reason": result.get("error") or f"HTTP {result.get('status_code')}"
                },
            )
    return redirect("integration-settings")
