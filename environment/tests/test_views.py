import json
from unittest import skipIf
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse

from environment.entities import (
    ResearchWorkspace,
    SimplifiedResearchWorkspace,
    WorkspaceStatus,
)
from environment.exceptions import (
    BillingVerificationFailed,
    GetAvailableEnvironmentsFailed,
)
from environment.tests.helpers import (
    create_user_with_cloud_identity,
    create_user_without_cloud_identity,
)
from environment.models import GCPRegion, InstanceType, VMInstance
from environment.services import (
    COLLABORATOR_DRAFT_PROJECT_MESSAGE,
    COLLABORATOR_INVALID_PROJECT_MESSAGE,
)
from environment.tests.test_services import (
    ActiveProjectFixtureMixin,
    CollaboratorFixtureMixin,
)
from environment.views import COLLABORATOR_CHECK_FAILED_MESSAGE


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class IdentityProvisioningTestCase(TestCase):
    url = reverse("identity_provisioning")

    def test_redirects_to_login_if_not_logged_in(self):
        response = self.client.get(self.url)
        redirect_url = f"{reverse('login')}?next={self.url}"
        self.assertRedirects(response, redirect_url)

    @patch("environment.services.create_cloud_identity")
    def test_redirects_after_successful_identity_creation(
        self, mock_create_cloud_identity
    ):
        user = create_user_without_cloud_identity()
        self.client.force_login(user=user)

        response = self.client.post(
            self.url,
            {
                "password": "Str0ng!Pass",
                "confirm_password": "Str0ng!Pass",
                "recovery_email": "recovery@example.com",
            },
        )
        mock_create_cloud_identity.assert_called_once()
        self.assertRedirects(
            response, reverse("research_environments"), fetch_redirect_response=False
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ResearchEnvironmentsTestCase(TestCase):
    url = reverse("research_environments")

    def test_redirects_to_login_if_not_logged_in(self):
        response = self.client.get(self.url)
        redirect_url = f"{reverse('login')}?next={self.url}"
        self.assertRedirects(response, redirect_url)

    def test_redirects_to_identity_provisioning_if_user_has_no_cloud_identity(self):
        user = create_user_without_cloud_identity()
        self.client.force_login(user=user)

        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("identity_provisioning"))

    @patch("environment.services.get_running_workflows")
    @patch("environment.services.get_shared_workspaces_list")
    @patch("environment.services.get_billing_accounts_list")
    @patch("environment.services.get_workspaces_list")
    def test_fetches_and_matches_available_environments_and_projects(
        self,
        mock_get_workspaces_list,
        mock_get_billing_accounts_list,
        mock_get_shared_workspaces_list,
        mock_get_running_workflows,
    ):
        mock_get_workspaces_list.return_value = []
        mock_get_billing_accounts_list.return_value = []
        mock_get_shared_workspaces_list.return_value = []
        mock_get_running_workflows.return_value = []

        user = create_user_with_cloud_identity()
        self.client.force_login(user=user)

        response = self.client.get(self.url)
        mock_get_workspaces_list.assert_called()
        mock_get_billing_accounts_list.assert_called()
        self.assertEqual(response.status_code, 200)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CreateResearchEnvironmentTestCase(TestCase):
    url = reverse(
        "create_research_environment",
        kwargs={"workspace_id": "some_workspace_id"},
    )

    def test_redirects_to_login_if_not_logged_in(self):
        response = self.client.get(self.url)
        redirect_url = f"{reverse('login')}?next={self.url}"
        self.assertRedirects(response, redirect_url)

    def test_redirects_to_identity_provisioning_if_user_has_no_cloud_identity(self):
        user = create_user_without_cloud_identity()
        self.client.force_login(user=user)

        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("identity_provisioning"))


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ResearchEnvironmentsApiFailureTestCase(TestCase):
    """An API failure must degrade the environments page, not 500 it
    (regression for the 2026-08-19 incident)."""

    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.client.force_login(user=self.user)

    def _patch_services(self):
        billing_accounts = [{"id": "b-1", "name": "Billing One"}]
        return (
            patch(
                "environment.services.get_workspaces_list",
                side_effect=GetAvailableEnvironmentsFailed("API unavailable"),
            ),
            patch(
                "environment.services.get_billing_accounts_list",
                return_value=billing_accounts,
            ),
            patch("environment.services.get_shared_workspaces_list", return_value=[]),
            billing_accounts,
        )

    def test_failed_section_degrades_only_itself(self):
        p1, p2, p3, billing_accounts = self._patch_services()
        with p1, p2, p3:
            response = self.client.get(reverse("research_environments"))

        # The page renders; only the workspaces section is empty and flagged.
        self.assertEqual(response.status_code, 200)
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("API unavailable" in m for m in messages))
        self.assertEqual(response.context["workspaces_with_workbenches"], [])
        self.assertEqual(response.context["billing_accounts_list"], billing_accounts)

    def test_partial_returns_503_when_api_fails(self):
        p1, p2, p3, _ = self._patch_services()
        with p1, p2, p3:
            response = self.client.get(reverse("research_environments_partial"))

        # The polling JS keeps the current cards when the refresh is not ok.
        self.assertEqual(response.status_code, 503)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CreateResearchEnvironmentDraftChoicesTestCase(
    ActiveProjectFixtureMixin, TestCase
):
    """The creation dropdown and POST honour the draft-workbenches setting."""

    DRAFT_GROUP = "My draft projects (read/write)"

    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.client.force_login(user=self.user)
        self.draft = self._create_draft_for(self.user)
        self.url = reverse(
            "create_research_environment", kwargs={"workspace_id": "ws-1"}
        )
        workspace = ResearchWorkspace(
            gcp_project_id="ws-1",
            gcp_billing_id="billing-1",
            status=WorkspaceStatus.CREATED,
            is_owner=True,
            workbenches=[],
        )
        patchers = (
            patch("environment.services.get_workspaces_list", return_value=[workspace]),
            patch("environment.services.get_shared_workspaces_list", return_value=[]),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _choice_groups(self, response):
        return {
            group: [value for value, _label in entries]
            for group, entries in response.context["form"].fields["project_id"].choices
        }

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=False)
    def test_offers_only_published_projects_while_disabled(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.DRAFT_GROUP, self._choice_groups(response))

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=False)
    @patch("environment.services.create_research_environment")
    def test_rejects_a_draft_selection_while_disabled(self, mock_create):
        response = self.client.post(
            self.url,
            {
                "project_id": f"active:{self.draft.id}",
                "environment_type": "jupyter",
                "machine_type": "1",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors.get("project_id"))
        mock_create.assert_not_called()

    @override_settings(CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True)
    def test_offers_editable_drafts_when_enabled(self):
        self._accept_upload_agreement(self.draft, self.user)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._choice_groups(response)[self.DRAFT_GROUP],
            [f"active:{self.draft.id}"],
        )
        self.assertEqual(response.context["drafts_awaiting_upload_agreement"], [])

    @override_settings(
        CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True,
        UPLOAD_AGREEMENT_START_DATE=None,
    )
    def test_links_drafts_that_await_the_upload_agreement(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.DRAFT_GROUP, self._choice_groups(response))
        agreement_url = reverse("project_upload_agreement", args=(self.draft.slug,))
        self.assertContains(response, f'href="{agreement_url}"')
        self.assertContains(response, "accept the upload agreement")

    @override_settings(
        CLOUD_RESEARCH_ENVIRONMENTS_ENABLE_DRAFT_WORKBENCHES=True,
        UPLOAD_AGREEMENT_START_DATE=None,
    )
    @patch("environment.services.create_research_environment")
    def test_rejects_a_draft_that_awaits_the_upload_agreement(self, mock_create):
        response = self.client.post(
            self.url,
            {
                "project_id": f"active:{self.draft.id}",
                "environment_type": "jupyter",
                "machine_type": "1",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors.get("project_id"))
        mock_create.assert_not_called()


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ValidateCollaboratorProjectAccessTestCase(
    CollaboratorFixtureMixin, ActiveProjectFixtureMixin, TestCase
):
    """The "Add User" pre-check on the creation page answers every request with
    a JSON verdict: the page shows `error` only on a 200."""

    url = reverse("validate_collaborator_project_access")

    def setUp(self):
        self._collaborator_fixtures()
        self.client.force_login(user=create_user_with_cloud_identity())

    def _check(self, project_id, collaborator_email="collaborator@example.com"):
        response = self.client.get(
            self.url,
            {"collaborator_email": collaborator_email, "project_id": project_id},
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_prefixed_published_id_with_access_is_valid(self):
        # The 3.2.26+ dropdown value for a known collaborator: this raised
        # ValueError in the integer lookup and returned a 500.
        verdict = self._check(f"published:{self.open_project.id}")

        self.assertEqual(verdict, {"valid": True})

    def test_bare_integer_is_valid(self):
        verdict = self._check(str(self.open_project.id))

        self.assertEqual(verdict, {"valid": True})

    def test_collaborator_without_access_is_invalid(self):
        verdict = self._check(f"published:{self.credentialed_project.id}")

        self.assertFalse(verdict["valid"])
        self.assertIn("cannot be added as a collaborator", verdict["error"])

    def test_unknown_email_is_valid(self):
        verdict = self._check(
            f"published:{self.credentialed_project.id}", "nobody@example.com"
        )

        self.assertEqual(verdict, {"valid": True})

    def test_active_id_is_invalid(self):
        draft = self._create_draft_for(self.collaborator)

        verdict = self._check(f"active:{draft.id}")

        self.assertEqual(
            verdict, {"valid": False, "error": COLLABORATOR_DRAFT_PROJECT_MESSAGE}
        )

    def test_malformed_project_id_is_invalid(self):
        for project_id in ("published:abc", "draft:9", ""):
            with self.subTest(project_id=project_id):
                verdict = self._check(project_id)

                self.assertEqual(
                    verdict,
                    {"valid": False, "error": COLLABORATOR_INVALID_PROJECT_MESSAGE},
                )

    def test_missing_project_id_is_invalid(self):
        response = self.client.get(
            self.url, {"collaborator_email": "collaborator@example.com"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"valid": False, "error": COLLABORATOR_INVALID_PROJECT_MESSAGE},
        )

    @patch(
        "environment.services.check_collaborator_project_access",
        side_effect=RuntimeError("boom"),
    )
    def test_unexpected_error_is_logged_and_answered(self, _mock_check):
        with self.assertLogs("environment.views", level="ERROR") as logs:
            verdict = self._check(f"published:{self.open_project.id}")

        self.assertEqual(
            verdict, {"valid": False, "error": COLLABORATOR_CHECK_FAILED_MESSAGE}
        )
        self.assertIn("RuntimeError: boom", logs.output[0])


class VMInstanceFixtureMixin:
    def _vm_instance(self):
        region, _created = GCPRegion.objects.get_or_create(region="us-central1")
        instance_type, _created = InstanceType.objects.get_or_create(
            family="general", value="n1"
        )
        return VMInstance.objects.create(
            instance_type=instance_type,
            machine_type="standard",
            cpu=2,
            memory=7.5,
            region=region,
            price=0.1,
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class CreateResearchEnvironmentCollaboratorsTestCase(
    CollaboratorFixtureMixin, VMInstanceFixtureMixin, TestCase
):
    """The creation POST applies the same collaborator check as the pre-check,
    so a request that skips the page's script cannot add a collaborator."""

    def setUp(self):
        self._collaborator_fixtures()
        self.client.force_login(user=create_user_with_cloud_identity())
        self.vm_instance = self._vm_instance()
        self.url = reverse(
            "create_research_environment", kwargs={"workspace_id": "ws-1"}
        )
        workspace = ResearchWorkspace(
            gcp_project_id="ws-1",
            gcp_billing_id="billing-1",
            status=WorkspaceStatus.CREATED,
            is_owner=True,
            workbenches=[],
        )
        patchers = (
            patch("environment.services.get_workspaces_list", return_value=[workspace]),
            patch("environment.services.get_shared_workspaces_list", return_value=[]),
            patch(
                "environment.services.get_available_projects",
                return_value=[self.open_project, self.credentialed_project],
            ),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, project, collaborators):
        return self.client.post(
            self.url,
            {
                "region": "us-central1",
                "project_id": f"published:{project.id}",
                "machine_type": str(self.vm_instance.id),
                "environment_type": "collaborative",
                "disk_size": 0,
                "gpu_accelerator": "",
                "users_list": json.dumps(collaborators),
            },
        )

    @patch("environment.services.create_research_environment")
    def test_creates_with_collaborators_who_have_access(self, mock_create):
        response = self._post(self.open_project, ["collaborator@example.com"])

        self.assertRedirects(
            response, reverse("research_environments"), fetch_redirect_response=False
        )
        mock_create.assert_called_once()
        self.assertEqual(
            mock_create.call_args.kwargs["collaborators"], ["collaborator@example.com"]
        )
        self.assertEqual(mock_create.call_args.kwargs["project"], self.open_project)

    @patch("environment.services.create_research_environment")
    def test_refuses_a_collaborator_without_access(self, mock_create):
        response = self._post(self.credentialed_project, ["collaborator@example.com"])

        self.assertEqual(response.status_code, 200)
        mock_create.assert_not_called()
        self.assertIn(
            "cannot be added as a collaborator",
            " ".join(str(message) for message in response.context["messages"]),
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ReactCreateResearchEnvironmentProjectIdTestCase(
    CollaboratorFixtureMixin, VMInstanceFixtureMixin, TestCase
):
    """The JSON create path offers published datasets only and parses the
    dropdown value with the same rules as the page."""

    def setUp(self):
        self._collaborator_fixtures()
        self.user = create_user_with_cloud_identity()
        self.client.force_login(user=self.user)
        self.vm_instance = self._vm_instance()
        self.url = reverse(
            "react_views.create_research_environment",
            kwargs={"workspace_project_id": "ws-1"},
        )
        patchers = (
            patch(
                "environment.services.get_simplified_workspace",
                return_value=SimplifiedResearchWorkspace(
                    gcp_project_id="ws-1",
                    status=WorkspaceStatus.CREATED,
                    owner="bar",
                ),
            ),
            patch("environment.services.get_workspaces_list", return_value=[]),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, project_id, collaborators=()):
        return self.client.post(
            self.url,
            json.dumps(
                {
                    "user_id": self.user.id,
                    "project_id": project_id,
                    "region": "us-central1",
                    "machine_type": str(self.vm_instance.id),
                    "environment_type": "collaborative",
                    "disk_size": 0,
                    "gpu_accelerator": "",
                    "users_list": json.dumps(list(collaborators)),
                }
            ),
            content_type="application/json",
        )

    @patch("environment.services.create_research_environment")
    def test_accepts_prefixed_and_bare_published_ids(self, mock_create):
        for project_id in (f"published:{self.open_project.id}", self.open_project.id):
            with self.subTest(project_id=project_id):
                mock_create.reset_mock()

                response = self._post(project_id, ["collaborator@example.com"])

                self.assertEqual(response.status_code, 202)
                self.assertEqual(
                    mock_create.call_args.kwargs["project"], self.open_project
                )

    @patch("environment.services.create_research_environment")
    def test_refuses_a_draft_id(self, mock_create):
        # Used to be read as the published project with the same number.
        response = self._post(f"active:{self.open_project.id}")

        self.assertEqual(response.status_code, 400)
        mock_create.assert_not_called()

    @patch("environment.services.create_research_environment")
    def test_refuses_malformed_and_unknown_ids(self, mock_create):
        missing_id = self.credentialed_project.id + 1000
        for project_id in ("published:abc", None, f"published:{missing_id}"):
            with self.subTest(project_id=project_id):
                response = self._post(project_id)

                self.assertEqual(response.status_code, 400)
        mock_create.assert_not_called()

    @patch("environment.services.create_research_environment")
    def test_refuses_a_collaborator_without_access(self, mock_create):
        response = self._post(
            f"published:{self.credentialed_project.id}", ["collaborator@example.com"]
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("cannot be added as a collaborator", response.json()["error"])
        mock_create.assert_not_called()


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ManageCollaborativeEnvironmentAddCollaboratorTestCase(
    CollaboratorFixtureMixin, TestCase
):
    """The management page's URL carries the bare published primary key."""

    def setUp(self):
        self._collaborator_fixtures()
        self.owner = create_user_with_cloud_identity()
        self.client.force_login(user=self.owner)
        patchers = (
            patch("environment.services.get_workbench_collaborators", return_value=[]),
            patch("environment.services.get_workbench_notifications", return_value=[]),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _url(self, project_id):
        return reverse(
            "manage_collaborative_environment",
            kwargs={
                "workspace_project_id": "ws-1",
                "environment_name": "wb-1",
                "workbench_owner_username": self.owner.username,
                "service_account_name": "sa-1",
                "project_id": project_id,
            },
        )

    @patch("environment.services.add_workbench_collaborator")
    def test_bare_integer_adds_a_collaborator_with_access(self, mock_add):
        url = self._url(str(self.open_project.id))

        response = self.client.post(
            url,
            {
                "action": "add_collaborator",
                "collaborator_email": "collaborator@example.com",
            },
        )

        self.assertRedirects(response, url, fetch_redirect_response=False)
        mock_add.assert_called_once()

    @patch("environment.services.add_workbench_collaborator")
    def test_malformed_project_id_is_reported_not_raised(self, mock_add):
        response = self.client.post(
            self._url("published:abc"),
            {
                "action": "add_collaborator",
                "collaborator_email": "collaborator@example.com",
            },
        )

        self.assertEqual(response.status_code, 200)
        mock_add.assert_not_called()
        self.assertIn(
            COLLABORATOR_INVALID_PROJECT_MESSAGE,
            [str(message) for message in response.context["messages"]],
        )
