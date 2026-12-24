"""
Models behind Horilla's integration surface.

``IntegrationApiKey`` and ``WebhookEndpoint`` are managed by an admin per
company. ``OutboundEvent`` is the outbox: one row per business moment,
recorded in the same transaction as the change. ``WebhookDelivery`` is one
row per (event, endpoint), retried by the scheduler until it succeeds or runs
out of attempts.
"""

import uuid

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from base.horilla_company_manager import HorillaCompanyManager
from base.models import Company
from horilla.models import HorillaModel


class IntegrationApiKey(HorillaModel):
    """A company-scoped key for the integration API. Only its hash is stored."""

    company_id = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="integration_api_keys",
        verbose_name=_("Company"),
    )
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    prefix = models.CharField(max_length=16, db_index=True, editable=False)
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    scopes = models.JSONField(default=list, verbose_name=_("Scopes"))
    last_used_at = models.DateTimeField(null=True, blank=True, editable=False)
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False)

    objects = HorillaCompanyManager("company_id")

    class Meta:
        ordering = ["-id"]
        verbose_name = _("Integration API key")

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"

    @property
    def is_usable(self):
        return self.is_active and self.revoked_at is None

    def has_scope(self, scope):
        return scope in (self.scopes or [])

    def revoke(self):
        self.revoked_at = timezone.now()
        self.is_active = False
        self.save(update_fields=["revoked_at", "is_active"])


class WebhookEndpoint(HorillaModel):
    """A URL that receives a company's events, signed with ``secret``."""

    company_id = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="webhook_endpoints",
        verbose_name=_("Company"),
    )
    url = models.URLField(max_length=500, verbose_name=_("URL"))
    description = models.CharField(max_length=200, blank=True, default="")
    secret = models.CharField(max_length=100, editable=False)
    # Empty means every event.
    event_types = models.JSONField(default=list, blank=True)
    # Static headers sent with every delivery, e.g. a receiver's tenant id.
    headers = models.JSONField(default=dict, blank=True)
    failure_count = models.PositiveIntegerField(default=0, editable=False)
    last_success_at = models.DateTimeField(null=True, blank=True, editable=False)
    disabled_at = models.DateTimeField(null=True, blank=True, editable=False)
    disabled_reason = models.CharField(max_length=200, blank=True, default="")
    # Random base64: the XSS heuristics can match it by chance.
    xss_exempt_fields = ["secret"]
    # Random base64: the XSS heuristics can match it by chance.
    xss_exempt_fields = ["secret"]

    objects = HorillaCompanyManager("company_id")

    class Meta:
        ordering = ["-id"]
        verbose_name = _("Webhook endpoint")

    def __str__(self):
        return self.url

    def wants(self, event_type):
        return not self.event_types or event_type in self.event_types


class OutboundEvent(models.Model):
    """One business moment, e.g. ``employee.deactivated``, for one company."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company_id = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="outbound_events"
    )
    event_type = models.CharField(max_length=64, db_index=True)
    version = models.PositiveSmallIntegerField(default=1)
    object_type = models.CharField(max_length=32)
    object_id = models.CharField(max_length=64)
    payload = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    objects = HorillaCompanyManager("company_id")

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["company_id", "object_type", "created_at"]),
        ]

    def __str__(self):
        return f"{self.event_type} {self.object_type}:{self.object_id}"


class WebhookDelivery(models.Model):
    """Delivery of one event to one endpoint, with its attempt history."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STATUS_CHOICES = [
        (PENDING, _("Pending")),
        (SUCCEEDED, _("Succeeded")),
        (FAILED, _("Failed")),
    ]

    event = models.ForeignKey(
        OutboundEvent, on_delete=models.CASCADE, related_name="deliveries"
    )
    endpoint = models.ForeignKey(
        WebhookEndpoint, on_delete=models.CASCADE, related_name="deliveries"
    )
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    last_status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["event", "endpoint"], name="unique_delivery_per_endpoint"
            )
        ]


class IdempotencyRecord(models.Model):
    """The stored response to a POST sent with an ``Idempotency-Key``."""

    api_key = models.ForeignKey(IntegrationApiKey, on_delete=models.CASCADE)
    key = models.CharField(max_length=200)
    method = models.CharField(max_length=8)
    path = models.CharField(max_length=300)
    status_code = models.PositiveSmallIntegerField()
    body = models.JSONField(null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["api_key", "key"], name="unique_idempotency_key"
            )
        ]
