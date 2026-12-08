"""Views act only on workspaces, workbenches and executions in the user's own lists.

Every view that takes a workspace, workbench or execution identifier resolves
it against the signed-in user's lists (as the workbench API reports them)
before calling the API, and passes the API the identifiers it found. A target
that does not exist and one that belongs to someone else get the same answer.
"""

import inspect
import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

import environment.api
import environment.ownership as ownership
import environment.urls
from environment.entities import (
    EnvironmentStatus,
    EnvironmentType,
    Region,
    ResearchEnvironment,
    ResearchWorkspace,
    SharedBucket,
    SharedWorkspace,
    WorkspaceStatus,
)
from environment.exceptions import GetAvailableEnvironmentsFailed
from environment.models import CloudIdentity, Workflow

User = get_user_model()

# Request fields and URL arguments that name a workspace, workbench or
# execution. A route that reads any of them must resolve it.
TARGET_FIELDS = (
    "gcp_project_id",
    "workspace_project_id",
    "workspace_id",
    "shared_workspace_name",
    "instance_name",
    "instance_id",
    "service_account_name",
    "environment_name",
    "execution_resource_name",
)

# Other request fields the views read, so that a request gets as far as the
# target lookup.
OTHER_FIELDS = {
    "environment_type": "jupyter",
    "machine_type": "n1-standard-2",
    "billing_account_id": "billing-own",
    "collaborator_email": "someone@example.com",
    "notification_id": 1,
    "action": "add_collaborator",
    "project_id": "published:1",
    "region": "us-central1",
    "user_defined_bucket_name": "bucket",
    "bucket_name": "bucket-own",
}

# The answer a route gives for a target outside the user's lists, where it is
# not a 404: pages that redirect with a message, and the cards partial, which
# ignores an execution that is not the user's.
EXPECTED_STATUS = {
    "manage_collaborative_environment": 302,
    "update_workspace_billing_account": 302,
    "research_environments_partial": 200,
}

OWN_WORKSPACE = "workspace-own"
OWN_SHARED_WORKSPACE = "sharing-own"
OWN_BUCKET = "bucket-own"
OWN_INSTANCE = "workbench-own"
OWN_SA = "workbench-own-sa"

OTHER_WORKSPACE = "workspace-other"
OTHER_INSTANCE = "workbench-other"
OTHER_SA = "workbench-other-sa"


def create_user(username):
    user = User.objects.create_user(
        email=f"{username}@example.com",
        password="pw",
        username=username,
        is_active=True,
    )
    CloudIdentity.objects.create(
        user=user, gcp_user_id=username, email=f"{username}@cloud.example.com"
    )
    return user


def make_workbench(
    workspace=OWN_WORKSPACE,
    instance=OWN_INSTANCE,
    service_account=OWN_SA,
    workbench_type=EnvironmentType.JUPYTER,
    cpu=2,
    status=EnvironmentStatus.RUNNING,
    dataset_identifier="dataset-group",
):
    return ResearchEnvironment(
        gcp_identifier=instance,
        dataset_identifier=dataset_identifier,
        url=None,
        workspace_name=workspace,
        status=status,
        cpu=cpu,
        memory=8,
        region=Region.US_CENTRAL,
        type=workbench_type,
        project=None,
        machine_type="n1-standard-2",
        disk_size=0,
        gpu_accelerator_type=None,
        service_account_name=service_account,
        workbench_owner_username="owner",
        rstudio_ssl_certificate_expiration_date=None,
    )


def make_workspace(
    gcp_project_id=OWN_WORKSPACE,
    workbenches=(),
    is_owner=True,
    billing="billing-own",
    status=WorkspaceStatus.CREATED,
):
    return ResearchWorkspace(
        gcp_project_id=gcp_project_id,
        gcp_billing_id=billing,
        status=status,
        is_owner=is_owner,
        workbenches=list(workbenches),
    )


def make_shared_workspace(
    gcp_project_id=OWN_SHARED_WORKSPACE,
    is_owner=True,
    buckets=None,
    billing="billing-own",
):
    if buckets is None:
        buckets = [SharedBucket(name=OWN_BUCKET, is_owner=is_owner, is_admin=True)]
    return SharedWorkspace(
        gcp_project_id=gcp_project_id,
        gcp_billing_id=billing,
        is_owner=is_owner,
        status=WorkspaceStatus.CREATED,
        buckets=buckets,
    )


def ok_response(payload=None):
    response = MagicMock()
    response.ok = True
    response.status_code = 200
    response.json.return_value = payload if payload is not None else {}
    return response


class ListsAndApiMixin:
    """Patches the user's lists and every workbench API call."""

    def setUp(self):
        super().setUp()
        self.user = create_user("member")
        self.client.force_login(self.user)
        self.workspaces = [
            make_workspace(workbenches=[make_workbench()]),
        ]
        self.shared_workspaces = [make_shared_workspace()]

        self.mock_workspaces = self._patch(
            "environment.services.get_workspaces_list",
            side_effect=lambda user: list(self.workspaces),
        )
        self.mock_shared_workspaces = self._patch(
            "environment.services.get_shared_workspaces_list",
            side_effect=lambda user: list(self.shared_workspaces),
        )
        self._patch(
            "environment.services.get_billing_accounts_list",
            return_value=[{"id": "billing-own", "name": "Own", "is_owner": True}],
        )
        self.api_calls = {}
        workflow_ids = iter(range(1, 10_000))

        def new_workflow(*args, **kwargs):
            return ok_response({"workflow_id": f"workflow-{next(workflow_ids)}"})

        for name, function in vars(environment.api).items():
            if (
                callable(function)
                and getattr(function, "__module__", "") == "environment.api"
                and hasattr(function, "__wrapped__")
            ):
                self.api_calls[name] = self._patch(
                    f"environment.api.{name}", side_effect=new_workflow
                )

    def api_returns(self, name, payload):
        self.api_calls[name].side_effect = None
        self.api_calls[name].return_value = ok_response(payload)

    def _patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def called_api(self):
        return sorted(name for name, mock in self.api_calls.items() if mock.called)

    def reset_calls(self):
        for mock in self.api_calls.values():
            mock.reset_mock()
        self.mock_workspaces.reset_mock()
        self.mock_shared_workspaces.reset_mock()

    def send(self, method, url, body=None, form=False):
        body = body or {}
        if method == "GET":
            return self.client.get(url, body)
        if form:
            return self.client.generic(
                method,
                url,
                data=_urlencode(body),
                content_type="application/x-www-form-urlencoded",
            )
        return self.client.generic(
            method, url, data=json.dumps(body), content_type="application/json"
        )


def _urlencode(body):
    from urllib.parse import urlencode

    return urlencode(body)


def _route_arguments(pattern):
    return list(getattr(pattern.pattern, "converters", {}).keys())


def _view_source(pattern):
    return inspect.getsource(inspect.unwrap(pattern.callback))


def targeted_patterns():
    """URL patterns whose route or view reads a target field."""
    found = []
    for pattern in environment.urls.urlpatterns:
        arguments = _route_arguments(pattern)
        source = _view_source(pattern)
        if any(argument in TARGET_FIELDS for argument in arguments) or any(
            f'"{field}"' in source for field in TARGET_FIELDS
        ):
            found.append(pattern)
    return found


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class EveryTargetedRouteResolvesItsTargetTestCase(ListsAndApiMixin, TestCase):
    """Walks the URL conf: every route that reads a workspace, workbench or
    execution identifier answers a target outside the user's lists without
    calling the workbench API."""

    def test_route_discovery_finds_the_workspace_and_workbench_routes(self):
        names = {pattern.name for pattern in targeted_patterns()}
        for expected in (
            "delete_workspace",
            "react_views.delete_workspace",
            "delete_shared_workspace",
            "react_views.delete_shared_workspace",
            "delete_environment",
            "react_views.delete_research_environment",
            "stop_running_environment",
            "react_views.stop_running_environment",
            "start_stopped_environment",
            "react_views.start_stopped_environment",
            "change_environment_machine_type",
            "react_views.change_environment_machine_type",
            "renew_environment_certificate",
            "leave_shared_environment",
            "react_views.leave_shared_environment",
            "create_research_environment",
            "react_views.create_research_environment",
            "create_shared_bucket",
            "react_views.create_shared_bucket",
            "update_workspace_billing_account",
            "react_views.update_workspace_billing_account",
            "get_quotas",
            "react_views.get_quotas",
            "manage_collaborative_environment",
            "react_views.mark_notification_viewed",
            "check_execution_status",
            "react_views.check_execution_status",
        ):
            self.assertIn(expected, names)

    def test_every_targeted_route_refuses_a_target_outside_the_users_lists(self):
        patterns = targeted_patterns()
        self.assertGreaterEqual(len(patterns), 35)
        failures = []
        for pattern in patterns:
            arguments = {
                name: f"not-listed-{name}" for name in _route_arguments(pattern)
            }
            if "current_billing_account_id" in arguments:
                arguments["current_billing_account_id"] = "none"
            url = reverse(pattern.name, kwargs=arguments)
            body = {field: f"not-listed-{field}" for field in TARGET_FIELDS}
            body.update(OTHER_FIELDS)
            form = "request.POST" in _view_source(pattern)
            expected = EXPECTED_STATUS.get(pattern.name, 404)
            answered = 0
            for method in ("GET", "POST", "PATCH", "DELETE"):
                self.reset_calls()
                response = self.send(method, url, body, form=form)
                if response.status_code == 405:
                    continue
                answered += 1
                problem = None
                if response.status_code != expected:
                    problem = f"status {response.status_code}, expected {expected}"
                elif self.called_api():
                    problem = f"called the API: {self.called_api()}"
                elif self.mock_workspaces.call_count > 1:
                    problem = "listed workspaces more than once"
                elif self.mock_shared_workspaces.call_count > 1:
                    problem = "listed shared workspaces more than once"
                if problem:
                    failures.append(f"{method} {pattern.name}: {problem}")
            if not answered:
                failures.append(f"{pattern.name}: no method accepted")
        self.assertEqual(failures, [])


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class WorkspaceActionsTestCase(ListsAndApiMixin, TestCase):
    """Workspace deletion and creation inside a workspace act only on the
    user's own workspaces."""

    def setUp(self):
        super().setUp()
        # A workspace the user only collaborates on, as the list reports it.
        self.workspaces.append(
            make_workspace(
                gcp_project_id=OTHER_WORKSPACE,
                is_owner=False,
                workbenches=[
                    make_workbench(
                        workspace=OTHER_WORKSPACE,
                        instance=OTHER_INSTANCE,
                        service_account=OTHER_SA,
                        workbench_type=EnvironmentType.COLLABORATIVE,
                    )
                ],
            )
        )

    def test_html_delete_workspace_acts_only_on_an_owned_workspace(self):
        url = reverse("delete_workspace")
        response = self.send(
            "DELETE",
            url,
            {"gcp_project_id": OTHER_WORKSPACE, "billing_account_id": "x"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.called_api(), [])

        response = self.send(
            "DELETE",
            url,
            {"gcp_project_id": OWN_WORKSPACE, "billing_account_id": "from-request"},
        )
        self.assertEqual(response.status_code, 200)
        self.api_calls["delete_workspace"].assert_called_once_with(
            email="member@cloud.example.com",
            gcp_project_id=OWN_WORKSPACE,
            billing_account_id="billing-own",
        )

    def test_json_delete_workspace_acts_only_on_an_owned_workspace(self):
        url = reverse("react_views.delete_workspace")
        for project in (OTHER_WORKSPACE, "workspace-unknown"):
            response = self.send(
                "DELETE", url, {"gcp_project_id": project, "billing_account_id": "x"}
            )
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"error": "Not found."})
        self.assertEqual(self.called_api(), [])

        response = self.send("DELETE", url, {"gcp_project_id": OWN_WORKSPACE})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.called_api(), ["delete_workspace"])

    def test_shared_workspace_deletion_is_for_its_owner(self):
        self.shared_workspaces.append(
            make_shared_workspace(gcp_project_id="sharing-other", is_owner=False)
        )
        for name in ("delete_shared_workspace", "react_views.delete_shared_workspace"):
            response = self.send(
                "DELETE", reverse(name), {"gcp_project_id": "sharing-other"}
            )
            self.assertEqual(response.status_code, 404, name)
        self.assertEqual(self.called_api(), [])

        response = self.send(
            "DELETE",
            reverse("delete_shared_workspace"),
            {"gcp_project_id": OWN_SHARED_WORKSPACE},
        )
        self.assertEqual(response.status_code, 200)
        self.api_calls["delete_shared_workspace"].assert_called_once_with(
            user_email="member@cloud.example.com",
            workspace_project_id=OWN_SHARED_WORKSPACE,
            billing_account_id="billing-own",
        )

    def test_workbench_creation_page_is_for_an_owned_workspace(self):
        response = self.client.get(
            reverse(
                "create_research_environment", kwargs={"workspace_id": OTHER_WORKSPACE}
            )
        )
        self.assertEqual(response.status_code, 404)
        self.reset_calls()
        response = self.client.get(
            reverse(
                "create_research_environment", kwargs={"workspace_id": OWN_WORKSPACE}
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_workspaces.call_count, 1)

    def test_json_workbench_creation_is_for_an_owned_workspace(self):
        response = self.send(
            "POST",
            reverse(
                "react_views.create_research_environment",
                kwargs={"workspace_project_id": OTHER_WORKSPACE},
            ),
            {"project_id": "published:1", "shared_bucket": ["someone-elses-bucket"]},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.called_api(), [])

    def test_shared_bucket_creation_is_for_an_owned_sharing_workspace(self):
        self.shared_workspaces.append(
            make_shared_workspace(gcp_project_id="sharing-other", is_owner=False)
        )
        response = self.client.post(
            reverse("create_shared_bucket", kwargs={"workspace_id": "sharing-other"}),
            {"region": "us-central1", "user_defined_bucket_name": "bucket"},
        )
        self.assertEqual(response.status_code, 404)
        response = self.send(
            "POST",
            reverse(
                "react_views.create_shared_bucket",
                kwargs={"workspace_id": "sharing-other"},
            ),
            {"region": "us-central1", "user_defined_bucket_name": "bucket"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.called_api(), [])

        response = self.send(
            "POST",
            reverse(
                "react_views.create_shared_bucket",
                kwargs={"workspace_id": OWN_SHARED_WORKSPACE},
            ),
            {
                "region": "us-central1",
                "user_defined_bucket_name": "bucket",
                "workspace_project_id": "sharing-other",
            },
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            self.api_calls["create_shared_bucket"].call_args.kwargs[
                "workspace_project_id"
            ],
            OWN_SHARED_WORKSPACE,
        )

    def test_quotas_are_read_for_an_owned_workspace(self):
        self.api_returns("list_quotas_data", {})
        for name in ("get_quotas", "react_views.get_quotas"):
            response = self.client.get(
                reverse(name, kwargs={"workspace_project_id": OTHER_WORKSPACE})
            )
            self.assertEqual(response.status_code, 404, name)
        self.assertEqual(self.called_api(), [])
        response = self.client.get(
            reverse(
                "react_views.get_quotas", kwargs={"workspace_project_id": OWN_WORKSPACE}
            )
        )
        self.assertEqual(response.status_code, 200)
        self.api_calls["list_quotas_data"].assert_called_once_with(
            OWN_WORKSPACE, user_email="member@cloud.example.com"
        )

    def test_owner_of_a_sharing_workspace_changes_its_billing(self):
        self.api_returns("update_workspace_billing_account", {})
        response = self.send(
            "POST",
            reverse("react_views.update_workspace_billing_account"),
            {
                "workspace_project_id": OWN_SHARED_WORKSPACE,
                "billing_account_id": "billing-own",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.api_calls["update_workspace_billing_account"].assert_called_once_with(
            OWN_SHARED_WORKSPACE, "billing-own", user_email="member@cloud.example.com"
        )

    def test_billing_of_a_members_workspace_that_has_one_is_not_changed(self):
        response = self.send(
            "POST",
            reverse("react_views.update_workspace_billing_account"),
            {
                "workspace_project_id": OTHER_WORKSPACE,
                "billing_account_id": "billing-own",
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.called_api(), [])

    def test_member_connects_billing_to_a_workspace_without_one(self):
        self.workspaces.append(
            make_workspace(
                gcp_project_id="workspace-no-billing", is_owner=False, billing=None
            )
        )
        self.api_returns("update_workspace_billing_account", {})
        response = self.send(
            "POST",
            reverse("react_views.update_workspace_billing_account"),
            {
                "workspace_project_id": "workspace-no-billing",
                "billing_account_id": "billing-own",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.api_calls["update_workspace_billing_account"].call_args.args[:2],
            ("workspace-no-billing", "billing-own"),
        )
        page = self.client.get(
            reverse(
                "update_workspace_billing_account",
                kwargs={
                    "workspace_project_id": "workspace-no-billing",
                    "current_billing_account_id": "__none__",
                },
            )
        )
        self.assertEqual(page.status_code, 200)

    def test_members_of_a_sharing_workspace_without_billing_do_not_connect_one(self):
        self.shared_workspaces.append(
            make_shared_workspace(
                gcp_project_id="sharing-no-billing", is_owner=False, billing=None
            )
        )
        response = self.send(
            "POST",
            reverse("react_views.update_workspace_billing_account"),
            {
                "workspace_project_id": "sharing-no-billing",
                "billing_account_id": "billing-own",
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.called_api(), [])

    def test_workspace_list_offers_what_the_server_allows(self):
        self.workspaces = [
            make_workspace(
                workbenches=[
                    make_workbench(
                        workbench_type=EnvironmentType.RSTUDIO, instance="rs-own"
                    )
                ]
            ),
            make_workspace(
                gcp_project_id="workspace-no-billing",
                is_owner=False,
                billing=None,
                workbenches=[
                    make_workbench(
                        workspace="workspace-no-billing",
                        instance="rs-shared",
                        workbench_type=EnvironmentType.RSTUDIO,
                    )
                ],
            ),
            make_workspace(gcp_project_id=OTHER_WORKSPACE, is_owner=False),
        ]
        expiring = "2000-01-01T00:00:00Z"
        for workspace in self.workspaces:
            for workbench in workspace.workbenches:
                workbench.rstudio_ssl_certificate_expiration_date = expiring
        with patch("environment.services.get_running_workflows", return_value=[]):
            content = self.client.get(reverse("research_environments")).content.decode()
        connect = reverse(
            "update_workspace_billing_account",
            kwargs={
                "workspace_project_id": "workspace-no-billing",
                "current_billing_account_id": "__none__",
            },
        )
        self.assertIn(f'href="{connect}"', content)
        self.assertNotIn(
            reverse(
                "update_workspace_billing_account",
                kwargs={
                    "workspace_project_id": OTHER_WORKSPACE,
                    "current_billing_account_id": "__none__",
                },
            ),
            content,
        )
        self.assertIn('data-target="#renew-rs-own"', content)
        self.assertNotIn('data-target="#renew-rs-shared"', content)

    def test_lists_that_cannot_load_refuse_without_calling_the_api(self):
        self.mock_workspaces.side_effect = GetAvailableEnvironmentsFailed("down")
        response = self.send(
            "DELETE",
            reverse("react_views.delete_workspace"),
            {"gcp_project_id": OWN_WORKSPACE},
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.called_api(), [])


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class WorkbenchActionsTestCase(ListsAndApiMixin, TestCase):
    """The workspace owner may stop, start, resize and destroy a workbench; a
    collaborator may open it, leave it and renew its certificate, as the
    workspace list offers."""

    def setUp(self):
        super().setUp()
        self.workspaces.append(
            make_workspace(
                gcp_project_id=OTHER_WORKSPACE,
                is_owner=False,
                workbenches=[
                    make_workbench(
                        workspace=OTHER_WORKSPACE,
                        instance=OTHER_INSTANCE,
                        service_account=OTHER_SA,
                        workbench_type=EnvironmentType.COLLABORATIVE,
                    )
                ],
            )
        )

    OWNER_ONLY = (
        ("PATCH", "stop_running_environment", "instance_name", "stop_workbench"),
        ("PATCH", "start_stopped_environment", "instance_name", "start_workbench"),
        (
            "PATCH",
            "change_environment_machine_type",
            "instance_name",
            "change_workbench_machine_type",
        ),
        ("DELETE", "delete_environment", "instance_name", "delete_workbench"),
        (
            "PATCH",
            "react_views.stop_running_environment",
            "instance_id",
            "stop_workbench",
        ),
        (
            "PATCH",
            "react_views.start_stopped_environment",
            "instance_id",
            "start_workbench",
        ),
        (
            "PATCH",
            "react_views.change_environment_machine_type",
            "instance_name",
            "change_workbench_machine_type",
        ),
        (
            "DELETE",
            "react_views.delete_research_environment",
            "instance_id",
            "delete_workbench",
        ),
    )

    def test_collaborator_cannot_stop_start_resize_or_destroy(self):
        for method, name, instance_field, _api in self.OWNER_ONLY:
            response = self.send(
                method,
                reverse(name),
                {
                    "gcp_project_id": OTHER_WORKSPACE,
                    instance_field: OTHER_INSTANCE,
                    "environment_type": "jupyter",
                    "machine_type": "n1-standard-2",
                },
            )
            self.assertEqual(response.status_code, 404, name)
        self.assertEqual(self.called_api(), [])

    def test_unlisted_workbench_gets_the_same_answer_as_a_collaborators(self):
        for method, name, instance_field, _api in self.OWNER_ONLY:
            unlisted = self.send(
                method,
                reverse(name),
                {"gcp_project_id": "workspace-unknown", instance_field: "unknown"},
            )
            collaborator = self.send(
                method,
                reverse(name),
                {"gcp_project_id": OTHER_WORKSPACE, instance_field: OTHER_INSTANCE},
            )
            self.assertEqual(unlisted.status_code, collaborator.status_code, name)
            self.assertEqual(unlisted.content, collaborator.content, name)

    def test_owner_actions_use_the_listed_workbench_not_request_values(self):
        for method, name, instance_field, api_name in self.OWNER_ONLY:
            self.reset_calls()
            response = self.send(
                method,
                reverse(name),
                {
                    "gcp_project_id": OWN_WORKSPACE,
                    instance_field: OWN_INSTANCE,
                    "environment_type": "collaborative",
                    "machine_type": "n1-standard-4",
                    "dataset_identifier": "not-the-workbench-dataset",
                },
            )
            self.assertIn(response.status_code, (200, 202), name)
            self.assertEqual(self.called_api(), [api_name], name)
            kwargs = self.api_calls[api_name].call_args.kwargs
            self.assertEqual(kwargs["workspace_project_id"], OWN_WORKSPACE, name)
            self.assertEqual(kwargs["workbench_resource_id"], OWN_INSTANCE, name)
            self.assertEqual(kwargs["workbench_type"], "jupyter", name)
            self.assertEqual(kwargs["user_email"], "member@cloud.example.com", name)
            self.assertLessEqual(self.mock_workspaces.call_count, 1, name)

    def test_collaborator_leaves_a_workbench_shared_with_them(self):
        for name in (
            "leave_shared_environment",
            "react_views.leave_shared_environment",
        ):
            self.reset_calls()
            response = self.send(
                "POST",
                reverse(name),
                {"gcp_project_id": OTHER_WORKSPACE, "service_account_name": OTHER_SA},
            )
            self.assertEqual(response.status_code, 200, name)
            self.api_calls["remove_workbench_collaborators"].assert_called_once_with(
                workspace_project_id=OTHER_WORKSPACE,
                service_account_name=OTHER_SA,
                collaborators=["member@cloud.example.com"],
            )

    def test_leave_is_only_for_a_workbench_shared_with_the_user(self):
        for body in (
            {"gcp_project_id": OWN_WORKSPACE, "service_account_name": OWN_SA},
            {"gcp_project_id": "workspace-unknown", "service_account_name": "sa"},
        ):
            response = self.send("POST", reverse("leave_shared_environment"), body)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.called_api(), [])

    def test_certificate_renewal_is_for_the_workspace_owner(self):
        url = reverse("renew_environment_certificate")
        for body in (
            {"gcp_project_id": "workspace-unknown", "instance_name": "x"},
            {"gcp_project_id": OTHER_WORKSPACE, "instance_name": OTHER_INSTANCE},
        ):
            response = self.send("PATCH", url, body)
            self.assertEqual(response.status_code, 404, body)
        self.assertEqual(self.called_api(), [])
        response = self.send(
            "PATCH",
            url,
            {"gcp_project_id": OWN_WORKSPACE, "instance_name": OWN_INSTANCE},
        )
        self.assertEqual(response.status_code, 200)
        self.api_calls["renew_environment_certificate"].assert_called_once_with(
            user_email="member@cloud.example.com",
            workspace_project_id=OWN_WORKSPACE,
            workbench_resource_id=OWN_INSTANCE,
        )

    def test_start_reads_the_draft_gate_from_the_listed_workbench(self):
        with patch(
            "environment.services._assert_draft_workbench_startable"
        ) as mock_gate:
            self.send(
                "PATCH",
                reverse("start_stopped_environment"),
                {
                    "gcp_project_id": OWN_WORKSPACE,
                    "instance_name": OWN_INSTANCE,
                    "dataset_identifier": "a" + "0" * 32,
                },
            )
        self.assertEqual(mock_gate.call_args.args[3], "dataset-group")


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ExecutionStatusTestCase(ListsAndApiMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.other = create_user("other")
        Workflow.objects.create(
            user=self.other, execution_resource_name="other-execution", in_progress=True
        )
        Workflow.objects.create(
            user=self.user, execution_resource_name="own-execution", in_progress=True
        )
        self.api_returns(
            "get_workflow",
            {
                "id": "x",
                "build_type": "workbench_stop",
                "status": "success",
                "error": None,
                "workspace_id": OWN_WORKSPACE,
            },
        )

    def test_status_of_another_users_execution_is_not_read_or_changed(self):
        for name in ("check_execution_status", "react_views.check_execution_status"):
            response = self.client.get(
                reverse(name), {"execution_resource_name": "other-execution"}
            )
            self.assertEqual(response.status_code, 404, name)
        self.assertEqual(self.called_api(), [])
        self.assertTrue(
            Workflow.objects.get(execution_resource_name="other-execution").in_progress
        )

    def test_status_of_own_execution(self):
        response = self.client.get(
            reverse("check_execution_status"),
            {"execution_resource_name": "own-execution"},
        )
        self.assertEqual(response.json(), {"finished": True})
        self.api_calls["get_workflow"].assert_called_once_with(
            "own-execution", user_email="member@cloud.example.com"
        )
        self.assertFalse(
            Workflow.objects.get(execution_resource_name="own-execution").in_progress
        )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class OwnershipLookupTestCase(TestCase):
    """The lookups themselves, on a request object."""

    def setUp(self):
        self.user = create_user("member")
        self.request = RequestFactory().get("/")
        self.request.user = self.user
        self.own = make_workbench()
        self.shared_with_user = make_workbench(
            workspace=OTHER_WORKSPACE, instance=OTHER_INSTANCE, service_account=OTHER_SA
        )
        self.workspaces = [
            make_workspace(workbenches=[self.own]),
            make_workspace(
                gcp_project_id=OTHER_WORKSPACE,
                is_owner=False,
                workbenches=[self.shared_with_user],
            ),
        ]

    @patch("environment.services.get_workspaces_list")
    def test_workbench_roles(self, mock_workspaces):
        mock_workspaces.return_value = self.workspaces
        self.assertIs(
            ownership.workbench(
                self.request, OWN_WORKSPACE, instance_name=OWN_INSTANCE
            ),
            self.own,
        )
        self.assertIs(
            ownership.workbench(
                self.request, OWN_WORKSPACE, service_account_name=OWN_SA
            ),
            self.own,
        )
        self.assertIs(
            ownership.workbench(
                self.request,
                OTHER_WORKSPACE,
                instance_name=OTHER_INSTANCE,
                role=ownership.COLLABORATOR,
            ),
            self.shared_with_user,
        )
        for args, kwargs in (
            ((OTHER_WORKSPACE,), {"instance_name": OTHER_INSTANCE}),
            ((OWN_WORKSPACE,), {"instance_name": OTHER_INSTANCE}),
            (
                (OWN_WORKSPACE,),
                {"instance_name": OWN_INSTANCE, "service_account_name": "x"},
            ),
            (
                (OWN_WORKSPACE,),
                {"instance_name": OWN_INSTANCE, "role": ownership.COLLABORATOR},
            ),
            ((OWN_WORKSPACE,), {}),
            ((None,), {"instance_name": OWN_INSTANCE}),
            ((["list"],), {"instance_name": OWN_INSTANCE}),
            ((OWN_WORKSPACE,), {"instance_name": ""}),
        ):
            with self.assertRaises(ownership.TargetNotFound, msg=(args, kwargs)):
                ownership.workbench(self.request, *args, **kwargs)
        # Every lookup above shared one fetch of the list.
        mock_workspaces.assert_called_once_with(self.user)

    @patch("environment.services.get_workspaces_list")
    def test_a_failed_list_is_not_cached(self, mock_workspaces):
        mock_workspaces.side_effect = [
            GetAvailableEnvironmentsFailed("down"),
            self.workspaces,
        ]
        with self.assertRaises(ownership.OwnershipListsUnavailable):
            ownership.workspace(self.request, OWN_WORKSPACE)
        self.assertEqual(
            ownership.workspace(self.request, OWN_WORKSPACE).gcp_project_id,
            OWN_WORKSPACE,
        )

    @patch("environment.services.get_workspaces_list")
    def test_created_workspaces_only_when_asked(self, mock_workspaces):
        mock_workspaces.return_value = [
            make_workspace(status=WorkspaceStatus.DESTROYING)
        ]
        self.assertEqual(
            ownership.workspace(self.request, OWN_WORKSPACE).status,
            WorkspaceStatus.DESTROYING,
        )
        with self.assertRaises(ownership.TargetNotFound):
            ownership.workspace(self.request, OWN_WORKSPACE, created=True)

    @patch("environment.services.get_shared_workspaces_list")
    def test_shared_bucket_under_its_workspace(self, mock_shared):
        mock_shared.return_value = [
            make_shared_workspace(),
            make_shared_workspace(
                gcp_project_id="sharing-other",
                is_owner=False,
                buckets=[
                    SharedBucket(name="bucket-other", is_owner=False, is_admin=False)
                ],
            ),
        ]
        self.assertEqual(
            ownership.shared_bucket(
                self.request, OWN_SHARED_WORKSPACE, OWN_BUCKET, owner=True
            ).name,
            OWN_BUCKET,
        )
        self.assertEqual(
            ownership.shared_bucket(
                self.request, "sharing-other", "bucket-other", owner=False
            ).name,
            "bucket-other",
        )
        for workspace_name, bucket_name, owner in (
            ("sharing-other", "bucket-other", True),
            ("sharing-other", OWN_BUCKET, False),
            (OWN_SHARED_WORKSPACE, "bucket-other", False),
        ):
            with self.assertRaises(ownership.TargetNotFound):
                ownership.shared_bucket(
                    self.request, workspace_name, bucket_name, owner=owner
                )

    def test_execution_belongs_to_the_user(self):
        other = create_user("other")
        Workflow.objects.create(user=other, execution_resource_name="theirs")
        Workflow.objects.create(user=self.user, execution_resource_name="mine")
        self.assertEqual(
            ownership.execution(self.request, "mine").execution_resource_name, "mine"
        )
        for name in ("theirs", "absent", "", None, ["mine"]):
            with self.assertRaises(ownership.TargetNotFound):
                ownership.execution(self.request, name)


class ActingUserOnApiRequestsTestCase(TestCase):
    """The acting user's email goes with the quota, billing and workflow
    requests, so the workbench API can check ownership as well."""

    def test_request_shapes(self):
        from environment.api import (
            get_workflow,
            list_quotas_data,
            update_workspace_billing_account,
        )

        sent = []

        def capture(prepared, timeout):
            sent.append(prepared)
            return MagicMock(ok=True)

        with patch("environment.api.decorators._apply_api_credentials"), patch(
            "environment.api.decorators.Session.send", side_effect=capture
        ):
            list_quotas_data("workspace-1", user_email="member@cloud.example.com")
            get_workflow("workflow-1", user_email="member@cloud.example.com")
            update_workspace_billing_account(
                "workspace-1", "billing-1", user_email="member@cloud.example.com"
            )
            list_quotas_data("workspace-1")
            update_workspace_billing_account("workspace-1", "billing-1")

        self.assertTrue(
            sent[0].url.endswith(
                "/workspace/quotas/workspace-1?user_email=member%40cloud.example.com"
            )
        )
        self.assertTrue(
            sent[1].url.endswith(
                "/workflow/workflow-1?user_email=member%40cloud.example.com"
            )
        )
        self.assertEqual(
            json.loads(sent[2].body),
            {
                "workspace_project_id": "workspace-1",
                "billing_account_id": "billing-1",
                "user_email": "member@cloud.example.com",
            },
        )
        self.assertTrue(sent[3].url.endswith("/workspace/quotas/workspace-1"))
        self.assertNotIn("user_email", json.loads(sent[4].body))
