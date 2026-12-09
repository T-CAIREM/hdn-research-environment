"""Every route of the app is classified by what it acts on, and each class is
checked.

ROUTES lists every URL name in environment.urls with the kind of target it
acts on. A route missing from ROUTES (or listed but gone) fails the test, so a
new view is classified when it is added, whatever its parameters are called.
Each class is then exercised with a target that is not the signed-in user's.
"""

import inspect
import json
import types
from unittest import skipIf
from unittest.mock import patch
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

import environment.api
import environment.export_requests as export_requests
import environment.services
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
# The signed-in user's own export requests; the API confirms each export id
# against the acting user.
EXPORT_REQUEST = "export request of the acting user"
# Export review by staff: the console permission, and the API confirms the
# acting staff member.
STAFF = "export review by staff"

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
    # Export requests and their review.
    "shared_bucket_export_requests": EXPORT_REQUEST,
    "shared_bucket_export_status": EXPORT_REQUEST,
    "shared_bucket_export_link": EXPORT_REQUEST,
    "export_review_queue": STAFF,
    "export_review_detail": STAFF,
    "export_review_release": STAFF,
    "export_review_deny": STAFF,
    "export_review_inspect": STAFF,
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

ALL_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")

# Every request field or URL argument that names a target or an acting user.
# The sweep sends each with another user's value.
FOREIGN_FIELDS = TARGET_FIELDS + (
    "workbench_resource_id",
    "workspace_name",
    "project_id",
    "bucket_name",
    "shared_bucket_name",
    "billing_account_id",
    "current_billing_account_id",
    "share_id",
    "token",
    "notification_id",
    "user_id",
    "cloud_group_id",
    "user_email",
    "staff_email",
    "export_id",
    "owner_email",
    "sharer_email",
    "accessor_email",
    "email",
)
FOREIGN = "foreign-"

# The only service and API functions a route without a target may use: they
# act on the signed-in user's own account and lists, or read the catalogue.
NO_TARGET_SERVICES = {
    "notify_decisions_if_enabled",
    "check_collaborator_project_access",
    "create_cloud_identity",
    "create_shared_workspace",
    "create_workspace",
    "exceeded_quotas",
    "get_available_projects",
    "get_billing_accounts_list",
    "get_running_workflows",
    "get_shared_workspaces_list",
    "get_workspaces_list",
}


def patterns_in(category):
    return [
        pattern
        for pattern in environment.urls.urlpatterns
        if ROUTES.get(pattern.name) == category
    ]


def route_arguments(pattern):
    return list(getattr(pattern.pattern, "converters", {}).keys())


# An export id that is not the signed-in user's (URL arguments take UUIDs).
FOREIGN_EXPORT_ID = "0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"


def argument_values(pattern, value_for):
    """URL arguments for the route: a UUID where the route takes one."""
    converters = getattr(pattern.pattern, "converters", {})
    return {
        name: (
            FOREIGN_EXPORT_ID
            if type(converter).__name__ == "UUIDConverter"
            else value_for(name)
        )
        for name, converter in converters.items()
    }


def view_source(pattern):
    return inspect.getsource(inspect.unwrap(pattern.callback))


def declared_methods(callback):
    """The methods a view declares through require_http_methods (or its
    shortcuts), read from the decorator; None when it declares none."""
    function, seen = callback, set()
    while function is not None and id(function) not in seen:
        seen.add(id(function))
        for cell in getattr(function, "__closure__", None) or ():
            try:
                value = cell.cell_contents
            except ValueError:
                continue
            if (
                isinstance(value, (list, tuple, set, frozenset))
                and value
                and all(isinstance(item, str) and item in ALL_METHODS for item in value)
            ):
                return tuple(value)
        function = getattr(function, "__wrapped__", None)
    return None


def methods_for(pattern):
    return declared_methods(pattern.callback) or ALL_METHODS


def referenced_names(function) -> set:
    """Every global or attribute name the function's code refers to,
    including nested code (comprehensions, lambdas, inner functions)."""

    def walk(code):
        names = set(code.co_names)
        for constant in code.co_consts:
            if isinstance(constant, types.CodeType):
                names |= walk(constant)
        return names

    return walk(inspect.unwrap(function).__code__)


def foreign_values(value) -> list:
    """Every string inside value (nested lists, tuples, dicts) that carries
    a foreign marker."""
    if isinstance(value, str):
        return [value] if FOREIGN in value else []
    if isinstance(value, dict):
        value = list(value.keys()) + list(value.values())
    if isinstance(value, (list, tuple, set)):
        return [found for item in value for found in foreign_values(item)]
    return []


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

    def answered_methods(self, url, body, form=False, pattern=None):
        """Yield (method, response) for each method the route accepts: the
        methods its view declares, or every HTTP method when it declares
        none.

        API calls and list fetches are reset before each request, so checks
        made in the loop body see that request's calls only.
        """
        methods = methods_for(pattern) if pattern is not None else ALL_METHODS
        declared = declared_methods(pattern.callback) if pattern else None
        answered = 0
        for method in methods:
            self.reset_calls()
            response = self.send(method, url, body, form=form)
            if response.status_code == 405:
                self.assertIsNone(declared, f"{method} {url} declared but refused")
                continue
            answered += 1
            yield method, response
        self.assertTrue(answered, url)

    def foreign_request(self, pattern, extra=None):
        arguments = argument_values(pattern, lambda name: f"not-listed-{name}")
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
            for method, response in self.answered_methods(
                url, body, form=form, pattern=pattern
            ):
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
            for method, response in self.answered_methods(url, body, pattern=pattern):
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
            for method, response in self.answered_methods(
                url, body, form=form, pattern=pattern
            ):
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
            for method, response in self.answered_methods(
                url, body, form=form, pattern=pattern
            ):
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
            for method, response in self.answered_methods(
                url, body, form=form, pattern=pattern
            ):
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
            for method, response in self.answered_methods(
                url, body, form=form, pattern=pattern
            ):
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

    def test_no_route_passes_another_users_target_to_the_api(self):
        """Every route, whatever its class, with target and acting-user fields
        set to another user's value in the URL, the query string and the body
        (JSON and form), with every method it accepts: no API call carries one
        of those values. The fields go all together and also one at a time,
        so an early refusal caused by one field cannot hide another field's
        path. (A client-sent user_id is refused before any view runs; that is
        tested in test_acting_user.) A shared bucket's name is passed on only
        by the routes the API authorises for the named user (checked above)."""
        self.client.raise_request_exception = False
        sent = [name for name in FOREIGN_FIELDS if name != "user_id"]
        everything = {field: f"{FOREIGN}{field}" for field in sent}
        payloads = [everything] + [{field: f"{FOREIGN}{field}"} for field in sent]
        failures = []
        requests_sent = 0
        for pattern in environment.urls.urlpatterns:
            arguments = argument_values(pattern, lambda name: f"{FOREIGN}{name}")
            path = reverse(pattern.name, kwargs=arguments)
            allowed = (
                {f"{FOREIGN}bucket_name"}
                if ROUTES.get(pattern.name) == BUCKET_API
                else set()
            )
            for payload in payloads:
                body = {**OTHER_FIELDS, **payload}
                url = path + "?" + urlencode(payload)
                for form in (False, True) if payload is everything else (False,):
                    for method, _response in self.answered_methods(
                        url, body, form=form, pattern=pattern
                    ):
                        requests_sent += 1
                        for name, mock in self.api_calls.items():
                            for call in mock.call_args_list:
                                carried = (
                                    set(
                                        foreign_values(list(call.args))
                                        + foreign_values(call.kwargs)
                                    )
                                    - allowed
                                )
                                if carried:
                                    failures.append(
                                        f"{method} {pattern.name} -> {name}: "
                                        f"{sorted(carried)}"
                                    )
        self.assertGreater(requests_sent, 3000)
        self.assertEqual(sorted(set(failures)), [])

    def test_routes_without_a_target_use_only_account_services(self):
        """A route without a target may call only the services that act on
        the signed-in user's own account and lists. The check reads the
        view's code, so it holds whatever the view's parameters are called
        and however it passes them on."""
        service_names = {
            name
            for module in (environment.services, environment.api, export_requests)
            for name, function in vars(module).items()
            if callable(function)
            and getattr(function, "__module__", "") == module.__name__
        }
        failures = []
        for pattern in patterns_in(NO_TARGET):
            used = referenced_names(pattern.callback) & service_names
            extra = used - NO_TARGET_SERVICES
            if extra:
                failures.append(f"{pattern.name}: {sorted(extra)}")
        self.assertEqual(failures, [])

    def _calls_naming(self, field):
        """(api name, value of field) for every API call that carries it."""
        found = []
        for name, mock in self.api_calls.items():
            for call in mock.call_args_list:
                if field in call.kwargs:
                    found.append((name, call.kwargs[field]))
        return found

    def test_export_request_routes_name_only_the_acting_user(self):
        """With other users' values in every field, the requester routes call
        the API naming the signed-in user, who the API confirms the export id
        against."""
        self.client.raise_request_exception = False
        failures = []
        fields = {
            field: f"{FOREIGN}{field}" for field in FOREIGN_FIELDS if field != "user_id"
        }
        for pattern in patterns_in(EXPORT_REQUEST):
            url = reverse(pattern.name, kwargs=argument_values(pattern, str))
            for method, _response in self.answered_methods(
                url + "?" + urlencode(fields), fields, pattern=pattern
            ):
                named = self._calls_naming("user_email")
                if not named:
                    failures.append(f"{method} {pattern.name}: no API call")
                for name, value in named:
                    if value != self.own_email:
                        failures.append(f"{method} {pattern.name} -> {name}: {value}")
        self.assertEqual(failures, [])

    def test_staff_routes_require_the_review_permission(self):
        """Without the review permission every staff route is refused and
        nothing reaches the API."""
        failures = []
        for pattern in patterns_in(STAFF):
            url, body = self.foreign_request(pattern)
            for method, response in self.answered_methods(
                url, body, form=True, pattern=pattern
            ):
                if response.status_code != 403:
                    failures.append(f"{method} {pattern.name}: {response.status_code}")
                if self.called_api():
                    failures.append(f"{method} {pattern.name}: {self.called_api()}")
        self.assertEqual(failures, [])

    def test_staff_routes_name_only_the_signed_in_reviewer(self):
        """With the permission, and other people's values in every field,
        every staff call names the signed-in reviewer's own identity."""
        from django.contrib.auth.models import Permission

        self.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="environment",
                codename="review_model_exports",
            )
        )
        self.client.raise_request_exception = False
        fields = {
            field: f"{FOREIGN}{field}" for field in FOREIGN_FIELDS if field != "user_id"
        }
        fields.update({"deny_reason": "other", "note": "a note"})
        failures = []
        for pattern in patterns_in(STAFF):
            url = reverse(pattern.name, kwargs=argument_values(pattern, str))
            for method, _response in self.answered_methods(
                url + "?" + urlencode(fields), fields, form=True, pattern=pattern
            ):
                named = self._calls_naming("staff_email")
                if not named:
                    failures.append(f"{method} {pattern.name}: no API call")
                for name, value in named:
                    if value != self.own_email:
                        failures.append(f"{method} {pattern.name} -> {name}: {value}")
                for name, mock in self.api_calls.items():
                    for call in mock.call_args_list:
                        carried = foreign_values(list(call.args)) + foreign_values(
                            call.kwargs
                        )
                        if carried:
                            failures.append(
                                f"{method} {pattern.name} -> {name}: {carried}"
                            )
        self.assertEqual(failures, [])
