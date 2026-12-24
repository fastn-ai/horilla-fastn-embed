from unittest import mock

from django.test import TestCase, override_settings

from horilla.testkit import clear_selected_company, make_company, make_employee
from horilla.testkit.factories import make_user
from horilla_fastn import client, provision
from horilla_integrations.keys import lookup_key
from horilla_integrations.models import IntegrationApiKey, WebhookEndpoint
from horilla_integrations.tests.helpers import public_dns

FASTN = {
    "FASTN_API_KEY": "test-workspace-key",
    "FASTN_BASE_URL": "https://api.fastn.example",
    "FASTN_WEBHOOK_URL": "https://webhooks.fastn.example/triggers/abc",
    "FASTN_CONNECTOR_ID": "connector-1",
    "FASTN_AUTH_METHOD_ID": "auth-1",
    "FASTN_HORILLA_URL": "https://hr.acme.example",
    "INTEGRATIONS_DELIVERY_THREADS": False,
}


@override_settings(**FASTN)
class ProvisionTests(TestCase):
    def setUp(self):
        self.acme = make_company("Acme")

    def tearDown(self):
        clear_selected_company()
        super().tearDown()

    def provision(self, **patches):
        with public_dns(), mock.patch.object(
            client, "ensure_customer"
        ) as customer, mock.patch.object(
            client, "save_horilla_connection", **patches
        ) as connection:
            wired = provision.ensure_company(self.acme)
        return wired, customer, connection

    def test_wires_webhook_key_and_connection(self):
        wired, customer, connection = self.provision()
        self.assertTrue(wired)
        customer.assert_called_once_with(f"horilla-{self.acme.pk}", "Acme")

        endpoint = WebhookEndpoint.objects.get(company_id=self.acme)
        self.assertEqual(endpoint.url, FASTN["FASTN_WEBHOOK_URL"])
        self.assertEqual(endpoint.headers["x-end-org-id"], f"horilla-{self.acme.pk}")

        customer_id, horilla_url, raw_key = connection.call_args.args
        self.assertEqual(customer_id, f"horilla-{self.acme.pk}")
        self.assertEqual(horilla_url, FASTN["FASTN_HORILLA_URL"])
        # fastn got a working key for this company, and only its hash is stored.
        self.assertEqual(lookup_key(raw_key).company_id, self.acme)
        self.assertFalse(IntegrationApiKey.objects.filter(key_hash=raw_key).exists())

    def test_second_visit_does_nothing_new(self):
        self.provision()
        _wired, customer, connection = self.provision()
        customer.assert_not_called()
        connection.assert_not_called()
        self.assertEqual(
            WebhookEndpoint.objects.filter(company_id=self.acme).count(), 1
        )
        self.assertEqual(
            IntegrationApiKey.objects.filter(company_id=self.acme).count(), 1
        )

    def test_key_is_revoked_when_fastn_refuses_it(self):
        wired, _customer, _connection = self.provision(
            side_effect=client.FastnError("500")
        )
        self.assertFalse(wired)
        key = IntegrationApiKey.objects.get(company_id=self.acme)
        self.assertIsNotNone(key.revoked_at)
        # The next visit tries again with a fresh key.
        wired, _customer, connection = self.provision()
        self.assertTrue(wired)
        connection.assert_called_once()

    def test_rotated_workspace_key_updates_the_webhook_headers(self):
        self.provision()
        with override_settings(FASTN_API_KEY="rotated"):
            self.provision()
        endpoint = WebhookEndpoint.objects.get(company_id=self.acme)
        self.assertEqual(endpoint.headers["x-api-key"], "rotated")

    @override_settings(FASTN_API_KEY="")
    def test_nothing_happens_without_fastn(self):
        wired, customer, connection = self.provision()
        self.assertFalse(wired)
        customer.assert_not_called()
        self.assertFalse(WebhookEndpoint.objects.exists())

    def test_employee_events_reach_the_fastn_webhook(self):
        self.provision()
        employee = make_employee(company=self.acme, email="jane.doe@acme.test")
        with public_dns(), mock.patch(
            "horilla_integrations.delivery.requests.post",
            return_value=mock.Mock(status_code=202),
        ) as post:
            employee.is_active = False
            with self.captureOnCommitCallbacks(execute=True):
                employee.save()
        self.assertEqual(post.call_args.args[0], FASTN["FASTN_WEBHOOK_URL"])
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-end-org-id"], f"horilla-{self.acme.pk}")
        self.assertEqual(headers["x-api-key"], FASTN["FASTN_API_KEY"])
        self.assertIn("employee.deactivated", post.call_args.kwargs["data"].decode())


@override_settings(**FASTN)
class TokenViewTests(TestCase):
    url = "/settings/integrations/token/"

    def setUp(self):
        self.acme = make_company("Acme")
        self.admin = make_user("acme.admin", is_superuser=True)
        make_employee(company=self.acme, email="admin@acme.test", user=self.admin)

    def tearDown(self):
        clear_selected_company()
        super().tearDown()

    def test_requires_sign_in(self):
        self.assertEqual(self.client.post(self.url).status_code, 401)

    def test_requires_superuser(self):
        user = make_user("jane")
        make_employee(company=self.acme, email="jane@acme.test", user=user)
        self.client.force_login(user)
        self.assertEqual(self.client.post(self.url).status_code, 403)

    @override_settings(FASTN_API_KEY="")
    def test_off_without_fastn(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.url).status_code, 503)

    def test_mints_token_and_wires_the_company(self):
        self.client.force_login(self.admin)
        with mock.patch.object(
            client,
            "mint_token",
            return_value={"token": "t", "baseUrl": "b", "expiresIn": 60},
        ), mock.patch.object(provision, "ensure_company") as wire:
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(wire.call_args.args[0], self.acme)

    def test_fastn_down_is_502(self):
        self.client.force_login(self.admin)
        with mock.patch.object(
            client, "mint_token", side_effect=client.FastnError("unreachable")
        ):
            self.assertEqual(self.client.post(self.url).status_code, 502)
