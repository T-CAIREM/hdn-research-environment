"""The acting user comes from the session, and ownership is checked server-side.

Most tests here have one user act on another user's bucket, workbench or
workspace and check that nothing reaches the API.
"""

import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

import environment.urls
from environment.entities import (
    EnvironmentStatus,
    EnvironmentType,
    Region,
    ResearchEnvironment,
    ResearchWorkspace,
    SharedBucket,
    SharedWorkspace,
    SimplifiedResearchWorkspace,
    WorkspaceStatus,
)
from environment.models import (
    BillingAccountSharingInvite,
    BucketSharingInvite,
    CloudIdentity,
)
from environment.services import (
    check_collaborators_project_access,
    get_owned_workbench,
    has_shared_bucket_access,
    is_owned_billing_account_share,
    is_owned_bucket_share,
    is_workspace_owner,
)
from environment.exceptions import (
    GetAvailableEnvironmentsFailed,
    PublishedProjectAccessFailed,
)
from project.models import AccessPolicy

User = get_user_model()
PublishedProject = apps.get_model("project", "PublishedProject")
CoreProject = apps.get_model("project", "CoreProject")
ProjectType = apps.get_model("project", "ProjectType")

OWNER_WORKSPACE = "owner-workspace"
OWNER_SA = "owner-workbench-sa"
OWNER_BUCKET = "owner-bucket"


def create_user_with_cloud_identity(username: str, email: str):
    user = User.objects.create_user(
        email=email, password="pw", username=username, is_active=True
    )
    CloudIdentity.objects.create(user=user, gcp_user_id=username, email=email)
    return user


def make_project(slug: str, access_policy) -> "PublishedProject":
    resource_type, _ = ProjectType.objects.get_or_create(
        id=99, defaults={"name": "Test type", "description": "Test type"}
    )
    return PublishedProject.objects.create(
        core_project=CoreProject.objects.create(),
        resource_type=resource_type,
        title=slug,
        slug=slug,
        submission_slug=slug,
        version="1.0",
        access_policy=access_policy,
    )


def make_workbench(service_account_name=OWNER_SA, project=None, owner="owner"):
    return ResearchEnvironment(
        gcp_identifier="workbench-1",
        dataset_identifier="dataset-group",
        url=None,
        workspace_name=OWNER_WORKSPACE,
        status=EnvironmentStatus.RUNNING,
        cpu=2,
        memory=8,
        region=Region.US_CENTRAL,
        type=EnvironmentType.COLLABORATIVE,
        project=project,
        machine_type="n1-standard-2",
        disk_size=0,
        gpu_accelerator_type=None,
        service_account_name=service_account_name,
        workbench_owner_username=owner,
        rstudio_ssl_certificate_expiration_date=None,
    )


def make_workspace(workbenches=(), is_owner=True, gcp_project_id=OWNER_WORKSPACE):
    return ResearchWorkspace(
        gcp_project_id=gcp_project_id,
        gcp_billing_id="billing",
        status=WorkspaceStatus.CREATED,
        is_owner=is_owner,
        workbenches=list(workbenches),
    )


def make_shared_workspaces(bucket_name=OWNER_BUCKET, is_owner=False, is_admin=False):
    return [
        SharedWorkspace(
            gcp_project_id="sharing-workspace",
            gcp_billing_id="billing",
            is_owner=is_owner,
            status=WorkspaceStatus.CREATED,
            buckets=[
                SharedBucket(name=bucket_name, is_owner=is_owner, is_admin=is_admin)
            ],
        )
    ]


def react_view_patterns():
    return [
        pattern
        for pattern in environment.urls.urlpatterns
        if getattr(pattern.callback, "__module__", "") == "environment.react_views"
    ]


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class EveryJsonViewUsesTheSessionUserTestCase(TestCase):
    def test_every_json_route_is_wrapped(self):
        patterns = react_view_patterns()
        self.assertGreaterEqual(len(patterns), 40)
        unwrapped = [
            pattern.name
            for pattern in patterns
            if not getattr(pattern.callback, "session_user_only", False)
        ]
        self.assertEqual(unwrapped, [])

    def test_no_json_view_looks_up_a_user_by_client_id(self):
        import inspect

        import environment.react_views as react_views

        source = inspect.getsource(react_views)
        self.assertNotIn("User.objects.get(", source)
        self.assertNotIn('get("user_id")', source)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ClientSuppliedUserIdTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity("owner", "owner@example.com")
        self.other = create_user_with_cloud_identity("other", "other@example.com")
        self.client.force_login(self.user)

    @patch("environment.services.get_workspaces_list", return_value=[])
    def test_get_with_another_users_id_is_refused(self, mock_list):
        response = self.client.get(
            reverse("react_views.get_workspaces_list"), {"user_id": self.other.id}
        )
        self.assertEqual(response.status_code, 403)
        mock_list.assert_not_called()

    @patch("environment.services.get_workspaces_list", return_value=[])
    def test_get_with_own_id_uses_session_user(self, mock_list):
        response = self.client.get(
            reverse("react_views.get_workspaces_list"), {"user_id": self.user.id}
        )
        self.assertEqual(response.status_code, 200)
        mock_list.assert_called_once_with(self.user)

    @patch("environment.services.get_workspaces_list", return_value=[])
    def test_get_without_id_uses_session_user(self, mock_list):
        response = self.client.get(reverse("react_views.get_workspaces_list"))
        self.assertEqual(response.status_code, 200)
        mock_list.assert_called_once_with(self.user)

    @patch("environment.services.delete_environment")
    def test_json_body_with_another_users_id_is_refused(self, mock_delete):
        response = self.client.delete(
            reverse("react_views.delete_research_environment"),
            data=json.dumps(
                {
                    "user_id": self.other.id,
                    "gcp_project_id": "p",
                    "environment_type": "jupyter",
                    "instance_id": "i",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        mock_delete.assert_not_called()

    @patch("environment.services.delete_environment")
    def test_json_body_acts_as_session_user(self, mock_delete):
        response = self.client.delete(
            reverse("react_views.delete_research_environment"),
            data=json.dumps(
                {
                    "user_id": self.user.id,
                    "gcp_project_id": "p",
                    "environment_type": "jupyter",
                    "instance_id": "i",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(mock_delete.call_args.kwargs["user"], self.user)

    @patch("environment.services.get_running_workflows")
    def test_string_id_of_own_user_is_accepted(self, mock_workflows):
        mock_workflows.return_value.values.return_value = []
        response = self.client.get(
            reverse("react_views.get_workflows"), {"user_id": str(self.user.id)}
        )
        self.assertEqual(response.status_code, 200)
        mock_workflows.assert_called_once_with(self.user)

    def test_anonymous_request_is_sent_to_login(self):
        self.client.logout()
        response = self.client.get(
            reverse("react_views.get_workspaces_list"), {"user_id": self.user.id}
        )
        self.assertEqual(response.status_code, 302)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class SharedBucketOwnershipTestCase(TestCase):
    """One user acting on another user's shared bucket."""

    def setUp(self):
        self.owner = create_user_with_cloud_identity("owner", "owner@example.com")
        self.other = create_user_with_cloud_identity("other", "other@example.com")

    @patch("environment.services.invite_user_to_shared_bucket")
    @patch("environment.services.get_shared_workspaces_list")
    def test_json_share_of_someone_elses_bucket_is_refused(
        self, mock_shared_workspaces, mock_invite
    ):
        # The caller names the owner as the acting user: refused outright.
        self.client.force_login(self.other)
        url = reverse(
            "react_views.share_bucket",
            kwargs={
                "shared_workspace_name": "sharing-workspace",
                "shared_bucket_name": OWNER_BUCKET,
            },
        )
        body = {
            "user_id": self.owner.id,
            "user_email": "x@example.com",
            "user_permissions": "read_write",
        }
        response = self.client.post(
            url, data=json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.status_code, 403)

        # Without the owner's id the session user is used, who does not own it.
        mock_shared_workspaces.return_value = make_shared_workspaces(is_owner=False)
        del body["user_id"]
        response = self.client.post(
            url, data=json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.status_code, 404)
        mock_shared_workspaces.assert_called_once_with(self.other)
        mock_invite.assert_not_called()

    @patch("environment.services.delete_shared_bucket")
    @patch("environment.services.get_shared_workspaces_list")
    def test_html_delete_of_someone_elses_bucket_is_refused(
        self, mock_shared_workspaces, mock_delete
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces(
            is_owner=False, is_admin=True
        )
        self.client.force_login(self.other)
        response = self.client.delete(
            reverse("delete_shared_bucket"),
            data=json.dumps({"bucket_name": OWNER_BUCKET}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        mock_delete.assert_not_called()

    @patch("environment.services.delete_shared_bucket")
    @patch("environment.services.get_shared_workspaces_list")
    def test_html_delete_by_owner_sends_owner(
        self, mock_shared_workspaces, mock_delete
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces(is_owner=True)
        self.client.force_login(self.owner)
        response = self.client.delete(
            reverse("delete_shared_bucket"),
            data=json.dumps({"bucket_name": OWNER_BUCKET}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        mock_delete.assert_called_once_with(bucket_name=OWNER_BUCKET, user=self.owner)

    @patch("environment.services.delete_shared_bucket")
    @patch("environment.services.get_shared_workspaces_list")
    def test_json_delete_of_someone_elses_bucket_is_refused(
        self, mock_shared_workspaces, mock_delete
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces(is_owner=False)
        self.client.force_login(self.other)
        response = self.client.delete(
            reverse("react_views.delete_shared_bucket"),
            data=json.dumps({"bucket_name": OWNER_BUCKET}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        mock_delete.assert_not_called()

    @patch("environment.services.get_shared_bucket_content", return_value=[])
    @patch("environment.services.revoke_shared_bucket_access")
    @patch("environment.services.get_shared_workspaces_list")
    def test_revoke_of_a_share_on_another_bucket_is_refused(
        self, mock_shared_workspaces, mock_revoke, _content
    ):
        # "other" owns their own bucket and tries to revoke a share of the
        # owner's bucket through it.
        others_share = BucketSharingInvite.objects.create(
            owner=self.owner,
            user_contact_email="x@example.com",
            shared_bucket_name=OWNER_BUCKET,
            shared_workspace_name="sharing-workspace",
            permissions="read",
        )
        mock_shared_workspaces.return_value = make_shared_workspaces(
            bucket_name="other-bucket", is_owner=True
        )
        self.client.force_login(self.other)
        response = self.client.post(
            reverse(
                "react_views.revoke_shared_bucket_access",
                kwargs={"shared_bucket_name": "other-bucket"},
            ),
            data=json.dumps({"share_id": others_share.id}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse(
                "manage_shared_bucket",
                kwargs={
                    "shared_workspace_name": "sharing-workspace",
                    "shared_bucket_name": "other-bucket",
                },
            ),
            {"action": "revoke_access", "share_id": others_share.id},
        )
        self.assertEqual(response.status_code, 404)
        mock_revoke.assert_not_called()

    @patch("environment.services.revoke_shared_bucket_access")
    @patch("environment.services.get_shared_workspaces_list")
    def test_owner_revokes_own_share(self, mock_shared_workspaces, mock_revoke):
        share = BucketSharingInvite.objects.create(
            owner=self.owner,
            user_contact_email="x@example.com",
            shared_bucket_name=OWNER_BUCKET,
            shared_workspace_name="sharing-workspace",
            permissions="read",
        )
        mock_shared_workspaces.return_value = make_shared_workspaces(is_owner=True)
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse(
                "react_views.revoke_shared_bucket_access",
                kwargs={"shared_bucket_name": OWNER_BUCKET},
            ),
            data=json.dumps({"share_id": share.id}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        mock_revoke.assert_called_once_with(share.id)

    @patch("environment.services.consume_bucket_sharing_token")
    def test_json_confirm_reads_token_from_body_and_acts_as_session_user(
        self, mock_consume
    ):
        self.client.force_login(self.other)
        response = self.client.post(
            reverse("react_views.confirm_bucket_sharing"),
            data=json.dumps({"token": "abc"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        mock_consume.assert_called_once_with(user=self.other, token="abc")


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class BillingShareOwnershipTestCase(TestCase):
    def setUp(self):
        self.owner = create_user_with_cloud_identity("owner", "owner@example.com")
        self.other = create_user_with_cloud_identity("other", "other@example.com")

    @patch("environment.services.revoke_billing_account_access")
    @patch("environment.services.is_billing_account_owner", return_value=True)
    def test_revoke_of_another_owners_share_is_refused(self, _owner, mock_revoke):
        share = BillingAccountSharingInvite.objects.create(
            owner=self.owner,
            billing_account_id="owners-account",
            user_contact_email="x@example.com",
        )
        self.client.force_login(self.other)
        response = self.client.post(
            reverse(
                "react_views.revoke_billing_account_access",
                kwargs={"billing_account_id": "others-account"},
            ),
            data=json.dumps({"share_id": share.id}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            reverse(
                "manage_billing_account",
                kwargs={"billing_account_id": "others-account"},
            ),
            {"action": "revoke_access", "share_id": share.id},
        )
        self.assertEqual(response.status_code, 404)
        mock_revoke.assert_not_called()

    @patch("environment.services.consume_billing_account_sharing_token")
    def test_json_billing_confirm_uses_billing_token(self, mock_consume):
        self.client.force_login(self.other)
        response = self.client.post(
            reverse("react_views.confirm_billing_account_sharing"),
            data=json.dumps({"token": "abc"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        mock_consume.assert_called_once_with(user=self.other, token="abc")


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class WorkbenchOwnershipTestCase(TestCase):
    """One user acting on another user's workbench (A6)."""

    def setUp(self):
        self.owner = create_user_with_cloud_identity("owner", "owner@example.com")
        self.other = create_user_with_cloud_identity("other", "other@example.com")
        self.dataset = make_project("workbench-dataset", AccessPolicy.RESTRICTED)
        self.open_dataset = make_project("open-dataset", AccessPolicy.OPEN)

    def html_url(self, owner_username, project_id):
        return reverse(
            "manage_collaborative_environment",
            kwargs={
                "workspace_project_id": OWNER_WORKSPACE,
                "environment_name": "workbench-1",
                "workbench_owner_username": owner_username,
                "service_account_name": OWNER_SA,
                "project_id": project_id,
            },
        )

    @patch("environment.services.add_workbench_collaborator")
    @patch("environment.services.get_workspaces_list")
    def test_html_owner_name_in_url_no_longer_grants_access(
        self, mock_workspaces, mock_add
    ):
        # "other" puts their own username in the URL; their workspace list
        # holds no workbench with that service account.
        mock_workspaces.return_value = [
            make_workspace(gcp_project_id="others-workspace")
        ]
        self.client.force_login(self.other)
        response = self.client.post(
            self.html_url("other", self.open_dataset.id),
            {"action": "add_collaborator", "collaborator_email": "other@example.com"},
        )
        self.assertRedirects(
            response, reverse("research_environments"), fetch_redirect_response=False
        )
        mock_workspaces.assert_called_with(self.other)
        mock_add.assert_not_called()

    @patch("environment.services.add_workbench_collaborator")
    @patch("environment.services.get_workspaces_list")
    def test_html_workbench_in_a_workspace_the_user_does_not_own_is_refused(
        self, mock_workspaces, mock_add
    ):
        # A collaborator sees the owner's workbench in their list, under a
        # workspace they do not own: still no management access.
        mock_workspaces.return_value = [
            make_workspace([make_workbench(project=self.dataset)], is_owner=False)
        ]
        self.client.force_login(self.other)
        response = self.client.post(
            self.html_url("owner", self.dataset.id),
            {"action": "add_collaborator", "collaborator_email": "x@example.com"},
        )
        self.assertEqual(response.status_code, 302)
        mock_add.assert_not_called()

    @patch("environment.services.add_workbench_collaborator")
    @patch("environment.services.get_workbench_notifications", return_value=[])
    @patch("environment.services.get_workbench_collaborators", return_value=[])
    @patch("environment.services.get_workspaces_list")
    def test_html_collaborator_check_uses_the_workbench_dataset_not_the_url(
        self, mock_workspaces, _collaborators, _notifications, mock_add
    ):
        mock_workspaces.return_value = [
            make_workspace([make_workbench(project=self.dataset)])
        ]
        # The URL names an open dataset the collaborator can reach; the
        # workbench's own dataset is restricted and they hold no DUA.
        self.client.force_login(self.owner)
        response = self.client.post(
            self.html_url("owner", self.open_dataset.id),
            {"action": "add_collaborator", "collaborator_email": "other@example.com"},
        )
        self.assertEqual(response.status_code, 200)
        mock_add.assert_not_called()

    @patch("environment.services.add_workbench_collaborator")
    @patch("environment.services.get_workbench_notifications", return_value=[])
    @patch("environment.services.get_workbench_collaborators", return_value=[])
    @patch("environment.services.get_workspaces_list")
    def test_html_owner_adds_entitled_collaborator(
        self, mock_workspaces, _collaborators, _notifications, mock_add
    ):
        mock_workspaces.return_value = [
            make_workspace([make_workbench(project=self.open_dataset)])
        ]
        self.client.force_login(self.owner)
        response = self.client.post(
            self.html_url("owner", self.open_dataset.id),
            {"action": "add_collaborator", "collaborator_email": "other@example.com"},
        )
        self.assertEqual(response.status_code, 302)
        mock_add.assert_called_once_with(
            workspace_project_id=OWNER_WORKSPACE,
            service_account_name=OWNER_SA,
            collaborator_email="other@example.com",
        )

    @patch("environment.services.add_workbench_collaborator")
    @patch("environment.services.get_workspaces_list")
    def test_json_add_collaborator_to_someone_elses_workbench_is_refused(
        self, mock_workspaces, mock_add
    ):
        mock_workspaces.return_value = [
            make_workspace(gcp_project_id="others-workspace")
        ]
        self.client.force_login(self.other)
        response = self.client.post(
            reverse(
                "react_views.add_collaborator",
                kwargs={
                    "workspace_project_id": OWNER_WORKSPACE,
                    "service_account_name": OWNER_SA,
                },
            ),
            data=json.dumps(
                {
                    "workbench_owner_username": "other",
                    "collaborator_email": "other@example.com",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        mock_add.assert_not_called()

    @patch("environment.services.add_workbench_collaborator")
    @patch("environment.services.get_workspaces_list")
    def test_json_add_collaborator_checks_workbench_dataset(
        self, mock_workspaces, mock_add
    ):
        mock_workspaces.return_value = [
            make_workspace([make_workbench(project=self.dataset)])
        ]
        self.client.force_login(self.owner)
        url = reverse(
            "react_views.add_collaborator",
            kwargs={
                "workspace_project_id": OWNER_WORKSPACE,
                "service_account_name": OWNER_SA,
            },
        )
        response = self.client.post(
            url,
            data=json.dumps({"collaborator_email": "other@example.com"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        mock_add.assert_not_called()

    @patch("environment.services.remove_workbench_collaborator")
    @patch("environment.services.clear_all_notifications")
    @patch("environment.services.get_workspaces_list")
    def test_json_remove_and_clear_on_someone_elses_workbench_are_refused(
        self, mock_workspaces, mock_clear, mock_remove
    ):
        mock_workspaces.return_value = []
        self.client.force_login(self.other)
        kwargs = {
            "workspace_project_id": OWNER_WORKSPACE,
            "service_account_name": OWNER_SA,
        }
        response = self.client.post(
            reverse("react_views.remove_collaborator", kwargs=kwargs),
            data=json.dumps(
                {"workbench_owner_username": "other", "collaborator_email": "a@b.c"}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            reverse("react_views.clear_all_notifications", kwargs=kwargs),
            data=json.dumps({"workbench_owner_username": "other"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.get(
            reverse(
                "react_views.get_collaborative_environment",
                kwargs={**kwargs, "environment_name": "workbench-1"},
            ),
            {"workbench_owner_username": "other"},
        )
        self.assertEqual(response.status_code, 403)
        mock_remove.assert_not_called()
        mock_clear.assert_not_called()

    @patch("environment.services.mark_notification_as_viewed")
    @patch("environment.services.get_workbench_notifications")
    @patch("environment.services.get_workspaces_list")
    def test_json_mark_viewed_only_for_own_workbench_notifications(
        self, mock_workspaces, mock_notifications, mock_mark
    ):
        mock_workspaces.return_value = [make_workspace([make_workbench()])]
        mock_notifications.return_value = [{"id": 7}]
        mock_mark.return_value = True
        self.client.force_login(self.owner)
        url = reverse("react_views.mark_notification_viewed")
        body = {
            "workspace_project_id": OWNER_WORKSPACE,
            "service_account_name": OWNER_SA,
            "notification_id": 8,
        }
        response = self.client.post(
            url, data=json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.status_code, 403)
        mock_mark.assert_not_called()

        body["notification_id"] = 7
        response = self.client.post(
            url, data=json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        mock_mark.assert_called_once_with(7)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class WorkspaceBillingOwnershipTestCase(TestCase):
    def setUp(self):
        self.other = create_user_with_cloud_identity("other", "other@example.com")
        self.client.force_login(self.other)

    @patch("environment.services.update_workspace_billing_account")
    @patch("environment.services.get_billing_accounts_list")
    @patch("environment.services.get_workspaces_list")
    def test_billing_change_on_someone_elses_workspace_is_refused(
        self, mock_workspaces, mock_billing, mock_update
    ):
        mock_workspaces.return_value = [
            make_workspace(gcp_project_id="others-workspace")
        ]
        mock_billing.return_value = [{"id": "acc", "name": "Mine", "is_owner": True}]
        response = self.client.post(
            reverse("react_views.update_workspace_billing_account"),
            data=json.dumps(
                {"workspace_project_id": OWNER_WORKSPACE, "billing_account_id": "acc"}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            reverse(
                "update_workspace_billing_account",
                kwargs={
                    "workspace_project_id": OWNER_WORKSPACE,
                    "current_billing_account_id": "none",
                },
            ),
            {"workspace_project_id": OWNER_WORKSPACE, "billing_account_id": "acc"},
        )
        self.assertRedirects(
            response, reverse("research_environments"), fetch_redirect_response=False
        )
        mock_update.assert_not_called()

    @patch("environment.services.update_workspace_billing_account")
    @patch("environment.services.get_billing_accounts_list")
    @patch("environment.services.get_workspaces_list")
    def test_body_cannot_swap_the_checked_workspace(
        self, mock_workspaces, mock_billing, mock_update
    ):
        mock_workspaces.return_value = [
            make_workspace(gcp_project_id="others-workspace")
        ]
        mock_billing.return_value = [{"id": "acc", "name": "Mine", "is_owner": True}]
        response = self.client.post(
            reverse(
                "update_workspace_billing_account",
                kwargs={
                    "workspace_project_id": "others-workspace",
                    "current_billing_account_id": "none",
                },
            ),
            {"workspace_project_id": OWNER_WORKSPACE, "billing_account_id": "acc"},
        )
        self.assertEqual(response.status_code, 302)
        mock_update.assert_called_once_with("others-workspace", "acc")


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class JsonWorkbenchCreationEntitlementTestCase(TestCase):
    """A7: the JSON creation path offers only datasets the user may access."""

    def setUp(self):
        self.user = create_user_with_cloud_identity("owner", "owner@example.com")
        self.restricted = make_project("restricted-dataset", AccessPolicy.RESTRICTED)
        self.open = make_project("open-dataset", AccessPolicy.OPEN)
        self.client.force_login(self.user)
        self.url = reverse(
            "react_views.create_research_environment",
            kwargs={"workspace_project_id": OWNER_WORKSPACE},
        )

    def post(self, project_id, **extra):
        return self.client.post(
            self.url,
            data=json.dumps({"project_id": project_id, **extra}),
            content_type="application/json",
        )

    def form_mock(self, users_list=()):
        form = MagicMock()
        form.is_valid.return_value = True
        machine_type = MagicMock(cpu=2)
        form.cleaned_data = {
            "machine_type": machine_type,
            "workspace_project_id": OWNER_WORKSPACE,
            "environment_type": "jupyter",
            "disk_size": 0,
            "gpu_accelerator": None,
            "shared_bucket": [],
            "users_list": list(users_list),
            "region": "us-central1",
        }
        return form

    @patch("environment.services.create_research_environment")
    @patch("environment.services.get_simplified_workspace")
    def test_dataset_the_user_cannot_access_is_refused(
        self, mock_workspace, mock_create
    ):
        mock_workspace.return_value = SimplifiedResearchWorkspace(
            gcp_project_id=OWNER_WORKSPACE,
            status=WorkspaceStatus.CREATED,
            owner="owner",
        )
        for project_id in (
            self.restricted.id,
            f"published:{self.restricted.id}",
            "999999",
            "not-a-number",
        ):
            response = self.post(project_id)
            self.assertEqual(response.status_code, 403, project_id)
        mock_create.assert_not_called()

    @patch("environment.react_views.CreateResearchEnvironmentForm")
    @patch("environment.services.get_workspaces_list", return_value=[])
    @patch("environment.services.create_research_environment")
    @patch("environment.services.get_simplified_workspace")
    def test_accessible_dataset_is_created(
        self, mock_workspace, mock_create, _workspaces, mock_form
    ):
        mock_workspace.return_value = SimplifiedResearchWorkspace(
            gcp_project_id=OWNER_WORKSPACE,
            status=WorkspaceStatus.CREATED,
            owner="owner",
        )
        mock_form.return_value = self.form_mock()
        response = self.post(f"published:{self.open.id}")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(mock_create.call_args.kwargs["project"], self.open)
        self.assertEqual(mock_create.call_args.kwargs["user"], self.user)

    @patch("environment.react_views.CreateResearchEnvironmentForm")
    @patch("environment.services.get_workspaces_list", return_value=[])
    @patch("environment.services.create_research_environment")
    @patch("environment.services.get_simplified_workspace")
    def test_collaborator_without_access_is_refused_at_creation(
        self, mock_workspace, mock_create, _workspaces, mock_form
    ):
        restricted_only = make_project("restricted-two", AccessPolicy.RESTRICTED)
        create_user_with_cloud_identity("collab", "collab@example.com")
        mock_workspace.return_value = SimplifiedResearchWorkspace(
            gcp_project_id=OWNER_WORKSPACE,
            status=WorkspaceStatus.CREATED,
            owner="owner",
        )
        mock_form.return_value = self.form_mock(users_list=["collab@example.com"])
        # The creator is entitled to the dataset (patched); the named
        # collaborator has a portal account but no DUA for it.
        with patch(
            "environment.services.get_available_projects",
            return_value=PublishedProject.objects.filter(id=restricted_only.id),
        ):
            response = self.post(restricted_only.id)
        self.assertEqual(response.status_code, 400)
        mock_create.assert_not_called()


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class OwnershipHelpersTestCase(TestCase):
    def setUp(self):
        self.owner = create_user_with_cloud_identity("owner", "owner@example.com")
        self.other = create_user_with_cloud_identity("other", "other@example.com")

    @patch("environment.services.get_workspaces_list")
    def test_get_owned_workbench(self, mock_workspaces):
        workbench = make_workbench()
        mock_workspaces.return_value = [make_workspace([workbench])]
        self.assertIs(
            get_owned_workbench(self.owner, OWNER_WORKSPACE, OWNER_SA), workbench
        )
        self.assertIsNone(get_owned_workbench(self.owner, OWNER_WORKSPACE, "other-sa"))
        self.assertIsNone(get_owned_workbench(self.owner, "other-ws", OWNER_SA))
        self.assertIsNone(get_owned_workbench(self.owner, OWNER_WORKSPACE, ""))
        mock_workspaces.return_value = [make_workspace([workbench], is_owner=False)]
        self.assertIsNone(get_owned_workbench(self.owner, OWNER_WORKSPACE, OWNER_SA))

    @patch("environment.services.get_workspaces_list")
    def test_ownership_fails_closed_when_the_list_cannot_load(self, mock_workspaces):
        mock_workspaces.side_effect = GetAvailableEnvironmentsFailed("down")
        self.assertIsNone(get_owned_workbench(self.owner, OWNER_WORKSPACE, OWNER_SA))
        self.assertFalse(is_workspace_owner(self.owner, OWNER_WORKSPACE))

    @patch("environment.services.get_workspaces_list")
    def test_is_workspace_owner(self, mock_workspaces):
        mock_workspaces.return_value = [
            make_workspace(gcp_project_id="mine"),
            make_workspace(gcp_project_id="theirs", is_owner=False),
        ]
        self.assertTrue(is_workspace_owner(self.owner, "mine"))
        self.assertFalse(is_workspace_owner(self.owner, "theirs"))
        self.assertFalse(is_workspace_owner(self.owner, "absent"))

    def test_has_shared_bucket_access(self):
        workspaces = make_shared_workspaces(is_owner=False, is_admin=False)
        self.assertTrue(has_shared_bucket_access(workspaces, OWNER_BUCKET))
        self.assertFalse(has_shared_bucket_access(workspaces, "elsewhere"))

    def test_is_owned_bucket_share(self):
        share = BucketSharingInvite.objects.create(
            owner=self.owner,
            user_contact_email="x@example.com",
            shared_bucket_name=OWNER_BUCKET,
            shared_workspace_name="ws",
            permissions="read",
        )
        self.assertTrue(is_owned_bucket_share(self.owner, OWNER_BUCKET, share.id))
        self.assertTrue(is_owned_bucket_share(self.owner, OWNER_BUCKET, str(share.id)))
        self.assertFalse(is_owned_bucket_share(self.other, OWNER_BUCKET, share.id))
        self.assertFalse(is_owned_bucket_share(self.owner, "elsewhere", share.id))
        self.assertFalse(is_owned_bucket_share(self.owner, OWNER_BUCKET, "x"))
        self.assertFalse(is_owned_bucket_share(self.owner, OWNER_BUCKET, None))

    def test_is_owned_billing_account_share(self):
        share = BillingAccountSharingInvite.objects.create(
            owner=self.owner,
            billing_account_id="acc",
            user_contact_email="x@example.com",
        )
        self.assertTrue(is_owned_billing_account_share(self.owner, "acc", share.id))
        self.assertFalse(is_owned_billing_account_share(self.other, "acc", share.id))
        self.assertFalse(is_owned_billing_account_share(self.owner, "b", share.id))

    def test_check_collaborators_project_access(self):
        restricted = make_project("restricted-helper", AccessPolicy.RESTRICTED)
        open_project = make_project("open-helper", AccessPolicy.OPEN)
        check_collaborators_project_access([], f"published:{restricted.id}")
        check_collaborators_project_access(
            ["other@example.com"], f"published:{open_project.id}"
        )
        with self.assertRaises(PublishedProjectAccessFailed):
            check_collaborators_project_access(
                ["other@example.com"], f"published:{restricted.id}"
            )
        with self.assertRaises(PublishedProjectAccessFailed):
            check_collaborators_project_access("other@example.com", "published:1")
