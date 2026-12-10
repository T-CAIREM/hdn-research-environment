"""File export requests held for staff release: the requester's side, the
staff review pages, the in-portal notifications and the decision e-mail."""

import json
from smtplib import SMTPRecipientsRefused
from unittest import skipIf
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.contrib.sites.models import Site
from django.core import mail
from django.core.cache import cache
from django.core.mail.backends.base import BaseEmailBackend
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.urls import reverse

import environment.export_requests as export_requests
from environment.entities import ExportHeld, ExportSettings
from environment.models import CloudIdentity, ExportRequestNotice
from environment.services import (
    EXPORT_SETTINGS_CACHE_KEY,
    _parse_export_settings,
    export_help_context,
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


# Every key the API's record views send: the requester's view and the fields
# the staff view adds to it. A fixture that could carry another key would make
# a page the API cannot feed look as if it worked.
RECORD_KEYS = frozenset(
    {
        "export_id",
        "state",
        "filename",
        "bucket_name",
        "object_name",
        "size",
        "format",
        "requested_at",
        "hold_expires_at",
        "reviewed_at",
        "link_window_ends_at",
        "deny_reason",
        "deny_note",
        "expired_reason",
        "error",
        "user_email",
        "workspace_project_number",
        "object_generation",
        "crc32c",
        "md5_hash",
        "check",
        "check_summary",
        "history",
        "reviewed_by",
        "review_note",
        "state_changed_at",
        "actions",
    }
)


def record(state="pending_release", **extra):
    unknown = sorted(set(extra) - RECORD_KEYS)
    if unknown:
        raise AssertionError(f"the API's record views send no {unknown}")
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


class RefusingEmailBackend(BaseEmailBackend):
    """A mail server that refuses the recipient, naming them in the error."""

    def send_messages(self, email_messages):
        raise SMTPRecipientsRefused(
            {address: (550, b"refused") for address in email_messages[0].to}
        )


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
            {
                "state": "released",
                "code": "export_released",
                "export_id": EXPORT_ID,
                "link_window_ends_at": "2026-12-22T10:00:00Z",
            },
        )
        payload, status = export_result_payload(result)
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "released")
        self.assertNotIn("signed_url", payload)
        self.assertIn("already been released", payload["message"])
        self.assertIn("by 22 December 2026", payload["message"])

    def test_denied_and_too_many_pending(self):
        # A generation a reviewer denied: 409 with the denied request's id
        # and the reviewer's note to the requester.
        result = self.export(
            409,
            {
                "error": "export_denied",
                "message": "x",
                "deny_reason": "contains_data",
                "deny_note": "Please remove the embedded table.",
                "export_id": EXPORT_ID,
            },
        )
        self.assertEqual((result.status, result.export_id), (409, EXPORT_ID))
        self.assertIn("the file contains data", result.message)
        self.assertIn(
            'Reviewer\'s note: "Please remove the embedded table."', result.message
        )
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
                # A record carries the refusal code, never the check's own
                # finding: the page has to read the code.
                record("refused", error="content_refused", object_name="fit.rds"),
                record("refused", error="content_refused", object_name="fit.pkl"),
            ]
        )
        content = response.content.decode()
        self.assertIn("Waiting for release by staff", content)
        self.assertIn("Expires 22 Dec 2026 if not reviewed", content)
        self.assertIn("Reason: the file is not a model", content)
        self.assertEqual(content.count("Refused by the checks"), 2)
        self.assertIn(
            "This file looks like data rather than a trained model, so it cannot "
            "be downloaded.",
            content,
        )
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
            api_answer(
                200,
                {
                    "export_id": EXPORT_ID,
                    "signed_url": "https://storage.example/copy?sig=a&b=c",
                    "expires_at": "2026-12-08T18:00:00Z",
                    "expires_in": 14400,
                    "filename": CRAFTED,
                    "size": 100 * 1024**3,
                    "format": "pytorch",
                    "crc32c": "AAAAAA==",
                    "md5_hash": "1B2M2Y8AsgTpgAmY7PhCfg==",
                },
            )
        )
        # A page with the link, its lifetime and checksums; the file comes
        # from storage directly.
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        content = response.content.decode()
        self.assertIn('href="https://storage.example/copy?sig=a&amp;b=c"', content)
        self.assertIn("4 hours from when it was issued", content)
        self.assertIn("8 Dec 2026", content)
        self.assertIn("100 GB", content)
        self.assertIn("1B2M2Y8AsgTpgAmY7PhCfg==", content)
        self.assertNotIn("<script>alert(1)</script>", content)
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
    def test_the_environments_page_makes_no_export_call_when_download_is_off(self):
        self.client.force_login(self.user)
        for enabled, calls in ((False, 0), (True, 1)):
            cache.clear()
            cache.set(
                EXPORT_SETTINGS_CACHE_KEY,
                ExportSettings(
                    enabled=enabled, allowed_extensions=[".pt"], max_bytes=10
                ),
                60,
            )
            with patch(
                "environment.services.get_workspaces_list", return_value=[]
            ), patch(
                "environment.services.get_billing_accounts_list", return_value=[]
            ), patch(
                "environment.services.get_shared_workspaces_list", return_value=[]
            ), patch(
                "environment.services.get_running_workflows", return_value=[]
            ), patch(
                "environment.api.get_export_settings"
            ) as settings_call, patch(
                "environment.api.list_export_requests",
                return_value=api_answer(200, {"exports": [record("released")]}),
            ) as listing:
                response = self.client.get(reverse("research_environments"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(listing.call_count, calls, enabled)
            # The settings came from the cache, so with download off the page
            # made no export call of any kind.
            settings_call.assert_not_called()
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)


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
            staff_email=self.staff_email, state="pending_release", limit=50, cursor=None
        )
        content = response.content.decode()
        self.assertIn("member@cloud.example.com", content)
        self.assertIn("123456", content)
        self.assertNotIn("<script>alert(1)</script>", content)
        self.assertIn(
            reverse("export_review_detail", kwargs={"export_id": EXPORT_ID}), content
        )
        # The check figures and the requester's history are on the request
        # page, not in the queue: they made every row several lines tall.
        self.assertNotIn("text budget", content)
        self.assertNotIn("Requester history", content)

    def test_not_on_the_staff_list(self):
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(403, {"error": "not_staff"}),
        ):
            response = self.client.get(reverse("export_review_queue"))
        self.assertContains(response, "not on the workbench API")

    def test_an_api_without_the_export_routes_degrades_every_staff_page(self):
        """A 404 with no refusal code of its own is an API that has no export
        routes: the request page says so, as the queue already does. A request
        the API really does not have is still a 404."""
        no_routes = api_answer(404, "<html>Not Found</html>")
        detail = reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
        with patch("environment.api.list_export_reviews", return_value=no_routes):
            queue = self.client.get(reverse("export_review_queue"))
        with patch("environment.api.get_export_review", return_value=no_routes):
            response = self.client.get(detail)
        for page in (queue, response):
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, "not available right now")
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(404, {"error": "not_found"}),
        ):
            self.assertEqual(self.client.get(detail).status_code, 404)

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
            "You cannot release your own request. Ask another reviewer to release "
            "it; if you are the only reviewer, an administrator must first add "
            "another reviewer to the workbench API's list.",
            shown(response),
        )
        # The 409 says who decided and when.
        with patch(
            "environment.api.release_export",
            return_value=api_answer(
                409,
                {
                    "error": "not_pending",
                    "state": "denied",
                    "decided_at": "2026-12-08T12:30:00Z",
                    "reviewed_by": "other.reviewer@cloud.example.com",
                },
            ),
        ), patch("environment.api.get_export_review") as reread:
            response = self.post("export_review_release")
        reread.assert_not_called()
        (message,) = [text for text in shown(response) if "no longer waiting" in text]
        self.assertIn("no longer waiting for release: Not released on", message)
        self.assertIn("8 December 2026", message)
        # Messages are rendered as they come in the host portal, so nothing
        # the API wrote goes into one: the request page names the reviewer.
        self.assertNotIn("other.reviewer", message)
        # A state this portal has no words for is not quoted either.
        with patch(
            "environment.api.release_export",
            return_value=api_answer(
                409,
                {
                    "error": "not_pending",
                    "state": "<something new>",
                    "decided_at": "2026-12-08T12:30:00Z",
                },
            ),
        ):
            response = self.post("export_review_release")
        message = [text for text in shown(response) if "no longer waiting" in text][-1]
        self.assertIn("no longer waiting for release: already decided on", message)
        self.assertNotIn("something new", message)
        # An answer without them: the record is read.
        with patch(
            "environment.api.release_export",
            return_value=api_answer(409, {"error": "not_pending"}),
        ), patch(
            "environment.api.get_export_review",
            return_value=api_answer(
                200,
                self.staff_record(
                    "expired",
                    reviewed_by=None,
                    reviewed_at="2026-12-09T08:00:00Z",
                ),
            ),
        ):
            response = self.post("export_review_release")
        (message,) = [text for text in shown(response) if "Expired on" in text]
        self.assertIn(
            "no longer waiting for release: Expired on 9 December 2026", message
        )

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
            {
                "staff_email": self.staff_email,
                "deny_reason": "policy",
                "note": "n",
                "requester_note": "",
            },
        )
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(400, {"error": "invalid_deny_reason"}),
        ):
            response = self.post("export_review_deny", {"deny_reason": "other"})
        self.assertIn("Choose one of the listed reasons.", shown(response))

    def told(self, user):
        return list(
            Notification.objects.filter(recipient=user).values_list(
                "message", flat=True
            )
        )

    def test_release_tells_the_requester_at_once(self):
        member = create_user("member")
        released = self.staff_record("released", user_email="Member@Cloud.Example.com")
        with patch(
            "environment.api.release_export", return_value=api_answer(200, released)
        ):
            response = self.post("export_review_release")
            # Done twice, the requester is told once.
            self.post("export_review_release")
        self.assertTrue(any(text.startswith("Released.") for text in shown(response)))
        (message,) = self.told(member)
        self.assertIn('Your download request for "model.pt" was released.', message)
        self.assertEqual(
            Notification.objects.get(recipient=member).url,
            reverse("shared_bucket_export_requests"),
        )
        self.assertEqual(self.told(self.staff), [])
        # Their own pages do not tell them again.
        export_requests.notify_decisions(member, [export_requests._record(released)])
        self.assertEqual(len(self.told(member)), 1)

    def test_deny_tells_the_requester_the_reason_and_note(self):
        member = create_user("member")
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(
                200,
                self.staff_record(
                    "denied",
                    deny_reason="contains_data",
                    deny_note="Remove the embedded table.",
                    review_note="seen rows of data",
                ),
            ),
        ):
            self.post(
                "export_review_deny",
                {
                    "deny_reason": "contains_data",
                    "note": "seen rows of data",
                    "requester_note": "Remove the embedded table.",
                },
            )
        (message,) = self.told(member)
        self.assertIn("was not released: the file contains data.", message)
        self.assertIn('Reviewer\'s note: "Remove the embedded table."', message)
        self.assertNotIn("seen rows of data", message)

    def test_a_requester_not_found_is_told_by_their_own_pages(self):
        # No portal user has the record's identity.
        with patch(
            "environment.api.release_export",
            return_value=api_answer(200, self.staff_record("released")),
        ):
            response = self.post("export_review_release")
        self.assertTrue(any(text.startswith("Released.") for text in shown(response)))
        # More than one has it, case aside.
        member = create_user("member")
        other = create_user("other")
        CloudIdentity.objects.filter(user=other).update(
            email="Member@cloud.example.com"
        )
        # The answer does not name the requester, or is not a decision.
        for answer in (
            self.staff_record("released"),
            self.staff_record("released", user_email=None),
            self.staff_record("pending_release"),
        ):
            with patch(
                "environment.api.release_export", return_value=api_answer(200, answer)
            ):
                response = self.post("export_review_release")
            self.assertTrue(
                any(text.startswith("Released.") for text in shown(response))
            )
        # A review the API refused tells nobody.
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(409, {"error": "not_pending", "state": "denied"}),
        ):
            self.post("export_review_deny", {"deny_reason": "policy"})
        self.assertEqual(Notification.objects.count(), 0)
        self.assertEqual(ExportRequestNotice.objects.count(), 0)
        # The requester's own pages still tell them.
        export_requests.notify_decisions(
            member, [export_requests._record(self.staff_record("released"))]
        )
        self.assertEqual(len(self.told(member)), 1)

    def test_a_notification_that_fails_does_not_fail_the_review(self):
        member = create_user("member")
        with patch(
            "environment.api.release_export",
            return_value=api_answer(200, self.staff_record("released")),
        ), patch(
            "environment.export_requests._notify", side_effect=RuntimeError("down")
        ), self.assertLogs(
            "environment.export_requests", level="WARNING"
        ) as logs:
            response = self.post("export_review_release")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(any(text.startswith("Released.") for text in shown(response)))
        self.assertEqual([entry.levelname for entry in logs.records], ["WARNING"])
        self.assertNotIn(member.cloud_identity.email, "\n".join(logs.output).lower())
        self.assertEqual(self.told(member), [])

    def emailed(self):
        """The one e-mail sent: its subject and its body on one line."""
        (message,) = mail.outbox
        return message, " ".join(message.body.split())

    def requests_page(self):
        return (
            f"https://{Site.objects.get_current().domain}"
            f"{reverse('shared_bucket_export_requests')}"
        )

    def test_release_emails_the_requester_once(self):
        member = create_user("member")
        released = self.staff_record(
            "released", link_window_ends_at="2026-12-15T10:00:00Z"
        )
        with patch(
            "environment.api.release_export", return_value=api_answer(200, released)
        ):
            self.post("export_review_release")
            # A repeated review sends no second e-mail.
            self.post("export_review_release")
        message, body = self.emailed()
        # The portal account's address, not the cloud identity's.
        self.assertEqual(message.to, ["member@example.com"])
        self.assertEqual(message.from_email, settings.DEFAULT_FROM_EMAIL)
        self.assertEqual(
            message.subject,
            f"{settings.SITE_NAME} Download Request Released: model.pt",
        )
        self.assertIn('Your download request for "model.pt" was released.', body)
        self.assertIn("The download link must be obtained by 15 December 2026.", body)
        self.assertIn(self.requests_page(), body)
        # The only address in it is the page of their requests: no link to
        # the file or to storage.
        self.assertEqual(body.count("://"), 1)
        self.assertNotIn("bucket-own", body)
        self.assertNotIn("member@cloud.example.com", body)
        # Their own pages tell them nothing more, in the portal or by e-mail.
        export_requests.notify_decisions(member, [export_requests._record(released)])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(self.told(member)), 1)

    def test_deny_emails_the_reason_and_the_note_to_the_requester(self):
        create_user("member")
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(
                200,
                self.staff_record(
                    "denied",
                    deny_reason="contains_data",
                    deny_note="Remove the embedded table.",
                    review_note="seen rows of data",
                    link_window_ends_at="2026-12-15T10:00:00Z",
                ),
            ),
        ):
            self.post(
                "export_review_deny",
                {
                    "deny_reason": "contains_data",
                    "note": "seen rows of data",
                    "requester_note": "Remove the embedded table.",
                },
            )
        message, body = self.emailed()
        self.assertEqual(message.to, ["member@example.com"])
        self.assertEqual(
            message.subject,
            f"{settings.SITE_NAME} Download Request Not Released: model.pt",
        )
        self.assertIn(
            'Your download request for "model.pt" was not released: the file '
            'contains data. Reviewer\'s note: "Remove the embedded table."',
            body,
        )
        self.assertNotIn("seen rows of data", body)
        self.assertNotIn("must be obtained by", body)
        self.assertIn(self.requests_page(), body)
        self.assertEqual(body.count("://"), 1)

    def test_no_email_without_a_requester_to_send_it_to(self):
        released = self.staff_record("released")
        # No portal user has the record's identity.
        with patch(
            "environment.api.release_export", return_value=api_answer(200, released)
        ):
            self.post("export_review_release")
        # The requester was told by their own pages before the review answered.
        member = create_user("member")
        export_requests.notify_decisions(member, [export_requests._record(released)])
        self.assertEqual(len(self.told(member)), 1)
        with patch(
            "environment.api.release_export", return_value=api_answer(200, released)
        ):
            self.post("export_review_release")
        # More than one portal user has the identity, case aside.
        other = create_user("other")
        CloudIdentity.objects.filter(user=other).update(
            email="Member@cloud.example.com"
        )
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(200, self.staff_record("denied")),
        ):
            self.post("export_review_deny", {"deny_reason": "policy"})
        # A review the API refused.
        CloudIdentity.objects.filter(user=other).delete()
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(409, {"error": "not_pending", "state": "denied"}),
        ):
            self.post("export_review_deny", {"deny_reason": "policy"})
        self.assertEqual(mail.outbox, [])
        # An account without an address is told in the portal only.
        type(member).objects.filter(pk=member.pk).update(email="")
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(200, self.staff_record("denied")),
        ):
            self.post("export_review_deny", {"deny_reason": "policy"})
        self.assertEqual(len(self.told(member)), 2)
        self.assertEqual(mail.outbox, [])

    @override_settings(
        EMAIL_BACKEND="environment.tests.test_export_release_hold.RefusingEmailBackend"
    )
    def test_an_email_that_fails_does_not_fail_the_review(self):
        member = create_user("member")
        with patch(
            "environment.api.release_export",
            return_value=api_answer(200, self.staff_record("released")),
        ), self.assertLogs("environment.export_requests", level="WARNING") as logs:
            response = self.post("export_review_release")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(any(text.startswith("Released.") for text in shown(response)))
        # The requester is still told in the portal.
        (message,) = self.told(member)
        self.assertIn('Your download request for "model.pt" was released.', message)
        self.assertEqual(
            logs.output,
            [
                "WARNING:environment.export_requests:Export decision e-mail not "
                "sent: SMTPRecipientsRefused"
            ],
        )

    def test_the_email_is_sent_when_the_notification_fails(self):
        create_user("member")
        with patch(
            "environment.api.release_export",
            return_value=api_answer(200, self.staff_record("released")),
        ), patch(
            "environment.export_requests._notify", side_effect=RuntimeError("down")
        ), self.assertLogs(
            "environment.export_requests", level="WARNING"
        ):
            response = self.post("export_review_release")
        self.assertTrue(any(text.startswith("Released.") for text in shown(response)))
        message, _ = self.emailed()
        self.assertEqual(message.to, ["member@example.com"])

    def test_a_file_name_cannot_add_a_header_to_the_email(self):
        create_user("member")
        crafted = "model.pt\r\nBcc: other@example.org\n\nGet it at\x00\u2028here"
        with patch(
            "environment.api.release_export",
            return_value=api_answer(
                200, self.staff_record("released", filename=crafted)
            ),
        ):
            self.post("export_review_release")
        message, _ = self.emailed()
        self.assertEqual(
            message.subject,
            f"{settings.SITE_NAME} Download Request Released: model.pt Bcc: "
            "other@example.org Get it at here",
        )
        sent = message.message()
        self.assertIsNone(sent["Bcc"])
        self.assertEqual(sent["To"], "member@example.com")
        self.assertEqual(message.recipients(), ["member@example.com"])
        self.assertNotIn("\nBcc:", message.body)
        # A long name is cut short in the subject.
        mail.outbox.clear()
        with patch(
            "environment.api.release_export",
            return_value=api_answer(
                200,
                self.staff_record(
                    "released", export_id=OTHER_EXPORT_ID, filename="m" * 400
                ),
            ),
        ):
            self.post("export_review_release")
        message, _ = self.emailed()
        self.assertTrue(message.subject.endswith(": " + "m" * 100))

    def test_inspect(self):
        with patch(
            "environment.api.inspect_export",
            return_value=api_answer(
                200, {"signed_url": "https://storage.example/audit", "expires_in": 300}
            ),
        ) as api:
            response = self.post("export_review_inspect")
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        content = response.content.decode()
        self.assertIn('href="https://storage.example/audit"', content)
        self.assertIn("5 minutes from when it was issued", content)
        self.assertEqual(api.call_args.kwargs, {"staff_email": self.staff_email})
        with patch(
            "environment.api.inspect_export",
            return_value=api_answer(403, {"error": "not_staff"}),
        ):
            response = self.post("export_review_inspect")
        self.assertTrue(
            any("not on the workbench API" in text for text in shown(response))
        )

    def detail_with(self, check_summary, **extra):
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(
                200, self.staff_record(check_summary=check_summary, **extra)
            ),
        ):
            return self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            ).content.decode()

    def test_a_partly_checked_file_is_shown_first(self):
        content = self.detail_with(
            {
                "text_bytes": 10,
                "text_budget": 81920,
                "fully_checked": False,
                "payload_bytes": 100 * 1024**3,
                "payload_checked_bytes": 4 * 1024**2,
                "unchecked": [
                    "numeric payload read in part: 4194304 of 107374182400 bytes",
                    "zip CRC of the tensor data members",
                    "<b>crafted</b>",
                ],
            }
        )
        self.assertIn("Only partly checked automatically", content)
        self.assertIn("Numeric payload read: 4 MB of 100 GB (under 0.01%).", content)
        self.assertIn("<li>zip CRC of the tensor data members</li>", content)
        self.assertIn("&lt;b&gt;crafted&lt;/b&gt;", content)
        self.assertLess(
            content.index('id="export-review-partial"'),
            content.index('id="export-review-record"'),
        )

    def test_fully_checked_and_not_reported(self):
        content = self.detail_with({"fully_checked": True, "unchecked": []})
        self.assertIn('id="export-review-full"', content)
        self.assertNotIn('id="export-review-partial"', content)
        content = self.detail_with({"text_bytes": 10})
        self.assertIn('id="export-review-coverage-unknown"', content)
        # Parts not read mean partly checked, whatever the flag says.
        content = self.detail_with({"fully_checked": True, "unchecked": ["x"]})
        self.assertIn('id="export-review-partial"', content)

    def test_queue_marks_partly_checked_files(self):
        records = [
            self.staff_record(check_summary={"fully_checked": False}),
            self.staff_record(
                check_summary={"fully_checked": True},
                export_id=OTHER_EXPORT_ID,
            ),
        ]
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(200, {"exports": records}),
        ):
            content = self.client.get(reverse("export_review_queue")).content.decode()
        self.assertEqual(content.count("Partly checked"), 1)
        self.assertEqual(content.count("Checked in full"), 1)
        # The figures behind the badge are on the request page.
        self.assertIn(
            "Requester history (30 days)",
            self.detail_with({"fully_checked": True}),
        )

    def test_action_log_in_words(self):
        content = self.detail_with(
            {"fully_checked": True},
            actions=[
                {"action": "link", "actor": "member@cloud.example.com", "at": None},
                {"action": "delete_copy", "actor": None, "at": None},
                {"action": "expire_hold", "actor": None, "at": None},
                {"action": "expire_link_window", "actor": None, "at": None},
                {"action": "requeue_copy", "actor": None, "at": None},
                {"action": "copy_failed", "actor": None, "at": None},
                {"action": "delete_copy_refused", "actor": None, "at": None},
                {"action": "<b>new</b>", "actor": None, "at": None},
            ],
        )
        for label in (
            "Download link issued to the requester",
            "Review copy deleted",
            "Expired without review",
            "Link window ended",
            "Review copy queued again",
            "Review copy failed",
            "Review copy deletion refused by storage",
            "&lt;b&gt;new&lt;/b&gt;",
        ):
            self.assertIn(label, content)

    def test_queue_pages(self):
        answer = api_answer(
            200,
            {
                "exports": [self.staff_record()],
                "total": 120,
                "next_cursor": "c&1<",
            },
        )
        with patch("environment.api.list_export_reviews", return_value=answer) as api:
            content = self.client.get(reverse("export_review_queue")).content.decode()
            self.assertIn(
                "120 requests in this state; showing 1 on this page.", content
            )
            self.assertIn("state=pending_release&amp;cursor=c%261%3C", content)
            self.assertNotIn("First page", content)
            content = self.client.get(
                reverse("export_review_queue"), {"state": "released", "cursor": "abc"}
            ).content.decode()
            self.assertEqual(api.call_args.kwargs["cursor"], "abc")
            self.assertEqual(api.call_args.kwargs["state"], "released")
            self.assertIn("First page", content)
            self.client.get(reverse("export_review_queue"), {"cursor": "x" * 600})
            self.assertIsNone(api.call_args.kwargs["cursor"])

    def test_two_notes_on_deny(self):
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(200, self.staff_record()),
        ):
            content = self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            ).content.decode()
        self.assertIn("Note to the requester (shown to them, optional)", content)
        self.assertIn("Internal note (staff only, optional)", content)
        with patch(
            "environment.api.deny_export",
            return_value=api_answer(200, self.staff_record("denied")),
        ) as api:
            self.post(
                "export_review_deny",
                {
                    "deny_reason": "contains_data",
                    "note": "seen rows of patient data",
                    "requester_note": "Remove the embedded table.",
                },
            )
        self.assertEqual(api.call_args.kwargs["note"], "seen rows of patient data")
        self.assertEqual(
            api.call_args.kwargs["requester_note"], "Remove the embedded table."
        )
        content = self.detail_with(
            {"fully_checked": True},
            state="denied",
            deny_reason="contains_data",
            deny_note="Remove the <b>table</b>.",
            review_note="internal <i>only</i>",
        )
        self.assertIn("Note to the requester", content)
        self.assertIn("Remove the &lt;b&gt;table&lt;/b&gt;.", content)
        self.assertIn("Internal note", content)
        self.assertIn("internal &lt;i&gt;only&lt;/i&gt;", content)

    def test_inspection_only_while_waiting_or_released(self):
        self.assertIn(
            'id="export-inspect-form"', self.detail_with({}, state="pending_release")
        )
        self.assertIn(
            'id="export-inspect-form"', self.detail_with({}, state="released")
        )
        self.assertNotIn(
            'id="export-inspect-form"', self.detail_with({}, state="denied")
        )
        for answer, expected in (
            (
                api_answer(409, {"error": "not_inspectable", "state": "expired"}),
                "The copy can be inspected only while the request is waiting for "
                "release or released. This request is expired.",
            ),
            (
                api_answer(410, {"error": "copy_deleted"}),
                "The review copy of this file no longer exists.",
            ),
        ):
            with patch("environment.api.inspect_export", return_value=answer):
                response = self.post("export_review_inspect")
            self.assertRedirects(
                response,
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID}),
                fetch_redirect_response=False,
            )
            self.assertIn(expected, shown(response))

    def test_unchecked_parts_worded_from_their_codes(self):
        content = self.detail_with(
            {
                "fully_checked": False,
                "unchecked": [
                    {
                        "code": "payload_partly_read",
                        "text": "numeric payload read in part",
                    },
                    {"code": "zip_crc_tensor_members", "text": "zip CRC"},
                    {"code": "zip_crc_weights_member", "text": "zip CRC"},
                    {"code": "a_new_code", "text": "A <i>new</i> part"},
                    {"code": "no_text_either"},
                ],
            }
        )
        for text in (
            "<li>The numeric payload was read in part only</li>",
            "<li>The zip checksums (CRC) of the tensor data members were not verified</li>",
            "<li>The zip checksum (CRC) of the weights member was not verified</li>",
            "<li>A &lt;i&gt;new&lt;/i&gt; part</li>",
        ):
            self.assertIn(text, content)
        self.assertNotIn("no_text_either", content)

    def test_queue_shows_how_long_each_has_waited(self):
        answer = api_answer(
            200,
            {
                "exports": [self.staff_record(state_changed_at="2026-12-08T11:30:00Z")],
                "total": 1,
                "next_cursor": None,
            },
        )
        with patch("environment.api.list_export_reviews", return_value=answer):
            content = self.client.get(reverse("export_review_queue")).content.decode()
        self.assertIn("Waiting since", content)
        from django.utils.dateformat import format as date_format
        from django.utils.dateparse import parse_datetime
        from django.utils.timezone import localtime

        self.assertIn(
            date_format(
                localtime(parse_datetime("2026-12-08T11:30:00Z")), "j M Y, H:i"
            ),
            content,
        )
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(404, {"error": "not_found"}),
        ):
            content = self.client.get(
                reverse("export_review_queue"), {"cursor": "stale"}
            ).content.decode()
        self.assertIn("That page of the queue no longer exists.", content)
        self.assertIn("First page", content)

    def test_reviewer_identity_refusals_are_worded(self):
        for answer, expected in (
            (
                api_answer(400, {"error": "staff_email_required"}),
                "The portal did not send your reviewer identity.",
            ),
            (
                api_answer(400, {"detail": [{"loc": ["staff_email"]}]}),
                "the reviewer identity must be a full email address",
            ),
        ):
            with patch("environment.api.list_export_reviews", return_value=answer):
                content = self.client.get(
                    reverse("export_review_queue")
                ).content.decode()
            self.assertIn(expected, content)
            with patch("environment.api.get_export_review", return_value=answer):
                content = self.client.get(
                    reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
                ).content.decode()
            self.assertIn(expected, content)

    def test_note_limits_are_shown(self):
        content = self.detail_with({"fully_checked": True})
        self.assertEqual(content.count("Up to 1,000 characters."), 3)
        self.assertEqual(content.count('maxlength="1000"'), 3)
        with patch("environment.api.deny_export") as api:
            response = self.post(
                "export_review_deny",
                {"deny_reason": "other", "requester_note": "x" * 1001},
            )
        api.assert_not_called()

    def test_new_action_names_in_words(self):
        content = self.detail_with(
            {"fully_checked": True},
            actions=[
                {"action": "copy_unattached", "actor": None, "at": None},
                {"action": "check_not_finished", "actor": None, "at": None},
            ],
        )
        self.assertIn(
            "Review copy finished after the request had moved on (kept)", content
        )
        self.assertIn("Check did not finish; request refused", content)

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


class CheckingAnswersTestCase(TestCase):
    """While exports are held, the API answers 202 export_checking and copies
    the file for review in the background."""

    def setUp(self):
        self.user = create_user("member")
        cache.set(
            EXPORT_SETTINGS_CACHE_KEY,
            ExportSettings(
                enabled=True,
                allowed_extensions=[".pt"],
                max_bytes=100 * 1024**3,
                link_expiry_seconds=14400,
                release_mode="hold_all",
            ),
            60,
        )
        self.addCleanup(cache.delete, EXPORT_SETTINGS_CACHE_KEY)

    def export(self, status_code, body):
        with patch(
            "environment.api.export_shared_bucket_file",
            return_value=api_answer(status_code, body),
        ):
            return request_shared_bucket_export("bucket", "runs/model.pt", self.user)

    def checking(self, export_id=EXPORT_ID):
        return self.export(
            202,
            {
                "state": "checking",
                "code": "export_checking",
                "export_id": export_id,
                "filename": "model.pt",
                "size": 5,
                "format": "pytorch",
            },
        )

    def test_being_checked_and_copied(self):
        result = self.checking()
        self.assertIsInstance(result, ExportHeld)
        payload, status = export_result_payload(result)
        self.assertEqual(status, 202)
        self.assertEqual(payload["state"], "checking")
        self.assertNotIn("signed_url", payload)
        self.assertIn("a copy is being made for review", payload["message"])
        self.assertEqual(
            payload["status_url"],
            reverse("shared_bucket_export_status", kwargs={"export_id": EXPORT_ID}),
        )
        self.checking()
        self.assertEqual(
            ExportRequestNotice.objects.filter(
                user=self.user, export_id=EXPORT_ID, state="checking"
            ).count(),
            1,
        )

    def test_repeat_while_held(self):
        result = self.export(
            202,
            {"state": "pending_release", "code": "export_held", "export_id": EXPORT_ID},
        )
        payload, status = export_result_payload(result)
        self.assertEqual((status, payload["state"]), (202, "pending_release"))
        self.assertIn("status_url", payload)

    def test_an_answer_without_a_valid_id_is_not_followed(self):
        result = self.checking(export_id="../other")
        self.assertNotIsInstance(result, ExportHeld)
        self.assertEqual(result.code, "export_unavailable")


class ExportSettingsHelpTestCase(TestCase):
    def help_for(self, **values):
        cache.set(
            EXPORT_SETTINGS_CACHE_KEY,
            ExportSettings(
                **dict({"enabled": True, "allowed_extensions": [".pt"]}, **values)
            ),
            60,
        )
        self.addCleanup(cache.delete, EXPORT_SETTINGS_CACHE_KEY)
        return render_to_string(
            "environment/_shared_bucket_download_help.html", export_help_context()
        )

    def test_settings_route_values(self):
        parsed = _parse_export_settings(
            {
                "enabled": True,
                "allowed_extensions": [".pt"],
                "max_bytes": 100 * 1024**3,
                "link_expiry_seconds": 14400,
                "release_mode": "hold_all",
            }
        )
        self.assertEqual(
            (parsed.release_mode, parsed.link_expiry_seconds), ("hold_all", 14400)
        )
        parsed = _parse_export_settings(
            {"allowed_extensions": [], "max_bytes": 1, "release_mode": "other"}
        )
        self.assertIsNone(parsed.release_mode)

    def test_settings_that_did_not_load_turn_download_off(self):
        parsed = _parse_export_settings(
            {
                "enabled": False,
                "allowed_extensions": [],
                "max_bytes": 0,
                "link_expiry_seconds": 0,
                "release_mode": None,
            }
        )
        self.assertFalse(parsed.enabled)
        self.assertIsNone(parsed.link_expiry_seconds)
        self.assertIsNone(parsed.release_mode)
        text = self.help_for(max_bytes=0, link_expiry_seconds=None, enabled=False)
        self.assertIn("not available right now", text)

    def test_help_while_held(self):
        text = self.help_for(
            max_bytes=100 * 1024**3,
            link_expiry_seconds=14400,
            release_mode="hold_all",
        )
        self.assertIn("Up to 100 GB per file.", text)
        self.assertIn("waits for a staff member to release it", text)
        self.assertIn("the link is valid for 4 hours", text)

    def test_help_when_links_are_issued_at_once(self):
        text = self.help_for(
            max_bytes=5 * 1024**3, link_expiry_seconds=300, release_mode="auto"
        )
        self.assertIn("Up to 5 GB per file.", text)
        self.assertNotIn("waits for a staff member", text)
        self.assertIn("The download link is valid for 5 minutes.", text)

    def test_an_api_that_accepts_every_file_type(self):
        parsed = _parse_export_settings(
            {
                "enabled": True,
                "allowed_extensions": [".pt", ".rds"],
                "checked_extensions": [".pt", ".rds"],
                "every_type_accepted": True,
                "max_bytes": 100 * 1024**3,
                "link_expiry_seconds": 14400,
                "release_mode": "hold_all",
            }
        )
        self.assertTrue(parsed.every_type_accepted)
        self.assertEqual(parsed.checked_extensions, [".pt", ".rds"])

    def test_an_api_that_does_not_report_the_new_fields(self):
        """The fields are additive: without them the portal behaves as it did
        before they existed."""
        parsed = _parse_export_settings(
            {
                "enabled": True,
                "allowed_extensions": [".pt", ".rds"],
                "max_bytes": 5 * 1024**3,
                "release_mode": "hold_all",
            }
        )
        self.assertFalse(parsed.every_type_accepted)
        # Every type it accepts is one it checks.
        self.assertEqual(parsed.checked_extensions, parsed.allowed_extensions)

    @override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    )
    def test_settings_that_cannot_be_read_turn_download_off(self):
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)
        self.addCleanup(cache.delete, EXPORT_SETTINGS_CACHE_KEY)
        with patch("environment.api.get_export_settings", side_effect=OSError):
            context = export_help_context()
        self.assertFalse(context["export_enabled"])
        self.assertFalse(context["export_every_type"])

    def test_help_for_every_file_type(self):
        text = self.help_for(
            max_bytes=100 * 1024**3,
            link_expiry_seconds=14400,
            release_mode="hold_all",
            checked_extensions=[".pt"],
            every_type_accepted=True,
        )
        self.assertIn("Any file type, up to 100 GB per file.", text)
        self.assertNotIn("Accepted formats", text)
        self.assertIn("there is no automatic check", text)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ExportStatusRouteTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)
        self.url = reverse(
            "shared_bucket_export_status", kwargs={"export_id": EXPORT_ID}
        )

    def status(self, answer):
        with patch("environment.api.get_export_request", return_value=answer) as api:
            response = self.client.get(self.url)
        return response, api

    def test_being_checked(self):
        response, api = self.status(api_answer(200, record("checking")))
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        data = response.json()
        self.assertEqual((data["state"], data["done"]), ("checking", False))
        self.assertIn("a copy is being made for review", data["message"])
        self.assertEqual(str(api.call_args.args[0]), EXPORT_ID)
        self.assertEqual(
            api.call_args.kwargs, {"user_email": "member@cloud.example.com"}
        )

    def test_held_after_the_copy(self):
        data = self.status(api_answer(200, record("pending_release")))[0].json()
        self.assertTrue(data["done"])
        self.assertIn("waiting for a staff member to release it", data["message"])
        self.assertIn("22 December 2026", data["message"])

    def test_refused_after_the_checks(self):
        for body, expected in (
            (
                record("refused", error="not_found"),
                "The file changed or was removed before it could be checked and copied.",
            ),
            (
                record("refused", error="export_unavailable"),
                "The file could not be checked or copied for review.",
            ),
        ):
            data = self.status(api_answer(200, body))[0].json()
            self.assertTrue(data["done"])
            self.assertTrue(data["message"].startswith(expected), data["message"])
        # The refusal code is all the record carries, so the R help and the
        # wording are chosen from it.
        data = self.status(
            api_answer(
                200, record("refused", error="content_refused", object_name="fit.rds")
            )
        )[0].json()
        self.assertEqual(data["guidance"], "r_training_data")
        self.assertEqual(data["state_label"], "Refused by the checks")
        self.assertIn("looks like data rather than a trained model", data["message"])
        data = self.status(
            api_answer(
                200, record("refused", error="content_refused", object_name="fit.pkl")
            )
        )[0].json()
        self.assertNotIn("guidance", data)

    def test_not_found_stops_and_unavailable_does_not(self):
        response = self.status(api_answer(404, {"error": "not_found"}))[0]
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.json()["done"])
        response = self.status(api_answer(503, {"error": "export_unavailable"}))[0]
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["done"])

    def test_get_only(self):
        self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_requests_page_follows_requests_being_checked(self):
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(
                200,
                {
                    "exports": [
                        record("checking"),
                        record("pending_release", export_id=OTHER_EXPORT_ID),
                    ]
                },
            ),
        ):
            content = self.client.get(
                reverse("shared_bucket_export_requests")
            ).content.decode()
        self.assertEqual(content.count("data-export-status-url="), 1)
        self.assertIn(f'data-export-status-url="{self.url}"', content)
        self.assertIn("environment/js/export_status.js", content)
        self.assertIn("environment/js/export_requests_page.js", content)
        self.assertIn("a copy is being made for review", content)
        main = content.split("<main>", 1)[1].split("</main>", 1)[0]
        self.assertNotIn("<script", main)


class CopyFailureNotificationTestCase(TestCase):
    def test_refusal_told_only_after_being_checked(self):
        user = create_user("member")
        ExportRequestNotice.objects.create(
            user=user, export_id=EXPORT_ID, state="checking"
        )
        export_requests.notify_decisions(
            user,
            [
                export_requests._record(record("refused", error="export_unavailable")),
                export_requests._record(
                    record(
                        "refused", error="content_refused", export_id=OTHER_EXPORT_ID
                    )
                ),
            ],
        )
        (message,) = Notification.objects.filter(recipient=user).values_list(
            "message", flat=True
        )
        self.assertIn(
            'Your download request for "model.pt" could not be completed', message
        )
        self.assertIn("could not be checked or copied for review", message)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class RequesterOutcomesTestCase(TestCase):
    """What the requester sees at each end of a request (v1.4.1)."""

    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)
        cache.clear()

    def page(self, records):
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(200, {"exports": records}),
        ):
            return self.client.get(
                reverse("shared_bucket_export_requests")
            ).content.decode()

    def test_outcomes_in_plain_words(self):
        content = self.page(
            [
                record(
                    "released",
                    reviewed_at="2026-12-09T10:00:00Z",
                    link_window_ends_at="2026-12-23T10:00:00Z",
                ),
                record(
                    "denied",
                    export_id=OTHER_EXPORT_ID,
                    deny_reason="excessive_text",
                    deny_note="Strip the <b>tokenizer</b> dump.",
                    reviewed_at="2026-12-09T10:00:00Z",
                ),
                record(
                    "expired",
                    export_id="11111111-1111-4111-8111-111111111111",
                    reviewed_at="2026-12-09T10:00:00Z",
                ),
                record("expired", export_id="22222222-2222-4222-8222-222222222222"),
                record(
                    "refused",
                    export_id="33333333-3333-4333-8333-333333333333",
                    error="copy_not_completed",
                ),
            ]
        )
        self.assertIn("Get the link by 23 Dec 2026", content)
        self.assertIn(
            "Reviewer's note: Strip the &lt;b&gt;tokenizer&lt;/b&gt; dump.",
            content,
        )
        self.assertIn(
            "The time to get download links for this released file has ended.", content
        )
        self.assertIn("No staff member reviewed the request in time", content)
        self.assertIn("The copy for review did not finish in time.", content)

    def test_link_answers(self):
        for answer, expected in (
            (
                api_answer(410, {"error": "copy_deleted"}),
                "The platform&#x27;s copy of this file no longer exists.",
            ),
            (
                api_answer(409, {"error": "export_not_released", "state": "expired"}),
                "This request has expired, so no download link can be issued.",
            ),
        ):
            with patch("environment.api.get_export_request_link", return_value=answer):
                response = self.client.post(
                    reverse(
                        "shared_bucket_export_link", kwargs={"export_id": EXPORT_ID}
                    ),
                    follow=False,
                )
            messages_text = " ".join(
                str(message) for message in get_messages(response.wsgi_request)
            )
            self.assertIn(expected.replace("&#x27;", "'"), messages_text)

    def test_released_status_names_the_window(self):
        with patch(
            "environment.api.get_export_request",
            return_value=api_answer(
                200, record("released", link_window_ends_at="2026-12-23T10:00:00Z")
            ),
        ):
            data = self.client.get(
                reverse("shared_bucket_export_status", kwargs={"export_id": EXPORT_ID})
            ).json()
        self.assertEqual(
            data["message"],
            "Released. Get the download link from your download requests by "
            "23 December 2026.",
        )

    def test_denial_notice_carries_the_note(self):
        export_requests.notify_decisions(
            self.user,
            [
                export_requests._record(
                    record("denied", deny_reason="policy", deny_note="See the DUA.")
                )
            ],
        )
        (message,) = Notification.objects.filter(recipient=self.user).values_list(
            "message", flat=True
        )
        self.assertIn('Reviewer\'s note: "See the DUA."', message)

    def test_expired_reason_decides_the_explanation(self):
        content = self.page(
            [
                record("expired", expired_reason="link_window"),
                record(
                    "expired",
                    export_id=OTHER_EXPORT_ID,
                    expired_reason="unreviewed",
                    reviewed_at="2026-12-09T10:00:00Z",
                ),
            ]
        )
        self.assertEqual(
            content.count("The time to get download links for this released file"), 1
        )
        self.assertEqual(
            content.count("No staff member reviewed the request in time"), 1
        )

    def test_a_check_that_did_not_finish_ends_the_follow_up(self):
        ExportRequestNotice.objects.create(
            user=self.user, export_id=EXPORT_ID, state="checking"
        )
        answer = api_answer(200, record("refused", error="check_did_not_finish"))
        with patch("environment.api.get_export_request", return_value=answer):
            data = self.client.get(
                reverse("shared_bucket_export_status", kwargs={"export_id": EXPORT_ID})
            ).json()
        self.assertEqual((data["state"], data["done"]), ("refused", True))
        self.assertEqual(
            data["message"],
            "The check of this file did not finish. Request the download again.",
        )
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(
                200, {"exports": [record("refused", error="check_did_not_finish")]}
            ),
        ):
            export_requests.notify_decisions(self.user)
        (message,) = Notification.objects.filter(recipient=self.user).values_list(
            "message", flat=True
        )
        self.assertIn("The check of this file did not finish.", message)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class RefusalCausesTestCase(TestCase):
    """A refusal is named by its cause: a refused file, a limit, a check that
    could not run, or the service being unavailable."""

    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)
        cache.clear()

    def refused(self, error, number, **extra):
        return record(
            "refused",
            error=error,
            export_id=f"{number:08d}-0000-4000-8000-000000000000",
            **extra,
        )

    def test_labels_follow_the_error(self):
        cases = {
            "content_refused": "Refused by the checks",
            "format_not_allowed": "Refused by the checks",
            "signature_mismatch": "Refused by the checks",
            "too_large": "Refused: file too large",
            "not_found": "File changed or removed",
            "not_authorized": "No access to the bucket",
            "too_many_pending": "Not accepted: you already have the most requests waiting",
            "quota_exceeded": "Not accepted: download limit reached",
            "not_checkable": "Could not be checked",
            # Stored on the record in place of the not_checkable the requester
            # was answered with, so it only ever arrives this way.
            "validator_failed": "Could not be checked",
            "check_did_not_finish": "Could not be checked",
            "export_unavailable": "Not available right now",
            "copy_not_completed": "Copy for review did not finish",
            "something_new": "Not completed",
        }
        for error, label in cases.items():
            described = export_requests.describe(
                export_requests._record(self.refused(error, 1))
            )
            self.assertEqual(described["state_label"], label, error)
        message = export_requests.status_message(
            export_requests._record(self.refused("something_new", 1))
        )
        self.assertEqual(message, "The request was not completed.")
        message = export_requests.status_message(
            export_requests._record(self.refused("validator_failed", 1))
        )
        self.assertIn("could not be checked for export", message)

    def test_a_record_cannot_carry_what_the_api_does_not_send(self):
        # The check's finding reaches the portal on the answer to the request,
        # never on a record, so neither the fixture nor a record has it.
        with self.assertRaises(AssertionError):
            self.refused("content_refused", 1, reason="keeps_training_data")
        built = export_requests._record(
            dict(self.refused("content_refused", 1), reason="keeps_training_data")
        )
        self.assertFalse(hasattr(built, "reason"))

    def test_limit_refusals_are_counted_not_listed(self):
        records = [self.refused("too_many_pending", n) for n in range(1, 36)] + [
            self.refused("content_refused", 40),
            record("pending_release"),
        ]
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(200, {"exports": records}),
        ):
            content = self.client.get(
                reverse("shared_bucket_export_requests")
            ).content.decode()
            everything = self.client.get(
                reverse("shared_bucket_export_requests"), {"show": "all"}
            ).content.decode()
        self.assertIn(
            "35 requests that were not accepted because of a limit (for example, "
            "too many requests already waiting) are not listed.",
            content,
        )
        self.assertIn("?show=all", content)
        self.assertNotIn(
            "Not accepted: you already have the most requests waiting", content
        )
        self.assertEqual(content.count("Refused by the checks"), 1)
        self.assertIn("Waiting for release by staff", content)
        self.assertEqual(
            everything.count(
                "Not accepted: you already have the most requests waiting"
            ),
            35,
        )
        self.assertIn("Hide them", everything)

    def test_only_limit_refusals(self):
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(
                200, {"exports": [self.refused("too_many_pending", 1)]}
            ),
        ):
            content = self.client.get(
                reverse("shared_bucket_export_requests")
            ).content.decode()
        self.assertIn("1 request that was not accepted because of a limit", content)
        self.assertIn("You have no other download requests.", content)

    def test_a_limit_is_a_notice_in_the_file_manager(self):
        for code, notice in (
            ("too_many_pending", True),
            ("quota_exceeded", True),
            ("content_refused", None),
        ):
            with patch(
                "environment.api.export_shared_bucket_file",
                return_value=api_answer(
                    429 if notice else 422,
                    {"error": code, "message": "x", "export_id": EXPORT_ID},
                ),
            ):
                response = self.client.post(
                    reverse("export_shared_bucket_file", args=["bucket"]),
                    {"full_path": "model.pt", "generation": "3"},
                )
            self.assertEqual(response.json().get("notice"), notice, code)

    def test_staff_see_the_cause(self):
        staff = create_user("reviewer")
        staff.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="environment",
                codename="review_model_exports",
            )
        )
        self.client.force_login(staff)
        records = [
            dict(
                self.refused("too_many_pending", 1),
                user_email="member@cloud.example.com",
            ),
            dict(
                self.refused("content_refused", 2),
                user_email="member@cloud.example.com",
            ),
        ]
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(
                200, {"exports": records, "total": 2, "next_cursor": None}
            ),
        ):
            content = self.client.get(
                reverse("export_review_queue"), {"state": "refused"}
            ).content.decode()
        self.assertIn(
            "Not accepted: you already have the most requests waiting", content
        )
        self.assertEqual(content.count("Refused by the checks"), 1)
        self.assertIn("Refused or not accepted", content)
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(200, records[0]),
        ):
            content = self.client.get(
                reverse(
                    "export_review_detail",
                    kwargs={"export_id": records[0]["export_id"]},
                )
            ).content.decode()
        self.assertIn(
            "Not accepted: you already have the most requests waiting", content
        )


# The content check's findings: the API's closed list, with the portal's own
# short label for the queue and its sentence for the request page.
FINDINGS = {
    "passed": ("Nothing unusual", "The checks found nothing unusual in the file."),
    "type_mismatch": (
        "Content does not match the type",
        "The file&#x27;s content does not match its type.",
    ),
    "looks_like_data": (
        "Looks like data",
        "The file looks like data rather than a trained model.",
    ),
    "keeps_training_data": (
        "Carries a data table",
        "The file carries a data table beside the model.",
    ),
    "too_much_text": (
        "More text than usual",
        "The file carries more text than a model file of this type usually does.",
    ),
    "rows_of_text": (
        "Rows of values in the text",
        "The file&#x27;s text holds rows of values.",
    ),
    "text_in_weights": (
        "Text in the numeric data",
        "The file&#x27;s numeric data holds text.",
    ),
    "not_checkable": ("Could not be checked", "The file could not be checked."),
    "check_did_not_finish": ("Check did not finish", "The check did not finish."),
    "not_checked": ("Not checked", "No content check ran on this file."),
    "no_checker_for_type": (
        "No check for this type",
        "There is no automatic check for this file type, so nothing has looked "
        "at this file. Judging what it holds is entirely yours.",
    ),
}


class AdvisoryCheckTestCase(TestCase):
    """The content check is reported to the reviewer and decides nothing: the
    staff pages name the finding, show what the checks said, warn beside the
    inspect link about a file that runs code when it is opened, and keep
    working against an API that reports no check at all. The requester is not
    told the finding."""

    def setUp(self):
        self.staff = create_user("reviewer")
        self.staff.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="environment",
                codename="review_model_exports",
            )
        )
        self.client.force_login(self.staff)

    def staff_record(self, check=None, **extra):
        data = record(
            extra.pop("state", "pending_release"),
            user_email="member@cloud.example.com",
            # The checks stop at a finding, so there is no coverage to report.
            check_summary=None,
        )
        if check is not None:
            data["check"] = check
        data.update(extra)
        return data

    def check(self, finding, **extra):
        data = {
            "mode": "advisory",
            "advisory": True,
            "finding": finding,
            "message": f"The API's sentence for {finding}.",
            "detail": None,
            "runs_code_on_load": False,
            "load_warning": None,
        }
        data.update(extra)
        return data

    def detail(self, check=None, **extra):
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(200, self.staff_record(check, **extra)),
        ):
            return self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            ).content.decode()

    def queue(self, records):
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(200, {"exports": records}),
        ):
            return self.client.get(reverse("export_review_queue")).content.decode()

    def test_an_api_that_reports_no_check_shows_nothing(self):
        # The field is additive: an older API sends no `check` at all, and a
        # request still being checked sends one without a finding.
        for body in (None, self.check(None, message=None)):
            content = self.detail(body)
            self.assertNotIn('id="export-review-check"', content)
            self.assertNotIn("Automatic check:", content)
            self.assertIn('id="export-review-record"', content)
            self.assertNotIn('id="export-review-load-warning"', content)
        content = self.queue([self.staff_record()])
        self.assertIn(">Check</th>", content)
        self.assertNotIn('class="badge badge-warning"', content)

    def test_each_finding_has_its_own_words(self):
        for finding, (label, message) in FINDINGS.items():
            content = self.detail(self.check(finding))
            self.assertIn(f"Automatic check: {label}", content, finding)
            self.assertIn(message, content, finding)
            # The portal's wording, not the API's sentence.
            self.assertNotIn("The API&#x27;s sentence", content, finding)
            self.assertIn(label, self.queue([self.staff_record(self.check(finding))]))

    def test_a_finding_the_portal_does_not_know_keeps_the_api_sentence(self):
        content = self.detail(self.check("something_new"))
        self.assertIn(
            "Automatic check: The API&#x27;s sentence for something_new.", content
        )
        content = self.queue([self.staff_record(self.check("something_new"))])
        self.assertIn("The API&#x27;s sentence for something_new.", content)

    def test_a_finding_without_a_sentence_shows_nothing(self):
        content = self.detail(self.check("something_new", message=None))
        self.assertNotIn('id="export-review-check"', content)
        self.assertIn('id="export-review-record"', content)

    def test_a_flagged_file_stands_out_in_the_queue(self):
        content = self.queue(
            [
                self.staff_record(self.check("passed")),
                self.staff_record(
                    self.check("looks_like_data"), export_id=OTHER_EXPORT_ID
                ),
            ]
        )
        self.assertEqual(content.count("badge badge-success"), 1)
        self.assertEqual(content.count("badge badge-warning"), 1)
        self.assertIn("Looks like data", content)

    def test_the_advisory_line_says_the_check_decided_nothing(self):
        content = self.detail(self.check("looks_like_data"))
        self.assertIn("did not decide anything about this file", content)
        self.assertIn("Judge the content yourself before releasing it.", content)
        # Enforced checks did decide: the file never reached the queue on a
        # finding, and the line would be wrong.
        content = self.detail(
            self.check("looks_like_data", mode="enforce", advisory=False)
        )
        self.assertNotIn("did not decide anything", content)
        self.assertIn("The file looks like data rather than a trained model.", content)

    def test_what_the_checks_said_is_shown_and_escaped(self):
        content = self.detail(
            self.check("too_much_text", detail="too much text <b>crafted</b>")
        )
        self.assertIn("What the checks said: too much text", content)
        self.assertIn("&lt;b&gt;crafted&lt;/b&gt;", content)
        self.assertNotIn("<b>crafted</b>", content)
        self.assertNotIn(
            "What the checks said", self.detail(self.check("too_much_text"))
        )

    def test_the_load_warning_sits_beside_the_inspect_link(self):
        warning = "Opening this file can run code it carries: it is a joblib file."
        content = self.detail(
            self.check(
                "passed",
                runs_code_on_load=True,
                load_warning=warning,
            )
        )
        self.assertIn(warning, content)
        self.assertIn("Before you inspect this file:", content)
        # Right above the inspect control, and after the record.
        self.assertLess(
            content.index('id="export-review-load-warning"'),
            content.index('id="export-inspect-form"'),
        )
        self.assertLess(
            content.index('id="export-review-record"'),
            content.index('id="export-review-load-warning"'),
        )
        # No finding can hide it, and it is not worded as a safe file.
        content = self.detail(
            self.check("looks_like_data", runs_code_on_load=True, load_warning=None)
        )
        self.assertIn("Open it only where running that code does no harm.", content)
        self.assertNotIn("safe to open", content)
        self.assertIn(
            "Runs code on load",
            self.queue(
                [self.staff_record(self.check("passed", runs_code_on_load=True))]
            ),
        )

    def test_no_load_warning_for_a_format_that_does_not_run_code(self):
        content = self.detail(self.check("passed"))
        self.assertNotIn('id="export-review-load-warning"', content)
        self.assertNotIn(
            "Runs code on load", self.queue([self.staff_record(self.check("passed"))])
        )

    def test_a_finding_leaves_the_coverage_notice_alone(self):
        # With a finding the API reports no check summary; the page still says
        # what it knows about coverage and shows no figures.
        content = self.detail(self.check("looks_like_data"))
        self.assertIn('id="export-review-coverage-unknown"', content)
        self.assertNotIn('id="export-review-partial"', content)


class RequesterCopyTestCase(TestCase):
    """What the requester is told holds whether the API's content checks
    decide anything or not: a file of an accepted type is held for a reviewer,
    who decides. The finding is for staff only."""

    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)
        cache.clear()

    def requests_page(self, records):
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(200, {"exports": records}),
        ):
            return self.client.get(
                reverse("shared_bucket_export_requests")
            ).content.decode()

    def test_the_held_messages_name_the_reviewer_not_a_content_check(self):
        held = export_requests.status_message(
            export_requests._record(record("pending_release"))
        )
        self.assertIn("waiting for a staff member to release it", held)
        self.assertIn(
            "a reviewer decides whether the file may leave the platform", held
        )
        checking = export_requests.status_message(
            export_requests._record(record("checking"))
        )
        self.assertIn("type and size were accepted", checking)
        self.assertNotIn("passed the automatic checks", checking)
        payload, status = export_result_payload(
            ExportHeld(export_id=EXPORT_ID, state="pending_release", filename="m.pt")
        )
        self.assertEqual(status, 202)
        self.assertIn("type and size were accepted", payload["message"])
        self.assertIn(
            "a reviewer decides whether it may leave the platform", payload["message"]
        )

    def test_the_download_help_does_not_promise_a_content_refusal(self):
        help_text = render_to_string(
            "environment/_shared_bucket_download_help.html",
            {
                "export_enabled": True,
                "export_formats": ".rds, .pkl",
                "export_max_size": "5 GB",
                "export_held": True,
            },
        )
        self.assertIn("its type must be one of the accepted formats", help_text)
        self.assertNotIn("its content must match that type", help_text)
        self.assertNotIn(
            "look like data tables rather than a model are refused", help_text
        )
        self.assertIn("held for a staff reviewer", help_text)
        self.assertIn("a file that holds data is not released", help_text)
        self.assertIn("save it without its training data", help_text)

    def test_the_download_help_follows_every_file_type(self):
        """With every file type accepted the help says so, and says which
        types are checked automatically and that the rest are not."""
        help_text = render_to_string(
            "environment/_shared_bucket_download_help.html",
            {
                "export_enabled": True,
                "export_formats": ".rds, .pkl",
                "export_checked_formats": ".rds, .pkl",
                "export_every_type": True,
                "export_max_size": "100 GB",
                "export_held": True,
            },
        )
        self.assertIn("Any file type, up to 100 GB per file.", help_text)
        self.assertNotIn("Accepted formats", help_text)
        self.assertNotIn("its type must be one of the accepted formats", help_text)
        self.assertIn("Some file types are also checked automatically", help_text)
        self.assertIn("there is no automatic check", help_text)
        self.assertIn("the reviewer judges the file on their own", help_text)
        # The rule about data is unchanged.
        self.assertIn(
            "Downloading data (datasets, extracts or data derived from them) is "
            "not permitted",
            help_text,
        )
        self.assertIn("a file that holds data is not released", help_text)
        self.assertIn("held for a staff reviewer", help_text)

    def test_the_requester_is_not_told_the_finding(self):
        content = self.requests_page(
            [
                record(
                    "pending_release",
                    check={
                        "mode": "advisory",
                        "advisory": True,
                        "finding": "looks_like_data",
                        "message": "The file looks like data rather than a trained model.",
                        "detail": "holds a data table (pandas.DataFrame)",
                        "runs_code_on_load": True,
                        "load_warning": "Opening this file can run code it carries.",
                    },
                )
            ]
        )
        self.assertIn("Waiting for release by staff", content)
        self.assertNotIn("looks like data", content)
        self.assertNotIn("pandas.DataFrame", content)
        self.assertNotIn("run code it carries", content)

    def test_the_r_help_follows_a_reviewer_who_found_data(self):
        # With the checks advisory no request is refused for its content, so
        # the help that used to come with that refusal follows the decision.
        content = self.requests_page(
            [
                record(
                    "denied",
                    deny_reason="contains_data",
                    object_name="runs/fit.rds",
                    reviewed_at="2026-12-09T10:00:00Z",
                ),
                record(
                    "denied",
                    deny_reason="contains_data",
                    object_name="runs/fit.pkl",
                    export_id=OTHER_EXPORT_ID,
                    reviewed_at="2026-12-09T10:00:00Z",
                ),
            ]
        )
        self.assertIn("Reason: the file contains data", content)
        # Only the R file: the help is about an R model.
        self.assertEqual(content.count("How to remove the data from an R model"), 1)
        self.assertIn("a file that holds data is not released", content)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ExportPageLayoutTestCase(TestCase):
    """The pages of the workflow have to be usable in the console card and on
    a narrow window: wide tables scroll inside their own box, long paths and
    addresses are allowed to break, and the two decision forms are separate
    controls with labels of their own."""

    def setUp(self):
        self.staff = create_user("reviewer")
        self.staff.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="environment",
                codename="review_model_exports",
            )
        )
        self.member = create_user("member")
        cache.clear()

    def staff_record(self, **extra):
        data = record(
            user_email="member@cloud.example.com",
            workspace_project_number="123456",
            object_name="a/very/long/path/that/would/force/the/table/wide/model.pt",
        )
        data.update(extra)
        return data

    def queue(self, records=None):
        self.client.force_login(self.staff)
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(200, {"exports": records or [self.staff_record()]}),
        ):
            return self.client.get(reverse("export_review_queue")).content.decode()

    def detail(self, **extra):
        self.client.force_login(self.staff)
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(200, self.staff_record(**extra)),
        ):
            return self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            ).content.decode()

    def requests_page(self, records):
        self.client.force_login(self.member)
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(200, {"exports": records}),
        ):
            return self.client.get(
                reverse("shared_bucket_export_requests")
            ).content.decode()

    def test_every_table_scrolls_inside_its_own_box(self):
        # Without this the queue pushed the whole console page sideways.
        for content, table in (
            (self.queue(), 'id="export-review-queue"'),
            (
                self.detail(
                    actions=[
                        {
                            "action": "inspect",
                            "actor": "r@cloud.example.com",
                            "at": None,
                        }
                    ]
                ),
                'id="export-review-actions"',
            ),
            (self.requests_page([record()]), 'id="export-requests"'),
        ):
            self.assertLess(
                content.index('class="table-responsive"'),
                content.index(table),
                table,
            )

    def test_the_queue_names_the_file_and_keeps_its_path(self):
        content = self.queue()
        # The name stands on its own and is the way into the request: the
        # button at the far right can be scrolled out of sight in the box.
        detail = reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
        self.assertIn(
            f'<a class="export-name font-weight-bold" href="{detail}">model.pt</a>',
            content,
        )
        self.assertEqual(content.count(f'href="{detail}"'), 2)
        # Bucket and path stay, in the title too, so a truncated path can
        # still be read in full.
        self.assertIn(
            'title="bucket-own/a/very/long/path/that/would/force/the/table/wide/'
            'model.pt"',
            content,
        )
        # Dates and sizes are not broken across lines.
        self.assertIn('<td class="text-nowrap">', content)
        # The check labels are long enough to widen the table past the card:
        # they wrap instead.
        self.assertIn('<td class="export-check">', content)
        self.assertIn(".export-check .badge { white-space: normal;", content)

    def test_the_two_decision_forms_have_separate_fields(self):
        content = self.detail()
        # Both forms have a `note`; one set of ids would point both labels at
        # the same box.
        self.assertIn('id="id_release_note"', content)
        self.assertIn('id="id_deny_note"', content)
        self.assertNotIn('id="id_note"', content)
        self.assertIn('for="id_release_note"', content)
        self.assertIn('for="id_deny_note"', content)
        # The field names the view reads are unchanged.
        self.assertIn('name="note"', content)
        self.assertIn('name="requester_note"', content)
        self.assertIn('name="deny_reason"', content)
        # Help text no longer outsizes the labels it belongs to.
        self.assertIn(
            '<small class="form-text text-muted">Up to 1,000 characters.</small>',
            content,
        )
        self.assertNotIn("helptext", content)

    def test_the_request_page_is_in_sections(self):
        content = self.detail()
        for heading in (
            "What the automatic check found",
            "What was asked",
            "Inspect the file",
            "Decide",
            "Actions",
        ):
            self.assertIn(heading, content)
        # Deciding comes after reading the record and inspecting the file.
        self.assertLess(
            content.index('id="export-inspect-form"'),
            content.index('id="export-release-form"'),
        )

    def test_the_requesters_states_carry_a_colour(self):
        content = self.requests_page(
            [
                record("pending_release"),
                record("released", export_id=OTHER_EXPORT_ID),
                record("denied", deny_reason="policy", reviewed_at=None),
                record("expired"),
                record("checking"),
            ]
        )
        for badge in (
            "badge badge-warning",
            "badge badge-success",
            "badge badge-danger",
            "badge badge-secondary",
            "badge badge-info",
        ):
            self.assertIn(badge, content)
        self.assertEqual(
            export_requests.describe(export_requests._record(record("refused")))[
                "state_badge"
            ],
            "badge-danger",
        )
        # A state the portal does not know is still shown, without a colour
        # that claims anything.
        self.assertEqual(
            export_requests.describe(export_requests._record(record("brand_new")))[
                "state_badge"
            ],
            "badge-secondary",
        )

    def test_the_download_column_has_a_width_of_its_own(self):
        # The theme gives the name column all the room that is left, so an
        # unsized column collapses and its button wraps one letter per line.
        content = render_to_string(
            "environment/shared_bucket_files.html",
            {
                "export_enabled": True,
                "can_write": False,
                "shared_bucket_name": "bucket-own",
                "bucket_content": [],
            },
        )
        self.assertIn(
            '<col class="files-panel-download" style="width: 11em;">', content
        )

    def test_the_record_says_so_when_there_are_no_check_figures(self):
        # With a finding the API sends no check summary at all; the row used
        # to render empty and collapse onto the next one.
        content = self.detail(check_summary=None)
        self.assertIn("Checks</dt>", content)
        self.assertIn('<span class="text-muted">Not reported</span>', content)
        content = self.detail(check_summary={"text_bytes": 10, "text_budget": 81920})
        self.assertIn("text bytes: 10; text budget: 81920", content)

    def test_the_requesters_history_is_named_and_ordered(self):
        content = self.detail(
            history={
                "refused": 55,
                "allowed": 0,
                "denied": 21,
                "released": 1,
                "pending_release": 3,
                "expired": 0,
                "something_new": 2,
            }
        )
        # The API's keys, named as the rest of the pages name them, in the
        # order a request passes through them.
        self.assertIn(
            "Waiting 3 &middot; Released 1 &middot; Link issued 0 &middot; "
            "Not released 21 &middot; Refused 55 &middot; Expired 0 &middot; "
            "something_new 2",
            content,
        )
        self.assertNotIn("pending_release:", content)
        # Nothing to count: say so rather than leave the row empty.
        self.assertIn(
            '<span class="text-muted">Not reported</span>', self.detail(history=None)
        )


class NoCheckerForTypeTestCase(TestCase):
    """A file type the workbench API has no automatic check for. The request
    is held like any other and nothing automatic has looked at the file, so
    the reviewer pages say exactly that and report no coverage."""

    SENTENCE = (
        "There is no automatic check for this file type, so nothing has looked "
        "at this file. Judging what it holds is entirely yours."
    )

    def setUp(self):
        self.staff = create_user("reviewer")
        self.staff.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="environment",
                codename="review_model_exports",
            )
        )
        self.client.force_login(self.staff)

    def unchecked(self, **extra):
        """The API's record for a file type it has no check for: no format,
        no check summary, the not-checked outcome."""
        data = record(
            "pending_release",
            filename="notes.txt",
            object_name="runs/notes.txt",
            format=None,
            user_email="member@cloud.example.com",
            check_summary=None,
            check={
                "mode": "advisory",
                "advisory": True,
                "finding": "no_checker_for_type",
                "message": (
                    "There is no automatic check for this file type, so nothing "
                    "has looked at the file and judging what it holds is the "
                    "reviewer's alone."
                ),
                "detail": None,
                "runs_code_on_load": False,
                "load_warning": None,
            },
        )
        data.update(extra)
        return data

    def detail(self, **extra):
        with patch(
            "environment.api.get_export_review",
            return_value=api_answer(200, self.unchecked(**extra)),
        ):
            return self.client.get(
                reverse("export_review_detail", kwargs={"export_id": EXPORT_ID})
            ).content.decode()

    def queue(self):
        with patch(
            "environment.api.list_export_reviews",
            return_value=api_answer(200, {"exports": [self.unchecked()]}),
        ):
            return self.client.get(reverse("export_review_queue")).content.decode()

    def test_the_request_page_says_nothing_checked_it(self):
        content = self.detail()
        self.assertIn("Automatic check: No check for this type", content)
        self.assertIn(self.SENTENCE, content)
        # The judgement is the reviewer's, and the page says so twice over.
        self.assertIn("Judge the content yourself before releasing it.", content)
        # Nothing read the file, so there is no coverage to report either way.
        self.assertNotIn('id="export-review-partial"', content)
        self.assertNotIn('id="export-review-full"', content)
        self.assertNotIn('id="export-review-coverage-unknown"', content)
        self.assertNotIn("does not say how much of this file", content)

    def test_the_format_row_says_the_type_was_not_identified(self):
        content = self.detail()
        self.assertIn("Not identified: no automatic check for this file type", content)

    def test_the_queue_badges_it_and_reports_no_coverage(self):
        content = self.queue()
        self.assertIn("No check for this type", content)
        self.assertIn("badge badge-warning", content)
        self.assertNotIn("Coverage not reported", content)
        self.assertNotIn("Checked in full", content)
        self.assertNotIn("Partly checked", content)

    def test_the_reviewer_can_still_release_or_deny(self):
        content = self.detail()
        self.assertIn('id="export-release-form"', content)
        self.assertIn('id="export-deny-form"', content)
        self.assertIn('id="export-inspect-form"', content)

    def test_the_requester_is_not_told_the_finding(self):
        user = create_user("member")
        self.client.force_login(user)
        with patch(
            "environment.api.list_export_requests",
            return_value=api_answer(200, {"exports": [self.unchecked()]}),
        ):
            content = self.client.get(
                reverse("shared_bucket_export_requests")
            ).content.decode()
        self.assertIn("Waiting for release by staff", content)
        self.assertNotIn("No check for this type", content)
        self.assertNotIn("no automatic check", content)
