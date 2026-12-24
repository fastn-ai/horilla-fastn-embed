"""
API-key authentication for the integration API.

A key belongs to one company. Authenticating sets the same company ContextVar
that ``TenantScopedJWTAuthentication`` sets, so ``HorillaCompanyManager``
scopes every query; the views also filter by the key's company explicitly.
"""

from datetime import timedelta

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission

from horilla.horilla_middlewares import set_selected_company
from horilla_integrations.keys import KEY_PREFIX, lookup_key


class IntegrationPrincipal:
    """The caller behind an API key. Not a user: it holds no permissions."""

    is_authenticated = True
    is_anonymous = False
    is_superuser = False
    is_staff = False
    pk = None
    id = None

    def __init__(self, api_key):
        self.api_key = api_key
        self.company = api_key.company_id

    def __str__(self):
        return f"api-key:{self.api_key.prefix}"

    def has_perm(self, *args, **kwargs):
        return False


class IntegrationKeyAuthentication(BaseAuthentication):
    keyword = b"bearer"

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if len(parts) != 2 or parts[0].lower() != self.keyword:
            return None
        raw = parts[1].decode(errors="ignore")
        if not raw.startswith(KEY_PREFIX):
            return None
        api_key = lookup_key(raw)
        if api_key is None:
            raise AuthenticationFailed(_("Invalid or revoked API key."))
        now = timezone.now()
        if api_key.last_used_at is None or now - api_key.last_used_at > timedelta(
            minutes=1
        ):
            type(api_key)._base_manager.filter(pk=api_key.pk).update(last_used_at=now)
        set_selected_company(api_key.company_id_id)
        return IntegrationPrincipal(api_key), api_key

    def authenticate_header(self, request):
        return 'Bearer realm="horilla-integrations"'


class HasScope(BasePermission):
    """Allow the request when the key holds the view's scope for the method."""

    message = _("This API key does not have the scope this endpoint needs.")

    def has_permission(self, request, view):
        if getattr(view, "swagger_fake_view", False):
            # Schema generation: list the endpoint in the API docs.
            return True
        api_key = request.auth
        if api_key is None or not hasattr(api_key, "has_scope"):
            return False
        scope = getattr(view, "required_scopes", {}).get(request.method)
        return scope is None or api_key.has_scope(scope)
