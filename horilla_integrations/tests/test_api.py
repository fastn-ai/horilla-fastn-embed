from datetime import date, timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from horilla.testkit import make_company, make_employee
from horilla.testkit.factories import (
    make_available_leave,
    make_job_position,
    make_leave_request,
    make_leave_type,
    make_recruitment,
)
from horilla_integrations.events import CATALOG
from horilla_integrations.models import OutboundEvent
from horilla_integrations.tests.helpers import ScopeResetMixin, client_for, public_dns

BASE = "/api/v1/integrations"


@override_settings(INTEGRATIONS_DELIVERY_THREADS=False)
class AuthTests(ScopeResetMixin, TestCase):
    def setUp(self):
        self.company = make_company("Acme")

    def test_no_key_is_401(self):
        response = APIClient().get(f"{BASE}/employees/")
        self.assertEqual(response.status_code, 401)
        self.assertIn("error", response.json())

    def test_unknown_key_is_401(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer hrk_not-a-real-key")
        self.assertEqual(client.get(f"{BASE}/employees/").status_code, 401)

    def test_revoked_key_is_401(self):
        from horilla_integrations.keys import issue_key

        api_key, raw = issue_key(self.company, "old", ["employees:read"])
        api_key.revoke()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        self.assertEqual(client.get(f"{BASE}/employees/").status_code, 401)

    def test_missing_scope_is_403(self):
        client = client_for(self.company, ["leave:read"])
        response = client.get(f"{BASE}/employees/")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "permission_denied")

    def test_catalog_lists_every_event_with_a_sample(self):
        response = client_for(self.company, ["leave:read"]).get(f"{BASE}/events/")
        types = [e["type"] for e in response.json()["data"]]
        self.assertEqual(sorted(types), sorted(CATALOG))
        self.assertTrue(all(e["sample"]["data"] for e in response.json()["data"]))


@override_settings(INTEGRATIONS_DELIVERY_THREADS=False)
class EmployeeApiTests(ScopeResetMixin, TestCase):
    def setUp(self):
        self.acme = make_company("Acme")
        self.globex = make_company("Globex")
        self.jane = make_employee(company=self.acme, email="jane@acme.test")
        self.john = make_employee(company=self.acme, email="john@acme.test")
        self.ann = make_employee(company=self.acme, email="ann@acme.test")
        self.outsider = make_employee(company=self.globex, email="eve@globex.test")
        self.client_a = client_for(self.acme)
        self.client_b = client_for(self.globex)

    def test_tenant_isolation(self):
        ids = [e["id"] for e in self.client_b.get(f"{BASE}/employees/").json()["data"]]
        self.assertEqual(ids, [self.outsider.pk])
        self.assertEqual(
            self.client_b.get(f"{BASE}/employees/{self.jane.pk}/").status_code, 404
        )
        response = self.client_b.post(f"{BASE}/employees/{self.jane.pk}/deactivate/")
        self.assertEqual(response.status_code, 404)
        self.jane.refresh_from_db()
        self.assertTrue(self.jane.is_active)

    def test_cursor_paging(self):
        first = self.client_a.get(f"{BASE}/employees/?limit=2").json()
        self.assertEqual(len(first["data"]), 2)
        self.assertIsNotNone(first["next_cursor"])
        second = self.client_a.get(
            f"{BASE}/employees/?limit=2&cursor={first['next_cursor']}"
        ).json()
        self.assertEqual(len(second["data"]), 1)
        self.assertIsNone(second["next_cursor"])
        seen = [e["id"] for e in first["data"] + second["data"]]
        self.assertEqual(seen, sorted({self.jane.pk, self.john.pk, self.ann.pk}))

    def test_bad_cursor_is_400(self):
        response = self.client_a.get(f"{BASE}/employees/?cursor=%%%")
        self.assertEqual(response.status_code, 400)

    def test_updated_since_returns_changed_employees_only(self):
        since = timezone.now()
        self.john.employee_first_name = "Johnny"
        self.john.save()
        response = self.client_a.get(
            f"{BASE}/employees/", {"updated_since": since.isoformat()}
        )
        self.assertEqual([e["id"] for e in response.json()["data"]], [self.john.pk])

    def test_updated_since_accepts_a_plain_date(self):
        self.john.employee_first_name = "Johnny"
        self.john.save()
        today = timezone.now().date().isoformat()
        response = self.client_a.get(f"{BASE}/employees/", {"updated_since": today})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([e["id"] for e in response.json()["data"]], [self.john.pk])

    def test_upsert_creates_then_updates_by_work_email(self):
        body = {
            "work_email": "sam.lee@acme.test",
            "first_name": "Sam",
            "last_name": "Lee",
            "date_joining": "2027-01-04",
        }
        with self.captureOnCommitCallbacks(execute=True):
            created = self.client_a.post(
                f"{BASE}/employees/upsert/", body, format="json"
            )
        self.assertEqual(created.status_code, 201, created.content)
        data = created.json()["data"]
        self.assertTrue(created.json()["created"])
        self.assertEqual(data["work_email"], "sam.lee@acme.test")
        self.assertEqual(data["company_id"], self.acme.pk)
        self.assertTrue(
            OutboundEvent.objects.filter(
                event_type="employee.created", object_id=str(data["id"])
            ).exists()
        )

        updated = self.client_a.post(
            f"{BASE}/employees/upsert/",
            {"work_email": "SAM.LEE@acme.test", "last_name": "Lee-Smith"},
            format="json",
        )
        self.assertEqual(updated.status_code, 200)
        self.assertFalse(updated.json()["created"])
        self.assertEqual(updated.json()["data"]["id"], data["id"])
        self.assertEqual(updated.json()["data"]["last_name"], "Lee-Smith")

    def test_upsert_rejects_another_companys_department(self):
        from base.models import Department

        foreign = Department.objects.create(department="Globex R&D")
        foreign.company_id.add(self.globex)
        response = self.client_a.post(
            f"{BASE}/employees/upsert/",
            {
                "work_email": "x@acme.test",
                "first_name": "X",
                "department_id": foreign.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("department_id", response.json()["error"]["details"])

    def test_idempotency_key_replays_the_first_response(self):
        body = {"work_email": "kim@acme.test", "first_name": "Kim"}
        headers = {"HTTP_IDEMPOTENCY_KEY": "create-kim-1"}
        first = self.client_a.post(
            f"{BASE}/employees/upsert/", body, format="json", **headers
        )
        second = self.client_a.post(
            f"{BASE}/employees/upsert/", body, format="json", **headers
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second["Idempotent-Replayed"], "true")
        self.assertEqual(first.json(), second.json())

    def test_idempotency_key_reused_elsewhere_is_409(self):
        headers = {"HTTP_IDEMPOTENCY_KEY": "same-key"}
        self.client_a.post(
            f"{BASE}/employees/upsert/",
            {"work_email": "lee@acme.test", "first_name": "Lee"},
            format="json",
            **headers,
        )
        response = self.client_a.post(
            f"{BASE}/employees/{self.jane.pk}/deactivate/", **headers
        )
        self.assertEqual(response.status_code, 409)

    def test_deactivate_archives_and_records_event(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client_a.post(f"{BASE}/employees/{self.ann.pk}/deactivate/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["data"]["is_active"])
        self.ann.refresh_from_db()
        self.assertFalse(self.ann.is_active)
        self.assertFalse(self.ann.employee_user_id.is_active)
        self.assertTrue(
            OutboundEvent.objects.filter(
                event_type="employee.deactivated", object_id=str(self.ann.pk)
            ).exists()
        )

    def test_deactivate_refuses_a_reporting_manager(self):
        work_info = self.john.employee_work_info
        work_info.reporting_manager_id = self.jane
        work_info.save()
        response = self.client_a.post(f"{BASE}/employees/{self.jane.pk}/deactivate/")
        self.assertEqual(response.status_code, 409)


@override_settings(INTEGRATIONS_DELIVERY_THREADS=False)
class LeaveApiTests(ScopeResetMixin, TestCase):
    def setUp(self):
        self.acme = make_company("Acme")
        self.globex = make_company("Globex")
        self.jane = make_employee(company=self.acme, email="jane@acme.test")
        self.leave_type = make_leave_type()
        self.balance = make_available_leave(
            employee=self.jane, leave_type=self.leave_type, available=10
        )
        self.client_a = client_for(self.acme)
        self.client_b = client_for(self.globex)

    def request(self, **kwargs):
        start = date.today() + timedelta(days=30)
        return make_leave_request(
            employee=self.jane,
            leave_type=self.leave_type,
            start_date=start,
            end_date=start + timedelta(days=1),
            status="requested",
            requested_days=2,
            **kwargs,
        )

    def test_create_leave_request(self):
        start = date.today() + timedelta(days=40)
        response = self.client_a.post(
            f"{BASE}/leave-requests/",
            {
                "employee_id": self.jane.pk,
                "leave_type_id": self.leave_type.pk,
                "start_date": start.isoformat(),
                "description": "Trip",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["data"]["status"], "requested")

    def test_other_company_cannot_create_for_my_employee(self):
        response = self.client_b.post(
            f"{BASE}/leave-requests/",
            {
                "employee_id": self.jane.pk,
                "leave_type_id": self.leave_type.pk,
                "start_date": (date.today() + timedelta(days=50)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_approve_and_event(self):
        leave_request = self.request()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client_a.post(
                f"{BASE}/leave-requests/{leave_request.pk}/approve/"
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["data"]["status"], "approved")
        self.assertTrue(
            OutboundEvent.objects.filter(
                event_type="leave_request.approved", object_id=str(leave_request.pk)
            ).exists()
        )

    def test_reject(self):
        leave_request = self.request()
        response = self.client_a.post(
            f"{BASE}/leave-requests/{leave_request.pk}/reject/",
            {"reason": "Team offsite"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        leave_request.refresh_from_db()
        self.assertEqual(leave_request.status, "rejected")
        self.assertEqual(leave_request.reject_reason, "Team offsite")

    def test_other_company_cannot_see_or_approve(self):
        leave_request = self.request()
        self.assertEqual(
            self.client_b.get(f"{BASE}/leave-requests/").json()["data"], []
        )
        response = self.client_b.post(
            f"{BASE}/leave-requests/{leave_request.pk}/approve/"
        )
        self.assertEqual(response.status_code, 404)


@override_settings(INTEGRATIONS_DELIVERY_THREADS=False)
class CandidateAndWebhookApiTests(ScopeResetMixin, TestCase):
    def setUp(self):
        self.acme = make_company("Acme")
        self.globex = make_company("Globex")
        self.position = make_job_position()
        self.recruitment = make_recruitment(
            company=self.acme, job_position=self.position
        )
        self.client_a = client_for(self.acme)
        self.client_b = client_for(self.globex)

    def test_create_candidate_is_idempotent_by_email(self):
        body = {
            "name": "Sam Lee",
            "email": "sam@example.com",
            "recruitment_id": self.recruitment.pk,
        }
        first = self.client_a.post(f"{BASE}/candidates/", body, format="json")
        self.assertEqual(first.status_code, 201, first.content)
        again = self.client_a.post(f"{BASE}/candidates/", body, format="json")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["data"]["id"], first.json()["data"]["id"])

    def test_candidate_for_another_companys_recruitment_is_400(self):
        response = self.client_b.post(
            f"{BASE}/candidates/",
            {
                "name": "X",
                "email": "x@example.com",
                "recruitment_id": self.recruitment.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_webhook_create_list_delete(self):
        with public_dns():
            created = self.client_a.post(
                f"{BASE}/webhooks/",
                {
                    "url": "https://hooks.example.com/a",
                    "event_types": ["employee.created"],
                },
                format="json",
            )
        self.assertEqual(created.status_code, 201, created.content)
        self.assertTrue(created.json()["data"]["secret"].startswith("whsec_"))
        endpoint_id = created.json()["data"]["id"]
        listed = self.client_a.get(f"{BASE}/webhooks/").json()["data"]
        self.assertEqual([e["id"] for e in listed], [endpoint_id])
        self.assertNotIn("secret", listed[0])
        self.assertEqual(self.client_b.get(f"{BASE}/webhooks/").json()["data"], [])
        self.assertEqual(
            self.client_b.delete(f"{BASE}/webhooks/{endpoint_id}/").status_code, 404
        )
        self.assertEqual(
            self.client_a.delete(f"{BASE}/webhooks/{endpoint_id}/").status_code, 204
        )

    def test_webhook_to_private_address_is_400(self):
        response = self.client_a.post(
            f"{BASE}/webhooks/", {"url": "https://127.0.0.1/hook"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("url", response.json()["error"]["details"])

    def test_unknown_event_type_is_400(self):
        with public_dns():
            response = self.client_a.post(
                f"{BASE}/webhooks/",
                {"url": "https://hooks.example.com/a", "event_types": ["nope"]},
                format="json",
            )
        self.assertEqual(response.status_code, 400)

    def test_webhook_test_sends_signed_ping(self):
        with public_dns():
            endpoint_id = self.client_a.post(
                f"{BASE}/webhooks/",
                {"url": "https://hooks.example.com/a"},
                format="json",
            ).json()["data"]["id"]
            with mock.patch(
                "horilla_integrations.api.requests.post",
                return_value=mock.Mock(status_code=200),
            ) as post:
                response = self.client_a.post(f"{BASE}/webhooks/{endpoint_id}/test/")
        self.assertTrue(response.json()["data"]["ok"])
        self.assertIn("webhook-signature", post.call_args.kwargs["headers"])


class OpenApiTests(TestCase):
    @override_settings(DEBUG=True)
    def test_schema_documents_integration_endpoints(self):
        response = self.client.get("/api/v1/swagger.json/")
        self.assertEqual(response.status_code, 200)
        schema = response.json()
        urls = [schema["basePath"].rstrip("/") + path for path in schema["paths"]]
        self.assertIn("/api/v1/integrations/employees/upsert/", urls)
