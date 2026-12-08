"""Model export requests held for staff release: the requester's side, the
staff review pages and the in-portal notifications."""

import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse

import environment.export_requests as export_requests
from environment.entities import ExportHeld, ExportSettings
from environment.models import ExportRequestNotice
from environment.services import (
    EXPORT_SETTINGS_CACHE_KEY,
    export_result_payload,
    request_shared_bucket_export,
)
from environment.tests.test_workspace_ownership import create_user

Notification = apps.get_model("notification", "Notification")

EXPORT_ID = "3f0c2a8e-7d0b-4c49-9f53-1d9a3c0b7e21"
OTHER_EXPORT_ID = "0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
CRAFTED = "x'+alert(document.domain)+'<script>alert(1)</script>.pt"


def api_answer(status_code, body):
    response = MagicMock()
    response.ok = 200 <= status_code < 300
    response.status_code = status_code
    response.json.return_value = body
    response.headers = {}
    return response


def record(state="pending_release", **extra):
    data = {
        "export_id": EXPORT_ID,
        "state": state,
        "filename": "model.pt",
        "bucket_name": "bucket-own",
        "object_name": "runs/model.pt",
        "size": 2048,
        "format": "pytorch",
        "requested_at": "2026-12-08T10:00:00Z",
        "hold_expires_at": "2026-12-22T10:00:00Z",
    }
    data.update(extra)
    return data


def shown(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


class HeldExportAnswersTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        cache.set(
            EXPORT_SETTINGS_CACHE_KEY,
            ExportSettings(enabled=True, allowed_extensions=[".pt"], max_bytes=10),
            60,
        )
        self.addCleanup(cache.delete, EXPORT_SETTINGS_CACHE_KEY)

    def export(self, status_code, body):
        with patch(
            "environment.api.export_shared_bucket_file",
            return_value=api_answer(status_code, body),
        ):
            return request_shared_bucket_export("bucket", "runs/model.pt", self.user)

    def test_held_for_release(self):
        result = self.export(
            202,
            {
                "state": "pending_release",
                "code": "export_held",
                "export_id": EXPORT_ID,
                "filename": "model.pt",
                "size": 5,
                "format": "pytorch",
                "hold_expires_at": "2026-12-22T10:00:00Z",
            },
        )
        self.assertIsInstance(result, ExportHeld)
        payload, status = export_result_payload(result)
        self.assertEqual(status, 202)
        self.assertEqual(payload["state"], "pending_release")
        self.assertNotIn("signed_url", payload)
        self.assertIn("waiting for a staff member to release it", payload["message"])
        self.assertIn("there is no download link yet", payload["message"])
        self.assertIn("22 December 2026", payload["message"])

    def test_repeat_request_of_a_released_file(self):
        result = self.export(
            200,
            {"state": "released", "code": "export_released", "export_id": EXPORT_ID},
        )
        payload, status = export_result_payload(result)
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "released")
        self.assertNotIn("signed_url", payload)
        self.assertIn("already been released", payload["message"])

    def test_denied_and_too_many_pending(self):
        result = self.export(
            403,
            {
                "error": "export_denied",
                "message": "x",
                "deny_reason": "contains_data",
                "export_id": EXPORT_ID,
            },
        )
        self.assertEqual(result.status, 403)
        self.assertIn("the file contains data", result.message)
        result = self.export(429, {"error": "too_many_pending", "message": "x"})
        self.assertEqual(result.status, 429)
        self.assertIn("waiting for review", result.message)

    def test_link_issued_at_once_still_works(self):
        result = self.export(
            200,
            {"signed_url": "https://storage.example/copy", "export_id": EXPORT_ID},
        )
        payload, status = export_result_payload(result)
        self.assertEqual(
            (status, payload["signed_url"]), (200, "https://storage.example/copy")
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class RequesterPagesTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)
        cache.clear()

    def list_page(self, records):
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(200, {"exports": records}),
        ) as api:
            response = self.client.get(reverse("shared_bucket_export_requests"))
        api.assert_called_once_with(user_email="member@cloud.example.com")
        return response

    def test_lists_states_dates_and_reasons(self):
        response = self.list_page(
            [
                record("pending_release"),
                record("released", reviewed_at="2026-12-09T10:00:00Z"),
                record(
                    "denied",
                    deny_reason="not_a_model",
                    reviewed_at="2026-12-09T10:00:00Z",
                ),
                record(
                    "refused",
                    error="content_refused",
                    reason="keeps_training_data",
                    object_name="fit.rds",
                ),
                record(
                    "refused",
                    error="content_refused",
                    reason="keeps_training_data",
                    object_name="fit.pkl",
                ),
            ]
        )
        content = response.content.decode()
        self.assertIn("Waiting for release by staff", content)
        self.assertIn("Expires 22 Dec 2026 if not reviewed", content)
        self.assertIn("Reason: the file is not a model", content)
        self.assertIn("This model file contains its training data.", content)
        # The R guidance only for the .rds file.
        self.assertEqual(content.count("How to remove the data from an R model"), 1)
        link = reverse("shared_bucket_export_link", kwargs={"export_id": EXPORT_ID})
        self.assertEqual(content.count(f'action="{link}"'), 1)
        self.assertIn("csrfmiddlewaretoken", content)

    def test_names_are_escaped(self):
        content = self.list_page([record(object_name=CRAFTED)]).content.decode()
        self.assertNotIn("<script>alert(1)</script>", content)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", content)

    def test_list_unavailable(self):
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(503, {"error": "export_unavailable"}),
        ):
            response = self.client.get(reverse("shared_bucket_export_requests"))
        self.assertContains(response, "not available right now")

    def link(self, answer, client=None):
        with patch(
            "environment.api.get_export_request_link", return_value=answer
        ) as api:
            response = (client or self.client).post(
                reverse("shared_bucket_export_link", kwargs={"export_id": EXPORT_ID})
            )
        return response, api

    def test_get_link_of_a_released_request(self):
        response, api = self.link(
            api_answer(200, {"signed_url": "https://storage.example/copy"})
        )
        self.assertRedirects(
            response, "https://storage.example/copy", fetch_redirect_response=False
        )
        self.assertEqual(str(api.call_args.args[0]), EXPORT_ID)
        self.assertEqual(
            api.call_args.kwargs, {"user_email": "member@cloud.example.com"}
        )

    def test_link_answers(self):
        for answer, expected in (
            (
                api_answer(409, {"error": "object_changed"}),
                "The file has changed since it was checked.",
            ),
            (
                api_answer(
                    409,
                    {
                        "error": "export_not_released",
                        "state": "denied",
                        "deny_reason": "policy",
                    },
                ),
                "A reviewer did not release this file (downloading it is not "
                "permitted under the data policy).",
            ),
            (
                api_answer(
                    409, {"error": "export_not_released", "state": "pending_release"}
                ),
                "This request has not been released",
            ),
            (
                api_answer(403, {"error": "not_authorized"}),
                "You no longer have access to this bucket.",
            ),
            (
                api_answer(503, {"error": "export_unavailable"}),
                "The download link could not be issued right now.",
            ),
            (
                api_answer(404, {"error": "not_found"}),
                "This download request was not found.",
            ),
            (
                api_answer(200, {"signed_url": "http://storage.example/copy"}),
                "The download link could not be issued right now.",
            ),
        ):
            response, _api = self.link(answer)
            self.assertRedirects(
                response,
                reverse("shared_bucket_export_requests"),
                fetch_redirect_response=False,
            )
            self.assertTrue(
                any(text.startswith(expected) for text in shown(response)),
                (expected, shown(response)),
            )

    def test_link_needs_post_with_csrf_and_a_uuid(self):
        self.assertEqual(
            self.client.get(
                reverse("shared_bucket_export_link", kwargs={"export_id": EXPORT_ID})
            ).status_code,
            405,
        )
        self.assertEqual(
            self.client.post(
                f"/environments/sharing/exports/not-a-uuid/link"
            ).status_code,
            404,
        )
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        response, api = self.link(api_answer(200, {"signed_url": "https://x"}), strict)
        self.assertEqual(response.status_code, 403)
        api.assert_not_called()


class NotificationsTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        cache.clear()

    def test_released_and_denied_are_notified_once(self):
        records = [
            export_requests._record(record("released")),
            export_requests._record(
                record("denied", deny_reason="contains_data", export_id=OTHER_EXPORT_ID)
            ),
            export_requests._record(
                record(
                    "pending_release",
                    export_id="11111111-1111-4111-8111-111111111111",
                )
            ),
        ]
        export_requests.notify_decisions(self.user, records)
        export_requests.notify_decisions(self.user, records)
        messages = sorted(
            Notification.objects.filter(recipient=self.user).values_list(
                "message", flat=True
            )
        )
        self.assertEqual(len(messages), 2)
        self.assertIn('Your download request for "model.pt" was released.', messages[1])
        self.assertIn("was not released: the file contains data.", messages[0])
        self.assertEqual(
            set(
                Notification.objects.filter(recipient=self.user).values_list(
                    "url", flat=True
                )
            ),
            {reverse("shared_bucket_export_requests")},
        )
        self.assertEqual(ExportRequestNotice.objects.filter(user=self.user).count(), 2)

    def test_page_view_polling_is_throttled_and_never_fails(self):
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(200, {"exports": [record("released")]}),
        ) as api:
            export_requests.notify_decisions(self.user)
            export_requests.notify_decisions(self.user)
        api.assert_called_once()
        self.assertEqual(Notification.objects.filter(recipient=self.user).count(), 1)
        cache.clear()
        with patch(
            "environment.api.list_export_requests", side_effect=RuntimeError("down")
        ):
            export_requests.notify_decisions(self.user)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class StaffReviewTestCase(TestCase):
    def setUp(self):
        self.staff = create_user("reviewer")
        self.staff.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="environment",
                codename="review_model_exports",
            )
        )
        self.client.force_login(self.staff)
        self.staff_email = "reviewer@cloud.example.com"

    def staff_record(self, state="pending_release", **extra):
        data = record(
            state,
            user_email="member@cloud.example.com",
            workspace_project_number="123456",
            crc32c="AAAAAA==",
            md5_hash="1B2M2Y8AsgTpgAmY7PhCfg==",
            object_generation=17,
            check_summary={
                "text_bytes": 10,
                "text_budget": 81920,
                "row_lines_max": 0,
                "payload_windows": 8,
                "payload_result": "numeric",
            },
            history={
                "allowed": 0,
                "released": 1,
                "pending_release": 1,
                "denied": 0,
                "expired": 0,
                "refused": 2,
            },
            actions=[
                {
                    "action": "inspect",
                    "actor": "other.reviewer@cloud.example.com",
                    "at": "2026-12-08T11:00:00Z",
                }
            ],
        )
        data.update(extra)
        return data

    def test_review_needs_the_permission(self):
        member = create_user("member")
        self.client.force_login(member)
        with patch("environment.api.list_export_reviews") as api:
            response = self.client.get(reverse("export_review_queue"))
        self.assertEqual(response.status_code, 403)
        api.assert_not_called()

    def test_queue(self):
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(
                200, {"exports": [self.staff_record(object_name=CRAFTED)]}
            ),
        ) as api:
            response = self.client.get(
                reverse("export_review_queue"), {"state": "nonsense"}
            )
        api.assert_called_once_with(
            staff_email=self.staff_email, state="pending_release"
        )
        content = response.content.decode()
        self.assertIn("member@cloud.example.com", content)
        self.assertIn("123456", content)
        self.assertIn("text 10 / 81920 bytes", content)
        self.assertIn("released 1", content)
        self.assertNotIn("<script>alert(1)</script>", content)
        self.assertIn(
            reverse("export_review_detail", kwargs={"export_id": EXPORT_ID}), content
        )

    def test_not_on_the_staff_list(self):
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(403, {"error": "not_staff"}),
        ):
            response = self.client.get(reverse("export_review_queue"))
        self.assertContains(response, "not on the workbench API")

    def test_detail(self):
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(200, self.staff_record()),
        ) as api:
            response = self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            )
        self.assertEqual(api.call_args.kwargs, {"staff_email": self.staff_email})
        content = response.content.decode()
        self.assertIn("other.reviewer@cloud.example.com", content)
        self.assertIn('id="export-release-form"', content)
        self.assertIn('id="export-deny-form"', content)
        self.assertIn("Inspect file", content)
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(200, self.staff_record("released")),
        ):
            content = self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            ).content.decode()
        self.assertNotIn('id="export-release-form"', content)
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(404, {"error": "not_found"}),
        ):
            response = self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            )
        self.assertEqual(response.status_code, 404)

    def post(self, name, data=None, client=None):
        return (client or self.client).post(
            reverse(name, kwargs={"export_id": EXPORT_ID}), data or {}
        )

    def test_release(self):
        with patch(
            "environment.api.release_export",
            return_value=api_answer(200, self.staff_record("released")),
        ) as api:
            response = self.post("export_review_release", {"note": "fine"})
        self.assertEqual(str(api.call_args.args[0]), EXPORT_ID)
        self.assertEqual(
            api.call_args.kwargs, {"staff_email": self.staff_email, "note": "fine"}
        )
        self.assertTrue(any(text.startswith("Released.") for text in shown(response)))

    def test_release_answers(self):
        with patch(
            "environment.api.release_export",
            return_value=api_answer(403, {"error": "self_release"}),
        ):
            response = self.post("export_review_release")
        self.assertIn(
            "You cannot release your own request; another reviewer must release it.",
            shown(response),
        )
        with patch(
            "environment.api.release_export",
            return_value=api_answer(409, {"error": "not_pending"}),
        ), patch(
            "environment.api.get_export_review",
            return_value=api_answer(
                200,
                self.staff_record(
                    "denied",
                    reviewed_by="other.reviewer@cloud.example.com",
                    reviewed_at="2026-12-08T12:30:00Z",
                ),
            ),
        ):
            response = self.post("export_review_release")
        (message,) = [text for text in shown(response) if "already decided" in text]
        self.assertIn("already decided: Not released by other.reviewer", message)
        self.assertIn("8 December 2026", message)

    def test_deny(self):
        with patch("environment.api.deny_export") as api:
            response = self.post("export_review_deny", {"deny_reason": "made_up"})
        api.assert_not_called()
        self.assertIn("Choose one of the listed reasons.", shown(response))
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(200, self.staff_record("denied")),
        ) as api:
            self.post("export_review_deny", {"deny_reason": "policy", "note": "n"})
        self.assertEqual(
            api.call_args.kwargs,
            {"staff_email": self.staff_email, "deny_reason": "policy", "note": "n"},
        )
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(400, {"error": "invalid_deny_reason"}),
        ):
            response = self.post("export_review_deny", {"deny_reason": "other"})
        self.assertIn("Choose one of the listed reasons.", shown(response))

    def test_inspect(self):
        with patch(
            "environment.api.inspect_export",
            return_value=api_answer(
                200, {"signed_url": "https://storage.example/audit", "expires_in": 300}
            ),
        ) as api:
            response = self.post("export_review_inspect")
        self.assertRedirects(
            response, "https://storage.example/audit", fetch_redirect_response=False
        )
        self.assertEqual(api.call_args.kwargs, {"staff_email": self.staff_email})
        with patch(
            "environment.api.inspect_export",
            return_value=api_answer(403, {"error": "not_staff"}),
        ):
            response = self.post("export_review_inspect")
        self.assertTrue(
            any("not on the workbench API" in text for text in shown(response))
        )

    def test_actions_need_post_and_csrf(self):
        for name in (
            "export_review_release",
            "export_review_deny",
            "export_review_inspect",
        ):
            self.assertEqual(
                self.client.get(
                    reverse(name, kwargs={"export_id": EXPORT_ID})
                ).status_code,
                405,
            )
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.staff)
        with patch("environment.api.release_export") as api:
            response = self.post("export_review_release", client=strict)
        self.assertEqual(response.status_code, 403)
        api.assert_not_called()


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class FileManagerExportAnswerTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)

    def test_export_view_answers_202_when_held(self):
        with patch(
            "environment.api.export_shared_bucket_file",
            return_value=api_answer(
                202,
                {
                    "state": "pending_release",
                    "code": "export_held",
                    "export_id": EXPORT_ID,
                    "hold_expires_at": "2026-12-22T10:00:00Z",
                },
            ),
        ):
            html = self.client.post(
                reverse("export_shared_bucket_file", args=["bucket"]),
                {"full_path": "model.pt", "generation": "3"},
            )
            json_answer = self.client.post(
                reverse("react_views.export_shared_bucket_file", args=["bucket"]),
                data=json.dumps({"full_path": "model.pt", "generation": 3}),
                content_type="application/json",
            )
        for response in (html, json_answer):
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["state"], "pending_release")
            self.assertNotIn("signed_url", response.json())
