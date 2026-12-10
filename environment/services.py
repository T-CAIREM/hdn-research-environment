import logging
import traceback
import uuid
from collections import defaultdict
from typing import Any, Dict, Iterable, Optional, Tuple

from datetime import datetime, timezone

import requests
from django.apps import apps
from django.utils.dateformat import format as date_format
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_naive, localtime, make_aware
from django.contrib.sites.shortcuts import get_current_site
from django.core.cache import cache
from django.db import transaction
from django.db.models import Model, Q
from django.urls import NoReverseMatch, reverse

import environment.constants as constants
import environment.mailers as mailers
from environment import api
from environment.config import draft_workbenches_enabled, get_support_email
from environment.decorators import handle_api_error
from environment.deserializers import (
    _active_project_data_group,
    _group_for,
    _project_data_group,
    deserialize_cloud_roles,
    deserialize_datasets_monitoring_data,
    deserialize_quotas,
    deserialize_shared_bucket_objects,
    deserialize_shared_workspaces,
    deserialize_simplified_workspace,
    deserialize_workflow_details,
    deserialize_workspaces,
    deserialize_shared_bucket_details,
    is_draft_identifier,
)
from environment.entities import (
    DatasetsMonitoringEntry,
    ExportHeld,
    ExportLink,
    ExportRefusal,
    ExportSettings,
    QuotaInfo,
    ResearchEnvironment,
    ResearchWorkspace,
    SharedBucket,
    SharedBucketObject,
    SharedWorkspace,
)
from environment.entities import Workflow as ApiWorkflow
from environment.exceptions import (
    AddRolesToCloudGroupFailed,
    AddWorkbenchCollaboratorFailed,
    BillingAccessRevokationFailed,
    BillingSharingFailed,
    BucketAccessRevokationFailed,
    BucketSharingFailed,
    ChangeEnvironmentInstanceTypeFailed,
    CreateCloudGroupFailed,
    CreateSharedBucketDirectoryFailed,
    CreateSharedBucketFailed,
    CreateWorkspaceFailed,
    DeleteCloudGroupFailed,
    DeleteEnvironmentFailed,
    DeleteSharedBucketContentFailed,
    DeleteSharedBucketFailed,
    DeleteWorkspaceFailed,
    EnvironmentCreationFailed,
    GenerateSignedUrlFailed,
    GetAvailableEnvironmentsFailed,
    GetBillingAccountsListFailed,
    GetGroupIAMRolesFailed,
    GetGroupsIAMRolesFailed,
    GetMonitoringDatasetsFailed,
    GetSharedBucketContentFailed,
    GetSharedBucketFailed,
    GetSimplifiedWorkspaceFailed,
    GetWorkflowFailed,
    IdentityProvisioningFailed,
    InvitationNotAvailable,
    InvitedUserIsAccountOwner,
    ListGroupRolesFailed,
    RemoveRolesFromCloudGroupFailed,
    RemoveWorkbenchCollaboratorFailed,
    RenewEnvironmentCertificateFailed,
    GetSharedBucketFailed,
    GetSimplifiedWorkspaceFailed,
    GetSharedBucketFailed,
    GetSimplifiedWorkspaceFailed,
    PublishedProjectAccessFailed,
    StartEnvironmentFailed,
    StopEnvironmentFailed,
    UpdateWorkspaceBillingAccountFailed,
    WorkbenchCollaborationUnavailable,
)
from environment.models import (
    BillingAccountSharingInvite,
    BucketSharingInvite,
    CloudGroup,
    CloudIdentity,
    ExportRequestNotice,
    VMInstance,
    Workflow,
)
from environment.utilities import (
    _handle_api_error,
    inner_join_iterators,
    left_join_iterators,
    validated_json,
)
from project.authorization.access import can_access_project
from project.models import SubmissionStatus

PublishedProject = apps.get_model("project", "PublishedProject")
ActiveProject = apps.get_model("project", "ActiveProject")
UserModel = apps.get_model("user", "User")


User = Model


DEFAULT_REGION = "us-central1"


# A draft's mount mode is fixed when the workbench is created, so a draft that
# has left the author-editable set must not be brought back up read-write.
DRAFT_NOT_EDITABLE_MESSAGE = (
    "This draft is not editable right now (submitted, published or archived), "
    "so its workbench cannot be started."
)

DRAFT_WORKBENCHES_DISABLED_MESSAGE = (
    "Draft projects cannot be attached to workbenches on this site."
)

# Draft workbenches write to the draft's files, so they are held to the same
# upload agreement as uploads through the portal.
UPLOAD_AGREEMENT_REQUIRED_MESSAGE = (
    "Accept the upload agreement for this draft project before attaching it to "
    "a workbench: the workbench can write to the project's files."
)


logger = logging.getLogger(__name__)


def _environment_data_group(environment: ResearchEnvironment) -> str:
    return environment.dataset_identifier


@handle_api_error(
    "Cloud Identity Creation",
    IdentityProvisioningFailed,
    lambda user, password, recovery_email: {
        "user_id": user.username,
        "recovery_email": recovery_email,
    },
)
def create_cloud_identity(
    user: User, password: str, recovery_email: str
) -> CloudIdentity:
    """Provision an identity even when the host user's profile needs repair."""
    gcp_user_id = user.username
    profile = getattr(user, "profile", None)
    if profile is None:
        logger.warning(
            "User %s has no profile; using the username for cloud identity names",
            user.pk,
        )
        first_names = last_name = user.username
    else:
        first_names, last_name = profile.first_names, profile.last_name
    response = api.create_cloud_identity(
        gcp_user_id,
        first_names,
        last_name,
        password,
        recovery_email,
    )
    body = validated_json(response, expect=dict)
    identity = CloudIdentity.objects.create(
        user=user,
        gcp_user_id=gcp_user_id,
        email=body["primary_email"],
    )
    return identity


@handle_api_error(
    "Billing Accounts List Retrieval",
    GetBillingAccountsListFailed,
    lambda user: {"user_email": user.cloud_identity.email},
)
def get_billing_accounts_list(user: User) -> list[dict]:
    response = api.list_billing_accounts(user.cloud_identity.email)
    return validated_json(response, expect=list, elements=dict)


def is_billing_account_owner(user: User, billing_account_id: str):
    billing_account_list = get_billing_accounts_list(user)
    for billing_account in billing_account_list:
        if (
            billing_account["id"] == billing_account_id
            and billing_account["is_owner"] is True
        ):
            return True

    return False


def is_shared_bucket_owner(
    shared_workspaces_list: Iterable[SharedWorkspace], shared_bucket_name: str
):
    return any(
        bucket.name == shared_bucket_name and bucket.is_owner is True
        for workspace in shared_workspaces_list
        for bucket in workspace.buckets
    )


def is_shared_bucket_admin(
    shared_workspaces_list: Iterable[SharedWorkspace], shared_bucket_name: str
):
    return any(
        bucket.name == shared_bucket_name and bucket.is_admin
        for workspace in shared_workspaces_list
        for bucket in workspace.buckets
    )


def has_shared_bucket_access(
    shared_workspaces_list: Iterable[SharedWorkspace], shared_bucket_name: str
) -> bool:
    """Whether the bucket is listed for the user at all: owner or any sharee.

    The API lists a shared bucket for a user only when the user holds a role on
    it, so presence in the list is the server-side record of access.
    """
    return any(
        bucket.name == shared_bucket_name
        for workspace in shared_workspaces_list
        for bucket in workspace.buckets
    )


def is_owned_bucket_share(owner: User, shared_bucket_name: str, share_id) -> bool:
    """Whether the share invite belongs to this owner and this bucket."""
    try:
        share_pk = int(share_id)
    except (TypeError, ValueError):
        return False
    return (
        get_owned_shares_of_bucket(owner=owner, shared_bucket_name=shared_bucket_name)
        .filter(pk=share_pk)
        .exists()
    )


def is_owned_billing_account_share(
    owner: User, billing_account_id: str, share_id
) -> bool:
    """Whether the share invite belongs to this owner and this billing account."""
    try:
        share_pk = int(share_id)
    except (TypeError, ValueError):
        return False
    return (
        get_owned_shares_of_billing_account(
            owner=owner, billing_account_id=billing_account_id
        )
        .filter(pk=share_pk)
        .exists()
    )


def is_workbench_notification(
    workspace_project_id: str,
    service_account_name: str,
    notification_id,
    user: User,
) -> bool:
    """Whether the notification belongs to this workbench."""
    return any(
        str(notification.get("id")) == str(notification_id)
        for notification in get_workbench_notifications(
            workspace_project_id=workspace_project_id,
            service_account_name=service_account_name,
            user=user,
        )
        if isinstance(notification, dict)
    )


def get_owned_shares_of_billing_account(owner: User, billing_account_id: str):
    return owner.owner_billingaccountsharinginvite_set.filter(
        billing_account_id=billing_account_id, is_revoked=False
    )


def invite_user_to_shared_billing_account(
    request, owner: User, user_email: str, billing_account_id: str
) -> BillingAccountSharingInvite:
    invite = BillingAccountSharingInvite.objects.create(
        owner=owner,
        billing_account_id=billing_account_id,
        user_contact_email=user_email,
    )
    site_domain = get_current_site(request).domain
    mailers.send_billing_sharing_confirmation(site_domain=site_domain, invite=invite)
    return invite


INVITATION_NOT_AVAILABLE_MESSAGE = (
    "This invitation is not available to your account. It may have been "
    "accepted or revoked, or sent to an email address that is not one of your "
    "account's verified addresses."
)


def invitation_addresses(user: User) -> set:
    """The addresses an invitation for this user can have been sent to.

    Invitations are mailed to the address the owner typed. The user it is for
    is the one who holds that address: one of the account's verified emails
    (the primary email included) or the account's cloud identity email.
    Compared without regard to case.
    """
    addresses = set()
    get_emails = getattr(user, "get_emails", None)
    if callable(get_emails):
        addresses.update(get_emails())
    elif getattr(user, "email", None):
        addresses.add(user.email)
    try:
        addresses.add(user.cloud_identity.email)
    except (CloudIdentity.DoesNotExist, AttributeError):
        pass
    return {address.strip().lower() for address in addresses if address}


def _is_invitation_addressee(user: User, invite) -> bool:
    address = (invite.user_contact_email or "").strip().lower()
    return bool(address) and address in invitation_addresses(user)


def _invitation_token(token) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(token))
    except (TypeError, ValueError, AttributeError):
        return None


def get_sharing_invitation(model, user: User, token):
    """The unrevoked invitation behind the token, if it is addressed to the
    user and not accepted by anyone else; otherwise InvitationNotAvailable."""
    return _available_invitation(model.objects.all(), user, token)


def _available_invitation(queryset, user: User, token):
    token = _invitation_token(token)
    invite = (
        queryset.select_related("owner").filter(token=token, is_revoked=False).first()
        if token is not None
        else None
    )
    if invite is None or not _is_invitation_addressee(user, invite):
        raise InvitationNotAvailable()
    if invite.user_id is not None and invite.user_id != user.pk:
        raise InvitationNotAvailable()
    return invite


def consume_billing_account_sharing_token(
    user: User, token: str
) -> BillingAccountSharingInvite:
    """Accept a billing account invitation for the user it was sent to.

    The invitation row is locked while it is checked and claimed, so a token
    is accepted once. Accepting it again as the same user changes nothing.
    The share itself is queued by the invite's post_save signal.
    """
    with transaction.atomic():
        invite = _available_invitation(
            BillingAccountSharingInvite.objects.select_for_update(of=("self",)),
            user,
            token,
        )
        if invite.owner_id == user.pk:
            raise InvitedUserIsAccountOwner
        if invite.user_id == user.pk:
            return invite
        if invite.is_consumed:
            raise InvitationNotAvailable()
        invite.user = user
        invite.save()
    return invite


def consume_bucket_sharing_token(user: User, token: str) -> BucketSharingInvite:
    """Accept a shared bucket invitation for the user it was sent to.

    The invitation row is locked while it is checked, shared and marked
    consumed, so a token is accepted once; if the share fails, the
    invitation stays open. Accepting it again as the same user changes
    nothing.
    """
    with transaction.atomic():
        invite = _available_invitation(
            BucketSharingInvite.objects.select_for_update(of=("self",)), user, token
        )
        if invite.owner_id == user.pk:
            raise InvitedUserIsAccountOwner
        if invite.is_consumed:
            if invite.user_id == user.pk:
                return invite
            raise InvitationNotAvailable()
        share_bucket(
            owner_email=invite.owner.cloud_identity.email,
            user_email=user.cloud_identity.email,
            bucket_name=invite.shared_bucket_name,
            workspace_project_id=invite.shared_workspace_name,
            permissions=invite.permissions,
        )
        invite.user = user
        invite.is_consumed = True
        invite.save()
    return invite


@handle_api_error(
    "Billing Account Sharing",
    BillingSharingFailed,
    lambda owner_email, user_email, billing_account_id: {
        "owner_email": owner_email,
        "user_email": user_email,
        "billing_account_id": billing_account_id,
    },
)
def share_billing_account(owner_email: str, user_email: str, billing_account_id: str):
    response = api.share_billing_account(
        owner_email=owner_email,
        user_email=user_email,
        billing_account_id=billing_account_id,
    )
    return response


def revoke_billing_account_access(billing_account_sharing_invite_id: int):
    """Revoke the invite, and the access it granted if it was consumed.

    The row is locked as the share task locks it, so a share in progress
    finishes first and its access is then revoked here.
    """
    with transaction.atomic():
        invite = (
            BillingAccountSharingInvite.objects.select_for_update(of=("self",))
            .select_related("owner__cloud_identity", "user__cloud_identity")
            .get(pk=billing_account_sharing_invite_id)
        )
        if invite.is_consumed:
            _revoke_granted_access(
                invite,
                lambda owner_email, user_email: api.revoke_billing_account_access(
                    owner_email=owner_email,
                    user_email=user_email,
                    billing_account_id=invite.billing_account_id,
                ),
                BillingAccessRevokationFailed,
            )
        invite.is_revoked = True
        invite.save()


REVOCATION_RETRY_MESSAGE = (
    "Access could not be revoked right now. Please try again later."
)


def _revoke_granted_access(invite, call_api, exception_class) -> None:
    """Remove the access a consumed invite granted, before it is marked
    revoked.

    Returns when the API removed the access, or when its target no longer
    exists: the API answers 404 or 410 (not_found), or the owner or the
    invitee no longer has a cloud identity. Those cases are logged and the
    invite is then marked revoked, so it does not stay listed as active with
    nothing left to revoke. Raises exception_class, which leaves the invite
    active, for an answer worth retrying (a failed request, 429, 5xx) and for
    any other refusal.
    """
    try:
        owner_email = invite.owner.cloud_identity.email
        user_email = invite.user.cloud_identity.email
    except (CloudIdentity.DoesNotExist, AttributeError):
        logger.warning(
            "Share %s marked revoked without an API call: an identity is gone",
            invite.pk,
        )
        return
    try:
        response = call_api(owner_email, user_email)
    except requests.exceptions.RequestException as error:
        logger.warning("Revocation of share %s failed; retryable", invite.pk)
        raise exception_class(REVOCATION_RETRY_MESSAGE, status_code=503) from error
    if response.ok:
        return
    try:
        data = response.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    code = data.get("error")
    if response.status_code in (404, 410) or code == "not_found":
        logger.warning(
            "Share %s marked revoked: the API reports its target gone "
            "(status=%s code=%s)",
            invite.pk,
            response.status_code,
            code,
        )
        return
    logger.warning(
        "Revocation of share %s refused: status=%s code=%s",
        invite.pk,
        response.status_code,
        code,
    )
    if response.status_code == 429 or response.status_code >= 500:
        raise exception_class(REVOCATION_RETRY_MESSAGE, status_code=503)
    message = data.get("message")
    if not isinstance(message, str) or not message:
        message = "Access could not be revoked."
    raise exception_class(message, status_code=response.status_code)


def invite_user_to_shared_bucket(
    request,
    owner: User,
    user_email: str,
    shared_bucket_name: str,
    shared_workspace_name: str,
    permissions: str,
) -> BucketSharingInvite:
    invite = BucketSharingInvite.objects.create(
        owner=owner,
        shared_bucket_name=shared_bucket_name,
        user_contact_email=user_email,
        shared_workspace_name=shared_workspace_name,
        permissions=permissions,
    )
    site_domain = get_current_site(request).domain
    mailers.send_bucket_sharing_confirmation(site_domain=site_domain, invite=invite)
    return invite


@handle_api_error(
    "Workspace Creation",
    CreateWorkspaceFailed,
    lambda user, billing_account_id: {
        "user_email": user.cloud_identity.email,
        "billing_account_id": billing_account_id,
    },
)
def create_workspace(user: User, billing_account_id: str):
    response = api.create_workspace(
        email=user.cloud_identity.email,
        billing_account_id=billing_account_id,
        user_groups=list(
            user.cloud_identity.user_groups.all().values_list("name", flat=True)
        ),
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return response


@handle_api_error(
    "Shared Workspace Creation",
    CreateWorkspaceFailed,
    lambda user, billing_account_id: {
        "user_email": user.cloud_identity.email,
        "billing_account_id": billing_account_id,
    },
)
def create_shared_workspace(user: User, billing_account_id: str):
    response = api.create_shared_workspace(
        user_email=user.cloud_identity.email,
        billing_account_id=billing_account_id,
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return response


@handle_api_error(
    "Workspace Deletion",
    DeleteWorkspaceFailed,
    lambda user, billing_account_id, gcp_project_id: {
        "user_email": user.cloud_identity.email,
        "gcp_project_id": gcp_project_id,
        "billing_account_id": billing_account_id,
    },
)
def delete_workspace(user: User, billing_account_id: str, gcp_project_id: str):
    response = api.delete_workspace(
        email=user.cloud_identity.email,
        gcp_project_id=gcp_project_id,
        billing_account_id=billing_account_id,
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return response


@handle_api_error(
    "Shared Workspace Deletion",
    DeleteWorkspaceFailed,
    lambda user, billing_account_id, gcp_project_id: {
        "user_email": user.cloud_identity.email,
        "gcp_project_id": gcp_project_id,
        "billing_account_id": billing_account_id,
    },
)
def delete_shared_workspace(user: User, billing_account_id: str, gcp_project_id: str):
    response = api.delete_shared_workspace(
        user_email=user.cloud_identity.email,
        workspace_project_id=gcp_project_id,
        billing_account_id=billing_account_id,
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return response


def _create_workbench_kwargs(
    user: User,
    project: Any,
    workspace_project_id: str,
    machine_type: VMInstance,
    workbench_type: str,
    disk_size: int,
    region: str,
    gpu_accelerator_type: Optional[str] = None,
    sharing_bucket_identifiers: Optional[list[str]] = None,
    collaborators: Optional[list[str]] = None,
) -> dict:
    user_email = user.cloud_identity.email

    if project._meta.model_name == "activeproject":
        bucket_name = project.files.file_root
        object_prefix = f"{project.FILE_STORAGE_SUBDIR}/{project.slug}"
        # Drafts are only offered while author-editable, so every draft mount is
        # read-write on its own prefix.
        writable = True
    else:
        bucket_name = project.project_file_root()
        object_prefix = ""
        writable = False

    kwargs = {
        "user_email": user_email,
        "workspace_project_id": workspace_project_id,
        "workbench_type": workbench_type,
        "machine_type": machine_type.get_instance_value(),
        "memory": machine_type.memory,
        "cpu": machine_type.cpu,
        "dataset_identifier": _group_for(project),
        "disk_size": disk_size,
        "region": region,
        "bucket_name": bucket_name,
        "object_prefix": object_prefix,
        "gpu_accelerator_type": gpu_accelerator_type,
        "sharing_bucket_identifiers": (
            sharing_bucket_identifiers if sharing_bucket_identifiers else []
        ),
        "user_groups": list(
            user.cloud_identity.user_groups.all().values_list("name", flat=True)
        ),
        "collaborators": collaborators,
    }
    # The key is added only on the draft branch: published kwargs (and therefore
    # published request bodies) are unchanged.
    if writable:
        kwargs["writable"] = True
    return kwargs


@handle_api_error(
    "Research Environment Creation",
    EnvironmentCreationFailed,
    lambda user, project, workspace_project_id, machine_type, workbench_type, disk_size, gpu_accelerator_type=None, sharing_bucket_identifiers=None, collaborators=None: {
        "user_email": user.cloud_identity.email,
        "workspace_project_id": workspace_project_id,
        "workbench_type": workbench_type,
        "machine_type": machine_type.get_instance_value(),
    },
)
def create_research_environment(
    user: User,
    project: Any,
    workspace_project_id: str,
    machine_type: VMInstance,
    workbench_type: str,
    disk_size: int,
    region: str,
    gpu_accelerator_type: Optional[str] = None,
    sharing_bucket_identifiers: Optional[list[str]] = None,
    collaborators: Optional[list[str]] = None,
) -> str:
    kwargs = _create_workbench_kwargs(
        user,
        project,
        workspace_project_id,
        machine_type,
        workbench_type,
        disk_size,
        region,
        gpu_accelerator_type,
        sharing_bucket_identifiers,
        collaborators,
    )
    response = api.create_workbench(**kwargs)
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return data


def get_available_projects(user: User) -> Iterable[Any]:
    return PublishedProject.objects.accessible_by(user)


def get_project(project_id: str) -> Any:
    return PublishedProject.objects.get(id=project_id)


def get_available_active_projects(user: User) -> Iterable[Any]:
    """Drafts the user may attach to a new workbench.

    The mount is read-write, so a draft only qualifies while its authors can
    still edit it. The two states below are the author-editable set; they mirror
    `ActiveProject.author_editable()`.
    """
    return ActiveProject.objects.filter(
        authors__user=user,
        authors__is_submitting=True,
        submission_status__in=[
            SubmissionStatus.UNSUBMITTED,
            SubmissionStatus.NEEDS_RESUBMISSION,
        ],
    )


def draft_upload_agreement_accepted(project: Any) -> bool:
    """Whether the draft's upload agreement allows writing to its files.

    Uses the check the host portal applies to uploads
    (ActiveProject.upload_agreement_accepted), including its exemption for
    projects created before UPLOAD_AGREEMENT_START_DATE. A host without an
    upload agreement has nothing to accept.
    """
    accepted = getattr(project, "upload_agreement_accepted", None)
    return accepted is None or bool(accepted())


def draft_upload_agreement_url(project: Any) -> Optional[str]:
    """Where the submitting author accepts the draft's upload agreement."""
    try:
        return reverse("project_upload_agreement", args=(project.slug,))
    except NoReverseMatch:
        return None


def get_selectable_active_projects(user: User) -> Tuple[list, list]:
    """Drafts for the workbench-creation dropdown.

    Returns the drafts that are offered, and the drafts held back until their
    upload agreement is accepted. Both lists are empty unless the deployment
    enables draft workbenches.
    """
    if not draft_workbenches_enabled():
        return [], []
    offered, awaiting_upload_agreement = [], []
    for project in get_available_active_projects(user):
        if draft_upload_agreement_accepted(project):
            offered.append(project)
        else:
            awaiting_upload_agreement.append(project)
    return offered, awaiting_upload_agreement


def _user_active_projects(user: User) -> Iterable[Any]:
    """Every draft the user authors, in any submission state.

    Used to *resolve* draft-backed workbenches rather than to offer drafts: a
    workbench on a submitted or archived draft must still render (flagged) and
    must still be visible to the reaper.
    """
    return ActiveProject.objects.filter(authors__user=user)


def _is_submitting_author(project: Any, user: User) -> bool:
    return project.authors.filter(user=user, is_submitting=True).exists()


def _draft_access_expired(project: Any, user: User) -> bool:
    return not (project.author_editable() and _is_submitting_author(project, user))


def _find_active_project_for_identifier(user: User, dataset_identifier: str) -> Any:
    return next(
        (
            project
            for project in _user_active_projects(user)
            if _group_for(project) == dataset_identifier
        ),
        None,
    )


def get_active_project(project_id: str) -> Any:
    return ActiveProject.objects.get(id=project_id)


def resolve_selectable_project(value: str) -> Any:
    kind, _, project_id = value.partition(":")
    if kind == "active":
        if not draft_workbenches_enabled():
            raise EnvironmentCreationFailed(DRAFT_WORKBENCHES_DISABLED_MESSAGE)
        project = get_active_project(project_id)
        if not draft_upload_agreement_accepted(project):
            raise EnvironmentCreationFailed(UPLOAD_AGREEMENT_REQUIRED_MESSAGE)
        return project
    return get_project(project_id)


def get_collaborator_user_by_email(email: str):
    return (
        UserModel.objects.only("id", "is_credentialed")
        .filter(cloud_identity__email=email)
        .first()
    )


def check_collaborator_project_access(collaborator_email: str, project_id: str) -> bool:
    # project_id is the creation form's "published:<id>" or "active:<id>", or a
    # bare published id (older pages, the collaborative management URL).
    kind, _, pk = str(project_id or "").rpartition(":")
    if kind == "active":
        # Only collaborative workbenches have collaborators, and the creation
        # form refuses a draft on that environment type.
        raise PublishedProjectAccessFailed(
            "Collaborators can only be added to a workbench on a published dataset."
        )
    if kind not in ("", "published") or not (pk.isascii() and pk.isdigit()):
        raise PublishedProjectAccessFailed(
            "Select a valid project before adding collaborators."
        )

    collaborator_user = get_collaborator_user_by_email(collaborator_email)
    if not collaborator_user:
        return

    if (
        not PublishedProject.objects.accessible_by(collaborator_user)
        .filter(id=pk)
        .exists()
    ):
        raise PublishedProjectAccessFailed(
            f"User '{collaborator_email}' cannoft be added as a collaborator because the user does not have access to the chosen project."
        )
    return True


def check_collaborators_project_access(collaborators, project_id: str) -> None:
    """Apply the add-collaborator access rule to every collaborator named at creation.

    Raises PublishedProjectAccessFailed for the first collaborator the rule refuses.
    """
    if not collaborators:
        return
    if not isinstance(collaborators, list) or not all(
        isinstance(email, str) for email in collaborators
    ):
        raise PublishedProjectAccessFailed("Invalid collaborator list.")
    for collaborator_email in collaborators:
        check_collaborator_project_access(collaborator_email, project_id)


def _get_projects_for_environments(
    environments: Iterable[ResearchEnvironment],
    user: User,
) -> Iterable[Any]:
    dataset_identifiers = set(map(_environment_data_group, environments))
    # FIXME: Given the fact that the groups are generated automatically in a non-reversible way,
    # the only way to match the projects to their environments is to fetch all the records and
    # calculate the group name for each of them.
    projects = [
        project
        for project in PublishedProject.objects.all()
        if _project_data_group(project) in dataset_identifiers
    ]
    # Draft-backed workbenches resolve against the user's own drafts, in every
    # submission state: the reaper has to see the ones that left the editable set.
    projects += [
        project
        for project in _user_active_projects(user)
        if _active_project_data_group(project) in dataset_identifiers
    ]
    return projects


def _get_project_for_environment(
    dataset_identifier: str,
    projects: Iterable[Any],
) -> Any:
    return next(
        iter(
            project
            for project in projects
            if _project_data_group(project) == dataset_identifier
        )
    )


@handle_api_error(
    "Available Environments Retrieval",
    GetAvailableEnvironmentsFailed,
    lambda user: {"user_email": user.cloud_identity.email},
)
def _listed_active_environments(
    user: User,
) -> Tuple[list[ResearchEnvironment], list[ResearchEnvironment]]:
    """The user's active workbenches: those in workspaces the user owns, and
    those in other users' workspaces that are shared with the user."""
    email = user.cloud_identity.email
    # Own drafts are resolved in every submission state (no author-editable
    # filter): a submitted draft's workbench must still deserialize with its
    # project so it renders, and so the reaper can see it.
    projects = list(PublishedProject.objects.accessible_by(user)) + list(
        _user_active_projects(user)
    )
    # user_billing_accounts = get_billing_accounts_list(user)  # No longer needed for deserialization

    response = api.get_workspace_list(email)
    data = validated_json(response, expect=list)
    # Process through full workspace deserialization to capture all service errors
    workspaces = deserialize_workspaces(data, projects)

    owned, shared_with_user = [], []
    for workspace in workspaces:
        listed = (
            owned if getattr(workspace, "is_owner", False) is True else shared_with_user
        )
        # A workbench that is still being created is listed as an
        # EntityScaffolding, which has no is_active and no project to check
        # access against.
        listed.extend(
            environment
            for environment in getattr(workspace, "workbenches", None) or []
            if isinstance(environment, ResearchEnvironment) and environment.is_active
        )
    return owned, shared_with_user


def get_active_environments(user: User) -> Iterable[ResearchEnvironment]:
    """The active workbenches in workspaces the user owns."""
    return _listed_active_environments(user)[0]


def get_collaborative_environments(user: User) -> Iterable[ResearchEnvironment]:
    """The active workbenches in other users' workspaces that are shared with
    the user as a collaborator."""
    return _listed_active_environments(user)[1]


def get_environments_with_projects(
    user: User,
) -> Iterable[Tuple[ResearchEnvironment, Any]]:
    active_environments = get_active_environments(user)
    projects = _get_projects_for_environments(active_environments, user)
    environment_project_pairs = inner_join_iterators(
        _environment_data_group, active_environments, _group_for, projects
    )
    return [
        (environment, project) for environment, project in environment_project_pairs
    ]


def get_available_projects_with_environments(
    user: User,
    environments: Iterable[ResearchEnvironment],
) -> Iterable[Tuple[Any, Optional[ResearchEnvironment]]]:
    available_projects = get_available_projects(user)
    project_environment_pairs = left_join_iterators(
        _project_data_group,
        available_projects,
        environments,
    )
    return [
        (project, environment) for project, environment in project_environment_pairs
    ]


def get_projects_with_environment_being_created(
    project_environment_workflow_triplets: Iterable[
        Tuple[Any, Optional[ResearchEnvironment], Iterable[Workflow]]
    ],
) -> Iterable[Tuple[None, Any, Iterable[Workflow]]]:
    return [
        (environment, project, workflows)
        for project, environment, workflows in project_environment_workflow_triplets
        if environment is None and workflows.exists()
    ]


def get_workspace_workflows(user: User) -> Iterable[Workflow]:
    return Workflow.objects.filter(
        (Q(type=Workflow.WORKSPACE_CREATE) | Q(type=Workflow.WORKSPACE_DESTROY))
        & Q(user=user, status=Workflow.INPROGRESS)
    )


def get_environment_project_pairs_with_expired_access(
    user: User,
) -> Iterable[Tuple[ResearchEnvironment, Any]]:
    """Workbenches in the user's own workspaces whose dataset the user can no
    longer access, with their projects."""
    return _pairs_with_expired_access(user, get_active_environments(user))


def get_collaborations_with_expired_access(
    user: User,
) -> Iterable[Tuple[ResearchEnvironment, Any]]:
    """Workbenches shared with the user in other users' workspaces whose
    dataset the user can no longer access, with their projects."""
    return _pairs_with_expired_access(user, get_collaborative_environments(user))


def _pairs_with_expired_access(
    user: User, active_environments: Iterable[ResearchEnvironment]
) -> Iterable[Tuple[ResearchEnvironment, Any]]:
    if not active_environments:
        return []
    projects = _get_projects_for_environments(active_environments, user)
    all_environment_project_pairs = left_join_iterators(
        _environment_data_group, active_environments, _group_for, projects
    )
    # The host's app contract for published-project access (DUAs, trainings,
    # access requests and events), the same set that offers projects at
    # creation and flags workbench cards, so the reaper agrees with the UI.
    accessible_project_ids = set(
        PublishedProject.objects.accessible_by(user).values_list("id", flat=True)
    )

    expired_pairs = []
    for environment, project in all_environment_project_pairs:
        if project is None:
            # A draft-backed workbench whose draft no longer exists (deleted, or
            # published, which deletes the ActiveProject row) has lost the prefix
            # it mounts read-write, so it is expired. Unmatched published
            # identifiers are skipped, exactly as the previous inner join did.
            if is_draft_identifier(environment.dataset_identifier):
                expired_pairs.append((environment, None))
        elif project._meta.model_name == "activeproject":
            if _draft_access_expired(project, user):
                expired_pairs.append((environment, project))
        elif project.id not in accessible_project_ids:
            expired_pairs.append((environment, project))
    return expired_pairs


# todo: it is not used anymore - check
def sort_environments_per_workspace(
    environment_project_workflow_triplets: Iterable[
        Tuple[ResearchEnvironment, Any, Iterable[Workflow]]
    ],
    workspaces: Iterable[ResearchWorkspace],
) -> Dict[ResearchWorkspace, Tuple[ResearchEnvironment, Any, Iterable[Workflow]],]:
    sorted_environments_project_workflow_triplets = defaultdict(
        list,
        {workspace.gcp_project_id: [] for workspace in workspaces},
    )
    for environment, project, workflows in environment_project_workflow_triplets:
        if environment:
            sorted_environments_project_workflow_triplets[
                environment.workspace_name
            ].append((environment, project, workflows))
        else:
            sorted_environments_project_workflow_triplets[
                workflows.last().workspace_name
            ].append((environment, project, workflows))

    sorted_environments_project_workflow_triplets_with_billing_info = {
        workspace: sorted_environments_project_workflow_triplets[
            workspace.gcp_project_id
        ]
        for workspace in workspaces
    }
    return sorted_environments_project_workflow_triplets_with_billing_info


# todo: it is not used anymore - check
def match_workspace_with_billing_id(
    workspaces: Iterable[ResearchWorkspace], billing_accounts_list: Iterable
):
    billing_id_mapping = {
        entry.gcp_billing_id: entry.gcp_billing_id for entry in workspaces
    }
    for billing_account in billing_accounts_list:
        if billing_account["id"] in billing_id_mapping:
            billing_id_mapping[billing_account["id"]] = billing_account["name"]
    return billing_id_mapping


def _dataset_groups_in_response(workspaces_data: Iterable[dict]) -> set:
    """Dataset identifiers referenced by the workbenches in a raw workspaces response.

    Tolerates malformed entries: the deserializers salvage the response per
    entry, so this helper must not fail on the entries they would skip.
    """
    return {
        workbench["dataset_identifier"]
        for workspace in workspaces_data
        if isinstance(workspace, dict)
        for workbench in (workspace.get("workbenches") or [])
        if isinstance(workbench, dict) and workbench.get("dataset_identifier")
    }


def _project_access_key(project: Any) -> Tuple[str, Any]:
    return (project._meta.model_name, project.id)


def _annotate_dataset_access(
    workspaces: Iterable[Any], accessible_project_keys: set
) -> None:
    """Set has_dataset_access on each workbench from the user's accessible projects."""
    for workspace in workspaces:
        for environment in getattr(workspace, "workbenches", None) or []:
            if not isinstance(environment, ResearchEnvironment):
                continue
            environment.has_dataset_access = (
                environment.project is not None
                and _project_access_key(environment.project) in accessible_project_keys
            )


@handle_api_error(
    "Workspaces List Retrieval",
    GetAvailableEnvironmentsFailed,
    lambda user: {"user_email": user.cloud_identity.email},
)
def get_workspaces_list(user: User) -> Iterable[ResearchWorkspace]:
    email = user.cloud_identity.email
    response = api.get_workspace_list(email)
    data = validated_json(response, expect=list)

    editable_drafts = list(get_available_active_projects(user))
    accessible_projects = list(PublishedProject.objects.accessible_by(user)) + list(
        editable_drafts
    )
    accessible_project_keys = {
        _project_access_key(project) for project in accessible_projects
    }

    # A draft that left the author-editable set keeps its (stopped) workbench
    # listed until the reaper removes it: resolve it so the card still renders
    # with its project, while accessible_project_keys leaves has_dataset_access
    # False so the UI flags it.
    projects = accessible_projects + [
        project
        for project in _user_active_projects(user)
        if _project_access_key(project) not in accessible_project_keys
    ]

    # Revoked datasets drop out of accessible_by; resolve their still-listed workbenches
    # against all projects so they render with a notice instead of 500-ing on a None project.
    accessible_groups = {_group_for(project) for project in projects}
    revoked_groups = _dataset_groups_in_response(data) - accessible_groups
    if revoked_groups:
        projects = projects + [
            project
            for project in PublishedProject.objects.all()
            if _project_data_group(project) in revoked_groups
        ]

    workspaces = deserialize_workspaces(data, projects)
    _annotate_dataset_access(workspaces, accessible_project_keys)
    return workspaces


@handle_api_error(
    "Quotas Data Retrieval",
    GetAvailableEnvironmentsFailed,
    lambda workspace_project_id, user=None: {
        "workspace_project_id": workspace_project_id,
    },
)
def list_quotas_data(workspace_project_id: str, user: User) -> Iterable[QuotaInfo]:
    """The workspace's quotas; with `user`, the API checks that user owns it."""
    response = api.list_quotas_data(
        workspace_project_id,
        user_email=user.cloud_identity.email,
    )
    data = validated_json(response, expect=dict)
    return deserialize_quotas(data)


@handle_api_error(
    "Shared Workspaces List Retrieval",
    GetAvailableEnvironmentsFailed,
    lambda user: {"user_email": user.cloud_identity.email},
)
def get_shared_workspaces_list(user: User) -> Iterable[SharedWorkspace]:
    response = api.get_shared_workspaces(user.cloud_identity.email)
    data = validated_json(response, expect=list)
    return deserialize_shared_workspaces(data)


def get_shared_buckets(shared_workspaces: list[SharedWorkspace]) -> list[SharedBucket]:
    return [
        bucket
        for shared_workspace in shared_workspaces
        for bucket in shared_workspace.buckets
    ]


@handle_api_error(
    "Environment Stop",
    StopEnvironmentFailed,
    lambda workbench_type, workbench_resource_id, user, workspace_project_id: {
        "workbench_type": workbench_type,
        "workbench_resource_id": workbench_resource_id,
        "user_email": user.cloud_identity.email,
        "workspace_project_id": workspace_project_id,
    },
)
def stop_running_environment(
    workbench_type: str,
    workbench_resource_id: str,
    user: User,
    workspace_project_id: str,
) -> str:
    response = api.stop_workbench(
        workbench_type=workbench_type,
        workbench_resource_id=workbench_resource_id,
        user_email=user.cloud_identity.email,
        workspace_project_id=workspace_project_id,
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return data


def _resolve_dataset_identifier(
    user: User, workbench_resource_id: str, workspace_project_id: str
) -> Optional[str]:
    """The dataset a workbench is attached to, read from the user's workspaces.

    Only consulted when the caller did not supply the identifier, so that the
    draft gate cannot be skipped by omitting a request field.
    """
    for workspace in get_workspaces_list(user):
        if getattr(workspace, "gcp_project_id", None) != workspace_project_id:
            continue
        for environment in getattr(workspace, "workbenches", None) or []:
            if getattr(environment, "gcp_identifier", None) == workbench_resource_id:
                return environment.dataset_identifier
    return None


def _assert_draft_workbench_startable(
    user: User,
    workbench_resource_id: str,
    workspace_project_id: str,
    dataset_identifier: Optional[str] = None,
) -> None:
    """Refuse to restart a draft-backed workbench that is no longer editable.

    Mount mode is fixed when a workbench is created and no API carries the
    bucket or prefix afterwards, so a read-write draft mount cannot be demoted
    in place. The portal therefore refuses the start instead.

    A caller that supplies the identifier (both start views do) costs nothing
    here; one that does not falls back to the workspaces list rather than
    letting the workbench through unchecked.
    """
    if dataset_identifier is None:
        dataset_identifier = _resolve_dataset_identifier(
            user, workbench_resource_id, workspace_project_id
        )
    if not is_draft_identifier(dataset_identifier):
        return

    project = _find_active_project_for_identifier(user, dataset_identifier)
    if project is None or _draft_access_expired(project, user):
        raise StartEnvironmentFailed(DRAFT_NOT_EDITABLE_MESSAGE)


@handle_api_error(
    "Environment Start",
    StartEnvironmentFailed,
    lambda workbench_type, workbench_resource_id, user, workspace_project_id, dataset_identifier=None: {
        "workbench_type": workbench_type,
        "workbench_resource_id": workbench_resource_id,
        "user_email": user.cloud_identity.email,
        "workspace_project_id": workspace_project_id,
    },
)
def start_stopped_environment(
    workbench_type: str,
    workbench_resource_id: str,
    user: User,
    workspace_project_id: str,
    dataset_identifier: Optional[str] = None,
) -> str:
    _assert_draft_workbench_startable(
        user, workbench_resource_id, workspace_project_id, dataset_identifier
    )
    response = api.start_workbench(
        workbench_type=workbench_type,
        workbench_resource_id=workbench_resource_id,
        user_email=user.cloud_identity.email,
        workspace_project_id=workspace_project_id,
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return data


@handle_api_error(
    "Environment Instance Type Change",
    ChangeEnvironmentInstanceTypeFailed,
    lambda user, workspace_project_id, machine_type, workbench_type, workbench_resource_id: {
        "workbench_type": workbench_type,
        "machine_type": machine_type,
        "user_email": user.cloud_identity.email,
        "workspace_project_id": workspace_project_id,
        "workbench_resource_id": workbench_resource_id,
    },
)
def change_environment_machine_type(
    user: User,
    workspace_project_id: str,
    machine_type: str,
    workbench_type: str,
    workbench_resource_id: str,
) -> str:
    response = api.change_workbench_machine_type(
        workbench_type=workbench_type,
        machine_type=machine_type,
        user_email=user.cloud_identity.email,
        workspace_project_id=workspace_project_id,
        workbench_resource_id=workbench_resource_id,
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return data


@handle_api_error(
    "Environment Deletion",
    DeleteEnvironmentFailed,
    lambda user, workspace_project_id, workbench_type, workbench_resource_id: {
        "workbench_type": workbench_type,
        "user_email": user.cloud_identity.email,
        "workspace_project_id": workspace_project_id,
        "workbench_resource_id": workbench_resource_id,
    },
)
def delete_environment(
    user: User,
    workspace_project_id: str,
    workbench_type: str,
    workbench_resource_id: str,
) -> str:
    response = api.delete_workbench(
        workbench_type=workbench_type,
        user_email=user.cloud_identity.email,
        workspace_project_id=workspace_project_id,
        workbench_resource_id=workbench_resource_id,
    )
    data = validated_json(response, expect=dict)
    persist_workflow(user=user, workflow_id=data["workflow_id"])
    return data


def renew_environment_certificate(
    user: User,
    workspace_project_id: str,
    workbench_resource_id: str,
) -> str:
    response = api.renew_environment_certificate(
        user_email=user.cloud_identity.email,
        workspace_project_id=workspace_project_id,
        workbench_resource_id=workbench_resource_id,
    )
    if not response.ok:
        _handle_api_error(
            response, "Certificate Renewal", RenewEnvironmentCertificateFailed
        )

    persist_workflow(user=user, workflow_id=response.json()["workflow_id"])

    return response.json()


@handle_api_error(
    "Shared Bucket Creation",
    CreateSharedBucketFailed,
    lambda region, workspace_project_id, user_defined_bucket_name, user: {
        "region": region,
        "user_email": user.cloud_identity.email,
        "user_defined_bucket_name": user_defined_bucket_name,
        "workspace_project_id": workspace_project_id,
    },
)
def create_shared_bucket(
    region: str,
    workspace_project_id: str,
    user_defined_bucket_name: str,
    user: User,
):
    response = api.create_shared_bucket(
        region=region,
        user_email=user.cloud_identity.email,
        user_defined_bucket_name=user_defined_bucket_name,
        workspace_project_id=workspace_project_id,
    )
    return response


@handle_api_error(
    "Shared Bucket Deletion",
    DeleteSharedBucketFailed,
    lambda bucket_name, user=None: {"bucket_name": bucket_name},
)
def delete_shared_bucket(bucket_name: str, user: User):
    response = api.delete_shared_bucket(
        bucket_name=bucket_name,
        user_email=user.cloud_identity.email,
    )
    return response


@handle_api_error(
    "Bucket Sharing",
    BucketSharingFailed,
    lambda owner_email, user_email, bucket_name, workspace_project_id, permissions: {
        "owner_email": owner_email,
        "user_email": user_email,
        "bucket_name": bucket_name,
        "workspace_project_id": workspace_project_id,
        "permissions": permissions,
    },
)
def share_bucket(
    owner_email: str,
    user_email: str,
    bucket_name: str,
    workspace_project_id: str,
    permissions: str,
):
    response = api.share_bucket(
        owner_email=owner_email,
        user_email=user_email,
        bucket_name=bucket_name,
        workspace_project_id=workspace_project_id,
        permissions=permissions,
    )
    return response


def revoke_shared_bucket_access(bucket_sharing_invite_id: str):
    """Revoke the invite, and the bucket access it granted if it was
    consumed. The access is removed first (see _revoke_granted_access); the
    row is locked meanwhile."""
    with transaction.atomic():
        invite = (
            BucketSharingInvite.objects.select_for_update(of=("self",))
            .select_related("owner__cloud_identity", "user__cloud_identity")
            .get(pk=bucket_sharing_invite_id)
        )
        if invite.is_consumed:
            _revoke_granted_access(
                invite,
                lambda owner_email, user_email: api.revoke_shared_bucket_access(
                    owner_email=owner_email,
                    user_email=user_email,
                    bucket_name=invite.shared_bucket_name,
                ),
                BucketAccessRevokationFailed,
            )
        invite.is_revoked = True
        invite.save()


def get_owned_shares_of_bucket(owner: User, shared_bucket_name: str):
    return owner.owner_bucketsharinginvite_set.filter(
        shared_bucket_name=shared_bucket_name, is_revoked=False
    )


@handle_api_error(
    "Workflow Retrieval",
    GetWorkflowFailed,
    lambda execution_resource_name, user=None: {
        "execution_resource_name": execution_resource_name
    },
)
def get_execution(execution_resource_name, user: User) -> ApiWorkflow:
    """A workflow's state; with `user`, the API checks it was started for them."""
    response = api.get_workflow(
        execution_resource_name,
        user_email=user.cloud_identity.email,
    )
    data = validated_json(response)
    if data:
        return deserialize_workflow_details(data)


def mark_workflow_as_finished(execution_resource_name: str):
    workflow = Workflow.objects.get(execution_resource_name=execution_resource_name)
    workflow.in_progress = False
    workflow.save()


def cpu_usage(workspaces: Iterable[ResearchWorkspace]) -> int:
    workbenches = [
        workbench
        for workspace in workspaces
        if hasattr(
            workspace, "workbenches"
        )  # HACK: Workspace scaffolding do not have the workbenches attribute.
        for workbench in workspace.workbenches
        if hasattr(
            workbench, "machine_type"
        )  # HACK: Workbench scaffoldings do not have the machine type attribute.
    ]
    return sum(workbench.cpu for workbench in workbenches)


def exceeded_quotas(user) -> Iterable[str]:
    quotas_exceeded = []
    # Check if user has exceeded MAX_RUNNING_ENVIRONMENTS
    running_workspaces = get_workspaces_list(user)
    if len(running_workspaces) >= constants.MAX_RUNNING_WORKSPACES:
        quotas_exceeded.append(
            f"You can only have {constants.MAX_RUNNING_WORKSPACES} running workspaces."
        )

    return quotas_exceeded


def persist_workflow(user: User, workflow_id: str):
    if not workflow_id:
        logger.error("persist_workflow called with null workflow_id")
        return
    Workflow.objects.create(
        user=user,
        execution_resource_name=workflow_id,
        in_progress=True,
    )


def get_running_workflows(user: User):
    return Workflow.objects.filter(user=user, in_progress=True)


EMPTY_FILE_MESSAGE = "Empty files cannot be uploaded."


def upload_link_refusal(error) -> Tuple[str, int]:
    """Message and HTTP status for an upload link the API did not issue.

    The API's own message (a schema error, for example) is not meant for
    users; the status says enough.
    """
    status = getattr(error, "api_status", None)
    if status == 403:
        return "You do not have permission to upload to this bucket.", 403
    if status == 404:
        return "This bucket was not found.", 404
    if isinstance(status, int) and 400 <= status < 500:
        return "The upload was not accepted. Check the file and try again.", 400
    return "Uploading is not available right now. Please try again later.", 503


@handle_api_error(
    "Signed URL Generation",
    GenerateSignedUrlFailed,
    lambda bucket_name, size, filename, user: {
        "bucket_name": bucket_name,
        "size": size,
        "filename": filename,
        "user_email": user.cloud_identity.email,
    },
)
def generate_signed_url(bucket_name: str, size: int, filename: str, user: User) -> str:
    user_email = user.cloud_identity.email
    response = api.generate_signed_url(
        bucket_name=bucket_name,
        size=size,
        filename=filename,
        user_email=user_email,
    )
    data = validated_json(response, expect=dict)
    return data["signed_url"]


@handle_api_error(
    "Shared Bucket Content Retrieval",
    GetSharedBucketContentFailed,
    lambda bucket_name, user, subdir="": {
        "bucket_name": bucket_name,
        "subdir": subdir,
        "user_email": user.cloud_identity.email,
    },
)
def get_shared_bucket_content(
    bucket_name: str, user: User, subdir: str = ""
) -> Iterable[SharedBucketObject]:
    user_email = user.cloud_identity.email
    response = api.get_shared_bucket_content(
        bucket_name=bucket_name, subdir=subdir, user_email=user_email
    )
    data = validated_json(response, expect=list, elements=dict)
    return deserialize_shared_bucket_objects(data)


# The longest object name Cloud Storage accepts, in bytes.
MAX_BUCKET_OBJECT_NAME_BYTES = 1024


def parse_bucket_folder(path) -> Optional[str]:
    """A folder of a shared bucket, as the file manager sends it.

    The top level is "" (or no value). Any other folder is a prefix as the
    bucket listing returns it: it ends with "/", has no "." or ".." segment
    and no control character, and fits an object name. Returns the folder,
    or None when the value is not one.
    """
    if path is None or path == "":
        return ""
    if not isinstance(path, str) or not path.endswith("/"):
        return None
    if len(path.encode("utf-8")) > MAX_BUCKET_OBJECT_NAME_BYTES:
        return None
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in path):
        return None
    if any(segment in (".", "..") for segment in path[:-1].split("/")):
        return None
    return path


@handle_api_error(
    "Shared Bucket Directory Creation",
    CreateSharedBucketDirectoryFailed,
    lambda bucket_name, parent_path, directory_name, user: {
        "bucket_name": bucket_name,
        "parent_path": parent_path,
        "directory_name": directory_name,
        "user_email": user.cloud_identity.email,
    },
)
def create_shared_bucket_directory(
    bucket_name: str, parent_path: str, directory_name: str, user: User
):
    user_email = user.cloud_identity.email
    response = api.create_shared_bucket_directory(
        bucket_name=bucket_name,
        parent_path=parent_path,
        directory_name=directory_name,
        user_email=user_email,
    )
    return response


@handle_api_error(
    "Shared Bucket Content Deletion",
    DeleteSharedBucketContentFailed,
    lambda bucket_name, full_path, user: {
        "bucket_name": bucket_name,
        "full_path": full_path,
        "user_email": user.cloud_identity.email,
    },
)
def delete_shared_bucket_content(bucket_name: str, full_path: str, user: User):
    user_email = user.cloud_identity.email
    response = api.delete_shared_bucket_content(
        bucket_name=bucket_name, full_path=full_path, user_email=user_email
    )
    return response


def add_user_to_cloud_group(user: User, cloud_group_list: list[CloudGroup]):
    for cloud_group in cloud_group_list:
        user.cloud_identity.user_groups.add(cloud_group)


def remove_user_from_cloud_group(user: User, cloud_group_list: list[CloudGroup]):
    for cloud_group in cloud_group_list:
        user.cloud_identity.user_groups.remove(cloud_group)


@handle_api_error(
    "Cloud Group Creation",
    CreateCloudGroupFailed,
    lambda group_name, description: {
        "group_name": group_name,
        "description": description,
    },
)
def create_cloud_group(group_name: str, description: str):
    response = api.create_cloud_user_group(group_name, description)
    CloudGroup.objects.create(name=group_name, description=description)
    return response


@handle_api_error(
    "Cloud Group Deletion",
    DeleteCloudGroupFailed,
    lambda group_name: {"group_name": group_name},
)
def delete_cloud_group(group_name: str):
    response = api.delete_cloud_user_group(group_name)
    CloudGroup.objects.filter(name=group_name).delete()
    return response


@handle_api_error("Cloud Group Roles List", ListGroupRolesFailed, lambda: {})
def list_cloud_group_roles():
    response = api.list_cloud_group_roles()
    data = validated_json(response, expect=list, elements=dict)
    return deserialize_cloud_roles(data)


@handle_api_error(
    "Cloud Group IAM Roles Retrieval",
    GetGroupIAMRolesFailed,
    lambda group_name: {"group_name": group_name},
)
def get_cloud_group_iam_roles(group_name: str):
    response = api.get_cloud_group_iam_roles(group_name)
    data = validated_json(response, expect=list, elements=dict)
    return deserialize_cloud_roles(data)


@handle_api_error(
    "Cloud Groups IAM Roles Retrieval", GetGroupsIAMRolesFailed, lambda: {}
)
def get_cloud_groups_iam_roles():
    response = api.get_cloud_groups_iam_roles()
    return validated_json(response)


@handle_api_error(
    "Cloud Group Roles Addition",
    AddRolesToCloudGroupFailed,
    lambda group_name, role_list: {"group_name": group_name, "role_list": role_list},
)
def add_roles_to_cloud_group(group_name: str, role_list: list[str]):
    response = api.add_roles_to_cloud_group(group_name, role_list)
    return response


@handle_api_error(
    "Cloud Group Roles Removal",
    RemoveRolesFromCloudGroupFailed,
    lambda group_name, role_list: {"group_name": group_name, "role_list": role_list},
)
def remove_roles_from_cloud_group(group_name: str, role_list: list[str]):
    response = api.remove_roles_from_cloud_group(group_name, role_list)
    return response


def match_groups_with_roles(cloud_groups: list[CloudGroup]):
    cloud_groups_iam_list = get_cloud_groups_iam_roles()
    return {
        group: deserialize_cloud_roles(cloud_groups_iam_list.get(group.name, ""))
        for group in cloud_groups
    }


@handle_api_error(
    "Monitoring Datasets Retrieval", GetMonitoringDatasetsFailed, lambda: {}
)
def get_datasets_monitoring_data() -> Iterable[DatasetsMonitoringEntry]:
    response = api.get_datasets_monitoring_data()
    data = validated_json(response, expect=list, elements=dict)
    return deserialize_datasets_monitoring_data(data)


BILLING_CHANGE_MESSAGES = {
    "not_authorized": "You cannot change the billing account of this workspace.",
    "not_found": "This workspace was not found.",
    "ownership_check_unavailable": (
        "The billing account could not be changed right now. Please try again later."
    ),
    "billing_changed": (
        "The workspace's billing account has just changed; refresh and try again."
    ),
    "acting_user_required": (
        "The billing account could not be changed. Please contact support."
    ),
}

# What the user is told when the workbench API refuses an action on a
# workspace or workbench, by the API's error code.
API_REFUSAL_MESSAGES = {
    "not_authorized": "Only the owner of this workspace can do this.",
    "not_found": "This workspace or workbench no longer exists. Refresh the page.",
    "ownership_check_unavailable": (
        "The owner of this workspace could not be checked right now. "
        "Please try again in a few minutes."
    ),
    "acting_user_required": "The request could not be completed. Please contact support.",
    "billing_changed": (
        "The workspace's billing account has just changed; refresh and try again."
    ),
}
API_REFUSAL_FALLBACK = "The request failed. Please try again."


def api_refusal_message(error: Exception) -> str:
    """The text to show for an action the workbench API did not carry out."""
    code = getattr(error, "api_error", None)
    if code in API_REFUSAL_MESSAGES:
        return API_REFUSAL_MESSAGES[code]
    if getattr(error, "api_status", None) is None and str(error):
        # Raised by the portal itself, with a message for the user.
        return str(error)
    return API_REFUSAL_FALLBACK


def api_refusal_status(error: Exception) -> int:
    """The HTTP status to answer with for that action."""
    status = getattr(error, "api_status", None)
    return status if isinstance(status, int) and 400 <= status < 600 else 502


def update_workspace_billing_account(
    workspace_project_id: str, billing_account_id: str, user: User
):
    """Set the workspace's billing account.

    With `user`, the API checks that the user owns the workspace, or is a
    recorded collaborator connecting a billing account to a research
    workspace that has none, and holds a role on the billing account.
    Raises UpdateWorkspaceBillingAccountFailed with a message for the user
    and the status to answer with: 403 not_authorized (the API's own
    message), 404 not_found, 503 ownership_check_unavailable or a failed
    request.
    """
    try:
        response = api.update_workspace_billing_account(
            workspace_project_id,
            billing_account_id,
            user_email=user.cloud_identity.email,
        )
    except requests.exceptions.RequestException as error:
        logger.warning(
            "Workspace billing change failed: workspace=%s", workspace_project_id
        )
        raise UpdateWorkspaceBillingAccountFailed(
            BILLING_CHANGE_MESSAGES["ownership_check_unavailable"], status_code=503
        ) from error
    if response.ok:
        return response

    try:
        data = response.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    code = data.get("error")
    message = BILLING_CHANGE_MESSAGES.get(
        code, BILLING_CHANGE_MESSAGES["ownership_check_unavailable"]
    )
    if code == "not_authorized" and isinstance(data.get("message"), str):
        message = data["message"] or message
    status_code = {
        "not_authorized": 403,
        "not_found": 404,
        "billing_changed": 409,
        "acting_user_required": 400,
        "ownership_check_unavailable": 503,
    }.get(code, 502)
    logger.warning(
        "Workspace billing change refused: status=%s code=%s workspace=%s",
        response.status_code,
        code,
        workspace_project_id,
    )
    raise UpdateWorkspaceBillingAccountFailed(message, status_code=status_code)


def _acting_email(user: User) -> str:
    """The cloud identity email the API checks ownership against."""
    return user.cloud_identity.email


def get_workbench_collaborators(
    workspace_project_id: str,
    service_account_name: str,
    user: User,
) -> list:
    """The workbench's collaborators. Raises WorkbenchCollaborationUnavailable
    when the API does not answer with the list."""
    return _read_collaboration(
        lambda: api.get_workbench_collaborators(
            workspace_project_id=workspace_project_id,
            service_account_name=service_account_name,
            user_email=_acting_email(user),
        ),
        "collaborators",
        "The collaborators of this workbench could not be loaded. Please try again.",
    )


def _read_collaboration(call_api, key: str, message: str) -> list:
    """The list under `key` in the API's answer, or
    WorkbenchCollaborationUnavailable(message) when the request fails, the
    answer is an error, or it holds no such list."""
    try:
        response = call_api()
        data = response.json() if response.ok else None
    except (requests.exceptions.RequestException, ValueError) as error:
        logger.warning("Reading workbench %s failed", key, exc_info=True)
        raise WorkbenchCollaborationUnavailable(message) from error
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list):
        logger.warning(
            "Reading workbench %s failed: status=%s", key, response.status_code
        )
        raise WorkbenchCollaborationUnavailable(message)
    return items


@handle_api_error(
    "Workbench Collaborator Addition",
    AddWorkbenchCollaboratorFailed,
    lambda workspace_project_id, service_account_name, collaborator_email, user=None: {
        "workspace_project_id": workspace_project_id,
        "service_account_name": service_account_name,
        "collaborator_email": collaborator_email,
    },
)
def add_workbench_collaborator(
    workspace_project_id: str,
    service_account_name: str,
    collaborator_email: str,
    user: User,
):
    """With `user`, the API checks that user owns the workspace."""
    response = api.add_workbench_collaborators(
        workspace_project_id=workspace_project_id,
        service_account_name=service_account_name,
        collaborators=[collaborator_email],
        user_email=_acting_email(user),
    )
    return response


@handle_api_error(
    "Workbench Collaborator Removal",
    RemoveWorkbenchCollaboratorFailed,
    lambda workspace_project_id, service_account_name, collaborator_email, user=None: {
        "workspace_project_id": workspace_project_id,
        "service_account_name": service_account_name,
        "collaborator_email": collaborator_email,
    },
)
def remove_workbench_collaborator(
    workspace_project_id: str,
    service_account_name: str,
    collaborator_email: str,
    user: User,
):
    """With `user`, the API checks that user owns the workspace, or that the
    user is removing themselves."""
    response = api.remove_workbench_collaborators(
        workspace_project_id=workspace_project_id,
        service_account_name=service_account_name,
        collaborators=[collaborator_email],
        user_email=_acting_email(user),
    )
    return response


def get_workbench_notifications(
    workspace_project_id: str,
    service_account_name: str,
    user: User,
) -> list:
    """The workbench's notifications. Raises WorkbenchCollaborationUnavailable
    when the API does not answer with the list."""
    return _read_collaboration(
        lambda: api.get_workbench_notifications(
            workspace_project_id=workspace_project_id,
            service_account_name=service_account_name,
            user_email=_acting_email(user),
        ),
        "notifications",
        "The notifications of this workbench could not be loaded. Please try again.",
    )


def mark_notification_as_viewed(notification_id: int, user: User) -> bool:
    response = api.mark_notification_as_viewed(
        notification_id=notification_id, user_email=_acting_email(user)
    )

    if not response.ok:
        try:
            error_message = response.json().get(
                "error", "Failed to mark notification as viewed"
            )
        except (ValueError, TypeError):
            error_message = (
                "Failed to mark notification as viewed - Invalid response format"
            )
        logger.error(
            f"Failed to mark notification as viewed: {error_message}",
            extra={"traceback": traceback.format_exc()},
        )
        return False

    return True


def clear_all_notifications(
    workspace_project_id: str,
    service_account_name: str,
    user: User,
) -> bool:
    response = api.clear_all_notifications(
        workspace_project_id=workspace_project_id,
        service_account_name=service_account_name,
        user_email=_acting_email(user),
    )

    if not response.ok:
        try:
            error_message = response.json().get(
                "error", "Failed to clear notifications"
            )
        except (ValueError, TypeError):
            error_message = "Failed to clear notifications - Invalid response format"
        logger.error(
            f"Failed to clear notifications: {error_message}",
            extra={"traceback": traceback.format_exc()},
        )
        return False

    return True


def get_simplified_workspace(workspace_project_id: str, user: User):
    response = api.get_simplified_workspace(
        workspace_project_id, user.cloud_identity.email
    )
    if not response.ok:
        error_message = response.json()["error"]
        logger.error(f"GetSimplifiedWorkspaceFailed: {error_message}")
        raise GetSimplifiedWorkspaceFailed(error_message)
    return deserialize_simplified_workspace(response.json())


def can_write_shared_bucket(bucket_name: str, user: User) -> bool:
    """Whether the user may upload to or delete from the bucket (owner or
    read-write sharee), per the API. False when it cannot be determined."""
    try:
        bucket = get_shared_bucket(bucket_name, user)
    except Exception:
        logger.warning("Could not read shared bucket permissions", exc_info=True)
        return False
    return bool(bucket and (bucket.is_owner or bucket.is_admin))


def get_shared_bucket(bucket_name: str, user: User):
    if not bucket_name:
        return
    response = api.get_shared_bucket(bucket_name, user.cloud_identity.email)
    if not response.ok:
        error_message = response.json()["error"]
        logger.error(f"GetSharedBucketFailed: {error_message}")
        raise GetSharedBucketFailed(error_message)
    return deserialize_shared_bucket_details([response.json()])[0]


# Shared-bucket file download (export).
#
# The workbench API checks, copies and logs every download; the portal only
# asks for it, the way it asks for a signed upload link, and shows the result.

# Refusal codes the portal has words for, in the order a user is most likely
# to meet them. All but `validator_failed` are codes the API answers a request
# with; `validator_failed` it only stores on the record, in place of the
# `not_checkable` the requester was answered with, so it reaches the portal on
# a record and not on an answer.
EXPORT_REFUSAL_CODES = (
    "not_authorized",
    "not_a_shared_bucket",
    "not_found",
    "format_not_allowed",
    "signature_mismatch",
    "content_refused",
    "too_large",
    "not_checkable",
    "validator_failed",
    "quota_exceeded",
    "validation_failures_exceeded",
    "too_many_pending",
    "export_denied",
    "export_busy",
    "export_unavailable",
)

# Refusals about the file itself (its type, content or size, or the file or
# bucket no longer being there for the user). Any other refusal is a limit, a
# check that could not run, or the service being unavailable.
EXPORT_FILE_REFUSAL_CODES = (
    "format_not_allowed",
    "signature_mismatch",
    "content_refused",
    "too_large",
    "not_found",
    "not_authorized",
    "not_a_shared_bucket",
)
# Refusals the checks made about the file's content: they read the file and
# refused what is in it.
EXPORT_CONTENT_REFUSAL_CODES = ("content_refused",)
# Not accepted because of a limit; the same request can work later.
EXPORT_LIMIT_CODES = (
    "too_many_pending",
    "quota_exceeded",
    "validation_failures_exceeded",
)

# Named in refusal messages only when the API cannot report its own settings.
# The API's configuration is what decides; these mirror its defaults.
DEFAULT_EXPORT_EXTENSIONS = (
    ".pt",
    ".pth",
    ".safetensors",
    ".onnx",
    ".gguf",
    ".h5",
    ".keras",
    ".tflite",
    ".pkl",
    ".joblib",
    ".rds",
)
DEFAULT_EXPORT_MAX_BYTES = 5 * 1024**3

EXPORT_SETTINGS_CACHE_KEY = "environment:shared-bucket-export-settings"
EXPORT_SETTINGS_CACHE_SECONDS = 300
EXPORT_SETTINGS_FALLBACK_CACHE_SECONDS = 60


def format_byte_size(size: Optional[int]) -> str:
    """A short human size, e.g. "5 GB" or "1.5 MB" (binary units)."""
    if size is None:
        return ""
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            break
        value /= 1024
    if unit == "bytes":
        return f"{int(value)} bytes"
    return f"{value:.1f}".rstrip("0").rstrip(".") + f" {unit}"


def _fallback_export_settings() -> ExportSettings:
    # Settings that cannot be read mean download is reported as unavailable.
    return ExportSettings(
        enabled=False,
        allowed_extensions=list(DEFAULT_EXPORT_EXTENSIONS),
        max_bytes=DEFAULT_EXPORT_MAX_BYTES,
        checked_extensions=list(DEFAULT_EXPORT_EXTENSIONS),
    )


def _parse_export_settings(data) -> Optional[ExportSettings]:
    if not isinstance(data, dict):
        return None
    extensions = data.get("allowed_extensions")
    max_bytes = data.get("max_bytes")
    if not isinstance(extensions, list) or not isinstance(max_bytes, int):
        return None
    expiry = data.get("link_expiry_seconds")
    release_mode = data.get("release_mode")
    allowed = [str(extension) for extension in extensions]
    # An API that does not report which types it checks reports only the list
    # it accepts, and every type on it is checked.
    checked = data.get("checked_extensions")
    checked = [str(e) for e in checked] if isinstance(checked, list) else list(allowed)
    return ExportSettings(
        enabled=data.get("enabled") is True,
        allowed_extensions=allowed,
        max_bytes=max_bytes,
        link_expiry_seconds=expiry if isinstance(expiry, int) and expiry > 0 else None,
        release_mode=release_mode if release_mode in ("hold_all", "auto") else None,
        checked_extensions=checked,
        # Absent means no: every API before this field accepted a list of
        # types and nothing else.
        every_type_accepted=data.get("every_type_accepted") is True,
    )


def get_export_settings() -> ExportSettings:
    """Whether download is available, and its accepted formats and size cap,
    as the API reports them.

    Cached briefly. If the API cannot report them, download is shown as
    unavailable (no Download buttons); the API still decides every request.
    """
    cached = cache.get(EXPORT_SETTINGS_CACHE_KEY)
    if cached is not None:
        return cached
    export_settings = None
    try:
        response = api.get_export_settings()
        if response.ok:
            export_settings = _parse_export_settings(response.json())
    except Exception:
        logger.warning("Could not read the export settings from the API", exc_info=True)
    if export_settings is None:
        cache.set(
            EXPORT_SETTINGS_CACHE_KEY,
            _fallback_export_settings(),
            EXPORT_SETTINGS_FALLBACK_CACHE_SECONDS,
        )
        return _fallback_export_settings()
    cache.set(EXPORT_SETTINGS_CACHE_KEY, export_settings, EXPORT_SETTINGS_CACHE_SECONDS)
    return export_settings


def format_duration(seconds: Optional[int]) -> str:
    """A short duration, e.g. "4 hours", "5 minutes" or "90 seconds"."""
    if not isinstance(seconds, int) or seconds <= 0:
        return ""
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return f"{hours} hour{'s' if hours != 1 else ''}"
    if seconds >= 120:
        minutes = round(seconds / 60)
        return f"{minutes} minutes"
    return f"{seconds} seconds"


def export_help_context() -> dict:
    """Template values for the download help line, as the API reports them:
    which file types are accepted, which of them are checked automatically,
    the size cap and link lifetime in force, and whether downloads wait for
    staff release."""
    export_settings = get_export_settings()
    return {
        "export_enabled": export_settings.enabled,
        "export_formats": ", ".join(export_settings.allowed_extensions),
        "export_checked_formats": ", ".join(export_settings.checked_extensions),
        "export_every_type": export_settings.every_type_accepted,
        "export_max_size": format_byte_size(export_settings.max_bytes),
        "export_link_lifetime": format_duration(export_settings.link_expiry_seconds),
        "export_held": export_settings.release_mode == "hold_all",
    }


# Seconds after which a request that timed out on the portal side is worth
# repeating: the API keeps preparing the file, and a repeat request for the
# same file version is answered from that copy.
EXPORT_TIMEOUT_RETRY_SECONDS = 60


def _wait_text(seconds: int) -> str:
    if seconds < 60:
        return f"about {seconds} seconds"
    minutes = -(-seconds // 60)
    return "about a minute" if minutes == 1 else f"about {minutes} minutes"


# What a refused file's `reason` (closed list from the workbench API) means
# for the user.
EXPORT_REASON_MESSAGES = {
    "keeps_training_data": (
        "This model file contains its training data. Remove the data and save "
        "the model again."
    ),
    "data_not_model": "This file looks like data, not a model.",
    "too_much_text": (
        "This file carries more text than a model file of this type normally does."
    ),
    "rows_of_text": "This file contains rows of data.",
    "text_in_weights": "This file's weights contain text.",
    "not_a_model_layout": "This file is not a valid file of its type.",
    "unsupported_layout": (
        "This variant of the format cannot be checked. Save it in the library's "
        "default format."
    ),
    "check_did_not_finish": "This file could not be checked.",
}

# Why staff did not release a request (closed list from the workbench API).
DENY_REASON_MESSAGES = {
    "contains_data": "the file contains data",
    "not_a_model": "the file is not a model",
    "excessive_text": "the file contains more text than a model needs",
    "policy": "downloading it is not permitted under the data policy",
    "other": "the reviewer did not release it",
}

# Shown with a refusal when the extra help applies: an R model file that keeps
# its training data.
R_TRAINING_DATA_GUIDANCE = "r_training_data"


def export_reason_message(reason) -> Optional[str]:
    """The text for a refused file's reason, if it is a known one."""
    return EXPORT_REASON_MESSAGES.get(reason) if isinstance(reason, str) else None


def deny_reason_message(deny_reason) -> str:
    """Why a request was not released, in plain words."""
    return DENY_REASON_MESSAGES.get(deny_reason, DENY_REASON_MESSAGES["other"])


def reviewer_note_text(deny_note) -> str:
    """The reviewer's note to the requester, as a sentence to append."""
    if not isinstance(deny_note, str) or not deny_note.strip():
        return ""
    return f' Reviewer\'s note: "{deny_note.strip()[:1000]}"'


def export_guidance(reason, filename) -> Optional[str]:
    """Which extra help to show with a refused file, if any."""
    if reason == "keeps_training_data" and str(filename or "").lower().endswith(".rds"):
        return R_TRAINING_DATA_GUIDANCE
    return None


def export_code_guidance(code, filename) -> Optional[str]:
    """Which extra help to show for a refusal known only by its code.

    A request record carries the refusal code, not the check's finding, so an
    R model file the checks refused on its content is shown the help for
    removing the data: that is what a refused `.rds` almost always carries.
    """
    if code in EXPORT_CONTENT_REFUSAL_CODES:
        return export_guidance("keeps_training_data", filename)
    return None


def export_refusal_message(
    code: str,
    export_settings: Optional[ExportSettings] = None,
    retry_after_seconds: Optional[int] = None,
    deny_reason: Optional[str] = None,
    deny_note: Optional[str] = None,
) -> str:
    """The text shown to the user for a refusal code."""
    export_settings = export_settings or get_export_settings()
    # A file type is refused only where the accepted types are a list, and
    # that list is the one an automatic check covers.
    formats = ", ".join(
        export_settings.checked_extensions or export_settings.allowed_extensions
    )
    max_size = format_byte_size(export_settings.max_bytes)
    if code == "not_authorized":
        return "You do not have access to this bucket."
    if code == "not_a_shared_bucket":
        return "Files can only be downloaded from shared buckets."
    if code == "not_found":
        return (
            "The file no longer exists or has changed since the list was loaded. "
            "Refresh the list and try again."
        )
    if code == "format_not_allowed":
        return f"This file type cannot be downloaded. Accepted formats: {formats}."
    if code == "signature_mismatch":
        return (
            "The file's content does not match its file type, so it cannot be "
            "downloaded. Save the file in one of the accepted formats and try again."
        )
    if code == "content_refused":
        return (
            "This file looks like data rather than a trained model, so it cannot "
            "be downloaded."
        )
    if code == "too_many_pending":
        return (
            "You already have the most download requests waiting for review. "
            "Wait until one of them is reviewed, then request again."
        )
    if code == "export_denied":
        return (
            "A reviewer did not release this file "
            f"({deny_reason_message(deny_reason)}).{reviewer_note_text(deny_note)} "
            "Change the file and request the download again."
        )
    if code == "not_checkable":
        return (
            "This file could not be checked for export; contact support if you "
            "need it."
        )
    if code == "validator_failed":
        return (
            "The check of this file did not finish, so it could not be checked "
            "for export. Request the download again."
        )
    if code == "too_large":
        return f"The file is larger than the download limit of {max_size} per file."
    if code == "quota_exceeded":
        wait = ""
        if isinstance(retry_after_seconds, int) and retry_after_seconds > 0:
            minutes = max(1, -(-retry_after_seconds // 60))
            wait = f" Try again in about {minutes} minute{'s' if minutes != 1 else ''}."
        return (
            f"You have reached the download limit for now.{wait or ' Try again later.'}"
        )
    if code == "validation_failures_exceeded":
        wait = (
            f" Try again in {_wait_text(retry_after_seconds)}."
            if isinstance(retry_after_seconds, int) and retry_after_seconds > 0
            else ""
        )
        return f"Too many of your files could not be checked; try again later.{wait}"
    if code == "export_busy":
        # No validation slot was free; asking again is safe.
        wait = (
            f" ({_wait_text(retry_after_seconds)})"
            if isinstance(retry_after_seconds, int) and retry_after_seconds > 0
            else ""
        )
        return f"Exports are busy right now; try again in a moment{wait}."
    if is_export_retryable(code, retry_after_seconds):
        # The API is still preparing this file; asking again is safe.
        return (
            "The file is being prepared for download. Try again in a moment "
            f"({_wait_text(retry_after_seconds)})."
        )
    return (
        "Download is not available right now. Please try again later or contact "
        f"{get_support_email()}."
    )


def request_shared_bucket_export(
    bucket_name: str,
    full_path: str,
    user: User,
    generation: Optional[int] = None,
):
    """Ask the API for a download link to one file in a shared bucket.

    Returns an ExportLink, or an ExportRefusal carrying the API's refusal code
    and the text to show. The API authorises the user, checks the file, keeps
    a copy and records the request; the link is for that copy.
    """
    try:
        response = api.export_shared_bucket_file(
            bucket_name=bucket_name,
            full_path=full_path,
            user_email=user.cloud_identity.email,
            generation=generation,
        )
    except requests.exceptions.Timeout:
        # The API carries on preparing the file; a repeat request is answered
        # from the same copy.
        logger.warning(
            "Shared bucket download request timed out: bucket=%s", bucket_name
        )
        return ExportRefusal(
            code="export_unavailable",
            message=export_refusal_message(
                "export_unavailable",
                retry_after_seconds=EXPORT_TIMEOUT_RETRY_SECONDS,
            ),
            retry_after_seconds=EXPORT_TIMEOUT_RETRY_SECONDS,
            status=503,
        )
    except Exception:
        logger.exception(
            "Shared bucket download request failed: bucket=%s", bucket_name
        )
        return ExportRefusal(
            code="export_unavailable",
            message=export_refusal_message("export_unavailable"),
            status=503,
        )

    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        data = {}

    held = _held_export(response, data, full_path)
    if held is not None:
        if held.state == "checking":
            _remember_checking(user, held.export_id)
        return held

    if response.ok and data.get("signed_url"):
        return export_link_from(data, full_path.rsplit("/", 1)[-1])

    code = data.get("error")
    if code not in EXPORT_REFUSAL_CODES:
        code = "export_unavailable"
    retry_after = data.get("retry_after_seconds")
    if not isinstance(retry_after, int):
        retry_after = _retry_after_header(response)
    status = response.status_code if 400 <= response.status_code < 600 else 502
    if is_export_retryable(code, retry_after):
        logger.info(
            "Shared bucket download to be tried again: code=%s export_id=%s bucket=%s",
            code,
            data.get("export_id"),
            bucket_name,
        )
    else:
        logger.warning(
            "Shared bucket download refused: code=%s status=%s export_id=%s bucket=%s",
            code,
            response.status_code,
            data.get("export_id"),
            bucket_name,
        )
    message = export_refusal_message(
        code,
        retry_after_seconds=retry_after,
        deny_reason=data.get("deny_reason"),
        deny_note=data.get("deny_note"),
    )
    reason = data.get("reason") if isinstance(data.get("reason"), str) else None
    message = export_reason_message(reason) or message
    return ExportRefusal(
        reason=reason,
        guidance=export_guidance(reason, full_path),
        code=code,
        message=message,
        export_id=data.get("export_id"),
        retry_after_seconds=retry_after if isinstance(retry_after, int) else None,
        status=status,
    )


def export_link_from(data: dict, filename: str = "") -> ExportLink:
    """A download link from the API's success body."""

    def text(name):
        value = data.get(name)
        return value if isinstance(value, str) else None

    def number(name):
        value = data.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return ExportLink(
        signed_url=data["signed_url"],
        filename=text("filename") or filename,
        export_id=text("export_id"),
        size=number("size"),
        format=text("format"),
        expires_in=number("expires_in"),
        expires_at=parse_api_datetime(data.get("expires_at")),
        crc32c=text("crc32c"),
        md5_hash=text("md5_hash"),
    )


def _remember_checking(user, export_id: str) -> None:
    """Note that the user was told this request is being checked, so that a
    later refusal (the copy for review failed) is told to them too."""
    try:
        ExportRequestNotice.objects.get_or_create(
            user=user, export_id=export_id, state="checking"
        )
    except Exception:
        logger.warning("Could not note an export request being checked", exc_info=True)


def _export_uuid(value) -> Optional[str]:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _held_export(response, data: dict, full_path: str) -> Optional[ExportHeld]:
    """An export request being checked and copied for review (202
    export_checking), held for staff release (202 export_held) or already
    released (200 export_released): no link in any of them."""
    state = data.get("state")
    if not response.ok or state not in ("checking", "pending_release", "released"):
        return None
    export_id = _export_uuid(data.get("export_id"))
    if export_id is None:
        return None
    return ExportHeld(
        export_id=export_id,
        state=state,
        filename=data.get("filename") or full_path.rsplit("/", 1)[-1],
        size=data.get("size") if isinstance(data.get("size"), int) else None,
        format=data.get("format"),
        hold_expires_at=parse_api_datetime(data.get("hold_expires_at")),
        link_window_ends_at=parse_api_datetime(data.get("link_window_ends_at")),
    )


def parse_api_datetime(value) -> Optional[datetime]:
    """An ISO-8601 time from the API, or None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_datetime(value)
    except ValueError:
        return None
    if parsed is not None and is_naive(parsed):
        parsed = make_aware(parsed, timezone.utc)
    return parsed


def parse_export_request(full_path, generation) -> Tuple[Optional[str], Optional[int]]:
    """Validate the file path and generation a page sent; (None, None) if invalid."""
    if not isinstance(full_path, str) or not full_path or full_path.endswith("/"):
        return None, None
    if generation in (None, ""):
        return full_path, None
    try:
        generation = int(generation)
    except (TypeError, ValueError):
        return None, None
    if generation <= 0:
        return None, None
    return full_path, generation


def _retry_after_header(response) -> Optional[int]:
    """The Retry-After header in seconds, when the response carries one."""
    try:
        value = int(response.headers.get("Retry-After"))
    except (AttributeError, TypeError, ValueError):
        return None
    return value if value > 0 else None


def is_export_retryable(code, retry_after_seconds) -> bool:
    """Whether an answer means "try again" rather than a refusal: exports are
    busy (export_busy), or the API is still preparing this file
    (export_unavailable with a wait)."""
    if code == "export_busy":
        return True
    return (
        code == "export_unavailable"
        and isinstance(retry_after_seconds, int)
        and retry_after_seconds > 0
    )


CHECKING_MESSAGE = (
    "The file's type and size were accepted and a copy is being made for review. "
    "A large file can take a few hours. You can leave this page: the request "
    "stays on your download requests."
)


def held_export_message(held: ExportHeld) -> str:
    if held.state == "checking":
        return CHECKING_MESSAGE
    if held.state == "released":
        until = (
            f" by {date_format(localtime(held.link_window_ends_at), 'j F Y')}"
            if held.link_window_ends_at
            else ""
        )
        return (
            "This file has already been released. Get the download link from "
            f"your download requests{until}."
        )
    expires = (
        f" If it is not reviewed by {date_format(localtime(held.hold_expires_at), 'j F Y')}, "
        "the request expires."
        if held.hold_expires_at
        else ""
    )
    return (
        "The file's type and size were accepted and it is waiting for a staff "
        "member to release it: a reviewer decides whether it may leave the "
        "platform, and there is no download link yet. You will be notified when "
        f"it is reviewed.{expires}"
    )


def export_result_payload(result) -> Tuple[dict, int]:
    """JSON body and HTTP status for a view to return.

    A "try again" answer carries "retry": true, so the page shows it as a
    notice, not as a refusal.
    """
    if isinstance(result, ExportHeld):
        return {
            "state": result.state,
            "export_id": result.export_id,
            "filename": result.filename,
            "size": result.size,
            "format": result.format,
            "hold_expires_at": (
                result.hold_expires_at.isoformat() if result.hold_expires_at else None
            ),
            "message": held_export_message(result),
            "status_url": reverse(
                "shared_bucket_export_status", kwargs={"export_id": result.export_id}
            ),
        }, (200 if result.state == "released" else 202)
    if isinstance(result, ExportLink):
        return {
            "signed_url": result.signed_url,
            "filename": result.filename,
            "export_id": result.export_id,
            "size": result.size,
            "format": result.format,
            "expires_in": result.expires_in,
        }, 200
    payload = {
        "error": result.code,
        "message": result.message,
        "export_id": result.export_id,
    }
    if result.retry_after_seconds is not None:
        payload["retry_after_seconds"] = result.retry_after_seconds
    if is_export_retryable(result.code, result.retry_after_seconds):
        payload["retry"] = True
    if result.code in EXPORT_LIMIT_CODES:
        # A limit, not a refused file: shown as a notice.
        payload["notice"] = True
    if result.reason:
        payload["reason"] = result.reason
    if result.guidance:
        payload["guidance"] = result.guidance
    return payload, result.status
