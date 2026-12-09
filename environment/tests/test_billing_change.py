"""The answers of the workbench API to a billing change, as the user sees them."""

import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from environment.exceptions import UpdateWorkspaceBillingAccountFailed
from environment.services import update_workspace_billing_account
from environment.tests.test_workspace_ownership import (
    OWN_WORKSPACE,
    create_user,
    make_workspace,
)


def api_answer(status_code, body):
    response = MagicMock()
    response.ok = 200 <= status_code < 300
    response.status_code = status_code
    response.json.return_value = body
    return response


ANSWERS = (
    (200, {}, 200, None),
    (
        403,
        {
            "error": "not_authorized",
            "message": "Only the workspace owner can change its billing account.",
        },
        403,
        "Only the workspace owner can change its billing account.",
    ),
    (
        403,
        {"error": "not_authorized", "message": "You cannot use this billing account."},
        403,
        "You cannot use this billing account.",
    ),
    (404, {"error": "not_found", "message": "x"}, 404, "This workspace was not found."),
    (
        503,
        {"error": "ownership_check_unavailable", "message": "x"},
        503,
        "The billing account could not be changed right now. Please try again later.",
    ),
)


class BillingChangeServiceTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")

    @patch("environment.api.update_workspace_billing_account")
    def test_each_answer(self, mock_update):
        for status, body, expected_status, expected_message in ANSWERS:
            mock_update.return_value = api_answer(status, body)
            if expected_message is None:
                update_workspace_billing_account("ws", "billing", user=self.user)
                continue
            with self.assertRaises(UpdateWorkspaceBillingAccountFailed) as raised:
                update_workspace_billing_account("ws", "billing", user=self.user)
            self.assertEqual(str(raised.exception), expected_message, body)
            self.assertEqual(raised.exception.status_code, expected_status, body)

    @patch(
        "environment.api.update_workspace_billing_account",
        side_effect=requests.exceptions.ConnectionError(),
    )
    def test_failed_request(self, _mock_update):
        with self.assertRaises(UpdateWorkspaceBillingAccountFailed) as raised:
            update_workspace_billing_account("ws", "billing", user=self.user)
        self.assertEqual(raised.exception.status_code, 503)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class BillingChangeViewsTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)
        for target, value in (
            (
                "environment.services.get_workspaces_list",
                [
                    make_workspace(),
                    make_workspace(
                        gcp_project_id="workspace-no-billing",
                        is_owner=False,
                        billing=None,
                    ),
                ],
            ),
            ("environment.services.get_shared_workspaces_list", []),
            (
                "environment.services.get_billing_accounts_list",
                [{"id": "billing-own", "name": "Own", "is_owner": True}],
            ),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @patch("environment.api.update_workspace_billing_account")
    def test_json_view_answers_with_the_status_and_message(self, mock_update):
        for workspace in (OWN_WORKSPACE, "workspace-no-billing"):
            for status, body, expected_status, expected_message in ANSWERS:
                mock_update.return_value = api_answer(status, body)
                response = self.client.post(
                    reverse("react_views.update_workspace_billing_account"),
                    data=json.dumps(
                        {
                            "workspace_project_id": workspace,
                            "billing_account_id": "billing-own",
                        }
                    ),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, expected_status, body)
                if expected_message:
                    self.assertEqual(response.json(), {"error": expected_message}, body)
                self.assertEqual(
                    mock_update.call_args.kwargs["user_email"],
                    "member@cloud.example.com",
                )

    @patch("environment.api.update_workspace_billing_account")
    def test_html_view_shows_the_message(self, mock_update):
        url = reverse(
            "update_workspace_billing_account",
            kwargs={
                "workspace_project_id": "workspace-no-billing",
                "current_billing_account_id": "__none__",
            },
        )
        for status, body, _expected_status, expected_message in ANSWERS:
            mock_update.return_value = api_answer(status, body)
            response = self.client.post(url, {"billing_account_id": "billing-own"})
            self.assertRedirects(
                response,
                reverse("research_environments"),
                fetch_redirect_response=False,
            )
            shown = [str(message) for message in get_messages(response.wsgi_request)]
            if expected_message:
                self.assertIn(expected_message, shown, body)
            else:
                self.assertTrue(
                    any(text.startswith("Billing account updated") for text in shown)
                )

    def test_json_view_refuses_a_billing_account_that_is_not_offered(self):
        response = self.client.post(
            reverse("react_views.update_workspace_billing_account"),
            data=json.dumps(
                {"workspace_project_id": OWN_WORKSPACE, "billing_account_id": "other"}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
