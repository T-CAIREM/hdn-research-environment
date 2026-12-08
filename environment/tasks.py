import json
import logging
from datetime import timedelta
from typing import Any, Iterable, Optional

import requests
from background_task import background
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from environment.config import (
    EXPIRED_ACCESS_ENFORCEMENT_DRY_RUN,
    EXPIRED_ACCESS_ENFORCEMENT_OFF,
    get_expired_access_enforcement,
)
from environment.entities import ResearchEnvironment
from environment.exceptions import (
    DeleteEnvironmentFailed,
    RemoveWorkbenchCollaboratorFailed,
    StopEnvironmentFailed,
)
from environment.mailers import send_environment_access_expired
from environment.models import BillingAccountSharingInvite
from environment.services import (
    delete_environment,
    get_collaborations_with_expired_access,
    get_environment_project_pairs_with_expired_access,
    remove_workbench_collaborator,
    share_billing_account,
    stop_running_environment,
)
from environment.utilities import user_has_cloud_identity

logger = logging.getLogger(__name__)

User = get_user_model()

Event = apps.get_model("events", "Event")


def _expired_environment_termination_schedule():
    return timezone.now() + timedelta(days=14)


def _load_enforcement_user(task: str, user_id: int, mode: str):
    """The user to enforce expired access for, or None when there is nothing to do."""
    if mode == EXPIRED_ACCESS_ENFORCEMENT_OFF:
        logger.debug("%s skipped for user_id=%s: enforcement is off", task, user_id)
        return None
    user = User.objects.select_related("cloud_identity").get(pk=user_id)
    if not user_has_cloud_identity(user):
        # Workbenches are only ever created through a cloud identity.
        logger.info("%s skipped for user_id=%s: no cloud identity", task, user_id)
        return None
    return user


def _log_dry_run(
    task: str,
    action: str,
    user_id: int,
    environment: ResearchEnvironment,
    project: Optional[Any],
) -> None:
    """One INFO line per workbench that an enforcing run would act on."""
    details = {
        "task": task,
        "action": action,
        "user_id": user_id,
        "workbench": environment.gcp_identifier,
        "workbench_type": environment.type.value,
        "workbench_status": environment.status.value,
        "workspace": environment.workspace_name,
        "dataset": environment.dataset_identifier,
        "project": (
            None if project is None else f"{project._meta.model_name}:{project.pk}"
        ),
    }
    logger.info(
        "Expired-access dry run: %s",
        json.dumps(details, sort_keys=True),
        extra={"expired_access_dry_run": details},
    )


@background
@transaction.atomic
def give_user_permission_to_access_billing_account(
    invite_id: int, owner_email: str, user_email: str, billing_account_id: str
):
    # The invite is read under a row lock, so a revocation that commits
    # first is seen here and one that comes later waits for this share.
    invite = (
        BillingAccountSharingInvite.objects.select_for_update(of=("self",))
        .filter(pk=invite_id)
        .first()
    )
    if invite is None or invite.is_revoked:
        logger.info(
            "Billing account share skipped: invite %s is revoked or gone", invite_id
        )
        return
    invite.is_consumed = True
    invite.save()
    share_billing_account(owner_email, user_email, billing_account_id)


@background
def stop_event_participants_environments_with_expired_access(event_id: int):
    event = Event.objects.prefetch_related("participants").get(pk=event_id)
    for participant in event.participants.all():
        stop_environments_with_expired_access(participant.user_id)


# Errors from a single workbench call. They are logged and the run carries on
# with the next workbench: a refusal (403), a workbench that is gone (404) or a
# failed request must not leave the user's other workbenches running.
WORKBENCH_CALL_ERRORS = (
    StopEnvironmentFailed,
    DeleteEnvironmentFailed,
    RemoveWorkbenchCollaboratorFailed,
    requests.exceptions.RequestException,
)


def _log_workbench_call_failed(
    task: str, action: str, user_id: int, environment: ResearchEnvironment
) -> None:
    logger.exception(
        "%s: %s failed for user_id=%s workbench=%s workspace=%s; continuing",
        task,
        action,
        user_id,
        environment.gcp_identifier,
        environment.workspace_name,
    )


def _remove_expired_collaborations(
    task: str, user, mode: str, expired_collaborations
) -> list:
    """Take the user off workbenches shared with them whose dataset they can no
    longer access; the workbench itself belongs to its owner and is left
    running. Returns the projects of the collaborations removed."""
    removed_projects = []
    for environment, project in expired_collaborations:
        if not environment.service_account_name:
            logger.warning(
                "%s: shared workbench %s has no service account; cannot remove "
                "user_id=%s from it",
                task,
                environment.gcp_identifier,
                user.pk,
            )
            continue
        if mode == EXPIRED_ACCESS_ENFORCEMENT_DRY_RUN:
            _log_dry_run(task, "remove_collaborator", user.pk, environment, project)
            continue
        try:
            # The user removes their own collaboration, which the API allows
            # without workspace ownership.
            remove_workbench_collaborator(
                workspace_project_id=environment.workspace_name,
                service_account_name=environment.service_account_name,
                collaborator_email=user.cloud_identity.email,
                user=user,
            )
        except WORKBENCH_CALL_ERRORS:
            _log_workbench_call_failed(
                task, "remove_collaborator", user.pk, environment
            )
            continue
        removed_projects.append(project)
    return removed_projects


@background
def stop_environments_with_expired_access(user_id: int):
    """Act on the workbenches of a user whose data access expired.

    Workbenches in the user's own workspaces are stopped, the user is mailed,
    and their termination is queued for 14 days later. On workbenches shared
    with the user in other users' workspaces, the user is removed as a
    collaborator; those workbenches are left to their owners. A failed call
    for one workbench is logged and the others are still handled.

    In dry_run mode each affected workbench is logged instead, with action
    "stop" when it is running, "already_stopped" otherwise, and
    "remove_collaborator" for a shared workbench. Nothing is stopped,
    removed, mailed or queued.
    """
    task = "stop_environments_with_expired_access"
    mode = get_expired_access_enforcement()
    user = _load_enforcement_user(task, user_id, mode)
    if user is None:
        return

    expired_pairs = get_environment_project_pairs_with_expired_access(user)
    expired_collaborations = get_collaborations_with_expired_access(user)
    if not expired_pairs and not expired_collaborations:
        return
    if mode == EXPIRED_ACCESS_ENFORCEMENT_DRY_RUN:
        for environment, project in expired_pairs:
            action = "stop" if environment.is_running else "already_stopped"
            _log_dry_run(task, action, user_id, environment, project)
        _remove_expired_collaborations(task, user, mode, expired_collaborations)
        return

    for environment, _project in expired_pairs:
        if environment.is_running:
            try:
                stop_running_environment(
                    workbench_type=environment.type.value,
                    workbench_resource_id=environment.gcp_identifier,
                    user=user,
                    workspace_project_id=environment.workspace_name,
                )
            except WORKBENCH_CALL_ERRORS:
                # Still queued for termination below, which checks again.
                _log_workbench_call_failed(task, "stop", user_id, environment)
    removed_projects = _remove_expired_collaborations(
        task, user, mode, expired_collaborations
    )
    # The project lists may contain None for a draft that no longer exists
    # (deleted, or published); the template renders a generic line for those.
    if expired_pairs or removed_projects:
        send_environment_access_expired(
            user,
            [project for _environment, project in expired_pairs],
            removed_collaboration_projects=removed_projects,
        )
    if expired_pairs:
        terminate_environments_if_access_still_expired(
            user_id,
            [environment.gcp_identifier for environment, _project in expired_pairs],
            schedule=_expired_environment_termination_schedule(),
        )


@background
def terminate_environments_if_access_still_expired(
    user_id: int, previously_stopped_environment_ids: Iterable[str]
):
    task = "terminate_environments_if_access_still_expired"
    mode = get_expired_access_enforcement()
    user = _load_enforcement_user(task, user_id, mode)
    if user is None:
        return

    expired_pairs = get_environment_project_pairs_with_expired_access(user)
    for environment, project in expired_pairs:
        if environment.gcp_identifier in previously_stopped_environment_ids:
            if mode == EXPIRED_ACCESS_ENFORCEMENT_DRY_RUN:
                _log_dry_run(task, "delete", user_id, environment, project)
                continue
            try:
                delete_environment(
                    user=user,
                    workspace_project_id=environment.workspace_name,
                    workbench_type=environment.type.value,
                    workbench_resource_id=environment.gcp_identifier,
                )
            except WORKBENCH_CALL_ERRORS:
                _log_workbench_call_failed(task, "delete", user_id, environment)
