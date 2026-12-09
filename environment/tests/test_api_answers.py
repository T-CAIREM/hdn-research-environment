"""What the user is told when the workbench API refuses or cannot do
something, and that every request the API may require an acting user for
carries one."""

import inspect
import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

import environment.services as services
from environment.entities import ExportSettings
from environment.services import (
    EXPORT_SETTINGS_CACHE_KEY,
    export_result_payload,
    request_shared_bucket_export,
)
from environment.tests.test_workspace_ownership import (
    OWN_INSTANCE,
    OWN_WORKSPACE,
    ListsAndApiMixin,
    create_user,
    make_workspace,
)


def api_answer(status_code, body):
    response = MagicMock()
    response.ok = 200 <= status_code < 300
    response.status_code = status_code
    response.content = json.dumps(body).encode()
    response.text = json.dumps(body)
    response.json.return_value = body
    response.headers = {}
    return response


R_GUIDANCE = """fit <- butcher::butcher(fit)
saveRDS(fit, "model.rds")"""


class ExportAnswersTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        cache.set(
            EXPORT_SETTINGS_CACHE_KEY,
            ExportSettings(enabled=True, allowed_extensions=[".rds"], max_bytes=10),
            60,
        )
        self.addCleanup(cache.delete, EXPORT_SETTINGS_CACHE_KEY)

    def export(self, status_code, body):
        with patch(
            "environment.api.export_shared_bucket_file",
            return_value=api_answer(status_code, body),
        ):
            return request_shared_bucket_export("bucket", "model.rds", self.user)

    def test_too_many_files_that_could_not_be_checked(self):
        result = self.export(
            429,
            {
                "error": "validation_failures_exceeded",
                "message": "x",
                "export_id": "e",
                "retry_after_seconds": 600,
            },
        )
        self.assertEqual(result.code, "validation_failures_exceeded")
        self.assertEqual(result.status, 429)
        self.assertEqual(
            result.message,
            "Too many of your files could not be checked; try again later. "
            "Try again in about 10 minutes.",
        )
        payload, _status = export_result_payload(result)
        self.assertEqual(payload["retry_after_seconds"], 600)
        self.assertNotIn("retry", payload)

    def test_reasons_are_shown_in_the_users_words(self):
        for reason in services.EXPORT_REASON_MESSAGES:
            result = self.export(
                422,
                {
                    "error": "content_refused",
                    "message": "x",
                    "reason": reason,
                    "export_id": "e",
                },
            )
            self.assertEqual(
                result.message, services.EXPORT_REASON_MESSAGES[reason], reason
            )
            payload, _status = export_result_payload(result)
            self.assertEqual(payload["reason"], reason)

    def test_r_guidance_only_for_an_r_model_that_keeps_its_data(self):
        cases = (
            ("model.rds", "keeps_training_data", "r_training_data"),
            ("model.RDS", "keeps_training_data", "r_training_data"),
            ("model.pkl", "keeps_training_data", None),
            ("model.rds", "data_not_model", None),
            ("model.rds", None, None),
        )
        for name, reason, guidance in cases:
            body = {"error": "content_refused", "message": "x"}
            if reason:
                body["reason"] = reason
            with patch(
                "environment.api.export_shared_bucket_file",
                return_value=api_answer(422, body),
            ):
                result = request_shared_bucket_export("bucket", name, self.user)
            self.assertEqual(result.guidance, guidance, (name, reason))
            payload, _status = export_result_payload(result)
            self.assertEqual(payload.get("guidance"), guidance, (name, reason))

    def test_unknown_reason_keeps_the_code_message(self):
        result = self.export(
            422, {"error": "content_refused", "message": "x", "reason": "new_one"}
        )
        self.assertIn("looks like data rather than a trained model", result.message)

    def test_r_guidance_is_the_contracts_text_and_not_in_the_general_help(self):
        help_text = render_to_string(
            "environment/_shared_bucket_download_help.html",
            {
                "export_enabled": True,
                "export_formats": ".rds",
                "export_max_size": "5 GB",
            },
        )
        self.assertNotIn("butcher", help_text)
        guidance = render_to_string("environment/_export_r_guidance.html")
        from html import unescape

        block = guidance.split("<pre", 1)[1]
        code = unescape(block.split("<code>", 1)[1].split("</code>", 1)[0])
        self.assertEqual(code, R_GUIDANCE)
        self.assertIn("predict(fit, newdata)", unescape(guidance))


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ActionAnswersTestCase(ListsAndApiMixin, TestCase):
    """A workspace or workbench action the API does not carry out answers with
    the API's status and a message for the user, never a server error."""

    TARGET = {"gcp_project_id": OWN_WORKSPACE, "instance_name": OWN_INSTANCE}

    def answer(self, api_name, status_code, code):
        self.api_calls[api_name].side_effect = None
        self.api_calls[api_name].return_value = api_answer(
            status_code, {"error": code, "message": "x"}
        )

    def test_owner_check_answers(self):
        for status_code, code, expected in (
            (
                503,
                "ownership_check_unavailable",
                services.API_REFUSAL_MESSAGES["ownership_check_unavailable"],
            ),
            (403, "not_authorized", services.API_REFUSAL_MESSAGES["not_authorized"]),
            (404, "not_found", services.API_REFUSAL_MESSAGES["not_found"]),
            (
                400,
                "acting_user_required",
                services.API_REFUSAL_MESSAGES["acting_user_required"],
            ),
            (500, "something_else", services.API_REFUSAL_FALLBACK),
        ):
            for method, name, api_name, body in (
                ("PATCH", "stop_running_environment", "stop_workbench", self.TARGET),
                ("PATCH", "start_stopped_environment", "start_workbench", self.TARGET),
                (
                    "PATCH",
                    "change_environment_machine_type",
                    "change_workbench_machine_type",
                    {**self.TARGET, "machine_type": "n1-standard-4"},
                ),
                ("DELETE", "delete_environment", "delete_workbench", self.TARGET),
                (
                    "PATCH",
                    "renew_environment_certificate",
                    "renew_environment_certificate",
                    self.TARGET,
                ),
                (
                    "DELETE",
                    "react_views.delete_research_environment",
                    "delete_workbench",
                    {"gcp_project_id": OWN_WORKSPACE, "instance_id": OWN_INSTANCE},
                ),
                (
                    "DELETE",
                    "react_views.delete_workspace",
                    "delete_workspace",
                    {"gcp_project_id": OWN_WORKSPACE},
                ),
                (
                    "DELETE",
                    "delete_shared_bucket",
                    "delete_shared_bucket",
                    {"bucket_name": "bucket-own"},
                ),
            ):
                self.answer(api_name, status_code, code)
                response = self.send(method, reverse(name), body)
                self.assertEqual(response.status_code, status_code, (name, code))
                self.assertEqual(response.json(), {"error": expected}, (name, code))

    def test_html_creation_form_shows_the_message(self):
        self.answer("create_shared_bucket", 503, "ownership_check_unavailable")
        response = self.client.post(
            reverse("create_shared_bucket", kwargs={"workspace_id": "sharing-own"}),
            {"region": "us-central1", "user_defined_bucket_name": "bucket"},
        )
        shown = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(
            any(
                services.API_REFUSAL_MESSAGES["ownership_check_unavailable"] in text
                for text in shown
            ),
            shown,
        )

    def test_billing_changed_meanwhile(self):
        self.workspaces.append(
            make_workspace(
                gcp_project_id="workspace-no-billing", is_owner=False, billing=None
            )
        )
        self.answer("update_workspace_billing_account", 409, "billing_changed")
        response = self.send(
            "POST",
            reverse("react_views.update_workspace_billing_account"),
            {
                "workspace_project_id": "workspace-no-billing",
                "billing_account_id": "billing-own",
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json(),
            {
                "error": "The workspace's billing account has just changed; "
                "refresh and try again."
            },
        )


class ActingUserIsAlwaysSentTestCase(TestCase):
    """Every service behind a route on which the API may require the acting
    user takes that user as a required argument and passes it on."""

    SERVICES = (
        "get_workbench_collaborators",
        "add_workbench_collaborator",
        "remove_workbench_collaborator",
        "get_workbench_notifications",
        "is_workbench_notification",
        "mark_notification_as_viewed",
        "clear_all_notifications",
        "list_quotas_data",
        "update_workspace_billing_account",
        "get_execution",
        "delete_shared_bucket",
    )

    def test_the_acting_user_is_a_required_argument(self):
        for name in self.SERVICES:
            function = inspect.unwrap(getattr(services, name))
            parameter = inspect.signature(function).parameters.get("user")
            self.assertIsNotNone(parameter, name)
            self.assertIs(parameter.default, inspect.Parameter.empty, name)

    def test_each_call_carries_the_acting_user(self):
        user = MagicMock()
        user.cloud_identity.email = "member@cloud.example.com"
        ok = api_answer(
            200,
            {"collaborators": [], "notifications": [], "workflow_id": "w"},
        )
        workflow = api_answer(
            200,
            {
                "id": "w",
                "build_type": "workbench_stop",
                "status": "success",
                "error": None,
                "workspace_id": "ws",
            },
        )
        calls = (
            ("get_workbench_collaborators", ("ws", "sa"), ok),
            ("add_workbench_collaborator", ("ws", "sa", "x@example.com"), ok),
            ("remove_workbench_collaborator", ("ws", "sa", "x@example.com"), ok),
            ("get_workbench_notifications", ("ws", "sa"), ok),
            ("mark_notification_as_viewed", (7,), ok),
            ("clear_all_notifications", ("ws", "sa"), ok),
            ("list_quotas_data", ("ws",), api_answer(200, {})),
            ("update_workspace_billing_account", ("ws", "billing"), ok),
            ("get_execution", ("w",), workflow),
            ("delete_shared_bucket", ("bucket",), ok),
        )
        api_names = {
            "get_workbench_collaborators": "get_workbench_collaborators",
            "add_workbench_collaborator": "add_workbench_collaborators",
            "remove_workbench_collaborator": "remove_workbench_collaborators",
            "get_workbench_notifications": "get_workbench_notifications",
            "mark_notification_as_viewed": "mark_notification_as_viewed",
            "clear_all_notifications": "clear_all_notifications",
            "list_quotas_data": "list_quotas_data",
            "update_workspace_billing_account": "update_workspace_billing_account",
            "get_execution": "get_workflow",
            "delete_shared_bucket": "delete_shared_bucket",
        }
        for name, args, answer in calls:
            with patch(
                f"environment.api.{api_names[name]}", return_value=answer
            ) as api:
                getattr(services, name)(*args, user=user)
            self.assertEqual(
                api.call_args.kwargs.get("user_email"),
                "member@cloud.example.com",
                name,
            )
