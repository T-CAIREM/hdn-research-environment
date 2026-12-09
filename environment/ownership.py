"""The workspace, shared workspace, workbench or execution a request acts on.

A view that acts on one of these looks it up in the signed-in user's own lists,
as the workbench API reports them, and passes the API the identifiers of what
it found, never an identifier taken from the request. A target that does not
exist and a target that belongs to someone else get the same answer: the
lookup raises TargetNotFound (an Http404).

Each list is fetched at most once per request and kept on the request object,
so several lookups in one request cost one API call per list.
"""

import json
import logging
from functools import wraps

from django.http import Http404, JsonResponse

import environment.services as services
from environment.entities import (
    ResearchEnvironment,
    ResearchWorkspace,
    SharedBucket,
    SharedWorkspace,
    WorkspaceStatus,
)
from environment.exceptions import (
    AddWorkbenchCollaboratorFailed,
    ChangeEnvironmentInstanceTypeFailed,
    CreateSharedBucketFailed,
    DeleteEnvironmentFailed,
    DeleteSharedBucketFailed,
    DeleteWorkspaceFailed,
    EnvironmentCreationFailed,
    GetAvailableEnvironmentsFailed,
    GetWorkflowFailed,
    RemoveWorkbenchCollaboratorFailed,
    RenewEnvironmentCertificateFailed,
    StartEnvironmentFailed,
    StopEnvironmentFailed,
)
from environment.models import Workflow

logger = logging.getLogger(__name__)

# The role the user must hold on the workspace that holds the target.
OWNER = "owner"  # the user owns the workspace
COLLABORATOR = "collaborator"  # listed for the user in a workspace they do not own
ANY = "any"  # either

NOT_FOUND_MESSAGE = "Not found."
LISTS_UNAVAILABLE_MESSAGE = (
    "Your workspaces could not be loaded, so the request was not sent. "
    "Please try again."
)

_WORKSPACES_ATTRIBUTE = "_environment_workspaces"
_SHARED_WORKSPACES_ATTRIBUTE = "_environment_shared_workspaces"


class TargetNotFound(Http404):
    """The target is not in the signed-in user's own lists."""


class OwnershipListsUnavailable(GetAvailableEnvironmentsFailed):
    """The user's lists could not be loaded, so no target can be resolved."""


def _cached_list(request, attribute: str, fetch) -> list:
    cached = getattr(request, attribute, None)
    if cached is None:
        try:
            cached = list(fetch(request.user))
        except GetAvailableEnvironmentsFailed as error:
            # Not cached: a later lookup in the same request may try again.
            raise OwnershipListsUnavailable(str(error)) from error
        setattr(request, attribute, cached)
    return cached


def workspaces(request) -> list:
    """The signed-in user's workspaces, fetched once per request."""
    return _cached_list(request, _WORKSPACES_ATTRIBUTE, services.get_workspaces_list)


def shared_workspaces(request) -> list:
    """The signed-in user's shared workspaces, fetched once per request."""
    return _cached_list(
        request, _SHARED_WORKSPACES_ATTRIBUTE, services.get_shared_workspaces_list
    )


def _holds_role(is_owner, role: str) -> bool:
    if role == OWNER:
        return is_owner is True
    if role == COLLABORATOR:
        return is_owner is not True
    if role == ANY:
        return True
    raise ValueError(f"Unknown role: {role}")


def _matches(value, expected) -> bool:
    return isinstance(value, str) and value != "" and value == expected


def _find_workspace(listed, entity_type, gcp_project_id, role, created):
    for candidate in listed:
        if (
            isinstance(candidate, entity_type)
            and _matches(gcp_project_id, candidate.gcp_project_id)
            and _holds_role(candidate.is_owner, role)
            and (not created or candidate.status == WorkspaceStatus.CREATED)
        ):
            return candidate
    raise TargetNotFound()


def workspace(
    request, gcp_project_id, *, role: str = OWNER, created: bool = False
) -> ResearchWorkspace:
    """The research workspace with this id in the user's list, held in `role`.

    With created=True the workspace must also have finished being created.
    """
    return _find_workspace(
        workspaces(request), ResearchWorkspace, gcp_project_id, role, created
    )


def shared_workspace(
    request, gcp_project_id, *, role: str = OWNER, created: bool = False
) -> SharedWorkspace:
    """The shared workspace with this id in the user's list, held in `role`."""
    return _find_workspace(
        shared_workspaces(request), SharedWorkspace, gcp_project_id, role, created
    )


def billing_check_user(request, workspace):
    """The user the workbench API checks a billing change against: always the
    signed-in user. The API accepts the workspace owner, and a recorded
    collaborator connecting a billing account to a research workspace that
    has none."""
    return request.user


def billable_workspace(request, gcp_project_id):
    """A workspace whose billing account the user may set.

    The owner of a research or sharing workspace may change its billing
    account. A member of a research workspace (listed for the user, owned by
    someone else) may connect one only while the workspace has none.
    """
    try:
        return workspace(request, gcp_project_id, role=OWNER)
    except TargetNotFound:
        pass
    try:
        return shared_workspace(request, gcp_project_id, role=OWNER)
    except TargetNotFound:
        pass
    member_workspace = workspace(request, gcp_project_id, role=COLLABORATOR)
    if member_workspace.gcp_billing_id:
        raise TargetNotFound()
    return member_workspace


def workbench(
    request,
    gcp_project_id,
    *,
    instance_name=None,
    service_account_name=None,
    role: str = OWNER,
) -> ResearchEnvironment:
    """The workbench in workspace `gcp_project_id` of the user's list.

    It is identified by its instance name or its service account name (or
    both), and the user must hold `role` on the workspace that holds it.
    """
    if instance_name is None and service_account_name is None:
        raise TargetNotFound()
    for candidate_workspace in workspaces(request):
        if not (
            isinstance(candidate_workspace, ResearchWorkspace)
            and _matches(gcp_project_id, candidate_workspace.gcp_project_id)
            and _holds_role(candidate_workspace.is_owner, role)
        ):
            continue
        for candidate in candidate_workspace.workbenches or []:
            if not isinstance(candidate, ResearchEnvironment):
                continue
            if instance_name is not None and not _matches(
                instance_name, candidate.gcp_identifier
            ):
                continue
            if service_account_name is not None and not _matches(
                service_account_name, candidate.service_account_name
            ):
                continue
            return candidate
    raise TargetNotFound()


def shared_bucket(
    request, shared_workspace_name, bucket_name, *, owner: bool
) -> SharedBucket:
    """The bucket as listed under that shared workspace in the user's list.

    With owner=True the user must own the bucket; otherwise any listed
    bucket (owned, or shared with the user) qualifies.
    """
    for candidate_workspace in shared_workspaces(request):
        if not (
            isinstance(candidate_workspace, SharedWorkspace)
            and _matches(shared_workspace_name, candidate_workspace.gcp_project_id)
        ):
            continue
        for bucket in candidate_workspace.buckets or []:
            if _matches(bucket_name, bucket.name) and (
                not owner or bucket.is_owner is True
            ):
                return bucket
    raise TargetNotFound()


def execution(request, execution_resource_name) -> Workflow:
    """A workflow execution the portal started for the signed-in user."""
    if not isinstance(execution_resource_name, str) or not execution_resource_name:
        raise TargetNotFound()
    workflow = Workflow.objects.filter(
        user=request.user, execution_resource_name=execution_resource_name
    ).first()
    if workflow is None:
        raise TargetNotFound()
    return workflow


def json_body(request) -> dict:
    """The request's JSON object body, or {} when it is not a JSON object."""
    try:
        body = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


# An action on a workspace or workbench that the workbench API did not carry
# out (it refused, e.g. 403 not_authorized, 404 not_found, 503
# ownership_check_unavailable, or the request failed).
ACTION_FAILURES = (
    AddWorkbenchCollaboratorFailed,
    ChangeEnvironmentInstanceTypeFailed,
    CreateSharedBucketFailed,
    DeleteEnvironmentFailed,
    DeleteSharedBucketFailed,
    DeleteWorkspaceFailed,
    EnvironmentCreationFailed,
    GetWorkflowFailed,
    RemoveWorkbenchCollaboratorFailed,
    RenewEnvironmentCertificateFailed,
    StartEnvironmentFailed,
    StopEnvironmentFailed,
)


def json_target_errors(view):
    """For views called from scripts: answer an unresolved target with a JSON
    404, lists that could not be loaded with a JSON 503, and an action the
    workbench API did not carry out with the API's status and a message for
    the user."""

    @wraps(view)
    def wrapped_view(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except TargetNotFound:
            return JsonResponse({"error": NOT_FOUND_MESSAGE}, status=404)
        except OwnershipListsUnavailable:
            logger.exception("Could not load the lists needed to resolve a target")
            return JsonResponse({"error": LISTS_UNAVAILABLE_MESSAGE}, status=503)
        except ACTION_FAILURES as error:
            return JsonResponse(
                {"error": services.api_refusal_message(error)},
                status=services.api_refusal_status(error),
            )

    return wrapped_view
