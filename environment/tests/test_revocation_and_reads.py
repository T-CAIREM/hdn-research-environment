"""Revoking a share, and reading a workbench's collaborators and notifications,
when the workbench API does not do what was asked."""

import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from environment.exceptions import (
    BillingAccessRevokationFailed,
    BucketAccessRevokationFailed,
)
from environment.models import BillingAccountSharingInvite, BucketSharingInvite
from environment.services import (
    revoke_billing_account_access,
    revoke_shared_bucket_access,
)
from environment.tests.test_workspace_ownership import (
    OWN_SA,
    OWN_WORKSPACE,
    ListsAndApiMixin,
    create_user,
    make_shared_workspace,
)


def answer(status_code, body=None):
    response = MagicMock()
    response.ok = 200 <= status_code < 300
    response.status_code = status_code
    response.json.return_value = body if body is not None else {}
    return response


GONE = (
    answer(404, {"error": "not_found", "message": "No such share."}),
    answer(410, {}),
    answer(400, {"error": "not_found", "message": "Gone."}),
)
RETRYABLE = (answer(503, {"error": "busy"}), answer(500, {}), answer(429, {}))


class RevocationOutcomesTestCase(TestCase):
    def setUp(self):
        self.owner = create_user("owner")
        self.sharee = create_user("sharee")

    def bucket_invite(self, consumed=True):
        return BucketSharingInvite.objects.create(
            owner=self.owner,
            user=self.sharee,
            user_contact_email="sharee@example.com",
            shared_bucket_name="bucket",
            shared_workspace_name="sharing",
            is_consumed=consumed,
        )

    def billing_invite(self, consumed=True):
        return BillingAccountSharingInvite.objects.create(
            owner=self.owner,
            user=self.sharee,
            user_contact_email="sharee@example.com",
            billing_account_id="012345-6789AB-CDEF01",
            is_consumed=consumed,
        )

    def cases(self):
        return (
            (
                self.bucket_invite,
                revoke_shared_bucket_access,
                "environment.api.revoke_shared_bucket_access",
                BucketAccessRevokationFailed,
            ),
            (
                self.billing_invite,
                revoke_billing_account_access,
                "environment.api.revoke_billing_account_access",
                BillingAccessRevokationFailed,
            ),
        )

    def test_removed_access_is_revoked(self):
        for make, revoke, target, _error in self.cases():
            with patch(target, return_value=answer(200)) as mock_api:
                invite = make()
                revoke(invite.pk)
            mock_api.assert_called_once()
            invite.refresh_from_db()
            self.assertTrue(invite.is_revoked, target)

    def test_a_target_that_no_longer_exists_is_revoked_locally(self):
        for make, revoke, target, _error in self.cases():
            for response in GONE:
                with patch(target, return_value=response), self.assertLogs(
                    "environment.services", level="WARNING"
                ):
                    invite = make()
                    revoke(invite.pk)
                invite.refresh_from_db()
                self.assertTrue(invite.is_revoked, (target, response.status_code))

    def test_a_retryable_answer_leaves_the_invite_active(self):
        for make, revoke, target, error in self.cases():
            for response in RETRYABLE:
                with patch(target, return_value=response):
                    invite = make()
                    with self.assertRaises(error) as raised:
                        revoke(invite.pk)
                self.assertEqual(raised.exception.status_code, 503)
                invite.refresh_from_db()
                self.assertFalse(invite.is_revoked, (target, response.status_code))
            with patch(target, side_effect=requests.exceptions.Timeout()):
                invite = make()
                with self.assertRaises(error):
                    revoke(invite.pk)
            invite.refresh_from_db()
            self.assertFalse(invite.is_revoked)

    def test_another_refusal_leaves_the_invite_active_with_the_apis_message(self):
        refusal = answer(403, {"error": "not_authorized", "message": "Not the owner."})
        for make, revoke, target, error in self.cases():
            with patch(target, return_value=refusal):
                invite = make()
                with self.assertRaises(error) as raised:
                    revoke(invite.pk)
            self.assertEqual(str(raised.exception), "Not the owner.")
            self.assertEqual(raised.exception.status_code, 403)
            invite.refresh_from_db()
            self.assertFalse(invite.is_revoked)

    def test_an_identity_that_is_gone_is_revoked_without_an_api_call(self):
        for make, revoke, target, _error in self.cases():
            invite = make()
            self.sharee.cloud_identity.delete()
            with patch(target) as mock_api, self.assertLogs(
                "environment.services", level="WARNING"
            ):
                revoke(invite.pk)
            mock_api.assert_not_called()
            invite.refresh_from_db()
            self.assertTrue(invite.is_revoked)
            self.sharee = create_user(f"sharee-{target.rsplit('.', 1)[-1]}")

    def test_an_unconsumed_invite_is_revoked_without_an_api_call(self):
        for make, revoke, target, _error in self.cases():
            with patch(target) as mock_api:
                invite = make(consumed=False)
                revoke(invite.pk)
            mock_api.assert_not_called()
            invite.refresh_from_db()
            self.assertTrue(invite.is_revoked)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class RevocationViewsTestCase(ListsAndApiMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.sharee = create_user("sharee")
        self.shared_workspaces[:] = [make_shared_workspace()]
        self.invite = BucketSharingInvite.objects.create(
            owner=self.user,
            user=self.sharee,
            user_contact_email="sharee@example.com",
            shared_bucket_name="bucket-own",
            shared_workspace_name="sharing-own",
            is_consumed=True,
        )

    def test_json_revocation_that_can_be_retried(self):
        self.api_calls["revoke_shared_bucket_access"].side_effect = None
        self.api_calls["revoke_shared_bucket_access"].return_value = answer(503)
        response = self.send(
            "POST",
            reverse("react_views.revoke_shared_bucket_access", args=["bucket-own"]),
            {"share_id": self.invite.pk},
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("try again", response.json()["error"])
        shares = self.client.get(
            reverse("react_views.get_bucket_shares", args=["bucket-own"])
        ).json()["bucket_sharing_invites"]
        self.assertEqual([share["id"] for share in shares], [self.invite.pk])

    def test_html_revocation_shows_the_message(self):
        self.api_returns("get_shared_bucket_content", [])
        self.api_calls["revoke_shared_bucket_access"].side_effect = None
        self.api_calls["revoke_shared_bucket_access"].return_value = answer(503)
        url = reverse(
            "manage_shared_bucket",
            kwargs={
                "shared_workspace_name": "sharing-own",
                "shared_bucket_name": "bucket-own",
            },
        )
        response = self.client.post(
            url, {"action": "revoke_access", "share_id": self.invite.pk}
        )
        self.assertEqual(response.status_code, 302)
        shown = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("try again" in text for text in shown), shown)
        self.invite.refresh_from_db()
        self.assertFalse(self.invite.is_revoked)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CollaborationReadErrorsTestCase(ListsAndApiMixin, TestCase):
    def setUp(self):
        super().setUp()
        for name in ("get_workbench_collaborators", "get_workbench_notifications"):
            self.api_calls[name].side_effect = None
            self.api_calls[name].return_value = answer(400, {"error": "bad"})

    def test_json_views_answer_with_the_error(self):
        response = self.client.get(
            reverse(
                "react_views.get_collaborative_environment",
                kwargs={
                    "workspace_project_id": OWN_WORKSPACE,
                    "environment_name": "workbench-own",
                    "service_account_name": OWN_SA,
                },
            )
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("could not be loaded", response.json()["error"])
        response = self.send(
            "POST",
            reverse("react_views.mark_notification_viewed"),
            {
                "workspace_project_id": OWN_WORKSPACE,
                "service_account_name": OWN_SA,
                "notification_id": 7,
            },
        )
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("mark_notification_as_viewed", self.called_api())

    def test_html_page_shows_the_error_not_an_empty_list(self):
        url = reverse(
            "manage_collaborative_environment",
            kwargs={
                "workspace_project_id": OWN_WORKSPACE,
                "environment_name": "workbench-own",
                "workbench_owner_username": "owner",
                "service_account_name": OWN_SA,
                "project_id": "1",
            },
        )
        content = self.client.get(url).content.decode()
        self.assertIn(
            "The collaborators of this workbench could not be loaded", content
        )
        self.assertIn(
            "The notifications of this workbench could not be loaded", content
        )
        container = content.split('<div id="notification-container">', 1)[1]
        container = container.split("</div>\n    </div>", 1)[0]
        self.assertNotIn("No notifications", container)
        response = self.client.post(
            url,
            {"action": "mark_notification_viewed", "notification_id": "7"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["success"], False)
