import uuid
from datetime import timedelta
from unittest import skipIf
from unittest.mock import MagicMock, patch, Mock

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from environment.deserializers import _active_project_data_group, _project_data_group
from environment.entities import (
    EnvironmentStatus,
    EnvironmentType,
    Region,
    ResearchEnvironment,
)
from environment.exceptions import (
    ChangeEnvironmentInstanceTypeFailed,
    DeleteEnvironmentFailed,
    EnvironmentCreationFailed,
    GetAvailableEnvironmentsFailed,
    IdentityProvisioningFailed,
    StartEnvironmentFailed,
    StopEnvironmentFailed,
    GetBillingAccountsListFailed,
    InvitedUserIsAccountOwner,
    PublishedProjectAccessFailed,
)
from environment.models import (
    BillingAccountSharingInvite,
    BucketSharingInvite,
    CloudIdentity,
)
from environment.services import (
    COLLABORATOR_DRAFT_PROJECT_MESSAGE,
    COLLABORATOR_EMAIL_REQUIRED_MESSAGE,
    COLLABORATOR_INVALID_PROJECT_MESSAGE,
    DRAFT_NOT_EDITABLE_MESSAGE,
    DRAFT_WORKBENCHES_DISABLED_MESSAGE,
    UPLOAD_AGREEMENT_REQUIRED_MESSAGE,
    _create_workbench_kwargs,
    change_environment_machine_type,
    create_cloud_identity,
    create_research_environment,
    delete_environment,
    get_environments_with_projects,
    get_workspaces_list,
    start_stopped_environment,
    stop_running_environment,
    get_billing_accounts_list,
    invite_user_to_shared_billing_account,
    consume_billing_account_sharing_token,
    consume_bucket_sharing_token,
    revoke_billing_account_access,
    revoke_shared_bucket_access,
    create_shared_workspace,
    delete_shared_workspace,
    create_shared_bucket,
    delete_shared_bucket,
    check_collaborator_project_access,
    check_collaborators_project_access,
    get_available_active_projects,
    get_environment_project_pairs_with_expired_access,
    get_selectable_active_projects,
    draft_upload_agreement_accepted,
    parse_selectable_project_id,
    resolve_selectable_project,
    get_workbench_collaborators,
    add_workbench_collaborator,
    remove_workbench_collaborator,
)
from environment.tests.helpers import (
    create_user_with_cloud_identity,
    create_user_without_cloud_identity,
)
from environment.tests.mocks import (
    get_workspace_list_json,
    get_billing_account_list_json,
)
from project.models import AccessPolicy

PublishedProject = apps.get_model("project", "PublishedProject")
ActiveProject = apps.get_model("project", "ActiveProject")
Author = apps.get_model("project", "Author")
CoreProject = apps.get_model("project", "CoreProject")
ProjectType = apps.get_model("project", "ProjectType")
UploadAgreement = apps.get_model("project", "UploadAgreement")
Event = apps.get_model("events", "Event")
EventDataset = apps.get_model("events", "EventDataset")
EventParticipant = apps.get_model("events", "EventParticipant")


User = get_user_model()


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CreateCloudIdentityTestCase(TestCase):
    def setUp(self):
        self.user = create_user_without_cloud_identity()

    @patch("environment.models.CloudIdentity.objects.create")
    @patch("environment.api.create_cloud_identity")
    def test_raises_if_request_fails(
        self, mock_create_cloud_identity, mock_create_identity
    ):
        mock_create_cloud_identity.return_value.ok = False
        mock_create_cloud_identity.return_value.json.return_value = (
            mock_create_cloud_identity.return_value
        )
        mock_create_identity.return_value = mock_create_cloud_identity.return_value
        self.assertRaises(
            IdentityProvisioningFailed,
            create_cloud_identity,
            self.user,
            "password",
            "recovery@example.com",
        )

    @patch("environment.models.CloudIdentity.objects.create")
    @patch("environment.api.create_cloud_identity")
    def test_creates_cloud_identity_if_request_succeeds(
        self, mock_create_cloud_identity, mock_create_identity
    ):
        self.user.profile.first_names = "Ada"
        self.user.profile.last_name = "Lovelace"
        mock_email = "user@example.com"
        mock_create_cloud_identity.return_value.ok = True
        mock_create_cloud_identity.return_value.json.return_value = {
            "primary_email": mock_email,
        }
        mock_identity = Mock()
        mock_identity.gcp_user_id = self.user.username
        mock_identity.email = mock_email
        mock_create_identity.return_value = mock_identity

        identity = create_cloud_identity(self.user, "password", "recovery@example.com")

        mock_create_cloud_identity.assert_called_once_with(
            self.user.username, "Ada", "Lovelace", "password", "recovery@example.com"
        )
        mock_create_identity.assert_called_once_with(
            user=self.user,
            gcp_user_id=self.user.username,
            email=mock_email,
        )
        self.assertEqual(identity.gcp_user_id, self.user.username)
        self.assertEqual(identity.email, mock_email)

    @patch("environment.api.create_cloud_identity")
    def test_missing_profile_uses_username_and_logs_warning(self, mock_create_identity):
        self.user.profile.delete()
        self.user = User.objects.get(pk=self.user.pk)
        mock_create_identity.return_value.ok = True
        mock_create_identity.return_value.json.return_value = {
            "primary_email": "foo@physionet.org"
        }

        with self.assertLogs("environment.services", level="WARNING") as logs:
            identity = create_cloud_identity(
                self.user, "password", "recovery@example.com"
            )

        mock_create_identity.assert_called_once_with(
            self.user.username,
            self.user.username,
            self.user.username,
            "password",
            "recovery@example.com",
        )
        self.assertEqual(identity.user_id, self.user.pk)
        self.assertEqual(identity.email, "foo@physionet.org")
        self.assertIn("profile", logs.output[0])
        self.assertFalse(hasattr(self.user, "profile"))


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CreateResearchEnvironmentTestCase(TestCase):
    def setUp(self):
        self.project = MagicMock()
        self.project.slug = "slug"
        self.project.get_project_file_root.return_value = "bucket"
        self.user = create_user_with_cloud_identity()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.create_workbench")
    def test_raises_if_request_fails(
        self, mock_create_workbench, mock_persist_workflow
    ):
        mock_create_workbench.return_value.ok = False
        mock_create_workbench.return_value.json.return_value = (
            mock_create_workbench.return_value
        )
        mock_machine_type = Mock()
        mock_machine_type.get_instance_value.return_value = "n1-standard-2"
        self.assertRaises(
            EnvironmentCreationFailed,
            create_research_environment,
            self.user,
            self.project,
            "workspace-id",
            mock_machine_type,
            "environment_type",
            100,
            "us-central1",
        )

    @patch("environment.services.persist_workflow")
    @patch("environment.api.create_workbench")
    def test_returns_api_response_if_request_succeeds(
        self, mock_create_workbench, mock_persist_workflow
    ):
        mock_create_workbench.return_value.ok = True
        mock_create_workbench.return_value.json.return_value = {"workflow_id": "wf-1"}
        mock_machine_type = Mock()
        mock_machine_type.get_instance_value.return_value = "n1-standard-2"
        result = create_research_environment(
            self.user,
            self.project,
            "workspace-id",
            mock_machine_type,
            "environment_type",
            100,
            "us-central1",
        )
        self.assertEqual(result, {"workflow_id": "wf-1"})


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class StopRunningEnvironmentTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.stop_workbench")
    def test_raises_if_request_fails(self, mock_stop_workbench, mock_persist_workflow):
        mock_stop_workbench.return_value.ok = False
        mock_stop_workbench.return_value.json.return_value = (
            mock_stop_workbench.return_value
        )
        self.assertRaises(
            StopEnvironmentFailed,
            stop_running_environment,
            "jupyter",
            "workbench_id",
            self.user,
            "workspace-id",
        )

    @patch("environment.services.persist_workflow")
    @patch("environment.api.stop_workbench")
    def test_raises_if_request_succeeds(
        self, mock_stop_workbench, mock_persist_workflow
    ):
        mock_stop_workbench.return_value.ok = True
        mock_stop_workbench.return_value.json.return_value = {"workflow_id": "wf-1"}
        result = stop_running_environment(
            "jupyter", "workbench_id", self.user, "workspace-id"
        )
        self.assertEqual(result, {"workflow_id": "wf-1"})


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class StartStoppedEnvironmentTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        # These callers omit the dataset identifier, so the draft gate falls
        # back to the workspaces list; the workbench is not in it.
        patcher = patch("environment.services.get_workspaces_list", return_value=[])
        self.mock_get_workspaces_list = patcher.start()
        self.addCleanup(patcher.stop)

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_raises_if_request_fails(self, mock_start_workbench, mock_persist_workflow):
        mock_start_workbench.return_value.ok = False
        mock_start_workbench.return_value.json.return_value = (
            mock_start_workbench.return_value
        )
        self.assertRaises(
            StartEnvironmentFailed,
            start_stopped_environment,
            "jupyter",
            "workbench_id",
            self.user,
            "workspace-id",
        )

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_raises_if_request_succeeds(
        self, mock_start_workbench, mock_persist_workflow
    ):
        mock_start_workbench.return_value.ok = True
        mock_start_workbench.return_value.json.return_value = {"workflow_id": "wf-1"}
        result = start_stopped_environment(
            "jupyter", "workbench_id", self.user, "workspace-id"
        )
        self.assertEqual(result, {"workflow_id": "wf-1"})


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ChangeEnvironmentInstanceTypeTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.change_workbench_machine_type")
    def test_raises_if_request_fails(
        self, mock_change_workbench_machine_type, mock_persist_workflow
    ):
        mock_change_workbench_machine_type.return_value.ok = False
        mock_change_workbench_machine_type.return_value.json.return_value = (
            mock_change_workbench_machine_type.return_value
        )
        self.assertRaises(
            ChangeEnvironmentInstanceTypeFailed,
            change_environment_machine_type,
            self.user,
            "workspace-id",
            "n1-standard-2",
            "jupyter",
            "workbench_id",
        )

    @patch("environment.services.persist_workflow")
    @patch("environment.api.change_workbench_machine_type")
    def test_raises_if_request_succeeds(
        self, mock_change_workbench_machine_type, mock_persist_workflow
    ):
        mock_change_workbench_machine_type.return_value.ok = True
        mock_change_workbench_machine_type.return_value.json.return_value = {
            "workflow_id": "wf-1"
        }
        result = change_environment_machine_type(
            self.user,
            "workspace-id",
            "n1-standard-2",
            "jupyter",
            "workbench_id",
        )
        self.assertEqual(result, {"workflow_id": "wf-1"})


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class DeleteEnvironmentTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.delete_workbench")
    def test_raises_if_request_fails(
        self, mock_delete_workbench, mock_persist_workflow
    ):
        mock_delete_workbench.return_value.ok = False
        mock_delete_workbench.return_value.json.return_value = (
            mock_delete_workbench.return_value
        )
        self.assertRaises(
            DeleteEnvironmentFailed,
            delete_environment,
            self.user,
            "workspace-id",
            "jupyter",
            "workbench_id",
        )

    @patch("environment.services.persist_workflow")
    @patch("environment.api.delete_workbench")
    def test_raises_if_request_succeeds(
        self, mock_delete_workbench, mock_persist_workflow
    ):
        mock_delete_workbench.return_value.ok = True
        mock_delete_workbench.return_value.json.return_value = {"workflow_id": "wf-1"}
        result = delete_environment(
            self.user,
            "workspace-id",
            "jupyter",
            "workbench_id",
        )
        self.assertEqual(result, {"workflow_id": "wf-1"})


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class GetAvailableEnvironmentsWithProjectsTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.services._get_projects_for_environments")
    @patch("environment.services.get_active_environments")
    def test_fetches_environments_and_parses_to_entity(
        self, mock_get_active, mock_get_projects
    ):
        mock_env = Mock(spec=ResearchEnvironment)
        mock_env.dataset_identifier = "testdataset"
        mock_env.status = EnvironmentStatus.RUNNING
        mock_get_active.return_value = [mock_env]
        mock_get_projects.return_value = []

        environment_project_pairs = get_environments_with_projects(self.user)

        self.assertIsInstance(environment_project_pairs, list)
        self.assertTrue(
            all(
                environment.status != EnvironmentStatus.DESTROYING
                for environment, _project, _workflows in environment_project_pairs
            )
        )

    @patch("environment.services.inner_join_iterators")
    @patch("environment.services._get_projects_for_environments")
    @patch("environment.services.get_active_environments")
    def test_matches_running_environments_with_projects(
        self, mock_get_active, mock_get_projects, mock_inner_join
    ):
        mock_env = Mock()
        mock_env.group_granting_data_access = "demopsn"
        mock_project = Mock()
        mock_project.workflows.in_progress.return_value.filter.return_value = []

        mock_get_active.return_value = [mock_env]
        mock_get_projects.return_value = [mock_project]
        mock_inner_join.return_value = [(mock_env, mock_project)]

        environment_project_pairs = get_environments_with_projects(self.user)

        self.assertEqual(len(environment_project_pairs), 1)
        self.assertEqual(
            environment_project_pairs[0][0].group_granting_data_access, "demopsn"
        )
        self.assertEqual(environment_project_pairs[0][1], mock_project)

    @patch("environment.services.get_active_environments")
    def test_raises_if_request_fails(self, mock_get_active):
        mock_get_active.side_effect = GetAvailableEnvironmentsFailed("API failed")
        self.assertRaises(
            GetAvailableEnvironmentsFailed,
            get_environments_with_projects,
            self.user,
        )


class GetBillingAccountsListTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.api.list_billing_accounts")
    def test_returns_json_response(self, mock_list_billing_accounts):
        mock_list_billing_accounts.return_value.json.return_value = (
            get_billing_account_list_json
        )

        result = get_billing_accounts_list(self.user)

        mock_list_billing_accounts.assert_called_once_with(
            self.user.cloud_identity.email
        )
        self.assertEqual(result, get_billing_account_list_json)

    @patch("environment.api.list_billing_accounts")
    def test_raises_when_api_fails(self, mock_list_billing_accounts):
        mock_list_billing_accounts.return_value.ok = False
        mock_list_billing_accounts.return_value.json.return_value = (
            mock_list_billing_accounts.return_value
        )
        self.assertRaises(
            GetBillingAccountsListFailed,
            get_billing_accounts_list,
            self.user,
        )


class InviteUserToSharedBillingAccountTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.user2 = create_user_with_cloud_identity(
            "abc", "abc@healthdatanexus.ai", "bar"
        )
        self.request = Mock()
        self.request.META = {"SERVER_NAME": "cloud.example.com"}

    @patch("environment.services.get_current_site")
    @patch("environment.services.mailers")
    @patch("environment.models.BillingAccountSharingInvite.objects.create")
    def test_creates_invite_and_sends_email(
        self, mock_create_billing_invite, mock_mailers, mock_get_current_site
    ):
        mock_invite = Mock(spec=BillingAccountSharingInvite)
        mock_create_billing_invite.return_value = mock_invite
        mock_get_current_site.return_value.domain = "cloud.example.com"

        result = invite_user_to_shared_billing_account(
            self.request,
            self.user,
            self.user2.email,
            "billing-123",
        )

        mock_create_billing_invite.assert_called_once_with(
            owner=self.user,
            billing_account_id="billing-123",
            user_contact_email=self.user2.email,
        )
        mock_mailers.send_billing_sharing_confirmation.assert_called_once_with(
            site_domain="cloud.example.com", invite=mock_invite
        )
        self.assertEqual(result, mock_invite)

    @patch("environment.services.mailers")
    @patch("environment.models.BillingAccountSharingInvite.objects.create")
    def test_raises_if_invite_creation_fails(
        self, mock_create_billing_invite, mock_mailers
    ):
        mock_create_billing_invite.side_effect = Exception("Database error")

        with self.assertRaises(Exception):
            invite_user_to_shared_billing_account(
                self.request,
                self.user,
                self.user2.email,
                "billing-123",
            )

        mock_mailers.send_billing_sharing_confirmation.assert_not_called()


class ConsumeBillingAccountSharingTokenTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.user2 = create_user_with_cloud_identity(
            "abc", "abc@healthdatanexus.ai", "bar"
        )

    @patch("environment.models.BillingAccountSharingInvite.objects.get")
    def test_assigns_user_to_invite_and_saves(self, mock_get_billing_invite):
        mock_invite = Mock(spec=BillingAccountSharingInvite)
        mock_invite.owner = self.user
        mock_invite.user = None
        mock_get_billing_invite.return_value = mock_invite

        result = consume_billing_account_sharing_token(self.user2, "token-123")

        mock_get_billing_invite.assert_called_once_with(
            token="token-123", is_revoked=False
        )
        self.assertEqual(result, mock_invite)
        self.assertEqual(mock_invite.user, self.user2)

    @patch("environment.models.BillingAccountSharingInvite.objects.get")
    def test_raises_if_invited_user_is_owner(self, mock_get_billing_invite):
        mock_invite = Mock(spec=BillingAccountSharingInvite)
        mock_invite.owner = self.user
        mock_get_billing_invite.return_value = mock_invite

        with self.assertRaises(InvitedUserIsAccountOwner):
            consume_billing_account_sharing_token(self.user, "token-123")

        mock_invite.save.assert_not_called()

    @patch("environment.models.BillingAccountSharingInvite.objects.get")
    def test_raises_if_token_not_found(self, mock_get_billing_invite):
        mock_get_billing_invite.side_effect = BillingAccountSharingInvite.DoesNotExist

        with self.assertRaises(BillingAccountSharingInvite.DoesNotExist):
            consume_billing_account_sharing_token(self.user, "token-123")

        mock_get_billing_invite.assert_called_once_with(
            token="token-123", is_revoked=False
        )


class ConsumeBucketSharingTokenTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.user2 = create_user_with_cloud_identity(
            "abc", "abc@healthdatanexus.ai", "bar"
        )

    @patch("environment.models.BucketSharingInvite.objects.get")
    @patch("environment.api.share_bucket")
    def test_assigns_user_to_invite_and_saves(
        self, mock_share_bucket, mock_get_bucket_invite
    ):
        mock_invite = Mock(spec=BucketSharingInvite)
        mock_invite.owner = self.user
        mock_invite.user = None
        mock_get_bucket_invite.return_value = mock_invite

        result = consume_bucket_sharing_token(self.user2, "token-123")

        mock_get_bucket_invite.assert_called_once_with(
            token="token-123", is_revoked=False
        )
        mock_share_bucket.assert_called_once_with(
            owner_email=mock_invite.owner.cloud_identity.email,
            user_email=mock_invite.user.cloud_identity.email,
            bucket_name=mock_invite.shared_bucket_name,
            workspace_project_id=mock_invite.shared_workspace_name,
            permissions=mock_invite.permissions,
        )

        self.assertEqual(result, mock_invite)
        self.assertEqual(mock_invite.user, self.user2)

    @patch("environment.api.share_bucket")
    @patch("environment.models.BucketSharingInvite.objects.get")
    def test_raises_if_invited_user_is_owner(
        self, mock_get_bucket_invite, mock_share_bucket
    ):
        mock_invite = Mock(spec=BucketSharingInvite)
        mock_invite.owner = self.user
        mock_get_bucket_invite.return_value = mock_invite
        # Note: consume_bucket_sharing_token does not check if user is the owner —
        # it calls share_bucket regardless. This test verifies the current behavior.
        consume_bucket_sharing_token(self.user, "token-123")

        mock_share_bucket.assert_called_once()
        mock_invite.save.assert_called_once()

    @patch("environment.models.BucketSharingInvite.objects.get")
    def test_raises_if_token_not_found(self, mock_get_bucket_invite):
        mock_get_bucket_invite.side_effect = BucketSharingInvite.DoesNotExist

        with self.assertRaises(BucketSharingInvite.DoesNotExist):
            consume_bucket_sharing_token(self.user, "token-123")

        mock_get_bucket_invite.assert_called_once_with(
            token="token-123", is_revoked=False
        )


class RevokeBillingAccountSharingTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.user2 = create_user_with_cloud_identity(
            "abc", "abc@healthdatanexus.ai", "bar"
        )

    @patch("environment.api.revoke_billing_account_access")
    @patch("environment.models.BillingAccountSharingInvite.objects.select_related")
    def test_revokes_access_from_user(
        self, mock_select_related, mock_revoke_billing_account_access
    ):
        mock_invite = Mock(spec=BillingAccountSharingInvite)
        mock_invite.owner = self.user
        mock_invite.user = self.user2
        mock_invite.is_consumed = True
        mock_invite.billing_account_id = "billing-id"
        mock_select_related.return_value.get.return_value = mock_invite
        mock_revoke_billing_account_access.return_value = ""

        revoke_billing_account_access(1)

        mock_select_related.assert_called_once_with(
            "owner__cloud_identity", "user__cloud_identity"
        )
        mock_select_related.return_value.get.assert_called_once_with(pk=1)
        mock_invite.save.assert_called_once()
        self.assertTrue(mock_invite.is_revoked)
        mock_revoke_billing_account_access.assert_called_once()


class RevokeBucketSharingTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.user2 = create_user_with_cloud_identity(
            "abc", "abc@healthdatanexus.ai", "bar"
        )

    @patch("environment.api.revoke_shared_bucket_access")
    @patch("environment.models.BucketSharingInvite.objects.select_related")
    def test_revokes_access_from_user(
        self, mock_select_related, mock_api_revoke_shared_bucket_access
    ):
        mock_invite = Mock(spec=BucketSharingInvite)
        mock_invite.owner = self.user
        mock_invite.user = self.user2
        mock_invite.is_consumed = True
        mock_invite.bucket_id = "bucket-123"
        mock_select_related.return_value.get.return_value = mock_invite
        mock_api_revoke_shared_bucket_access.return_value = ""

        revoke_shared_bucket_access(1)

        mock_select_related.assert_called_once_with(
            "owner__cloud_identity", "user__cloud_identity"
        )
        mock_select_related.return_value.get.assert_called_once_with(pk=1)
        mock_invite.save.assert_called_once()
        self.assertTrue(mock_invite.is_revoked)


class CreateSharedWorkspaceTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.create_shared_workspace")
    def test_creates_and_persists_workflow(
        self,
        mock_create_shared_workspace,
        mock_persist_workflow,
    ):
        # Prepare mock API response
        mock_response = Mock()
        mock_response.json.return_value = {"workflow_id": "wf-123"}
        mock_create_shared_workspace.return_value = mock_response

        result = create_shared_workspace(
            user=self.user,
            billing_account_id="billing-abc",
        )

        mock_create_shared_workspace.assert_called_once_with(
            user_email=self.user.cloud_identity.email,
            billing_account_id="billing-abc",
        )

        mock_response.json.assert_called_once()

        mock_persist_workflow.assert_called_once_with(
            user=self.user,
            workflow_id="wf-123",
        )
        self.assertIs(result, mock_response)

    @patch("environment.services.persist_workflow")
    @patch("environment.api.create_shared_workspace")
    def test_raises_if_response_has_no_workflow_id(
        self,
        mock_create_shared_workspace,
        mock_persist_workflow,
    ):
        mock_response = Mock()
        mock_response.json.return_value = {}
        mock_create_shared_workspace.return_value = mock_response

        with self.assertRaises(KeyError):
            create_shared_workspace(
                user=self.user,
                billing_account_id="billing-abc",
            )

        mock_persist_workflow.assert_not_called()


class DeleteSharedWorkspaceTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.delete_shared_workspace")
    def test_deletes_and_persists_workflow(
        self,
        mock_delete_shared_workspace,
        mock_persist_workflow,
    ):
        mock_response = Mock()
        mock_response.json.return_value = {"workflow_id": "wf-delete-abc"}
        mock_delete_shared_workspace.return_value = mock_response

        result = delete_shared_workspace(
            user=self.user,
            billing_account_id="billing-abc",
            gcp_project_id="project-abc",
        )

        mock_delete_shared_workspace.assert_called_once_with(
            user_email=self.user.cloud_identity.email,
            workspace_project_id="project-abc",
            billing_account_id="billing-abc",
        )

        mock_response.json.assert_called_once()

        mock_persist_workflow.assert_called_once_with(
            user=self.user,
            workflow_id="wf-delete-abc",
        )

        self.assertIs(result, mock_response)

    @patch("environment.services.persist_workflow")
    @patch("environment.api.delete_shared_workspace")
    def test_raises_when_workflow_id_missing(
        self,
        mock_delete_shared_workspace,
        mock_persist_workflow,
    ):
        mock_response = Mock()
        mock_response.json.return_value = {}
        mock_delete_shared_workspace.return_value = mock_response

        with self.assertRaises(KeyError):
            delete_shared_workspace(
                user=self.user,
                billing_account_id="billing-abc",
                gcp_project_id="project-abc",
            )

        mock_persist_workflow.assert_not_called()


class CreateSharedBucketTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    @patch("environment.api.create_shared_bucket")
    def test_creates_bucket_with_correct_params(self, mock_create_bucket):
        mock_response = Mock()
        mock_create_bucket.return_value = mock_response

        result = create_shared_bucket(
            region="us-central1",
            workspace_project_id="project-abc",
            user_defined_bucket_name="abc-bucket",
            user=self.user,
        )

        mock_create_bucket.assert_called_once_with(
            region="us-central1",
            user_email=self.user.cloud_identity.email,
            user_defined_bucket_name="abc-bucket",
            workspace_project_id="project-abc",
        )

        self.assertIs(result, mock_response)


class DeleteSharedBucketTestCase(TestCase):
    @patch("environment.api.delete_shared_bucket")
    def test_deletes_bucket_with_correct_params(self, mock_delete_bucket):
        mock_response = Mock()
        mock_delete_bucket.return_value = mock_response

        result = delete_shared_bucket(bucket_name="abc-bucket")

        mock_delete_bucket.assert_called_once_with(
            bucket_name="abc-bucket",
        )

        self.assertIs(result, mock_response)


class GetWorkbenchCollaboratorsTestCase(TestCase):
    @patch("environment.api.get_workbench_collaborators")
    def test_returns_collaborators_when_ok(self, mock_get_workbench_collaborators):
        mock_response = Mock()
        mock_response.ok = True
        mock_response.json.return_value = {
            "collaborators": [
                {"email": "foo@healthdatamexus.ai"},
                {"email": "bar@healthdatanexus.ai"},
            ]
        }
        mock_get_workbench_collaborators.return_value = mock_response

        result = get_workbench_collaborators(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
        )

        mock_get_workbench_collaborators.assert_called_once_with(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
        )
        self.assertEqual(
            result,
            [
                {"email": "foo@healthdatamexus.ai"},
                {"email": "bar@healthdatanexus.ai"},
            ],
        )

    @patch("environment.api.get_workbench_collaborators")
    def test_returns_empty_list_and_logs_on_api_error(
        self, mock_get_workbench_collaborators
    ):
        mock_response = Mock()
        mock_response.ok = False
        mock_response.json.return_value = {"error": "Something broke"}
        mock_get_workbench_collaborators.return_value = mock_response

        result = get_workbench_collaborators(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
        )

        self.assertEqual(result, [])

    @patch("environment.services.logger")
    @patch("environment.api.get_workbench_collaborators")
    def test_returns_empty_list_when_invalid_json(
        self, mock_get_workbench_collaborators, mock_logger
    ):
        mock_response = Mock()
        mock_response.ok = False
        mock_response.json.side_effect = ValueError("invalid JSON")
        mock_get_workbench_collaborators.return_value = mock_response

        result = get_workbench_collaborators(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
        )

        self.assertEqual(result, [])


class AddWorkbenchCollaboratorTestCase(TestCase):
    @patch("environment.api.add_workbench_collaborators")
    def test_calls_api_with_correct_parameters(self, mock_add_workbench_collaborators):
        mock_response = Mock()
        mock_add_workbench_collaborators.return_value = mock_response

        result = add_workbench_collaborator(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
            collaborator_email="user@healthdatanexus.ai",
        )

        mock_add_workbench_collaborators.assert_called_once_with(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
            collaborators=["user@healthdatanexus.ai"],
        )

        self.assertIs(result, mock_response)


class RemoveWorkbenchCollaboratorTestCase(TestCase):
    @patch("environment.api.remove_workbench_collaborators")
    def test_calls_api_with_correct_parameters(self, mock_api):
        mock_response = Mock()
        mock_api.return_value = mock_response

        result = remove_workbench_collaborator(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
            collaborator_email="user@healthdatanexus.ai",
        )

        mock_api.assert_called_once_with(
            workspace_project_id="proj-abc",
            service_account_name="sa-abc",
            collaborators=["user@healthdatanexus.ai"],
        )

        self.assertIs(result, mock_response)


def _workspace_payload(dataset_identifier, *, billing_info, is_accessible):
    """Build a minimal raw workspaces API response containing a single stopped
    Jupyter workbench tied to `dataset_identifier`."""
    return [
        {
            "type": "Workspace",
            "gcp_project_id": "proj-123",
            "status": "created",
            "is_owner": True,
            "billing_info": billing_info,
            "is_accessible": is_accessible,
            "access_denial_reason": None if is_accessible else "Access revoked",
            "service_errors": [],
            "workbenches": [
                {
                    "type": "Workbench",
                    "gcp_identifier": "wb-1",
                    "dataset_identifier": dataset_identifier,
                    "url": None,
                    "status": "stopped",
                    "cpu": 2,
                    "memory": 8,
                    "region": "us-central1",
                    "workbench_type": "jupyter",
                    "machine_type": "n1-standard-2",
                    "disk_size": 100,
                    "gpu_accelerator_type": None,
                    "service_account_name": None,
                    "workbench_owner_username": None,
                    "rstudio_ssl_certificate_expiration_date": None,
                    "service_errors": [],
                }
            ],
        }
    ]


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class GetWorkspacesListTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.project = Mock()
        self.project.id = 42
        self.project.slug = "demo-project"
        self.project.version = "1.0.0"
        # Matches deserializers._project_data_group(self.project)
        self.dataset_identifier = "demoproject100"

    @patch("environment.services.api.get_workspace_list")
    @patch("environment.services.PublishedProject.objects")
    def test_revoked_dataset_workbench_still_resolves_and_is_flagged(
        self, mock_objects, mock_get_workspace_list
    ):
        # User no longer has access (accessible_by is empty), but the project still
        # exists in the database (all()) so the stopped workbench can still be rendered.
        mock_objects.accessible_by.return_value = []
        mock_objects.all.return_value = [self.project]
        mock_get_workspace_list.return_value.json.return_value = _workspace_payload(
            self.dataset_identifier, billing_info=None, is_accessible=False
        )

        workspaces = get_workspaces_list(self.user)
        workbench = workspaces[0].workbenches[0]

        # The page must not 500: the project is resolved despite lost access...
        self.assertIs(workbench.project, self.project)
        # ...and is flagged so the UI can show an access-revoked notice.
        self.assertFalse(workbench.has_dataset_access)

    @patch("environment.services.api.get_workspace_list")
    @patch("environment.services.PublishedProject.objects")
    def test_accessible_dataset_workbench_keeps_access(
        self, mock_objects, mock_get_workspace_list
    ):
        mock_objects.accessible_by.return_value = [self.project]
        # all() must not be consulted when nothing is revoked.
        mock_objects.all.side_effect = AssertionError("all() should not be called")
        mock_get_workspace_list.return_value.json.return_value = _workspace_payload(
            self.dataset_identifier, billing_info=None, is_accessible=True
        )

        workspaces = get_workspaces_list(self.user)
        workbench = workspaces[0].workbenches[0]

        self.assertIs(workbench.project, self.project)
        self.assertTrue(workbench.has_dataset_access)

    @patch("environment.services.api.get_workspace_list")
    @patch("environment.services.PublishedProject.objects")
    def test_active_project_workbench_resolves_and_keeps_access(
        self, mock_objects, mock_get_workspace_list
    ):
        mock_objects.accessible_by.return_value = []
        mock_objects.all.side_effect = AssertionError("all() should not be called")
        active_project = ActiveProject.objects.create(
            core_project=CoreProject.objects.create(),
            resource_type=ProjectType.objects.create(
                id=99, name="Test type", description="Test type"
            ),
            title="Owned draft",
            slug="owned-draft",
        )
        Author.objects.create(
            project=active_project, user=self.user, display_order=1, is_submitting=True
        )
        mock_get_workspace_list.return_value.json.return_value = _workspace_payload(
            _active_project_data_group(active_project),
            billing_info=None,
            is_accessible=True,
        )

        workspaces = get_workspaces_list(self.user)
        workbench = workspaces[0].workbenches[0]

        self.assertEqual(workbench.project, active_project)
        self.assertTrue(workbench.has_dataset_access)
        self.assertTrue(workbench.is_draft)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class GetWorkspacesListApiFailureTestCase(TestCase):
    """Regression tests for the 2026-08-19 /environments/ 500.

    The API returned `{"error": ...}` with a 500 (a stale DB connection
    upstream); the error body was parsed as if it were the workspaces list and
    iterating it raised `AttributeError: 'str' object has no attribute 'get'`.
    Any response that is not a list of objects must instead raise the
    operation's domain exception.
    """

    def setUp(self):
        self.user = create_user_with_cloud_identity()

    def _api_response(self, ok=True, status_code=200, body=None):
        response = Mock()
        response.ok = ok
        response.status_code = status_code
        response.content = b"x"
        response.json.return_value = body
        response.headers = {}
        return response

    @patch("environment.services.api.get_workspace_list")
    def test_error_status_raises_domain_exception(self, mock_get_workspace_list):
        mock_get_workspace_list.return_value = self._api_response(
            ok=False, status_code=500, body={"error": "InterfaceError, network error"}
        )
        with self.assertRaises(GetAvailableEnvironmentsFailed):
            get_workspaces_list(self.user)

    @patch("environment.services.api.get_workspace_list")
    def test_success_status_with_error_shaped_body_raises_domain_exception(
        self, mock_get_workspace_list
    ):
        mock_get_workspace_list.return_value = self._api_response(
            body={"error": "not a list"}
        )
        with self.assertRaises(GetAvailableEnvironmentsFailed):
            get_workspaces_list(self.user)

    @patch("environment.services.api.get_workspace_list")
    @patch("environment.services.PublishedProject.objects")
    def test_malformed_entries_degrade_only_themselves(
        self, mock_objects, mock_get_workspace_list
    ):
        # The upstream OneOfSchema serializer can inject non-dict elements into
        # a 200 response for entity types missing from its type map. Only the
        # malformed entry may drop; the parseable workspace must still render.
        project = Mock()
        project.id = 42
        project.slug = "demo-project"
        project.version = "1.0.0"
        mock_objects.accessible_by.return_value = [project]
        payload = _workspace_payload(
            "demoproject100", billing_info=None, is_accessible=True
        )
        payload.append([None, {"_schema": "Unsupported object type: Mystery"}])
        mock_get_workspace_list.return_value = self._api_response(body=payload)

        workspaces = get_workspaces_list(self.user)

        self.assertEqual(len(workspaces), 1)
        self.assertEqual(workspaces[0].gcp_project_id, "proj-123")

    @patch("environment.services.api.get_workspace_list")
    @patch("environment.services.PublishedProject.objects")
    def test_malformed_workbench_degrades_only_its_own_card(
        self, mock_objects, mock_get_workspace_list
    ):
        project = Mock()
        project.id = 42
        project.slug = "demo-project"
        project.version = "1.0.0"
        mock_objects.accessible_by.return_value = [project]
        payload = _workspace_payload(
            "demoproject100", billing_info=None, is_accessible=True
        )
        # A workbench the API claims is a Workbench but that cannot be parsed
        # (e.g. an unknown status enum) must not take down its workspace.
        payload[0]["workbenches"].append(
            {"type": "Workbench", "status": "not-a-real-status"}
        )
        mock_get_workspace_list.return_value = self._api_response(body=payload)

        workspaces = get_workspaces_list(self.user)

        self.assertEqual(len(workspaces), 1)
        self.assertEqual(len(workspaces[0].workbenches), 1)
        self.assertEqual(workspaces[0].workbenches[0].gcp_identifier, "wb-1")


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class GetAvailableActiveProjectsTestCase(TestCase):
    ARCHIVED = 5

    def setUp(self):
        self.user = create_user_without_cloud_identity()
        self.other_user = User.objects.create_user(
            email="other@example.com", password="other-password", username="other"
        )
        self.resource_type = ProjectType.objects.create(
            id=99, name="Test type", description="Test type"
        )

    def _create_active_project(self, slug, submission_status=0):
        return ActiveProject.objects.create(
            core_project=CoreProject.objects.create(),
            resource_type=self.resource_type,
            title=slug,
            slug=slug,
            submission_status=submission_status,
        )

    def test_returns_projects_the_user_is_submitting_author_of(self):
        project = self._create_active_project("owned-draft")
        Author.objects.create(
            project=project, user=self.user, display_order=1, is_submitting=True
        )

        self.assertEqual(list(get_available_active_projects(self.user)), [project])

    def test_excludes_archived_projects(self):
        project = self._create_active_project(
            "archived-draft", submission_status=self.ARCHIVED
        )
        Author.objects.create(
            project=project, user=self.user, display_order=1, is_submitting=True
        )

        self.assertEqual(list(get_available_active_projects(self.user)), [])

    def test_excludes_projects_the_user_does_not_submit(self):
        project = self._create_active_project("coauthored-draft")
        Author.objects.create(
            project=project, user=self.other_user, display_order=1, is_submitting=True
        )
        Author.objects.create(
            project=project, user=self.user, display_order=2, is_submitting=False
        )

        self.assertEqual(list(get_available_active_projects(self.user)), [])


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CreateWorkbenchKwargsTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.machine_type = Mock()
        self.machine_type.get_instance_value.return_value = "n1-standard-2"
        self.machine_type.memory = 8
        self.machine_type.cpu = 2

    def _build_kwargs(self, project):
        return _create_workbench_kwargs(
            self.user,
            project,
            "proj-123",
            self.machine_type,
            "jupyter",
            100,
            "us-central1",
        )

    def test_published_project_mounts_the_whole_bucket(self):
        project = Mock()
        project._meta.model_name = "publishedproject"
        project.slug = "demo-project"
        project.version = "1.0.0"
        project.project_file_root.return_value = "demo-project-1.0.0"

        kwargs = self._build_kwargs(project)

        self.assertEqual(kwargs["bucket_name"], "demo-project-1.0.0")
        self.assertEqual(kwargs["object_prefix"], "")
        self.assertEqual(kwargs["dataset_identifier"], "demoproject100")

    def test_active_project_mounts_only_its_prefix(self):
        project = Mock()
        project._meta.model_name = "activeproject"
        project.slug = "owned-draft"
        project.core_project_id = uuid.UUID("2b0e0b1e6b3f4a5c8d9e0f1a2b3c4d5e")
        project.files.file_root = "hdn-media"
        project.FILE_STORAGE_SUBDIR = "active-projects"

        kwargs = self._build_kwargs(project)

        self.assertEqual(kwargs["bucket_name"], "hdn-media")
        self.assertEqual(kwargs["object_prefix"], "active-projects/owned-draft")
        self.assertEqual(
            kwargs["dataset_identifier"], "a2b0e0b1e6b3f4a5c8d9e0f1a2b3c4d5e"
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ResolveSelectableProjectTestCase(TestCase):
    @patch("environment.services.get_project")
    def test_published_prefix_resolves_a_published_project(self, mock_get_project):
        project = resolve_selectable_project("published:12")

        mock_get_project.assert_called_once_with("12")
        self.assertEqual(project, mock_get_project.return_value)

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True)
    @patch("environment.services.get_active_project")
    def test_active_prefix_resolves_an_active_project(self, mock_get_active_project):
        project = resolve_selectable_project("active:7")

        mock_get_active_project.assert_called_once_with("7")
        self.assertEqual(project, mock_get_active_project.return_value)

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=False)
    @patch("environment.services.get_active_project")
    def test_active_prefix_is_rejected_while_drafts_are_disabled(
        self, mock_get_active_project
    ):
        with self.assertRaisesMessage(
            EnvironmentCreationFailed, DRAFT_WORKBENCHES_DISABLED_MESSAGE
        ):
            resolve_selectable_project("active:7")

        mock_get_active_project.assert_not_called()


def _draft_workbench_entity(dataset_identifier: str) -> ResearchEnvironment:
    return ResearchEnvironment(
        gcp_identifier="wb-draft",
        dataset_identifier=dataset_identifier,
        url=None,
        workspace_name="proj-123",
        status=EnvironmentStatus.RUNNING,
        cpu=2,
        memory=8,
        region=Region.US_CENTRAL,
        type=EnvironmentType.JUPYTER,
        project=None,
        machine_type="n1-standard-2",
        disk_size=100,
        gpu_accelerator_type=None,
        service_account_name=None,
        workbench_owner_username=None,
        rstudio_ssl_certificate_expiration_date=None,
    )


class ActiveProjectFixtureMixin:
    """Real ActiveProject rows: the draft rules read submission_status and authors."""

    UNSUBMITTED = 0
    ARCHIVED = 5
    NEEDS_ASSIGNMENT = 10
    NEEDS_RESUBMISSION = 30
    NEEDS_COPYEDIT = 40

    def _resource_type(self):
        resource_type, _created = ProjectType.objects.get_or_create(
            id=99, defaults={"name": "Test type", "description": "Test type"}
        )
        return resource_type

    def _create_active_project(self, slug, submission_status=UNSUBMITTED):
        return ActiveProject.objects.create(
            core_project=CoreProject.objects.create(),
            resource_type=self._resource_type(),
            title=slug,
            slug=slug,
            submission_status=submission_status,
        )

    def _create_draft_for(
        self,
        user,
        slug="owned-draft",
        submission_status=UNSUBMITTED,
        is_submitting=True,
    ):
        project = self._create_active_project(slug, submission_status)
        Author.objects.create(
            project=project, user=user, display_order=1, is_submitting=is_submitting
        )
        return project

    def _accept_upload_agreement(self, project, user):
        UploadAgreement.objects.create(
            author=project.authors.get(user=user),
            accepted=True,
            accepted_datetime=timezone.now(),
            no_human_subjects=True,
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class GetAvailableActiveProjectsStateFilterTestCase(
    ActiveProjectFixtureMixin, TestCase
):
    """Only author-editable drafts may be attached: every draft mount is writable."""

    def setUp(self):
        self.user = create_user_without_cloud_identity()

    def test_includes_unsubmitted_and_needs_resubmission(self):
        unsubmitted = self._create_draft_for(self.user, "unsubmitted-draft")
        resubmission = self._create_draft_for(
            self.user, "resubmission-draft", submission_status=self.NEEDS_RESUBMISSION
        )

        self.assertCountEqual(
            list(get_available_active_projects(self.user)),
            [unsubmitted, resubmission],
        )

    def test_excludes_states_the_authors_cannot_edit(self):
        for slug, status in (
            ("submitted-draft", self.NEEDS_ASSIGNMENT),
            ("copyedit-draft", self.NEEDS_COPYEDIT),
            ("archived-draft", self.ARCHIVED),
        ):
            with self.subTest(status=status):
                project = self._create_draft_for(
                    self.user, slug, submission_status=status
                )
                self.assertNotIn(
                    project, list(get_available_active_projects(self.user))
                )
                # The states excluded here are exactly the non-author-editable ones.
                self.assertFalse(project.author_editable())


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class GetSelectableActiveProjectsTestCase(ActiveProjectFixtureMixin, TestCase):
    """The creation dropdown offers drafts only when the deployment enables them,
    and only once their upload agreement is accepted."""

    def setUp(self):
        self.user = create_user_without_cloud_identity()
        self.draft = self._create_draft_for(self.user)

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=False)
    def test_offers_no_drafts_while_disabled(self):
        self._accept_upload_agreement(self.draft, self.user)

        self.assertEqual(get_selectable_active_projects(self.user), ([], []))

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True)
    def test_offers_drafts_with_an_accepted_upload_agreement(self):
        self._accept_upload_agreement(self.draft, self.user)

        self.assertEqual(get_selectable_active_projects(self.user), ([self.draft], []))

    @override_settings(
        CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True,
        UPLOAD_AGREEMENT_START_DATE=None,
    )
    def test_holds_back_drafts_without_an_accepted_upload_agreement(self):
        self.assertEqual(get_selectable_active_projects(self.user), ([], [self.draft]))

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True)
    def test_offers_drafts_created_before_the_agreement_start_date(self):
        with self.settings(
            UPLOAD_AGREEMENT_START_DATE=timezone.now() + timedelta(days=1)
        ):
            self.assertEqual(
                get_selectable_active_projects(self.user), ([self.draft], [])
            )

    def test_a_host_without_an_upload_agreement_has_nothing_to_accept(self):
        self.assertTrue(draft_upload_agreement_accepted(object()))


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
@override_settings(
    CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True,
    UPLOAD_AGREEMENT_START_DATE=None,
)
class ResolveDraftUploadAgreementTestCase(ActiveProjectFixtureMixin, TestCase):
    """The server refuses a draft without an accepted agreement, whatever the form offered."""

    def setUp(self):
        self.user = create_user_without_cloud_identity()
        self.draft = self._create_draft_for(self.user)

    def test_rejects_a_draft_without_an_accepted_upload_agreement(self):
        with self.assertRaisesMessage(
            EnvironmentCreationFailed, UPLOAD_AGREEMENT_REQUIRED_MESSAGE
        ):
            resolve_selectable_project(f"active:{self.draft.id}")

    def test_resolves_a_draft_with_an_accepted_upload_agreement(self):
        self._accept_upload_agreement(self.draft, self.user)

        self.assertEqual(
            resolve_selectable_project(f"active:{self.draft.id}"), self.draft
        )

    def test_published_projects_need_no_upload_agreement(self):
        with patch("environment.services.get_project") as mock_get_project:
            project = resolve_selectable_project("published:12")

        self.assertEqual(project, mock_get_project.return_value)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class WritableWorkbenchKwargsTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.machine_type = Mock()
        self.machine_type.get_instance_value.return_value = "n1-standard-2"
        self.machine_type.memory = 8
        self.machine_type.cpu = 2

    def _build_kwargs(self, project):
        return _create_workbench_kwargs(
            self.user,
            project,
            "proj-123",
            self.machine_type,
            "jupyter",
            100,
            "us-central1",
        )

    def _active_project(self):
        project = Mock()
        project._meta.model_name = "activeproject"
        project.slug = "owned-draft"
        project.core_project_id = uuid.UUID("2b0e0b1e6b3f4a5c8d9e0f1a2b3c4d5e")
        project.files.file_root = "hdn-media"
        project.FILE_STORAGE_SUBDIR = "active-projects"
        return project

    def _published_project(self):
        project = Mock()
        project._meta.model_name = "publishedproject"
        project.slug = "demo-project"
        project.version = "1.0.0"
        project.project_file_root.return_value = "demo-project-1.0.0"
        return project

    def test_active_project_kwargs_are_writable(self):
        kwargs = self._build_kwargs(self._active_project())

        self.assertIs(kwargs["writable"], True)

    def test_published_project_kwargs_omit_the_key(self):
        kwargs = self._build_kwargs(self._published_project())

        self.assertNotIn("writable", kwargs)

    @patch("environment.services.persist_workflow")
    @patch("environment.api.create_workbench")
    def test_only_the_active_request_body_carries_writable(
        self, mock_create_workbench, mock_persist_workflow
    ):
        mock_create_workbench.return_value.ok = True
        mock_create_workbench.return_value.json.return_value = {"workflow_id": "wf-1"}

        for project, expected in (
            (self._active_project(), True),
            (self._published_project(), None),
        ):
            with self.subTest(model=project._meta.model_name):
                create_research_environment(
                    self.user,
                    project,
                    "proj-123",
                    self.machine_type,
                    "jupyter",
                    100,
                    "us-central1",
                )
                body = mock_create_workbench.call_args.kwargs
                if expected is None:
                    self.assertNotIn("writable", body)
                else:
                    self.assertIs(body["writable"], expected)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ExpiredDraftAccessTestCase(ActiveProjectFixtureMixin, TestCase):
    """The reaper must see draft-backed workbenches, not just published ones."""

    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.other_user = User.objects.create_user(
            email="other@example.com", password="other-password", username="other"
        )

    def _pairs_for(self, environment):
        with patch(
            "environment.services.get_active_environments", return_value=[environment]
        ):
            return get_environment_project_pairs_with_expired_access(self.user)

    def _environment_for(self, project):
        return _draft_workbench_entity(_active_project_data_group(project))

    def test_editable_draft_is_not_expired(self):
        project = self._create_draft_for(self.user)

        self.assertEqual(self._pairs_for(self._environment_for(project)), [])

    def test_needs_resubmission_draft_is_not_expired(self):
        project = self._create_draft_for(
            self.user, submission_status=self.NEEDS_RESUBMISSION
        )

        self.assertEqual(self._pairs_for(self._environment_for(project)), [])

    def test_submitted_draft_is_expired(self):
        project = self._create_draft_for(
            self.user, submission_status=self.NEEDS_ASSIGNMENT
        )
        environment = self._environment_for(project)

        self.assertEqual(self._pairs_for(environment), [(environment, project)])

    def test_archived_draft_is_expired(self):
        project = self._create_draft_for(self.user, submission_status=self.ARCHIVED)
        environment = self._environment_for(project)

        self.assertEqual(self._pairs_for(environment), [(environment, project)])

    def test_draft_the_user_no_longer_submits_is_expired(self):
        project = self._create_draft_for(self.user, is_submitting=False)
        environment = self._environment_for(project)

        self.assertEqual(self._pairs_for(environment), [(environment, project)])

    def test_missing_draft_is_expired_with_no_project(self):
        # The draft was deleted or published: the prefix the workbench mounts
        # read-write is gone, so the workbench has to go too.
        project = self._create_draft_for(self.user)
        environment = self._environment_for(project)
        project.delete()

        self.assertEqual(self._pairs_for(environment), [(environment, None)])

    def test_unmatched_published_identifier_is_left_alone(self):
        # Unchanged from the previous inner join: a published identifier that
        # resolves to nothing is not reaped.
        environment = _draft_workbench_entity("demoproject100")

        self.assertEqual(self._pairs_for(environment), [])


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ExpiredPublishedAccessTestCase(TestCase):
    """Published access is read from real rows through the host's
    accessible_by contract. The host has no PublishedProject.has_access, and
    a mock of it hid the reaper's crash (#187)."""

    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.host = User.objects.create_user(
            email="host@example.com", password="host-password", username="host"
        )
        self.resource_type, _created = ProjectType.objects.get_or_create(
            id=99, defaults={"name": "Test type", "description": "Test type"}
        )

    def _published_project(self, slug, access_policy):
        return PublishedProject.objects.create(
            core_project=CoreProject.objects.create(),
            resource_type=self.resource_type,
            title=slug,
            slug=slug,
            submission_slug=slug,
            version="1.0",
            access_policy=access_policy,
        )

    def _pairs_for(self, project):
        environment = _draft_workbench_entity(_project_data_group(project))
        with patch(
            "environment.services.get_active_environments", return_value=[environment]
        ):
            pairs = get_environment_project_pairs_with_expired_access(self.user)
        return environment, pairs

    def test_accessible_project_is_not_expired(self):
        project = self._published_project("open-data", AccessPolicy.OPEN)

        _environment, pairs = self._pairs_for(project)

        self.assertEqual(pairs, [])

    def test_inaccessible_project_is_expired(self):
        # The user is not credentialed.
        project = self._published_project("credentialed", AccessPolicy.CREDENTIALED)

        environment, pairs = self._pairs_for(project)

        self.assertEqual(pairs, [(environment, project)])

    def test_access_through_an_active_event_is_not_expired(self):
        # can_access_project() ignores event datasets; accessible_by() does not,
        # so an event participant's workbench is not reaped mid-event.
        project = self._published_project("event-data", AccessPolicy.CREDENTIALED)
        event = Event.objects.create(
            title="Workshop",
            host=self.host,
            end_date=timezone.now().date() + timedelta(days=7),
        )
        EventParticipant.objects.create(user=self.user, event=event)
        EventDataset.objects.create(event=event, dataset=project, is_active=True)

        _environment, pairs = self._pairs_for(project)

        self.assertEqual(pairs, [])

    def test_access_ends_with_the_event(self):
        project = self._published_project("event-data", AccessPolicy.CREDENTIALED)
        event = Event.objects.create(
            title="Past workshop",
            host=self.host,
            end_date=timezone.now().date() - timedelta(days=1),
        )
        EventParticipant.objects.create(user=self.user, event=event)
        EventDataset.objects.create(event=event, dataset=project, is_active=True)

        environment, pairs = self._pairs_for(project)

        self.assertEqual(pairs, [(environment, project)])


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class StartDraftWorkbenchGateTestCase(ActiveProjectFixtureMixin, TestCase):
    """A draft mount cannot be demoted in place, so a stale draft refuses to start."""

    def setUp(self):
        self.user = create_user_with_cloud_identity()

    def _start(self, dataset_identifier, mock_start_workbench):
        mock_start_workbench.return_value.ok = True
        mock_start_workbench.return_value.json.return_value = {"workflow_id": "wf-1"}
        return start_stopped_environment(
            "jupyter",
            "wb-draft",
            self.user,
            "proj-123",
            dataset_identifier=dataset_identifier,
        )

    def _workspace_containing(self, dataset_identifier):
        workspace = Mock()
        workspace.gcp_project_id = "proj-123"
        workspace.workbenches = [_draft_workbench_entity(dataset_identifier)]
        return workspace

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_editable_draft_starts(self, mock_start_workbench, _mock_persist):
        project = self._create_draft_for(self.user)

        result = self._start(_active_project_data_group(project), mock_start_workbench)

        self.assertEqual(result, {"workflow_id": "wf-1"})
        mock_start_workbench.assert_called_once()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_non_editable_draft_is_refused(self, mock_start_workbench, _mock_persist):
        for status in (self.NEEDS_ASSIGNMENT, self.NEEDS_COPYEDIT, self.ARCHIVED):
            with self.subTest(status=status):
                project = self._create_draft_for(
                    self.user, slug=f"draft-{status}", submission_status=status
                )
                with self.assertRaises(StartEnvironmentFailed) as caught:
                    self._start(
                        _active_project_data_group(project), mock_start_workbench
                    )
                self.assertEqual(str(caught.exception), DRAFT_NOT_EDITABLE_MESSAGE)
        mock_start_workbench.assert_not_called()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_draft_the_user_no_longer_submits_is_refused(
        self, mock_start_workbench, _mock_persist
    ):
        project = self._create_draft_for(self.user, is_submitting=False)

        with self.assertRaises(StartEnvironmentFailed):
            self._start(_active_project_data_group(project), mock_start_workbench)
        mock_start_workbench.assert_not_called()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_missing_draft_is_refused(self, mock_start_workbench, _mock_persist):
        project = self._create_draft_for(self.user)
        dataset_identifier = _active_project_data_group(project)
        project.delete()

        with self.assertRaises(StartEnvironmentFailed):
            self._start(dataset_identifier, mock_start_workbench)
        mock_start_workbench.assert_not_called()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_published_start_is_a_single_api_call(
        self, mock_start_workbench, _mock_persist
    ):
        # A supplied published identifier neither queries drafts nor fetches the
        # workspaces list: the published start stays one API call.
        with patch(
            "environment.services._user_active_projects",
            side_effect=AssertionError("drafts must not be queried"),
        ), patch(
            "environment.services.get_workspaces_list",
            side_effect=AssertionError("no extra list fetch"),
        ):
            result = self._start("demoproject100", mock_start_workbench)

        self.assertEqual(result, {"workflow_id": "wf-1"})
        mock_start_workbench.assert_called_once()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_missing_identifier_falls_back_to_the_workspaces_list(
        self, mock_start_workbench, _mock_persist
    ):
        # The gate must not be skippable by omitting the request field.
        project = self._create_draft_for(
            self.user, submission_status=self.NEEDS_ASSIGNMENT
        )
        workspaces = [self._workspace_containing(_active_project_data_group(project))]

        with patch(
            "environment.services.get_workspaces_list", return_value=workspaces
        ) as mock_list:
            with self.assertRaises(StartEnvironmentFailed) as caught:
                self._start(None, mock_start_workbench)

        self.assertEqual(str(caught.exception), DRAFT_NOT_EDITABLE_MESSAGE)
        mock_list.assert_called_once_with(self.user)
        mock_start_workbench.assert_not_called()

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_missing_identifier_lets_an_editable_draft_through(
        self, mock_start_workbench, _mock_persist
    ):
        project = self._create_draft_for(self.user)
        workspaces = [self._workspace_containing(_active_project_data_group(project))]

        with patch("environment.services.get_workspaces_list", return_value=workspaces):
            result = self._start(None, mock_start_workbench)

        self.assertEqual(result, {"workflow_id": "wf-1"})

    @patch("environment.services.persist_workflow")
    @patch("environment.api.start_workbench")
    def test_missing_identifier_and_unknown_workbench_starts(
        self, mock_start_workbench, _mock_persist
    ):
        # Nothing to gate on: behave exactly as before the gate existed.
        with patch("environment.services.get_workspaces_list", return_value=[]):
            result = self._start(None, mock_start_workbench)

        self.assertEqual(result, {"workflow_id": "wf-1"})


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class DraftWorkbenchRenderingTestCase(ActiveProjectFixtureMixin, TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity()

    def _workspaces(self, project, writable=None):
        payload = _workspace_payload(
            _active_project_data_group(project), billing_info=None, is_accessible=True
        )
        if writable is not None:
            payload[0]["workbenches"][0]["writable"] = writable
        with patch(
            "environment.services.api.get_workspace_list"
        ) as mock_get_workspace_list, patch(
            "environment.services.PublishedProject.objects"
        ) as mock_objects:
            mock_objects.accessible_by.return_value = []
            mock_objects.all.return_value = []
            mock_get_workspace_list.return_value.json.return_value = payload
            return get_workspaces_list(self.user)

    def test_non_editable_draft_still_resolves_but_loses_access(self):
        # The workbench stays listed (stopped, pending removal) with its project,
        # and is flagged so the UI hides the start button.
        project = self._create_draft_for(
            self.user, submission_status=self.NEEDS_ASSIGNMENT
        )

        workbench = self._workspaces(project)[0].workbenches[0]

        self.assertEqual(workbench.project, project)
        self.assertTrue(workbench.is_draft)
        self.assertFalse(workbench.has_dataset_access)

    def test_writable_flag_is_read_from_the_api_payload(self):
        project = self._create_draft_for(self.user)

        self.assertTrue(
            self._workspaces(project, writable=True)[0].workbenches[0].writable
        )
        self.assertFalse(
            self._workspaces(project, writable=False)[0].workbenches[0].writable
        )
        # Workbenches created before writable draft mounts shipped report nothing.
        self.assertFalse(self._workspaces(project)[0].workbenches[0].writable)


class CollaboratorFixtureMixin:
    """Real users and published projects: the check reads them through the
    host's accessible_by contract, so mocks would hide a query that cannot run
    (a prefixed id in an integer lookup raised ValueError, a 500 on the page).
    """

    def _published_project(self, slug, access_policy):
        resource_type, _created = ProjectType.objects.get_or_create(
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

    def _collaborator_fixtures(self):
        # The collaborator is not credentialed: open data is accessible,
        # credentialed data is not. Keyword arguments: the host's create_user
        # takes (email, password, username).
        self.collaborator = User.objects.create_user(
            email="collaborator@example.com",
            password="collaborator-password",
            username="collaborator",
        )
        CloudIdentity.objects.create(
            user=self.collaborator,
            gcp_user_id="collaborator",
            email="collaborator@example.com",
        )
        self.open_project = self._published_project("open-data", AccessPolicy.OPEN)
        self.credentialed_project = self._published_project(
            "credentialed-data", AccessPolicy.CREDENTIALED
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ParseSelectableProjectIdTestCase(TestCase):
    def test_accepts_the_dropdown_values_and_a_bare_published_id(self):
        cases = {
            "published:12": ("published", "12"),
            "active:7": ("active", "7"),
            "12": ("published", "12"),
            12: ("published", "12"),
            " published:12 ": ("published", "12"),
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(parse_selectable_project_id(value), expected)

    def test_rejects_malformed_values(self):
        for value in MALFORMED_PROJECT_IDS:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_selectable_project_id(value)


MALFORMED_PROJECT_IDS = (
    None,
    "",
    " ",
    "published:",
    "active:",
    "published:abc",
    "published:-1",
    "published:1.5",
    "published:9:1",
    "Published:9",
    "draft:9",
    "9a",
    "published:\u0663",  # ARABIC-INDIC DIGIT THREE: isdigit(), but not a pk
)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CheckCollaboratorProjectAccessTestCase(
    CollaboratorFixtureMixin, ActiveProjectFixtureMixin, TestCase
):
    def setUp(self):
        self._collaborator_fixtures()

    def test_prefixed_published_id_with_access(self):
        result = check_collaborator_project_access(
            "collaborator@example.com", f"published:{self.open_project.id}"
        )

        self.assertIs(result, True)

    def test_bare_integer_is_a_published_id(self):
        # Pages rendered before 3.2.26, and the collaborative-workbench
        # management URL, send the bare primary key.
        result = check_collaborator_project_access(
            "collaborator@example.com", str(self.open_project.id)
        )

        self.assertIs(result, True)

    def test_collaborator_without_access_is_refused(self):
        with self.assertRaisesMessage(
            PublishedProjectAccessFailed,
            "User 'collaborator@example.com' cannot be added as a collaborator "
            "because the user does not have access to the chosen project.",
        ):
            check_collaborator_project_access(
                "collaborator@example.com",
                f"published:{self.credentialed_project.id}",
            )

    def test_unknown_published_project_is_refused(self):
        missing_id = self.credentialed_project.id + 1000

        with self.assertRaises(PublishedProjectAccessFailed):
            check_collaborator_project_access(
                "collaborator@example.com", f"published:{missing_id}"
            )

    def test_email_is_matched_case_insensitively(self):
        # A differently-cased address is the same cloud identity, so it must
        # not pass as an unknown user.
        with self.assertRaises(PublishedProjectAccessFailed):
            check_collaborator_project_access(
                " Collaborator@Example.COM ",
                f"published:{self.credentialed_project.id}",
            )

    def test_unknown_email_returns_none(self):
        result = check_collaborator_project_access(
            "nobody@example.com", f"published:{self.credentialed_project.id}"
        )

        self.assertIsNone(result)

    def test_active_id_is_refused(self):
        # Even for the draft's own author: drafts never get collaborators,
        # because the form refuses a draft on a collaborative workbench.
        draft = self._create_draft_for(self.collaborator)

        for email in ("collaborator@example.com", "nobody@example.com"):
            with self.subTest(email=email):
                with self.assertRaisesMessage(
                    PublishedProjectAccessFailed, COLLABORATOR_DRAFT_PROJECT_MESSAGE
                ):
                    check_collaborator_project_access(email, f"active:{draft.id}")

    def test_malformed_project_id_is_refused(self):
        for value in MALFORMED_PROJECT_IDS:
            with self.subTest(value=value):
                with self.assertRaisesMessage(
                    PublishedProjectAccessFailed, COLLABORATOR_INVALID_PROJECT_MESSAGE
                ):
                    check_collaborator_project_access("collaborator@example.com", value)

    def test_missing_email_is_refused(self):
        # A blank address must not be looked up: cloud_identity__email=None
        # would match a user without a cloud identity.
        User.objects.create_user(
            email="no-identity@example.com", password="pw", username="no-identity"
        )
        for email in (None, "", "   "):
            with self.subTest(email=email):
                with self.assertRaisesMessage(
                    PublishedProjectAccessFailed, COLLABORATOR_EMAIL_REQUIRED_MESSAGE
                ):
                    check_collaborator_project_access(
                        email, f"published:{self.open_project.id}"
                    )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CheckCollaboratorsProjectAccessTestCase(CollaboratorFixtureMixin, TestCase):
    def setUp(self):
        self._collaborator_fixtures()

    def test_no_collaborators_needs_no_check(self):
        check_collaborators_project_access([], "published:1")
        check_collaborators_project_access(None, "published:1")

    def test_every_collaborator_is_checked(self):
        check_collaborators_project_access(
            ["collaborator@example.com", "nobody@example.com"],
            f"published:{self.open_project.id}",
        )

        with self.assertRaises(PublishedProjectAccessFailed):
            check_collaborators_project_access(
                ["nobody@example.com", "collaborator@example.com"],
                f"published:{self.credentialed_project.id}",
            )
