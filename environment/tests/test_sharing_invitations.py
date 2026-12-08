"""Sharing invitations are accepted once, by the user they were sent to."""

import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from environment.exceptions import (
    BucketSharingFailed,
    InvitationNotAvailable,
    InvitedUserIsAccountOwner,
)
from environment.models import (
    BillingAccountSharingInvite,
    BucketSharingInvite,
    CloudIdentity,
)
from environment.services import (
    consume_billing_account_sharing_token,
    consume_bucket_sharing_token,
    invitation_addresses,
)

User = get_user_model()
AssociatedEmail = apps.get_model("user", "AssociatedEmail")


def create_user(username, email=None):
    user = User.objects.create_user(
        email=email or f"{username}@example.com",
        password="pw",
        username=username,
        is_active=True,
    )
    CloudIdentity.objects.create(
        user=user, gcp_user_id=username, email=f"{username}@cloud.example.com"
    )
    return user


def ok_response():
    response = MagicMock()
    response.ok = True
    response.status_code = 200
    response.json.return_value = {}
    return response


class InvitationAddressesTestCase(TestCase):
    def test_verified_emails_and_cloud_identity(self):
        user = create_user("invitee", "Invitee@Example.com")
        AssociatedEmail.objects.create(
            user=user, email="second@example.org", is_verified=True
        )
        AssociatedEmail.objects.create(
            user=user, email="unverified@example.org", is_verified=False
        )
        self.assertEqual(
            invitation_addresses(user),
            {
                "invitee@example.com",
                "second@example.org",
                "invitee@cloud.example.com",
            },
        )


@patch("environment.api.share_bucket", return_value=ok_response())
class BucketInvitationTestCase(TestCase):
    def setUp(self):
        self.owner = create_user("owner")
        self.invitee = create_user("invitee")
        self.other = create_user("other")
        self.invite = BucketSharingInvite.objects.create(
            owner=self.owner,
            user_contact_email="INVITEE@example.com",
            shared_bucket_name="owner-bucket",
            shared_workspace_name="owner-sharing",
            permissions="read_write",
        )

    def test_accepted_once_by_the_invitee(self, mock_share):
        consume_bucket_sharing_token(self.invitee, self.invite.token)
        with self.assertRaises(InvitationNotAvailable):
            consume_bucket_sharing_token(self.other, self.invite.token)
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.user, self.invitee)
        self.assertTrue(self.invite.is_consumed)
        self.assertEqual(mock_share.call_count, 1)
        self.assertEqual(
            mock_share.call_args.kwargs["user_email"], "invitee@cloud.example.com"
        )

    def test_another_user_cannot_accept_it(self, mock_share):
        with self.assertRaises(InvitationNotAvailable):
            consume_bucket_sharing_token(self.other, self.invite.token)
        mock_share.assert_not_called()
        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.user)
        self.assertFalse(self.invite.is_consumed)

    def test_accepted_through_any_verified_address_or_the_cloud_identity(
        self, mock_share
    ):
        AssociatedEmail.objects.create(
            user=self.other, email="other.work@example.org", is_verified=True
        )
        for address in ("other.work@example.org", "Other@Cloud.Example.com"):
            invite = BucketSharingInvite.objects.create(
                owner=self.owner,
                user_contact_email=address,
                shared_bucket_name=f"bucket-{address}",
                shared_workspace_name="owner-sharing",
            )
            consume_bucket_sharing_token(self.other, invite.token)
            invite.refresh_from_db()
            self.assertEqual(invite.user, self.other, address)

    def test_unverified_address_does_not_accept(self, mock_share):
        AssociatedEmail.objects.create(
            user=self.other, email="claimed@example.org", is_verified=False
        )
        self.invite.user_contact_email = "claimed@example.org"
        self.invite.save()
        with self.assertRaises(InvitationNotAvailable):
            consume_bucket_sharing_token(self.other, self.invite.token)
        mock_share.assert_not_called()

    def test_revoked_invitation_is_not_accepted(self, mock_share):
        self.invite.is_revoked = True
        self.invite.save()
        with self.assertRaises(InvitationNotAvailable):
            consume_bucket_sharing_token(self.invitee, self.invite.token)
        mock_share.assert_not_called()

    def test_accepting_again_changes_nothing(self, mock_share):
        consume_bucket_sharing_token(self.invitee, self.invite.token)
        consume_bucket_sharing_token(self.invitee, self.invite.token)
        self.assertEqual(mock_share.call_count, 1)

    def test_owner_is_told_they_own_the_bucket(self, mock_share):
        self.invite.user_contact_email = "owner@example.com"
        self.invite.save()
        with self.assertRaises(InvitedUserIsAccountOwner):
            consume_bucket_sharing_token(self.owner, self.invite.token)
        mock_share.assert_not_called()

    def test_failed_share_leaves_the_invitation_open(self, mock_share):
        mock_share.return_value = MagicMock(
            ok=False, status_code=500, json=MagicMock(return_value={"error": "x"})
        )
        with self.assertRaises(BucketSharingFailed):
            consume_bucket_sharing_token(self.invitee, self.invite.token)
        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.user)
        self.assertFalse(self.invite.is_consumed)

    def test_malformed_tokens(self, mock_share):
        for token in ("", "not-a-token", None, 5, ["x"]):
            with self.assertRaises(InvitationNotAvailable):
                consume_bucket_sharing_token(self.invitee, token)
        mock_share.assert_not_called()


class BillingInvitationTestCase(TestCase):
    def setUp(self):
        self.owner = create_user("owner")
        self.invitee = create_user("invitee")
        self.other = create_user("other")
        self.invite = BillingAccountSharingInvite.objects.create(
            owner=self.owner,
            user_contact_email="invitee@example.com",
            billing_account_id="012345-6789AB-CDEF01",
        )

    def test_claimed_once_by_the_invitee(self):
        consume_billing_account_sharing_token(self.invitee, self.invite.token)
        with self.assertRaises(InvitationNotAvailable):
            consume_billing_account_sharing_token(self.other, self.invite.token)
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.user, self.invitee)

    def test_another_user_cannot_claim_it(self):
        with self.assertRaises(InvitationNotAvailable):
            consume_billing_account_sharing_token(self.other, self.invite.token)
        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.user)

    def test_consumed_invitation_is_not_claimed(self):
        self.invite.is_consumed = True
        self.invite.save()
        with self.assertRaises(InvitationNotAvailable):
            consume_billing_account_sharing_token(self.invitee, self.invite.token)

    def test_claiming_again_as_the_invitee_changes_nothing(self):
        consume_billing_account_sharing_token(self.invitee, self.invite.token)
        result = consume_billing_account_sharing_token(self.invitee, self.invite.token)
        self.assertEqual(result.user, self.invitee)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
@patch("environment.api.share_bucket", return_value=ok_response())
class InvitationViewsTestCase(TestCase):
    def setUp(self):
        self.owner = create_user("owner")
        self.invitee = create_user("invitee")
        self.other = create_user("other")
        self.invite = BucketSharingInvite.objects.create(
            owner=self.owner,
            user_contact_email="invitee@example.com",
            shared_bucket_name="owner-bucket",
            shared_workspace_name="owner-sharing",
            permissions="read_write",
        )

    def test_second_user_does_not_take_over_an_accepted_invitation(self, mock_share):
        """Two users post the same token: the invitee gets the share, the
        other user is refused and the invitation keeps pointing at the
        invitee."""
        answers = []
        for who in (self.invitee, self.other):
            self.client.force_login(who)
            answers.append(
                self.client.post(
                    reverse("react_views.confirm_bucket_sharing"),
                    data=json.dumps({"token": str(self.invite.token)}),
                    content_type="application/json",
                ).status_code
            )
        self.assertEqual(answers, [200, 404])
        granted = [call.kwargs["user_email"] for call in mock_share.call_args_list]
        self.assertEqual(granted, ["invitee@cloud.example.com"])
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.user, self.invitee)

    def test_html_accept_by_another_user_is_refused_with_a_message(self, mock_share):
        self.client.force_login(self.other)
        response = self.client.post(
            reverse("confirm_bucket_sharing"), {"token": str(self.invite.token)}
        )
        self.assertRedirects(
            response, reverse("research_environments"), fetch_redirect_response=False
        )
        mock_share.assert_not_called()

    def test_invitation_page_shows_the_invitation_only_to_its_invitee(self, mock_share):
        url = reverse("confirm_bucket_sharing")
        self.client.force_login(self.other)
        response = self.client.get(url, {"token": str(self.invite.token)})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["invitation_owner"])
        self.assertNotContains(response, "Accept Invitation")

        self.client.force_login(self.invitee)
        response = self.client.get(url, {"token": str(self.invite.token)})
        self.assertEqual(response.context["invitation_owner"], self.owner)
        self.assertContains(response, "Accept Invitation")

        response = self.client.get(url, {"token": "not-a-token"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["invitation_owner"])

    def test_json_invitation_details_only_for_its_invitee(self, mock_share):
        url = reverse("react_views.get_bucket_sharing_invitation")
        self.client.force_login(self.other)
        response = self.client.get(url, {"token": str(self.invite.token)})
        self.assertEqual(response.status_code, 404)
        self.client.force_login(self.invitee)
        response = self.client.get(url, {"token": str(self.invite.token)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["bucket_sharing_invite"]["id"], self.invite.id)

    def test_billing_invitation_page_and_accept(self, mock_share):
        invite = BillingAccountSharingInvite.objects.create(
            owner=self.owner,
            user_contact_email="invitee@example.com",
            billing_account_id="012345-6789AB-CDEF01",
        )
        self.client.force_login(self.other)
        response = self.client.get(
            reverse("confirm_billing_account_sharing"), {"token": str(invite.token)}
        )
        self.assertIsNone(response.context["invitation_owner"])
        response = self.client.post(
            reverse("react_views.confirm_billing_account_sharing"),
            data=json.dumps({"token": str(invite.token)}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        invite.refresh_from_db()
        self.assertIsNone(invite.user)
