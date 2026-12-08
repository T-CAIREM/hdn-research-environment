"""Every route of the app is classified by what it acts on, and each class is
checked.

ROUTES lists every URL name in environment.urls with the kind of target it
acts on. A route missing from ROUTES (or listed but gone) fails the test, so a
new view is classified when it is added, whatever its parameters are called.
Each class is then exercised with a target that is not the signed-in user's.
"""

import inspect
import json
from unittest import skipIf
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

import environment.urls
from environment.models import (
    BillingAccountSharingInvite,
    BucketSharingInvite,
    CloudIdentity,
)
from environment.tests.test_workspace_ownership import (
    OTHER_FIELDS,
    TARGET_FIELDS,
    ListsAndApiMixin,
    create_user,
)

User = get_user_model()

# A workspace, sharing workspace, workbench or execution, resolved from the
# user's own lists before any API call.
WORKSPACE = "workspace"
# A shared bucket the portal checks against the user's shared workspaces (or a
# share record of the user's).
BUCKET_PORTAL = "bucket checked by the portal"
# A shared bucket the workbench API authorises from the bucket's IAM bindings,
# for the acting user named in the request.
BUCKET_API = "bucket authorised by the API for the acting user"
# A billing account checked against the user's own billing accounts (or a
# share record of the user's).
BILLING = "billing account"
# An invitation token, accepted only by its addressee.
INVITATION = "invitation"
# The admin console, behind the console permission.
ADMIN = "admin console"
# No target: the user's own lists and account, or the site's catalogue.
NO_TARGET = "no target"

ROUTES = {
    # Workspaces, sharing workspaces, workbenches and executions.
    "research_environments_partial": WORKSPACE,
    "stop_running_environment": WORKSPACE,
    "start_stopped_environment": WORKSPACE,
    "change_environment_machine_type": WORKSPACE,
    "delete_environment": WORKSPACE,
    "create_research_environment": WORKSPACE,
    "leave_shared_environment": WORKSPACE,
    "renew_environment_certificate": WORKSPACE,
    "manage_collaborative_environment": WORKSPACE,
    "check_execution_status": WORKSPACE,
    "delete_workspace": WORKSPACE,
    "get_quotas": WORKSPACE,
    "delete_shared_workspace": WORKSPACE,
    "create_shared_bucket": WORKSPACE,
    "manage_shared_bucket": WORKSPACE,
    "manage_shared_bucket_files": WORKSPACE,
    "update_workspace_billing_account": WORKSPACE,
    "react_views.delete_shared_workspace": WORKSPACE,
    "react_views.delete_workspace": WORKSPACE,
    "react_views.create_research_environment": WORKSPACE,
    "react_views.delete_research_environment": WORKSPACE,
    "react_views.stop_running_environment": WORKSPACE,
    "react_views.start_stopped_environment": WORKSPACE,
    "react_views.change_environment_machine_type": WORKSPACE,
    "react_views.create_shared_bucket": WORKSPACE,
    "react_views.share_bucket": WORKSPACE,
    "react_views.update_workspace_billing_account": WORKSPACE,
    "react_views.get_quotas": WORKSPACE,
    "react_views.get_collaborative_environment": WORKSPACE,
    "react_views.add_collaborator": WORKSPACE,
    "react_views.remove_collaborator": WORKSPACE,
    "react_views.mark_notification_viewed": WORKSPACE,
    "react_views.clear_all_notifications": WORKSPACE,
    "react_views.leave_shared_environment": WORKSPACE,
    "react_views.check_execution_status": WORKSPACE,
    # Shared buckets.
    "delete_shared_bucket": BUCKET_PORTAL,
    "react_views.delete_shared_bucket": BUCKET_PORTAL,
    "react_views.revoke_shared_bucket_access": BUCKET_PORTAL,
    "react_views.get_bucket_shares": BUCKET_PORTAL,
    "generate_bucket_signed_url": BUCKET_API,
    "export_shared_bucket_file": BUCKET_API,
    "get_shared_bucket_content": BUCKET_API,
    "create_shared_bucket_directory": BUCKET_API,
    "delete_shared_bucket_content": BUCKET_API,
    "react_views.generate_signed_url": BUCKET_API,
    "react_views.export_shared_bucket_file": BUCKET_API,
    "react_views.get_shared_bucket_content": BUCKET_API,
    "react_views.create_shared_bucket_directory": BUCKET_API,
    "react_views.delete_shared_bucket_content": BUCKET_API,
    # Billing accounts.
    "manage_billing_account": BILLING,
    "react_views.share_billing_account": BILLING,
    "react_views.revoke_billing_account_access": BILLING,
    "react_views.get_billing_shares": BILLING,
    # Invitations.
    "confirm_billing_account_sharing": INVITATION,
    "confirm_bucket_sharing": INVITATION,
    "react_views.confirm_bucket_sharing": INVITATION,
    "react_views.confirm_billing_account_sharing": INVITATION,
    "react_views.get_bucket_sharing_invitation": INVITATION,
    # Admin console.
    "create_cloud_group": ADMIN,
    "delete_cloud_group": ADMIN,
    "add_user_to_cloud_group": ADMIN,
    "remove_user_from_cloud_group": ADMIN,
    "cloud_groups": ADMIN,
    "cloud_groups_management": ADMIN,
    "cloud_groups_management_partial": ADMIN,
    "add_roles_to_cloud_group": ADMIN,
    "remove_roles_from_cloud_group": ADMIN,
    "get_datasets_monitoring_data": ADMIN,
    # No target.
    "research_environments": NO_TARGET,  # the user's own lists
    "identity_provisioning": NO_TARGET,  # the user's own cloud identity
    "create_workspace": NO_TARGET,  # billing account chosen from the user's own
    "create_shared_workspace": NO_TARGET,  # billing account chosen from the user's own
    "get_available_machine_types_and_gpus_partial": NO_TARGET,  # machine catalogue
    # Reads whether an email's account may use a dataset; changes nothing.
    "validate_collaborator_project_access": NO_TARGET,
    "react_views.get_workspaces_list": NO_TARGET,
    "react_views.get_shared_workspaces_list": NO_TARGET,
    "react_views.get_billing_accounts_list": NO_TARGET,
    "react_views.get_user": NO_TARGET,
    "react_views.create_shared_workspace": NO_TARGET,
    "react_views.create_workspace": NO_TARGET,
    "react_views.get_available_projects": NO_TARGET,
    "react_views.get_environment_resource_options": NO_TARGET,
    "react_views.identity_provisioning": NO_TARGET,
    "react_views.static_pages": NO_TARGET,
    "react_views.front_page_buttons": NO_TARGET,
    # Emails of accounts that may use a dataset; changes nothing.
    "react_views.search_users_by_cloud_email": NO_TARGET,
    "react_views.get_workflows": NO_TARGET,
}

# The answer to a target outside the user's own lists, where it is not 404.
EXPECTED_STATUS = {
    "manage_collaborative_environment": 302,
    "update_workspace_billing_account": 302,
    "research_environments_partial": 200,
    "react_views.get_bucket_shares": 200,
    "react_views.get_billing_shares": 200,
}

# API calls that carry no user and return no user data.
USERLESS_API_CALLS = {"get_export_settings"}

METHODS = ("GET", "POST", "PATCH", "DELETE")


def patterns_in(category):
    return [
        pattern
        for pattern in environment.urls.urlpatterns
        if ROUTES.get(pattern.name) == category
    ]


def route_arguments(pattern):
    return list(getattr(pattern.pattern, "converters", {}).keys())


def view_source(pattern):
    return inspect.getsource(inspect.unwrap(pattern.callback))


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class RouteRegistryTestCase(ListsAndApiMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.other = create_user("other")
        self.own_email = self.user.cloud_identity.email

    def test_every_route_is_classified(self):
        names = [pattern.name for pattern in environment.urls.urlpatterns]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(sorted(set(names) - set(ROUTES)), [], "unclassified routes")
        self.assertEqual(sorted(set(ROUTES) - set(names)), [], "routes that are gone")

    def answered_methods(self, url, body, form=False):
        """Yield (method, response) for each method the route accepts.

        API calls and list fetches are reset before each request, so checks
        made in the loop body see that request's calls only.
        """
        answered = 0
        for method in METHODS:
            self.reset_calls()
            response = self.send(method, url, body, form=form)
            if response.status_code == 405:
                continue
            answered += 1
            yield method, response
        self.assertTrue(answered, url)

    def foreign_request(self, pattern, extra=None):
        arguments = {name: f"not-listed-{name}" for name in route_arguments(pattern)}
        if "current_billing_account_id" in arguments:
            arguments["current_billing_account_id"] = "none"
        for name in ("user_id", "cloud_group_id"):
            if name in arguments:
                arguments[name] = "1"
        body = {field: f"not-listed-{field}" for field in TARGET_FIELDS}
        body.update(OTHER_FIELDS)
        body["bucket_name"] = "not-listed-bucket"
        body.update(extra or {})
        return reverse(pattern.name, kwargs=arguments), body

    def test_workspace_routes_refuse_targets_outside_the_users_lists(self):
        failures = []
        patterns = patterns_in(WORKSPACE)
        self.assertEqual(len(patterns), 35)
        for pattern in patterns:
            url, body = self.foreign_request(pattern)
            expected = EXPECTED_STATUS.get(pattern.name, 404)
            form = "request.POST" in view_source(pattern)
            for method, response in self.answered_methods(url, body, form=form):
                if response.status_code != expected:
                    failures.append(f"{method} {pattern.name}: {response.status_code}")
                if self.called_api():
                    failures.append(f"{method} {pattern.name}: {self.called_api()}")
                if self.mock_workspaces.call_count > 1:
                    failures.append(f"{method} {pattern.name}: listed twice")
                if self.mock_shared_workspaces.call_count > 1:
                    failures.append(f"{method} {pattern.name}: shared listed twice")
        self.assertEqual(failures, [])

    def test_bucket_routes_checked_by_the_portal(self):
        share = BucketSharingInvite.objects.create(
            owner=self.other,
            user_contact_email="third@example.com",
            shared_bucket_name="not-listed-bucket",
            shared_workspace_name="sharing-other",
        )
        failures = []
        for pattern in patterns_in(BUCKET_PORTAL):
            url, body = self.foreign_request(
                pattern, {"share_id": share.pk, "bucket_name": "not-listed-bucket"}
            )
            expected = EXPECTED_STATUS.get(pattern.name, 404)
            for method, response in self.answered_methods(url, body):
                if response.status_code != expected:
                    failures.append(f"{method} {pattern.name}: {response.status_code}")
                if self.called_api():
                    failures.append(f"{method} {pattern.name}: {self.called_api()}")
                if expected == 200 and response.json() != {
                    "bucket_sharing_invites": []
                }:
                    failures.append(f"{method} {pattern.name}: {response.json()}")
        share.refresh_from_db()
        self.assertFalse(share.is_revoked)
        self.assertEqual(failures, [])

    def test_bucket_routes_authorised_by_the_api_name_the_acting_user(self):
        self.api_returns(
            "generate_signed_url", {"signed_url": "https://storage.example/upload"}
        )
        self.api_returns("get_shared_bucket_content", [])
        self.api_returns(
            "get_shared_bucket",
            {"bucket_name": "not-listed-bucket", "is_owner": False, "is_admin": False},
        )
        failures = []
        extra = {
            "filename": "model.pt",
            "size": 10,
            "full_path": "model.pt",
            "parent_path": "",
            "directory_name": "folder",
        }
        for pattern in patterns_in(BUCKET_API):
            url, body = self.foreign_request(pattern, extra)
            form = "request.POST" in view_source(pattern)
            for method, response in self.answered_methods(url, body, form=form):
                calls = [
                    (name, mock.call_args)
                    for name, mock in self.api_calls.items()
                    if mock.called and name not in USERLESS_API_CALLS
                ]
                if not calls:
                    failures.append(f"{method} {pattern.name}: no API call")
                for name, call in calls:
                    values = list(call.args) + list(call.kwargs.values())
                    emails = {v for v in values if isinstance(v, str) and "@" in v}
                    if emails != {self.own_email}:
                        failures.append(f"{method} {pattern.name}: {name} {emails}")
        self.assertEqual(failures, [])

    def test_billing_routes_refuse_another_users_billing_account(self):
        share = BillingAccountSharingInvite.objects.create(
            owner=self.other,
            user_contact_email="third@example.com",
            billing_account_id="012345-6789AB-CDEF01",
        )
        failures = []
        for pattern in patterns_in(BILLING):
            url, body = self.foreign_request(
                pattern, {"share_id": share.pk, "action": "revoke_access"}
            )
            expected = EXPECTED_STATUS.get(pattern.name, 404)
            form = "request.POST" in view_source(pattern)
            for method, response in self.answered_methods(url, body, form=form):
                if response.status_code != expected:
                    failures.append(f"{method} {pattern.name}: {response.status_code}")
                if self.called_api():
                    failures.append(f"{method} {pattern.name}: {self.called_api()}")
                if expected == 200 and response.json() != {
                    "billing_sharing_invites": []
                }:
                    failures.append(f"{method} {pattern.name}: {response.json()}")
        share.refresh_from_db()
        self.assertFalse(share.is_revoked)
        self.assertEqual(failures, [])

    def test_invitation_routes_refuse_an_invitation_for_another_address(self):
        bucket_invite = BucketSharingInvite.objects.create(
            owner=self.other,
            user_contact_email="third@example.com",
            shared_bucket_name="bucket-other",
            shared_workspace_name="sharing-other",
        )
        billing_invite = BillingAccountSharingInvite.objects.create(
            owner=self.other,
            user_contact_email="third@example.com",
            billing_account_id="012345-6789AB-CDEF01",
        )
        failures = []
        for pattern in patterns_in(INVITATION):
            invite = bucket_invite if "bucket" in pattern.name else billing_invite
            url, body = self.foreign_request(pattern, {"token": str(invite.token)})
            form = "request.POST" in view_source(pattern)
            for method, response in self.answered_methods(url, body, form=form):
                if self.called_api():
                    failures.append(f"{method} {pattern.name}: {self.called_api()}")
                if response.status_code == 200 and response.context is not None:
                    if response.context.get("invitation_owner") is not None:
                        failures.append(f"{method} {pattern.name}: invitation shown")
                elif response.status_code not in (302, 404):
                    failures.append(f"{method} {pattern.name}: {response.status_code}")
        for invite in (bucket_invite, billing_invite):
            invite.refresh_from_db()
            self.assertIsNone(invite.user)
            self.assertFalse(invite.is_consumed)
        self.assertEqual(failures, [])

    def test_admin_routes_require_the_console_permission(self):
        failures = []
        for pattern in patterns_in(ADMIN):
            url, body = self.foreign_request(pattern, {"group_name": "group"})
            form = "request.POST" in view_source(pattern)
            for method, response in self.answered_methods(url, body, form=form):
                refused = response.status_code == 403 or (
                    response.status_code == 200
                    and "environment/error_template.html"
                    in [template.name for template in response.templates]
                )
                if not refused:
                    failures.append(f"{method} {pattern.name}: {response.status_code}")
                if self.called_api():
                    failures.append(f"{method} {pattern.name}: {self.called_api()}")
        self.assertEqual(failures, [])

    def test_routes_without_a_target_read_no_target_identifier(self):
        failures = []
        for pattern in patterns_in(NO_TARGET):
            if route_arguments(pattern):
                failures.append(f"{pattern.name}: {route_arguments(pattern)}")
            source = view_source(pattern)
            # A billing account id is read only from a form whose choices are
            # the user's own accounts, so it is not in this list.
            for field in TARGET_FIELDS + ("bucket_name", "token", "share_id"):
                if f'.get("{field}")' in source or f'["{field}"]' in source:
                    failures.append(f"{pattern.name}: reads {field}")
        self.assertEqual(failures, [])
