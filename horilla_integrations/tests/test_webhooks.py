import json
import time
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from horilla.testkit import make_company, make_employee
from horilla_integrations import delivery
from horilla_integrations.api import create_endpoint
from horilla_integrations.models import OutboundEvent, WebhookDelivery
from horilla_integrations.tests.helpers import (
    ScopeResetMixin,
    fake_response,
    public_dns,
)


class SignatureTests(TestCase):
    secret = "whsec_" + "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"

    def signed(self, body, timestamp=None):
        timestamp = str(timestamp or int(time.time()))
        return {
            "webhook-id": "msg_1",
            "webhook-timestamp": timestamp,
            "webhook-signature": delivery.sign(self.secret, "msg_1", timestamp, body),
        }

    def test_valid_signature_verifies(self):
        body = '{"type":"employee.created"}'
        self.assertTrue(delivery.verify(self.secret, self.signed(body), body))

    def test_tampered_body_fails(self):
        headers = self.signed('{"type":"employee.created"}')
        self.assertFalse(
            delivery.verify(self.secret, headers, '{"type":"employee.deactivated"}')
        )

    def test_old_timestamp_is_a_replay(self):
        body = "{}"
        headers = self.signed(body, timestamp=int(time.time()) - 3600)
        self.assertFalse(delivery.verify(self.secret, headers, body))

    def test_matches_standard_webhooks_reference_vector(self):
        # From the Standard Webhooks specification's test vectors.
        signature = delivery.sign(
            "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
            "msg_p5jXN8AQM9LWM0D4loKWxJek",
            "1614265330",
            '{"test": 2432232314}',
        )
        self.assertEqual(signature, "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=")


class UrlSafetyTests(TestCase):
    def test_blocks_private_and_local_addresses(self):
        for url in (
            "https://127.0.0.1/hook",
            "https://10.0.0.5/hook",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/hook",
        ):
            with self.subTest(url=url), self.assertRaises(delivery.UnsafeURL):
                delivery.check_url(url)

    def test_requires_https(self):
        with self.assertRaises(delivery.UnsafeURL):
            delivery.check_url("http://example.com/hook")

    def test_allows_public_https(self):
        with public_dns():
            delivery.check_url("https://hooks.example.com/horilla")


@override_settings(INTEGRATIONS_DELIVERY_THREADS=False)
class DeliveryTests(ScopeResetMixin, TestCase):
    def setUp(self):
        self.company = make_company("Acme")
        self.other = make_company("Globex")
        with public_dns():
            self.endpoint, self.secret = create_endpoint(
                self.company, {"url": "https://hooks.example.com/horilla"}
            )
            self.other_endpoint, _ = create_endpoint(
                self.other, {"url": "https://hooks.example.com/globex"}
            )
        self.employee = make_employee(company=self.company, email="jane.doe@acme.test")

    def archive(self):
        self.employee.is_active = False
        with self.captureOnCommitCallbacks(execute=True):
            self.employee.save()

    def test_archive_sends_signed_event_to_own_company_only(self):
        with public_dns(), mock.patch(
            "horilla_integrations.delivery.requests.post",
            return_value=fake_response(200),
        ) as post:
            self.archive()

        self.assertEqual(post.call_count, 1)
        url = post.call_args.args[0]
        headers = post.call_args.kwargs["headers"]
        body = post.call_args.kwargs["data"].decode()
        self.assertEqual(url, "https://hooks.example.com/horilla")
        self.assertTrue(delivery.verify(self.secret, headers, body))
        payload = json.loads(body)
        self.assertEqual(payload["type"], "employee.deactivated")
        self.assertEqual(payload["data"]["work_email"], None)
        self.assertEqual(payload["data"]["personal_email"], "jane.doe@acme.test")
        self.assertFalse(payload["data"]["is_active"])
        self.assertEqual(payload["company"]["id"], self.company.pk)
        delivered = WebhookDelivery.objects.get()
        self.assertEqual(delivered.status, WebhookDelivery.SUCCEEDED)
        self.assertFalse(
            WebhookDelivery.objects.filter(endpoint=self.other_endpoint).exists()
        )

    def test_failure_schedules_a_retry(self):
        with public_dns(), mock.patch(
            "horilla_integrations.delivery.requests.post",
            return_value=fake_response(500),
        ):
            self.archive()
        item = WebhookDelivery.objects.get()
        self.assertEqual(item.status, WebhookDelivery.PENDING)
        self.assertEqual(item.attempts, 1)
        self.assertEqual(item.last_status_code, 500)
        self.assertGreater(item.next_attempt_at, timezone.now())

    def test_retries_until_attempts_run_out(self):
        with public_dns(), mock.patch(
            "horilla_integrations.delivery.requests.post",
            return_value=fake_response(503),
        ):
            self.archive()
            for _ in range(delivery.MAX_ATTEMPTS):
                WebhookDelivery.objects.update(next_attempt_at=timezone.now())
                delivery.deliver_due()
        item = WebhookDelivery.objects.get()
        self.assertEqual(item.status, WebhookDelivery.FAILED)
        self.assertEqual(item.attempts, delivery.MAX_ATTEMPTS)

    def test_retry_succeeds_later(self):
        with public_dns(), mock.patch(
            "horilla_integrations.delivery.requests.post",
            side_effect=[fake_response(502), fake_response(204)],
        ):
            self.archive()
            WebhookDelivery.objects.update(next_attempt_at=timezone.now())
            delivery.deliver_due()
        item = WebhookDelivery.objects.get()
        self.assertEqual(item.status, WebhookDelivery.SUCCEEDED)
        self.assertEqual(item.attempts, 2)

    def test_endpoint_failing_for_a_day_is_disabled(self):
        type(self.endpoint)._base_manager.filter(pk=self.endpoint.pk).update(
            created_at=timezone.now() - timedelta(days=2),
            failure_count=delivery.DISABLE_AFTER_FAILURES - 1,
        )
        with public_dns(), mock.patch(
            "horilla_integrations.delivery.requests.post",
            return_value=fake_response(500),
        ):
            self.archive()
        self.endpoint.refresh_from_db()
        self.assertIsNotNone(self.endpoint.disabled_at)

    def test_private_address_is_refused_at_send_time(self):
        with mock.patch(
            "horilla_integrations.delivery.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("10.0.0.7", 443))],
        ), mock.patch("horilla_integrations.delivery.requests.post") as post:
            self.archive()
        post.assert_not_called()
        self.assertIn("private", WebhookDelivery.objects.get().last_error)

    def test_rolled_back_change_records_nothing(self):
        from django.db import transaction

        with mock.patch("horilla_integrations.delivery.requests.post") as post:
            try:
                with transaction.atomic():
                    self.employee.is_active = False
                    self.employee.save()
                    raise RuntimeError("abort")
            except RuntimeError:
                pass
        post.assert_not_called()
        self.assertFalse(
            OutboundEvent.objects.filter(event_type="employee.deactivated").exists()
        )

    def test_hook_failure_does_not_break_the_save(self):
        with mock.patch(
            "horilla_integrations.models.OutboundEvent.objects.create",
            side_effect=RuntimeError("db down"),
        ):
            self.employee.is_active = False
            self.employee.save()
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active)
