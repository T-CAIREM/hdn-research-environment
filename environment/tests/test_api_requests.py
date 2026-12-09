"""The requests the portal sends to the workbench API, pinned.

Each case drives a view (or task) as the signed-in owner and captures the
HTTP request at the session layer: method, path, query and JSON body. The
expected requests match the workbench API's request schemas, which refuse
unknown fields, so a field added here must be added to the API first. These
shapes need the API release that accepts user_email on bucket deletion,
billing changes, quotas, workflow status, collaborators and notifications.
"""

import json
from unittest import skipIf
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from environment.entities import EnvironmentType
from project.models import AccessPolicy
from environment.models import BucketSharingInvite, Workflow
from environment.tasks import stop_environments_with_expired_access
from environment.tests.test_acting_user import make_project
from environment.tests.test_workspace_ownership import (
    OTHER_INSTANCE,
    OTHER_SA,
    OTHER_WORKSPACE,
    OWN_BUCKET,
    OWN_INSTANCE,
    OWN_SA,
    OWN_SHARED_WORKSPACE,
    OWN_WORKSPACE,
    create_user,
    make_shared_workspace,
    make_workbench,
    make_workspace,
)

EMAIL = "member@cloud.example.com"


def api_response(payload):
    response = MagicMock()
    response.ok = True
    response.status_code = 200
    response.content = json.dumps(payload).encode()
    response.json.return_value = payload
    return response


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ApiRequestShapesTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)
        self.workspaces = [
            make_workspace(workbenches=[make_workbench()]),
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
            ),
        ]
        self.shared_workspaces = [make_shared_workspace()]
        for target, value in (
            ("environment.services.get_workspaces_list", self.workspaces),
            ("environment.services.get_shared_workspaces_list", self.shared_workspaces),
            (
                "environment.services.get_billing_accounts_list",
                [{"id": "billing-own", "name": "Own", "is_owner": True}],
            ),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sent = []
        self.responses = {}
        workflow_ids = iter(range(1, 1000))

        def send(prepared, timeout):
            self.sent.append(prepared)
            path = urlparse(prepared.url).path
            for suffix, payload in self.responses.items():
                if path.endswith(suffix):
                    return api_response(payload)
            return api_response({"workflow_id": f"workflow-{next(workflow_ids)}"})

        for patcher in (
            patch("environment.api.decorators._apply_api_credentials"),
            patch("environment.api.decorators.Session.send", side_effect=send),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, prepared):
        url = urlparse(prepared.url)
        base = urlparse(settings.CLOUD_RESEARCH_ENVIRONMENTS_API_URL).path
        return (
            prepared.method,
            url.path[len(base) :],
            {key: values[0] for key, values in parse_qs(url.query).items()},
            json.loads(prepared.body) if prepared.body else None,
        )

    def assert_sent(self, *expected):
        self.assertEqual(
            [self.request(prepared) for prepared in self.sent], list(expected)
        )

    def call(self, method, name, body=None, kwargs=None, form=False):
        url = reverse(name, kwargs=kwargs)
        if method == "GET":
            return self.client.get(url, body or {})
        if form:
            return self.client.post(url, body or {})
        return self.client.generic(
            method, url, data=json.dumps(body or {}), content_type="application/json"
        )

    def test_workspace_deletion(self):
        self.call("DELETE", "delete_workspace", {"gcp_project_id": OWN_WORKSPACE})
        self.call(
            "DELETE",
            "react_views.delete_shared_workspace",
            {"gcp_project_id": OWN_SHARED_WORKSPACE},
        )
        self.assert_sent(
            (
                "DELETE",
                "/workspace/delete",
                {},
                {
                    "user_email": EMAIL,
                    "workspace_project_id": OWN_WORKSPACE,
                    "billing_account_id": "billing-own",
                },
            ),
            (
                "DELETE",
                "/workspace/shared/delete",
                {},
                {
                    "user_email": EMAIL,
                    "workspace_project_id": OWN_SHARED_WORKSPACE,
                    "billing_account_id": "billing-own",
                },
            ),
        )

    def test_workbench_actions(self):
        target = {"gcp_project_id": OWN_WORKSPACE, "instance_name": OWN_INSTANCE}
        self.call("PATCH", "stop_running_environment", target)
        self.call("PATCH", "start_stopped_environment", target)
        self.call(
            "PATCH",
            "change_environment_machine_type",
            {**target, "machine_type": "n1-standard-4"},
        )
        self.call("DELETE", "delete_environment", target)
        self.call("PATCH", "renew_environment_certificate", target)
        workbench = {
            "workbench_type": "jupyter",
            "workbench_resource_id": OWN_INSTANCE,
            "user_email": EMAIL,
            "workspace_project_id": OWN_WORKSPACE,
        }
        self.assert_sent(
            ("PUT", "/workbench/stop", {}, workbench),
            ("PUT", "/workbench/start", {}, workbench),
            (
                "PUT",
                "/workbench/update",
                {},
                {**workbench, "machine_type": "n1-standard-4"},
            ),
            ("DELETE", "/workbench/destroy", {}, workbench),
            (
                "PUT",
                "/workbench/renew-ssl-certificate",
                {},
                {
                    "user_email": EMAIL,
                    "workspace_project_id": OWN_WORKSPACE,
                    "workbench_resource_id": OWN_INSTANCE,
                },
            ),
        )

    def test_collaborators(self):
        self.call(
            "POST",
            "leave_shared_environment",
            {"gcp_project_id": OTHER_WORKSPACE, "service_account_name": OTHER_SA},
        )
        self.call(
            "POST",
            "react_views.remove_collaborator",
            {"collaborator_email": "someone@example.com"},
            kwargs={
                "workspace_project_id": OWN_WORKSPACE,
                "service_account_name": OWN_SA,
            },
        )
        self.assert_sent(
            (
                "DELETE",
                "/workbench/collaborators",
                {},
                {
                    "workspace_project_id": OTHER_WORKSPACE,
                    "service_account_name": OTHER_SA,
                    "collaborators": [EMAIL],
                    "user_email": EMAIL,
                },
            ),
            (
                "DELETE",
                "/workbench/collaborators",
                {},
                {
                    "workspace_project_id": OWN_WORKSPACE,
                    "service_account_name": OWN_SA,
                    "collaborators": ["someone@example.com"],
                    "user_email": EMAIL,
                },
            ),
        )

    def test_shared_bucket_creation_and_deletion(self):
        self.call(
            "POST",
            "react_views.create_shared_bucket",
            {"region": "us-central1", "user_defined_bucket_name": "bucket"},
            kwargs={"workspace_id": OWN_SHARED_WORKSPACE},
        )
        self.call("DELETE", "delete_shared_bucket", {"bucket_name": OWN_BUCKET})
        self.assert_sent(
            (
                "POST",
                "/sharing/bucket/create",
                {},
                {
                    "region": "us-central1",
                    "workspace_project_id": OWN_SHARED_WORKSPACE,
                    "user_defined_bucket_name": "bucket",
                    "user_email": EMAIL,
                },
            ),
            (
                "DELETE",
                "/sharing/bucket/delete",
                {},
                {"bucket_name": OWN_BUCKET, "user_email": EMAIL},
            ),
        )

    def test_billing_quotas_and_workflow(self):
        self.responses["/workspace/quotas/" + OWN_WORKSPACE] = {}
        self.responses["/workflow/own-execution"] = {
            "id": "own-execution",
            "build_type": "workbench_stop",
            "status": "in_progress",
            "error": None,
            "workspace_id": OWN_WORKSPACE,
        }
        Workflow.objects.create(
            user=self.user, execution_resource_name="own-execution", in_progress=True
        )
        self.call(
            "POST",
            "react_views.update_workspace_billing_account",
            {
                "workspace_project_id": OWN_WORKSPACE,
                "billing_account_id": "billing-own",
            },
        )
        self.call(
            "GET",
            "react_views.get_quotas",
            kwargs={"workspace_project_id": OWN_WORKSPACE},
        )
        self.call(
            "GET",
            "check_execution_status",
            {"execution_resource_name": "own-execution"},
        )
        self.assert_sent(
            (
                "POST",
                "/workspace/update_billing",
                {},
                {
                    "workspace_project_id": OWN_WORKSPACE,
                    "billing_account_id": "billing-own",
                    "user_email": EMAIL,
                },
            ),
            ("GET", f"/workspace/quotas/{OWN_WORKSPACE}", {"user_email": EMAIL}, None),
            ("GET", "/workflow/own-execution", {"user_email": EMAIL}, None),
        )

    def test_bucket_invitation(self):
        owner = create_user("owner")
        invite = BucketSharingInvite.objects.create(
            owner=owner,
            user_contact_email="member@example.com",
            shared_bucket_name="owner-bucket",
            shared_workspace_name="owner-sharing",
            permissions="read",
        )
        self.call(
            "POST", "react_views.confirm_bucket_sharing", {"token": str(invite.token)}
        )
        self.assert_sent(
            (
                "POST",
                "/sharing/bucket/share",
                {},
                {
                    "sharer_email": "owner@cloud.example.com",
                    "accessor_email": EMAIL,
                    "bucket_name": "owner-bucket",
                    "project_id": "owner-sharing",
                    "permissions": "read",
                },
            ),
        )

    @patch("environment.tasks.get_expired_access_enforcement", return_value="enforce")
    def test_expired_access_job(self, _mode):
        with patch(
            "environment.tasks.get_environment_project_pairs_with_expired_access",
            return_value=[(make_workbench(), None)],
        ), patch(
            "environment.tasks.get_collaborations_with_expired_access",
            return_value=[(self.workspaces[1].workbenches[0], None)],
        ), patch(
            "environment.tasks.send_environment_access_expired"
        ), patch(
            "environment.tasks.terminate_environments_if_access_still_expired"
        ):
            stop_environments_with_expired_access.now(self.user.id)
        self.assert_sent(
            (
                "PUT",
                "/workbench/stop",
                {},
                {
                    "workbench_type": "jupyter",
                    "workbench_resource_id": OWN_INSTANCE,
                    "user_email": EMAIL,
                    "workspace_project_id": OWN_WORKSPACE,
                },
            ),
            (
                "DELETE",
                "/workbench/collaborators",
                {},
                {
                    "workspace_project_id": OTHER_WORKSPACE,
                    "service_account_name": OTHER_SA,
                    "collaborators": [EMAIL],
                    "user_email": EMAIL,
                },
            ),
        )

    def test_collaborator_management_names_the_owner(self):
        self.workspaces[0].workbenches[0].project = make_project(
            "open-dataset", AccessPolicy.OPEN
        )
        self.responses["/workbench/collaborators"] = {"collaborators": []}
        self.responses["/workbench/notifications"] = {"notifications": [{"id": 7}]}
        kwargs = {"workspace_project_id": OWN_WORKSPACE, "service_account_name": OWN_SA}
        self.call(
            "GET",
            "react_views.get_collaborative_environment",
            kwargs={**kwargs, "environment_name": OWN_INSTANCE},
        )
        self.call(
            "POST",
            "react_views.add_collaborator",
            {"collaborator_email": "someone@example.com"},
            kwargs=kwargs,
        )
        self.call(
            "POST",
            "react_views.mark_notification_viewed",
            {**kwargs, "notification_id": 7},
        )
        self.call("POST", "react_views.clear_all_notifications", kwargs=kwargs)
        target = {"workspace_project_id": OWN_WORKSPACE, "service_account_name": OWN_SA}
        self.assert_sent(
            ("GET", "/workbench/collaborators", {**target, "user_email": EMAIL}, None),
            ("GET", "/workbench/notifications", {**target, "user_email": EMAIL}, None),
            (
                "POST",
                "/workbench/collaborators",
                {},
                {
                    **target,
                    "collaborators": ["someone@example.com"],
                    "user_email": EMAIL,
                },
            ),
            ("GET", "/workbench/notifications", {**target, "user_email": EMAIL}, None),
            (
                "POST",
                "/workbench/mark-notification-viewed",
                {},
                {"notification_id": 7, "user_email": EMAIL},
            ),
            ("DELETE", "/workbench/notifications", {}, {**target, "user_email": EMAIL}),
        )

    def test_member_connecting_billing_is_named(self):
        """A member connecting a billing account to a research workspace that
        has none is named, as the owner is; the API checks both cases."""
        self.workspaces.append(
            make_workspace(
                gcp_project_id="workspace-no-billing", is_owner=False, billing=None
            )
        )
        self.call(
            "POST",
            "react_views.update_workspace_billing_account",
            {
                "workspace_project_id": "workspace-no-billing",
                "billing_account_id": "billing-own",
            },
        )
        self.assert_sent(
            (
                "POST",
                "/workspace/update_billing",
                {},
                {
                    "workspace_project_id": "workspace-no-billing",
                    "billing_account_id": "billing-own",
                    "user_email": EMAIL,
                },
            ),
        )

    def test_export_requests_and_their_review(self):
        from django.contrib.auth.models import Permission

        from environment.tests.test_export_release_hold import EXPORT_ID, record

        self.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="environment",
                codename="review_model_exports",
            )
        )
        staff_record = dict(record(), user_email=EMAIL)
        self.responses.update(
            {
                "/sharing/export/requests": {"exports": [record()]},
                f"/sharing/export/requests/{EXPORT_ID}": record("checking"),
                "/link": {"signed_url": "https://storage.example/copy"},
                "/sharing/export/review": {
                    "exports": [staff_record],
                    "total": 1,
                    "next_cursor": None,
                },
                f"/sharing/export/review/{EXPORT_ID}": staff_record,
                "/release": dict(staff_record, state="released"),
                "/deny": dict(staff_record, state="denied"),
                "/inspect": {"signed_url": "https://storage.example/audit"},
            }
        )
        target = {"export_id": EXPORT_ID}
        self.call("GET", "shared_bucket_export_requests")
        self.call("GET", "shared_bucket_export_status", kwargs=target)
        self.call("POST", "shared_bucket_export_link", kwargs=target, form=True)
        self.call("GET", "export_review_queue", {"cursor": "abc"})
        self.call("GET", "export_review_detail", kwargs=target)
        self.call("POST", "export_review_release", {"note": "ok"}, target, form=True)
        self.call(
            "POST",
            "export_review_deny",
            {"deny_reason": "other", "note": "internal", "requester_note": "to you"},
            target,
            form=True,
        )
        self.call("POST", "export_review_inspect", kwargs=target, form=True)
        self.assert_sent(
            ("GET", "/sharing/export/requests", {"user_email": EMAIL}, None),
            (
                "GET",
                f"/sharing/export/requests/{EXPORT_ID}",
                {"user_email": EMAIL},
                None,
            ),
            (
                "POST",
                f"/sharing/export/requests/{EXPORT_ID}/link",
                {},
                {"user_email": EMAIL},
            ),
            (
                "GET",
                "/sharing/export/review",
                {
                    "staff_email": EMAIL,
                    "state": "pending_release",
                    "limit": "50",
                    "cursor": "abc",
                },
                None,
            ),
            (
                "GET",
                f"/sharing/export/review/{EXPORT_ID}",
                {"staff_email": EMAIL},
                None,
            ),
            (
                "POST",
                f"/sharing/export/review/{EXPORT_ID}/release",
                {},
                {"staff_email": EMAIL, "note": "ok"},
            ),
            (
                "POST",
                f"/sharing/export/review/{EXPORT_ID}/deny",
                {},
                {
                    "staff_email": EMAIL,
                    "deny_reason": "other",
                    "note": "internal",
                    "requester_note": "to you",
                },
            ),
            (
                "POST",
                f"/sharing/export/review/{EXPORT_ID}/inspect",
                {},
                {"staff_email": EMAIL},
            ),
        )
