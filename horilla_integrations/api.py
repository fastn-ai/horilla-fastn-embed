"""
The integration API, served under ``/api/v1/integrations/``.

Every endpoint is authenticated by a company API key, checks the key's scope,
and only ever sees that company's rows. Lists are cursor-paged in id order and
accept ``updated_since``. POSTs accept an ``Idempotency-Key`` header.
"""

import base64
import json
import time
from datetime import datetime
from datetime import time as dt_time
from datetime import timezone as dt_timezone

import requests
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler

from base.models import Department, JobPosition
from employee.models import Employee, EmployeeWorkInformation
from horilla_integrations import delivery, resources
from horilla_integrations.authentication import HasScope, IntegrationKeyAuthentication
from horilla_integrations.events import catalog
from horilla_integrations.keys import new_webhook_secret
from horilla_integrations.models import (
    IdempotencyRecord,
    OutboundEvent,
    WebhookDelivery,
    WebhookEndpoint,
)

TAG = ["Integrations"]
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

CURSOR_PARAMS = [
    openapi.Parameter(
        "cursor", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
    ),
    openapi.Parameter(
        "limit", openapi.IN_QUERY, type=openapi.TYPE_INTEGER, required=False
    ),
    openapi.Parameter(
        "updated_since",
        openapi.IN_QUERY,
        type=openapi.TYPE_STRING,
        format=openapi.FORMAT_DATETIME,
        required=False,
        description="Only records created or changed at or after this time.",
    ),
]
IDEMPOTENCY_PARAM = openapi.Parameter(
    "Idempotency-Key", openapi.IN_HEADER, type=openapi.TYPE_STRING, required=False
)


class Conflict(APIException):
    status_code = 409
    default_code = "conflict"


class NotFound(APIException):
    status_code = 404
    default_code = "not_found"
    default_detail = "Not found."


def error_body(code, message, details=None):
    return {"error": {"code": code, "message": message, "details": details or {}}}


def integration_exception_handler(exc, context):
    """Every error as ``{"error": {"code", "message", "details"}}``."""
    if isinstance(exc, DjangoValidationError):
        exc = ValidationError(
            exc.message_dict if hasattr(exc, "message_dict") else exc.messages
        )
    response = exception_handler(exc, context)
    if response is None:
        return None
    data = response.data
    if isinstance(exc, ValidationError):
        details = data if isinstance(data, dict) else {"non_field_errors": data}
        response.data = error_body(
            "validation_error", "The request is invalid.", details
        )
    else:
        message = data.get("detail", "") if isinstance(data, dict) else str(data)
        code = getattr(getattr(exc, "detail", None), "code", None) or getattr(
            exc, "default_code", "error"
        )
        response.data = error_body(str(code), str(message))
    return response


def encode_cursor(last_id):
    return base64.urlsafe_b64encode(str(last_id).encode()).decode().rstrip("=")


def decode_cursor(cursor):
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        return int(base64.urlsafe_b64decode(padded.encode()).decode())
    except (ValueError, UnicodeDecodeError):
        raise ValidationError({"cursor": ["Invalid cursor."]})


def parse_since(value):
    parsed = parse_datetime(value)
    if parsed is None:
        day = parse_date(value)
        if day is None:
            raise ValidationError({"updated_since": ["Use an ISO 8601 date or time."]})
        parsed = datetime.combine(day, dt_time.min)
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed


class IntegrationAPIView(APIView):
    authentication_classes = [IntegrationKeyAuthentication]
    permission_classes = [HasScope]
    required_scopes = {}
    object_type = None

    def get_exception_handler(self):
        return integration_exception_handler

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # DRF copies the authenticated principal onto the Django request, which
        # HorillaModel.save() reads to fill created_by / modified_by. Changes
        # made with a key are attributed to the admin who created it.
        api_key = request.auth
        if api_key is not None and hasattr(api_key, "has_scope"):
            from django.contrib.auth.models import AnonymousUser

            request._request.user = api_key.created_by or AnonymousUser()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # DRF copies the authenticated principal onto the Django request, which
        # HorillaModel.save() reads to fill created_by / modified_by. Changes
        # made with a key are attributed to the admin who created it.
        api_key = request.auth
        if api_key is not None and hasattr(api_key, "has_scope"):
            from django.contrib.auth.models import AnonymousUser

            request._request.user = api_key.created_by or AnonymousUser()

    @property
    def company(self):
        return self.request.auth.company_id

    # Paging -----------------------------------------------------------------

    def page(self, request, queryset, render):
        try:
            limit = min(int(request.GET.get("limit", DEFAULT_LIMIT)), MAX_LIMIT)
        except ValueError:
            raise ValidationError({"limit": ["Must be a number."]})
        limit = max(limit, 1)
        since = request.GET.get("updated_since")
        if since:
            queryset = queryset.filter(pk__in=self.changed_since(parse_since(since)))
        cursor = request.GET.get("cursor")
        if cursor:
            queryset = queryset.filter(pk__gt=decode_cursor(cursor))
        rows = list(queryset.order_by("pk")[: limit + 1])
        has_more = len(rows) > limit
        rows = rows[:limit]
        return Response(
            {
                "data": [render(row) for row in rows],
                "next_cursor": encode_cursor(rows[-1].pk) if has_more else None,
            }
        )

    def changed_since(self, since):
        """Ids with an outbox event at or after ``since``."""
        ids = (
            OutboundEvent._base_manager.filter(
                company_id=self.company,
                object_type=self.object_type,
                created_at__gte=since,
            )
            .values_list("object_id", flat=True)
            .distinct()
        )
        return [int(i) for i in ids if str(i).isdigit()]

    # Idempotency ------------------------------------------------------------

    def idempotent(self, request, handler):
        key = request.headers.get("Idempotency-Key")
        if not key:
            return handler()
        api_key = request.auth
        stored = IdempotencyRecord.objects.filter(api_key=api_key, key=key).first()
        if stored is not None:
            if stored.path != request.path or stored.method != request.method:
                raise Conflict("This Idempotency-Key was used for another request.")
            response = Response(stored.body, status=stored.status_code)
            response["Idempotent-Replayed"] = "true"
            return response
        response = handler()
        if response.status_code < 500:
            try:
                IdempotencyRecord.objects.create(
                    api_key=api_key,
                    key=key[:200],
                    method=request.method,
                    path=request.path,
                    status_code=response.status_code,
                    body=json.loads(json.dumps(response.data, default=str)),
                )
            except IntegrityError:
                pass
        return response


# Scoped querysets ------------------------------------------------------------


def employees_of(company):
    return Employee._base_manager.select_related(
        "employee_work_info__company_id",
        "employee_work_info__department_id",
        "employee_work_info__job_position_id",
        "employee_work_info__reporting_manager_id",
    ).filter(employee_work_info__company_id=company)


def departments_of(company):
    return Department._base_manager.filter(
        Q(company_id=company) | Q(company_id__isnull=True)
    ).distinct()


def job_positions_of(company):
    return JobPosition._base_manager.filter(
        Q(department_id__company_id=company) | Q(department_id__company_id__isnull=True)
    ).distinct()


def leave_requests_of(company):
    from leave.models import LeaveRequest

    return LeaveRequest._base_manager.select_related("leave_type_id").filter(
        employee_id__employee_work_info__company_id=company
    )


def get_or_404(queryset, pk):
    obj = queryset.filter(pk=pk).first()
    if obj is None:
        raise NotFound()
    return obj


# Events and webhooks ---------------------------------------------------------


class EventCatalogView(IntegrationAPIView):
    @swagger_auto_schema(tags=TAG, operation_id="integrations_events_list")
    def get(self, request):
        """Every event Horilla sends, with a sample delivery body."""
        return Response({"data": catalog()})


def endpoint_data(endpoint, secret=None):
    data = {
        "id": endpoint.pk,
        "url": endpoint.url,
        "description": endpoint.description,
        "event_types": endpoint.event_types,
        "headers": sorted((endpoint.headers or {}).keys()),
        "is_active": endpoint.is_active and endpoint.disabled_at is None,
        "disabled_reason": endpoint.disabled_reason or None,
        "created_at": endpoint.created_at.isoformat() if endpoint.created_at else None,
    }
    if secret is not None:
        data["secret"] = secret
    return data


WEBHOOK_BODY = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["url"],
    properties={
        "url": openapi.Schema(type=openapi.TYPE_STRING, format=openapi.FORMAT_URI),
        "description": openapi.Schema(type=openapi.TYPE_STRING),
        "event_types": openapi.Schema(
            type=openapi.TYPE_ARRAY, items=openapi.Schema(type=openapi.TYPE_STRING)
        ),
        "headers": openapi.Schema(
            type=openapi.TYPE_OBJECT,
            additional_properties=openapi.Schema(type=openapi.TYPE_STRING),
        ),
    },
)


def create_endpoint(company, data, user=None):
    """Validate and save a webhook endpoint. Shared by the API and the UI."""
    from horilla_integrations.events import CATALOG

    url = (data.get("url") or "").strip()
    event_types = data.get("event_types") or []
    headers = data.get("headers") or {}
    errors = {}
    if not url:
        errors["url"] = ["This field is required."]
    else:
        try:
            delivery.check_url(url)
        except delivery.UnsafeURL as exc:
            errors["url"] = [str(exc)]
    if not isinstance(event_types, list) or any(e not in CATALOG for e in event_types):
        errors["event_types"] = ["Use event types from the events catalog."]
    if not isinstance(headers, dict) or any(
        not isinstance(v, str) or k.lower().startswith("webhook-")
        for k, v in headers.items()
    ):
        errors["headers"] = ["Use string values, and no webhook-* headers."]
    if errors:
        raise ValidationError(errors)
    secret = new_webhook_secret()
    endpoint = WebhookEndpoint(
        company_id=company,
        url=url,
        description=(data.get("description") or "")[:200],
        event_types=event_types,
        headers=headers,
        secret=secret,
    )
    if user is not None and getattr(user, "pk", None):
        endpoint.created_by = user
    endpoint.save()
    return endpoint, secret


class WebhookListCreateView(IntegrationAPIView):
    required_scopes = {"GET": "webhooks:manage", "POST": "webhooks:manage"}

    @swagger_auto_schema(tags=TAG, operation_id="integrations_webhooks_list")
    def get(self, request):
        endpoints = WebhookEndpoint.objects.filter(
            company_id=self.company, is_active=True
        )
        return Response({"data": [endpoint_data(e) for e in endpoints]})

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_webhooks_create",
        request_body=WEBHOOK_BODY,
        manual_parameters=[IDEMPOTENCY_PARAM],
    )
    def post(self, request):
        """Subscribe a URL. The signing secret is returned once."""

        def handler():
            endpoint, secret = create_endpoint(self.company, request.data)
            return Response(
                {"data": endpoint_data(endpoint, secret)},
                status=status.HTTP_201_CREATED,
            )

        return self.idempotent(request, handler)


class WebhookDetailView(IntegrationAPIView):
    required_scopes = {"GET": "webhooks:manage", "DELETE": "webhooks:manage"}

    def get_endpoint(self, pk):
        return get_or_404(
            WebhookEndpoint.objects.filter(company_id=self.company, is_active=True), pk
        )

    @swagger_auto_schema(tags=TAG, operation_id="integrations_webhooks_read")
    def get(self, request, pk):
        return Response({"data": endpoint_data(self.get_endpoint(pk))})

    @swagger_auto_schema(tags=TAG, operation_id="integrations_webhooks_delete")
    def delete(self, request, pk):
        endpoint = self.get_endpoint(pk)
        endpoint.is_active = False
        endpoint.save(update_fields=["is_active"])
        WebhookDelivery.objects.filter(
            endpoint=endpoint, status=WebhookDelivery.PENDING
        ).update(status=WebhookDelivery.FAILED, last_error="Endpoint deleted")
        return Response(status=status.HTTP_204_NO_CONTENT)


def send_test(endpoint):
    """Send a signed ``webhook.test`` body and report the receiver's answer."""
    body = json.dumps(
        {
            "id": f"test_{int(time.time())}",
            "type": "webhook.test",
            "version": 1,
            "timestamp": timezone.now().isoformat(),
            "company": {
                "id": endpoint.company_id_id,
                "name": endpoint.company_id.company,
            },
            "data": {},
        },
        separators=(",", ":"),
    )
    msg_id = f"test_{endpoint.pk}_{int(time.time())}"
    timestamp = str(int(time.time()))
    headers = {
        **(endpoint.headers or {}),
        "content-type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": delivery.sign(endpoint.secret, msg_id, timestamp, body),
    }
    try:
        delivery.check_url(endpoint.url)
        response = requests.post(
            endpoint.url,
            data=body.encode(),
            headers=headers,
            timeout=delivery.TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        return {
            "ok": 200 <= response.status_code < 300,
            "status_code": response.status_code,
        }
    except (delivery.UnsafeURL, requests.RequestException) as exc:
        return {"ok": False, "status_code": None, "error": str(exc)[:300]}


class WebhookTestView(WebhookDetailView):
    required_scopes = {"POST": "webhooks:manage"}

    @swagger_auto_schema(tags=TAG, operation_id="integrations_webhooks_test")
    def post(self, request, pk):
        return Response({"data": send_test(self.get_endpoint(pk))})


# Employees -------------------------------------------------------------------


EMPLOYEE_UPSERT_BODY = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["work_email"],
    properties={
        "work_email": openapi.Schema(type=openapi.TYPE_STRING, format="email"),
        "first_name": openapi.Schema(type=openapi.TYPE_STRING),
        "last_name": openapi.Schema(type=openapi.TYPE_STRING),
        "personal_email": openapi.Schema(type=openapi.TYPE_STRING, format="email"),
        "phone": openapi.Schema(type=openapi.TYPE_STRING),
        "department_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "job_position_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "reporting_manager_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "date_joining": openapi.Schema(type=openapi.TYPE_STRING, format="date"),
    },
)


class EmployeeListView(IntegrationAPIView):
    required_scopes = {"GET": "employees:read"}
    object_type = "employee"

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_employees_list",
        manual_parameters=CURSOR_PARAMS
        + [
            openapi.Parameter("is_active", openapi.IN_QUERY, type=openapi.TYPE_BOOLEAN),
            openapi.Parameter("email", openapi.IN_QUERY, type=openapi.TYPE_STRING),
        ],
    )
    def get(self, request):
        queryset = employees_of(self.company)
        if request.GET.get("is_active") in ("true", "false"):
            queryset = queryset.filter(is_active=request.GET["is_active"] == "true")
        email = request.GET.get("email")
        if email:
            queryset = queryset.filter(
                Q(employee_work_info__email__iexact=email) | Q(email__iexact=email)
            )
        return self.page(request, queryset, resources.employee_data)


class EmployeeDetailView(IntegrationAPIView):
    required_scopes = {"GET": "employees:read"}

    @swagger_auto_schema(tags=TAG, operation_id="integrations_employees_read")
    def get(self, request, pk):
        employee = get_or_404(employees_of(self.company), pk)
        return Response({"data": resources.employee_data(employee)})


class EmployeeUpsertView(IntegrationAPIView):
    required_scopes = {"POST": "employees:write"}

    def related(self, queryset, value, field):
        if value in (None, ""):
            return None
        obj = queryset.filter(pk=value).first()
        if obj is None:
            raise ValidationError({field: ["Not found in this company."]})
        return obj

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_employees_upsert",
        request_body=EMPLOYEE_UPSERT_BODY,
        manual_parameters=[IDEMPOTENCY_PARAM],
    )
    def post(self, request):
        """Create an employee, or update the one with this work email."""
        return self.idempotent(request, lambda: self.upsert(request.data))

    def upsert(self, data):
        work_email = (data.get("work_email") or "").strip().lower()
        if not work_email:
            raise ValidationError({"work_email": ["This field is required."]})
        department = self.related(
            departments_of(self.company), data.get("department_id"), "department_id"
        )
        position = self.related(
            job_positions_of(self.company),
            data.get("job_position_id"),
            "job_position_id",
        )
        manager = self.related(
            employees_of(self.company),
            data.get("reporting_manager_id"),
            "reporting_manager_id",
        )
        date_joining = data.get("date_joining")
        if date_joining and parse_date(str(date_joining)) is None:
            raise ValidationError({"date_joining": ["Use YYYY-MM-DD."]})

        employee = (
            employees_of(self.company)
            .filter(
                Q(employee_work_info__email__iexact=work_email)
                | Q(email__iexact=work_email)
            )
            .first()
        )
        created = employee is None
        with transaction.atomic():
            if created:
                if not data.get("first_name"):
                    raise ValidationError(
                        {"first_name": ["Required for a new employee."]}
                    )
                employee = Employee(email=data.get("personal_email") or work_email)
            for source, target in (
                ("first_name", "employee_first_name"),
                ("last_name", "employee_last_name"),
                ("phone", "phone"),
            ):
                if source in data:
                    setattr(employee, target, data.get(source) or "")
            if "personal_email" in data and not created:
                employee.email = data.get("personal_email") or None
            employee.save()

            work_info = EmployeeWorkInformation.objects.filter(
                employee_id=employee
            ).first() or EmployeeWorkInformation(employee_id=employee)
            work_info.company_id = self.company
            work_info.email = work_email
            if "department_id" in data:
                work_info.department_id = department
            if "job_position_id" in data:
                work_info.job_position_id = position
            if "reporting_manager_id" in data:
                work_info.reporting_manager_id = manager
            if date_joining:
                work_info.date_joining = parse_date(str(date_joining))
            work_info.save()

        employee = employees_of(self.company).get(pk=employee.pk)
        return Response(
            {"data": resources.employee_data(employee), "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class EmployeeDeactivateView(IntegrationAPIView):
    required_scopes = {"POST": "employees:write"}

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_employees_deactivate",
        manual_parameters=[IDEMPOTENCY_PARAM],
    )
    def post(self, request, pk):
        """Archive an employee, with the same checks as the web archive."""
        return self.idempotent(request, lambda: self.deactivate(pk))

    def deactivate(self, pk):
        employee = get_or_404(employees_of(self.company), pk)
        if employee.is_active:
            user = employee.employee_user_id
            if user is not None and user.is_superuser:
                raise Conflict("A superuser can't be archived through the API.")
            blockers = employee.get_archive_condition()
            if blockers:
                raise Conflict(
                    "This employee still has duties (for example as a reporting "
                    "manager or in onboarding). Reassign them in Horilla first."
                )
            employee.is_active = False
            employee.save()
            employee.sync_login_access()
        employee = employees_of(self.company).get(pk=employee.pk)
        return Response({"data": resources.employee_data(employee)})


class DepartmentListView(IntegrationAPIView):
    required_scopes = {"GET": "employees:read"}

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_departments_list",
        manual_parameters=CURSOR_PARAMS[:2],
    )
    def get(self, request):
        return self.page(
            request, departments_of(self.company), resources.department_data
        )


class JobPositionListView(IntegrationAPIView):
    required_scopes = {"GET": "employees:read"}

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_job_positions_list",
        manual_parameters=CURSOR_PARAMS[:2],
    )
    def get(self, request):
        return self.page(
            request, job_positions_of(self.company), resources.job_position_data
        )


# Leave -----------------------------------------------------------------------


LEAVE_CREATE_BODY = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["employee_id", "leave_type_id", "start_date"],
    properties={
        "employee_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "leave_type_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "start_date": openapi.Schema(type=openapi.TYPE_STRING, format="date"),
        "end_date": openapi.Schema(type=openapi.TYPE_STRING, format="date"),
        "start_date_breakdown": openapi.Schema(type=openapi.TYPE_STRING),
        "end_date_breakdown": openapi.Schema(type=openapi.TYPE_STRING),
        "description": openapi.Schema(type=openapi.TYPE_STRING),
    },
)
REJECT_BODY = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    properties={"reason": openapi.Schema(type=openapi.TYPE_STRING)},
)


class LeaveRequestListCreateView(IntegrationAPIView):
    required_scopes = {"GET": "leave:read", "POST": "leave:write"}
    object_type = "leave_request"

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_leave_requests_list",
        manual_parameters=CURSOR_PARAMS
        + [
            openapi.Parameter("status", openapi.IN_QUERY, type=openapi.TYPE_STRING),
            openapi.Parameter(
                "employee_id", openapi.IN_QUERY, type=openapi.TYPE_INTEGER
            ),
        ],
    )
    def get(self, request):
        queryset = leave_requests_of(self.company)
        if request.GET.get("status"):
            queryset = queryset.filter(status=request.GET["status"])
        if request.GET.get("employee_id", "").isdigit():
            queryset = queryset.filter(employee_id=request.GET["employee_id"])
        return self.page(request, queryset, resources.leave_request_data)

    def changed_since(self, since):
        ids = super().changed_since(since)
        created = leave_requests_of(self.company).filter(created_at__gte=since)
        return set(ids) | set(created.values_list("pk", flat=True))

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_leave_requests_create",
        request_body=LEAVE_CREATE_BODY,
        manual_parameters=[IDEMPOTENCY_PARAM],
    )
    def post(self, request):
        """Submit a leave request on an employee's behalf."""
        return self.idempotent(request, lambda: self.create(request.data))

    def create(self, data):
        from horilla_api.api_serializers.leave.serializers import (
            LeaveRequestCreateUpdateSerializer,
        )

        employee_id = data.get("employee_id")
        if not employees_of(self.company).filter(pk=employee_id).exists():
            raise ValidationError({"employee_id": ["Not found in this company."]})
        payload = {
            key: data.get(key)
            for key in (
                "employee_id",
                "leave_type_id",
                "start_date",
                "end_date",
                "start_date_breakdown",
                "end_date_breakdown",
                "description",
            )
            if data.get(key) not in (None, "")
        }
        payload.setdefault("end_date", payload.get("start_date"))
        payload.setdefault("description", "")
        serializer = LeaveRequestCreateUpdateSerializer(data=payload)
        serializer.is_valid(raise_exception=True)
        leave_request = serializer.save()
        return Response(
            {"data": resources.leave_request_data(leave_request)},
            status=status.HTTP_201_CREATED,
        )


class LeaveRequestDetailView(IntegrationAPIView):
    required_scopes = {"GET": "leave:read"}

    @swagger_auto_schema(tags=TAG, operation_id="integrations_leave_requests_read")
    def get(self, request, pk):
        leave_request = get_or_404(leave_requests_of(self.company), pk)
        return Response({"data": resources.leave_request_data(leave_request)})


class LeaveRequestApproveView(IntegrationAPIView):
    required_scopes = {"POST": "leave:write"}

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_leave_requests_approve",
        manual_parameters=[IDEMPOTENCY_PARAM],
    )
    def post(self, request, pk):
        """Approve a requested leave. Multi-step approvals stay in Horilla."""
        return self.idempotent(request, lambda: self.approve(pk))

    def approve(self, pk):
        from horilla_api.api_serializers.leave.serializers import (
            LeaveRequestApproveSerializer,
        )
        from leave.services import charge_leave_request

        leave_request = get_or_404(leave_requests_of(self.company), pk)
        if leave_request.multiple_approvals():
            raise Conflict(
                "This request needs approval from several managers; approve it in Horilla."
            )
        serializer = LeaveRequestApproveSerializer(leave_request, data={})
        serializer.is_valid(raise_exception=True)
        available_leave = serializer.validated_data["available_leave"]
        with transaction.atomic():
            charge_leave_request(leave_request, available_leave)
            available_leave.save()
            leave_request.status = "approved"
            leave_request.save()
        return Response({"data": resources.leave_request_data(leave_request)})


class LeaveRequestRejectView(IntegrationAPIView):
    required_scopes = {"POST": "leave:write"}

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_leave_requests_reject",
        request_body=REJECT_BODY,
        manual_parameters=[IDEMPOTENCY_PARAM],
    )
    def post(self, request, pk):
        return self.idempotent(
            request, lambda: self.reject(pk, request.data.get("reason") or "")
        )

    def reject(self, pk, reason):
        from leave.models import AvailableLeave
        from leave.services import refund_leave_days

        leave_request = get_or_404(leave_requests_of(self.company), pk)
        if leave_request.status not in ("requested", "approved"):
            raise Conflict("Only a requested or approved leave can be rejected.")
        with transaction.atomic():
            available_leave = AvailableLeave.objects.filter(
                leave_type_id=leave_request.leave_type_id,
                employee_id=leave_request.employee_id,
            ).first()
            if available_leave is not None:
                refund_leave_days(leave_request, available_leave)
                available_leave.save()
            if reason:
                leave_request.reject_reason = reason
            leave_request.status = "rejected"
            leave_request.save()
        return Response({"data": resources.leave_request_data(leave_request)})


# Recruitment -----------------------------------------------------------------


CANDIDATE_BODY = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["name", "email", "recruitment_id"],
    properties={
        "name": openapi.Schema(type=openapi.TYPE_STRING),
        "email": openapi.Schema(type=openapi.TYPE_STRING, format="email"),
        "mobile": openapi.Schema(type=openapi.TYPE_STRING),
        "recruitment_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "job_position_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "portfolio": openapi.Schema(type=openapi.TYPE_STRING, format="uri"),
        "source": openapi.Schema(type=openapi.TYPE_STRING),
    },
)


class CandidateCreateView(IntegrationAPIView):
    required_scopes = {"POST": "recruitment:write"}

    @swagger_auto_schema(
        tags=TAG,
        operation_id="integrations_candidates_create",
        request_body=CANDIDATE_BODY,
        manual_parameters=[IDEMPOTENCY_PARAM],
    )
    def post(self, request):
        """Add an applicant to an open recruitment, e.g. from an ATS."""
        return self.idempotent(request, lambda: self.create(request.data))

    def create(self, data):
        from recruitment.models import Candidate, Recruitment

        errors = {}
        for field in ("name", "email", "recruitment_id"):
            if not data.get(field):
                errors[field] = ["This field is required."]
        if errors:
            raise ValidationError(errors)
        recruitment = Recruitment._base_manager.filter(
            pk=data.get("recruitment_id"), company_id=self.company
        ).first()
        if recruitment is None:
            raise ValidationError({"recruitment_id": ["Not found in this company."]})
        if recruitment.closed:
            raise ValidationError({"recruitment_id": ["This recruitment is closed."]})
        email = data["email"].strip().lower()
        existing = Candidate._base_manager.filter(
            recruitment_id=recruitment, email__iexact=email
        ).first()
        if existing is not None:
            return Response(
                {"data": resources.candidate_data(existing), "created": False}
            )
        candidate = Candidate(
            name=data["name"],
            email=email,
            mobile=data.get("mobile") or "",
            recruitment_id=recruitment,
            portfolio=data.get("portfolio") or "",
        )
        if data.get("job_position_id"):
            position = recruitment.open_positions.filter(
                pk=data["job_position_id"]
            ).first()
            if position is None:
                raise ValidationError(
                    {"job_position_id": ["Not an open position of this recruitment."]}
                )
            candidate.job_position_id = position
        if data.get("source"):
            candidate.source = data["source"]
        candidate.save()
        return Response(
            {"data": resources.candidate_data(candidate), "created": True},
            status=status.HTTP_201_CREATED,
        )
