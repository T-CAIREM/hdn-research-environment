import concurrent
import json
import re
from collections import namedtuple

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods
from django.contrib.auth import get_user_model

import environment.constants as constants
import environment.export_requests as export_requests
import environment.ownership as ownership
import environment.services as services
from environment.config import get_support_email
from environment.decorators import (
    cloud_identity_required,
    require_DELETE,
    require_PATCH,
    require_POST,
    billing_account_required,
    console_permission_required,
    try_except_context_decorator,
)
from environment.entities import WorkflowStatus, WorkspaceStatus, Region, WorkflowType
from environment.exceptions import (
    GenerateSignedUrlFailed,
    CreateCloudGroupFailed,
    CreateSharedBucketFailed,
    ChangeEnvironmentInstanceTypeFailed,
    EnvironmentCreationFailed,
    GetAvailableEnvironmentsFailed,
    GetBillingAccountsListFailed,
    InvitationNotAvailable,
    InvitedUserIsAccountOwner,
    RenewEnvironmentCertificateFailed,
    UpdateWorkspaceBillingAccountFailed,
    WorkbenchCollaborationUnavailable,
    AccessRevocationFailed,
)

from environment.forms import (
    CloudIdentityPasswordForm,
    CreateResearchEnvironmentForm,
    CreateWorkspaceForm,
    ShareBillingAccountForm,
    CreateSharedWorkspaceForm,
    CreateSharedBucketForm,
    BucketSharingForm,
    AddUserToCloudGroupForm,
    AddCloudGroupForm,
    RemoveUserFromCloudGroupForm,
    AddRolesToCloudGroupForm,
    RemoveRolesFromCloudGroupForm,
    UpdateWorkspaceBillingAccountForm,
)
from environment.models import (
    BillingAccountSharingInvite,
    Workflow,
    BucketSharingInvite,
    VMInstance,
    CloudGroup,
    CloudIdentity,
    GPUAccelerator,
)
from environment.utilities import user_has_cloud_identity

User = get_user_model()


ProjectedWorkbenchCost = namedtuple("ProjectedWorkbenchCost", "resource cost")


@require_http_methods(["GET", "POST"])
@try_except_context_decorator
@login_required
def identity_provisioning(request):
    if user_has_cloud_identity(request.user):
        return redirect("research_environments")

    # TODO: Handle the case where the user was created successfully, but the response was lost.
    if request.method == "POST":
        form = CloudIdentityPasswordForm(request.POST)
        if form.is_valid():
            services.create_cloud_identity(
                request.user,
                form.cleaned_data.get("password"),
                form.cleaned_data.get("recovery_email"),
            )
            return redirect("research_environments")
    else:
        form = CloudIdentityPasswordForm()

    return render(
        request, "environment/identity_provisioning.html", context={"form": form}
    )


def _section_or_default(future, default):
    """Resolve one section's future, containing an API failure to that section.

    Returns (result, None) on success and (default, error) when the fetch
    failed -- so one section's API failure degrades that section only, never
    the whole page.
    """
    try:
        return future.result(), None
    except (GetAvailableEnvironmentsFailed, GetBillingAccountsListFailed) as error:
        return default, error
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        # Transport errors can include the internal URL in their message.
        return default, "The service is temporarily unavailable. Please try again."


@require_GET
@login_required
@cloud_identity_required
def research_environments(request):
    with concurrent.futures.ThreadPoolExecutor() as executor:
        workspaces_list_future = executor.submit(
            services.get_workspaces_list, request.user
        )
        billing_accounts_list_future = executor.submit(
            services.get_billing_accounts_list, request.user
        )
        shared_workspaces_list_feature = executor.submit(
            services.get_shared_workspaces_list, request.user
        )

    workspaces, workspaces_error = _section_or_default(workspaces_list_future, [])
    billing_accounts_list, billing_error = _section_or_default(
        billing_accounts_list_future, []
    )
    shared_workspaces, shared_error = _section_or_default(
        shared_workspaces_list_feature, []
    )
    for section, error in (
        ("workspaces", workspaces_error),
        ("billing accounts", billing_error),
        ("shared workspaces", shared_error),
    ):
        if error:
            # An API failure degrades this section only; the page still renders.
            messages.error(request, f"Could not load your {section}: {error}")
    running_workflows = services.get_running_workflows(request.user)
    billing_account_id_to_name_map = {
        acc["id"]: acc["name"] for acc in billing_accounts_list
    }
    should_display_google_link = (
        CloudIdentity.objects.get(user=request.user).user_groups.count() > 0
    )
    # Tells the user about download requests released or not released,
    # where download is switched on at all.
    export_requests.notify_decisions_if_enabled(request.user)

    context = {
        "shared_workspaces": shared_workspaces,
        "workspaces_with_workbenches": workspaces,
        "billing_accounts_list": billing_accounts_list,
        "billing_account_id_to_name_map": billing_account_id_to_name_map,
        "workflows": running_workflows,
        "websocket_url": settings.CLOUD_RESEARCH_ENVIRONMENTS_API_URL,
        "should_display_google_link": should_display_google_link,
        "environment_poll_interval_ms": getattr(
            settings, "RESEARCH_ENVIRONMENTS_POLL_INTERVAL_MS", 30000
        ),
    }

    return render(
        request,
        "environment/research_environments.html",
        context,
    )


@require_GET
@login_required
@cloud_identity_required
def research_environments_partial(request):
    with concurrent.futures.ThreadPoolExecutor() as executor:
        workspaces_list_future = executor.submit(
            services.get_workspaces_list, request.user
        )
        billing_accounts_list_future = executor.submit(
            services.get_billing_accounts_list, request.user
        )
        shared_workspaces_list_feature = executor.submit(
            services.get_shared_workspaces_list, request.user
        )

    workspaces, workspaces_error = _section_or_default(workspaces_list_future, [])
    billing_accounts_list, billing_error = _section_or_default(
        billing_accounts_list_future, []
    )
    shared_workspaces, shared_error = _section_or_default(
        shared_workspaces_list_feature, []
    )
    if workspaces_error or billing_error or shared_error:
        # The polling JS only swaps the cards when the refresh is ok, so a 503
        # keeps the last good state on screen instead of blanking a section.
        error = workspaces_error or billing_error or shared_error
        return HttpResponse(str(error), status=503)
    running_workflows = services.get_running_workflows(request.user)
    billing_account_id_to_name_map = {
        acc["id"]: acc["name"] for acc in billing_accounts_list
    }
    should_display_google_link = (
        CloudIdentity.objects.get(user=request.user).user_groups.count() > 0
    )

    context = {
        "shared_workspaces": shared_workspaces,
        "workspaces_with_workbenches": workspaces,
        "billing_accounts_list": billing_accounts_list,
        "workflows": running_workflows,
        "websocket_url": settings.CLOUD_RESEARCH_ENVIRONMENTS_API_URL,
        "billing_account_id_to_name_map": billing_account_id_to_name_map,
        "should_display_google_link": should_display_google_link,
        "environment_poll_interval_ms": getattr(
            settings, "RESEARCH_ENVIRONMENTS_POLL_INTERVAL_MS", 30000
        ),
    }

    execution_resource_name = request.GET.get("execution_resource_name")
    if execution_resource_name:
        try:
            # Only an execution the portal started for this user is read.
            ownership.execution(request, execution_resource_name)
        except ownership.TargetNotFound:
            execution_resource_name = None
    if execution_resource_name:
        workflow = services.get_execution(execution_resource_name, user=request.user)
        success = workflow.status == WorkflowStatus.SUCCESS
        workflow_state_context = {
            "recent_workflow": workflow,
            "recent_workflow_failed": workflow.status == WorkflowStatus.FAILURE,
            "recent_workflow_succeeded": success,
            "workflow_finished_message": workflow.error_information,
        }

        # remove workspace from active workspaces if it was just deleted successfully
        if success and workflow.type == WorkflowType.WORKSPACE_DELETION:
            context["workspaces_with_workbenches"] = [
                workspace
                for workspace in context["workspaces_with_workbenches"]
                if workspace.gcp_project_id != workflow.workspace_id
            ]

        if success and workflow.type == WorkflowType.SHARED_WORKSPACE_DELETION:
            context["shared_workspaces"] = [
                workspace
                for workspace in context["shared_workspaces"]
                if workspace.gcp_project_id != workflow.workspace_id
            ]

        context = {**context, **workflow_state_context}

    return render(
        request,
        "environment/_environment_tabs.html",
        context,
    )


@require_http_methods(["GET", "POST"])
@try_except_context_decorator
@login_required
@cloud_identity_required
@billing_account_required
def create_workspace(request):
    billing_accounts_list = services.get_billing_accounts_list(request.user)

    if request.method == "POST":
        form = CreateWorkspaceForm(
            request.POST, billing_accounts_list=billing_accounts_list
        )
        if form.is_valid():
            services.create_workspace(
                user=request.user,
                billing_account_id=form.cleaned_data["billing_account_id"],
            )
            return redirect("research_environments")
    else:
        form = CreateWorkspaceForm(billing_accounts_list=billing_accounts_list)

    exceeded_quotas = services.exceeded_quotas(request.user)
    context = {
        "form": form,
        "exceeded_quotas": exceeded_quotas,
    }
    return render(request, "environment/create_workspace.html", context)


@require_http_methods(["GET", "POST"])
@try_except_context_decorator
@login_required
@cloud_identity_required
@billing_account_required
def create_shared_workspace(request):
    billing_accounts_list = services.get_billing_accounts_list(request.user)

    if request.method == "POST":
        form = CreateSharedWorkspaceForm(
            request.POST, billing_accounts_list=billing_accounts_list
        )
        if form.is_valid():
            services.create_shared_workspace(
                user=request.user,
                billing_account_id=form.cleaned_data["billing_account_id"],
            )
            return redirect("research_environments")
    else:
        form = CreateSharedWorkspaceForm(billing_accounts_list=billing_accounts_list)

    context = {
        "form": form,
    }
    return render(request, "environment/create_shared_workspace.html", context)


@require_http_methods(["GET", "POST"])
@login_required
@cloud_identity_required
def create_research_environment(request, workspace_id):
    with concurrent.futures.ThreadPoolExecutor() as executor:
        workspaces_list_future = executor.submit(ownership.workspaces, request)
        shared_workspaces_list_feature = executor.submit(
            ownership.shared_workspaces, request
        )
    workspaces_list, workspaces_error = _section_or_default(workspaces_list_future, [])
    shared_workspaces, shared_error = _section_or_default(
        shared_workspaces_list_feature, []
    )
    if workspaces_error or shared_error:
        # Creation requires both the owned workspaces and the shared bucket choices.
        messages.error(request, ownership.LISTS_UNAVAILABLE_MESSAGE)
        return redirect("research_environments")

    shared_buckets = services.get_shared_buckets(shared_workspaces)

    available_workspaces = list(
        workspace
        for workspace in workspaces_list
        if workspace.status == WorkspaceStatus.CREATED
    )
    if not available_workspaces:
        messages.info(
            request,
            "You have to have at least one workspace in order to create a research environment. You can create one using the form below.",
        )
        return redirect("create_workspace")
    # Workbenches are created only in a workspace the user owns.
    selected_workspace = ownership.workspace(
        request, workspace_id, role=ownership.OWNER, created=True
    )
    projects = services.get_available_projects(request.user)
    (
        active_projects,
        drafts_awaiting_upload_agreement,
    ) = services.get_selectable_active_projects(request.user)

    if request.method == "POST":
        form = CreateResearchEnvironmentForm(
            request.POST,
            selected_workspace=selected_workspace,
            projects_list=projects,
            buckets_list=shared_buckets,
            active_projects_list=active_projects,
        )
        if form.is_valid():
            selected_workbench = form.cleaned_data["machine_type"]
            workbench_cpu_usage = selected_workbench.cpu
            new_cpu_usage = (
                services.cpu_usage(available_workspaces) + workbench_cpu_usage
            )
            if new_cpu_usage <= constants.MAX_CPU_USAGE:
                try:
                    project = services.resolve_selectable_project(
                        form.cleaned_data["project_id"]
                    )
                    services.check_collaborators_project_access(
                        form.cleaned_data.get("users_list", []),
                        form.cleaned_data["project_id"],
                    )
                    services.create_research_environment(
                        user=request.user,
                        project=project,
                        workspace_project_id=selected_workspace.gcp_project_id,
                        machine_type=form.cleaned_data["machine_type"],
                        workbench_type=form.cleaned_data["environment_type"],
                        disk_size=form.cleaned_data.get("disk_size"),
                        gpu_accelerator_type=form.cleaned_data.get("gpu_accelerator"),
                        sharing_bucket_identifiers=form.cleaned_data.get(
                            "shared_bucket"
                        ),
                        collaborators=form.cleaned_data.get("users_list", []),
                        region=form.cleaned_data["region"],
                    )
                    messages.info(
                        request,
                        "Workbench creation has been started - it takes between 3 and 10 minutes based on the selected configuration.",
                    )
                    return redirect("research_environments")
                except EnvironmentCreationFailed as e:
                    messages.error(request, services.api_refusal_message(e))
                except services.PublishedProjectAccessFailed as e:
                    messages.error(request, str(e))
            else:
                messages.error(
                    request,
                    f"Quota exceeded - the specified configuration would use {new_cpu_usage} out of {constants.MAX_CPU_USAGE} CPUs",
                )
    else:
        form = CreateResearchEnvironmentForm(
            selected_workspace=selected_workspace,
            projects_list=projects,
            buckets_list=shared_buckets,
            active_projects_list=active_projects,
        )

    instance_projected_costs = {
        region: [
            ProjectedWorkbenchCost(instance.id, instance.price)
            for instance in VMInstance.objects.filter(region__region=region.value)
        ]
        for region in Region
    }

    gpu_projected_costs = {
        region: [
            ProjectedWorkbenchCost(gpu.name, gpu.price)
            for gpu in GPUAccelerator.objects.filter(region__region=region.value)
        ]
        for region in Region
    }

    context = {
        "selected_workspace": selected_workspace,
        "form": form,
        "instance_projected_costs": instance_projected_costs,
        "gpu_projected_costs": gpu_projected_costs,
        "data_storage_projected_costs": constants.DATA_STORAGE_PROJECTED_COSTS,
        "drafts_awaiting_upload_agreement": [
            (project, services.draft_upload_agreement_url(project))
            for project in drafts_awaiting_upload_agreement
        ],
    }
    return render(request, "environment/create_research_environment.html", context)


@require_http_methods(["GET", "POST"])
@login_required
@cloud_identity_required
def create_shared_bucket(request, workspace_id):
    shared_workspaces_list = ownership.shared_workspaces(request)
    available_shared_workspaces = [
        workspace
        for workspace in shared_workspaces_list
        if workspace.status == WorkspaceStatus.CREATED
    ]
    if not available_shared_workspaces:
        messages.info(
            request,
            "You have to have at least one shared workspace in order to create a shared_bucket. You can create one using the form below.",
        )
        return redirect("create_workspace")
    # Buckets are created only in a sharing workspace the user owns.
    selected_shared_workspace = ownership.shared_workspace(
        request, workspace_id, role=ownership.OWNER, created=True
    )

    if request.method == "POST":
        form = CreateSharedBucketForm(
            request.POST, selected_shared_workspace=selected_shared_workspace
        )
        if form.is_valid():
            try:
                services.create_shared_bucket(
                    user=request.user,
                    region=form.cleaned_data["region"],
                    user_defined_bucket_name=form.cleaned_data[
                        "user_defined_bucket_name"
                    ],
                    workspace_project_id=selected_shared_workspace.gcp_project_id,
                )
                return redirect("research_environments")
            except (CreateSharedBucketFailed, ValueError, ConnectionError) as e:
                # Capture bucket creation failure and add as message
                messages.error(
                    request,
                    f"Failed to create shared bucket. Please contact {get_support_email()} for assistance. Error: {services.api_refusal_message(e)}",
                )
    else:
        form = CreateSharedBucketForm(
            selected_shared_workspace=selected_shared_workspace
        )

    context = {
        "selected_shared_workspace": selected_shared_workspace,
        "form": form,
    }
    return render(request, "environment/create_shared_bucket.html", context)


@require_http_methods(["GET", "POST"])
@login_required
@cloud_identity_required
@transaction.atomic
def manage_billing_account(request, billing_account_id):
    if not services.is_billing_account_owner(request.user, billing_account_id):
        raise Http404()

    owner = request.user
    billing_account_sharing_form = ShareBillingAccountForm()

    if request.method == "POST":
        form_action = request.POST["action"]
        if form_action == "share_account":
            billing_account_sharing_form = ShareBillingAccountForm(request.POST)
            if billing_account_sharing_form.is_valid():
                services.invite_user_to_shared_billing_account(
                    request=request,
                    owner=owner,
                    user_email=billing_account_sharing_form.cleaned_data["user_email"],
                    billing_account_id=billing_account_id,
                )
                return redirect(request.path)
        elif form_action == "revoke_access":
            share_id = request.POST.get("share_id")
            if not services.is_owned_billing_account_share(
                owner, billing_account_id, share_id
            ):
                raise Http404()
            try:
                services.revoke_billing_account_access(share_id)
            except AccessRevocationFailed as error:
                messages.error(request, str(error))
            return redirect(request.path)

    billing_account_shares = services.get_owned_shares_of_billing_account(
        owner=owner, billing_account_id=billing_account_id
    )
    pending_shares = [
        share for share in billing_account_shares if not share.is_consumed
    ]
    consumed_shares = [share for share in billing_account_shares if share.is_consumed]

    context = {
        "billing_account_sharing_form": billing_account_sharing_form,
        "billing_account_id": billing_account_id,
        "pending_shares": pending_shares,
        "consumed_shares": consumed_shares,
    }

    return render(request, "environment/manage_billing_account.html", context)


@require_http_methods(["GET", "POST"])
@login_required
def confirm_billing_account_sharing(request):
    if request.method == "POST":
        try:
            services.consume_billing_account_sharing_token(
                user=request.user, token=request.POST.get("token")
            )
        except InvitationNotAvailable:
            messages.error(request, services.INVITATION_NOT_AVAILABLE_MESSAGE)
            return redirect("research_environments")
        except InvitedUserIsAccountOwner:
            messages.error(request, "You own this billing account.")
            return redirect("research_environments")
        messages.info(
            request,
            "You accepted the billing invitation! The account will be accessible in a few moments.",
        )
        return redirect("research_environments")

    token = request.GET.get("token")
    if not token:
        messages.error(request, "The invitation is either invalid or expired.")
        return redirect("research_environments")

    try:
        invite = services.get_sharing_invitation(
            BillingAccountSharingInvite, request.user, token
        )
    except InvitationNotAvailable:
        invite = None
    context = {
        "token": token,
        "invitation_owner": invite.owner if invite else None,
        "is_owner": invite is not None and request.user == invite.owner,
        "not_available_message": services.INVITATION_NOT_AVAILABLE_MESSAGE,
    }
    return render(request, "environment/manage_shared_billing_invitation.html", context)


@require_http_methods(["GET", "POST"])
@login_required
@cloud_identity_required
@transaction.atomic
def manage_shared_bucket(request, shared_workspace_name, shared_bucket_name):
    # The user's own bucket, listed under the sharing workspace in the URL.
    ownership.shared_bucket(
        request, shared_workspace_name, shared_bucket_name, owner=True
    )

    bucket_content = services.get_shared_bucket_content(
        shared_bucket_name, request.user
    )

    owner = request.user
    bucket_sharing_form = BucketSharingForm(
        invitation_owner=owner, shared_bucket_name=shared_bucket_name
    )

    if request.method == "POST":
        form_action = request.POST["action"]
        if form_action == "share_account":
            bucket_sharing_form = BucketSharingForm(
                request.POST,
                invitation_owner=owner,
                shared_bucket_name=shared_bucket_name,
            )
            if bucket_sharing_form.is_valid():
                services.invite_user_to_shared_bucket(
                    request=request,
                    owner=owner,
                    user_email=bucket_sharing_form.cleaned_data["user_email"],
                    shared_bucket_name=shared_bucket_name,
                    shared_workspace_name=shared_workspace_name,
                    permissions=bucket_sharing_form.cleaned_data["user_permissions"],
                )
                return redirect(request.path)
        elif form_action == "revoke_access":
            share_id = request.POST.get("share_id")
            if not services.is_owned_bucket_share(owner, shared_bucket_name, share_id):
                raise Http404()
            try:
                services.revoke_shared_bucket_access(share_id)
            except AccessRevocationFailed as error:
                messages.error(request, str(error))
            return redirect(request.path)

    bucket_shares = services.get_owned_shares_of_bucket(
        owner=owner, shared_bucket_name=shared_bucket_name
    )
    pending_shares = [share for share in bucket_shares if not share.is_consumed]
    consumed_shares = [share for share in bucket_shares if share.is_consumed]

    context = {
        "bucket_sharing_form": bucket_sharing_form,
        "shared_bucket_name": shared_bucket_name,
        "shared_workspace_name": shared_workspace_name,
        "pending_shares": pending_shares,
        "consumed_shares": consumed_shares,
        "bucket_content": bucket_content,
        "can_write": True,
        **services.export_help_context(),
    }

    export_requests.notify_decisions_if_enabled(request.user)
    return render(request, "environment/manage_shared_bucket.html", context)


@require_http_methods(["GET"])
@login_required
@cloud_identity_required
@transaction.atomic
def manage_shared_bucket_files(request, shared_workspace_name, shared_bucket_name):
    # The bucket as listed under the sharing workspace in the URL.
    shared_workspaces_list = ownership.shared_workspaces(request)
    bucket = ownership.shared_bucket(
        request, shared_workspace_name, shared_bucket_name, owner=False
    )
    if bucket.is_owner:
        return redirect(
            "manage_shared_bucket",
            shared_workspace_name=shared_workspace_name,
            shared_bucket_name=shared_bucket_name,
        )
    # Every sharee may list and download; only read-write sharees may change
    # the bucket's contents.
    can_write = bucket.is_admin is True

    bucket_content = services.get_shared_bucket_content(
        shared_bucket_name, request.user
    )

    # Check if the workspace has service errors
    workspace = next(
        (
            ws
            for ws in shared_workspaces_list
            if ws.gcp_project_id == shared_workspace_name
        ),
        None,
    )
    workspace_has_errors = (
        workspace and not workspace.is_accessible if workspace else False
    )

    context = {
        "shared_bucket_name": shared_bucket_name,
        "shared_workspace_name": shared_workspace_name,
        "bucket_content": bucket_content,
        "workspace_has_errors": workspace_has_errors,
        "can_write": can_write,
        **services.export_help_context(),
    }

    export_requests.notify_decisions_if_enabled(request.user)
    return render(request, "environment/manage_shared_bucket_files.html", context)


@require_http_methods(["GET", "POST"])
@login_required
def confirm_bucket_sharing(request):
    if request.method == "POST":
        try:
            services.consume_bucket_sharing_token(
                user=request.user, token=request.POST.get("token")
            )
        except InvitationNotAvailable:
            messages.error(request, services.INVITATION_NOT_AVAILABLE_MESSAGE)
            return redirect("research_environments")
        except InvitedUserIsAccountOwner:
            messages.error(request, "You own this shared bucket.")
            return redirect("research_environments")
        messages.info(
            request,
            "You accepted the shared bucket invitation! The bucket will be accessible in a few moments.",
        )
        return redirect("research_environments")

    token = request.GET.get("token")
    if not token:
        messages.error(request, "The invitation is either invalid or expired.")
        return redirect("research_environments")

    try:
        invite = services.get_sharing_invitation(
            BucketSharingInvite, request.user, token
        )
    except InvitationNotAvailable:
        invite = None
    context = {
        "token": token,
        "invitation_owner": invite.owner if invite else None,
        "is_owner": invite is not None and request.user == invite.owner,
        "not_available_message": services.INVITATION_NOT_AVAILABLE_MESSAGE,
    }
    return render(request, "environment/manage_shared_bucket_invitation.html", context)


@require_POST
@login_required
@cloud_identity_required
@ownership.json_target_errors
def leave_shared_environment(request):
    data = ownership.json_body(request)
    # Only a collaborator leaves: the workbench is listed for the user in a
    # workspace they do not own.
    workbench = ownership.workbench(
        request,
        data.get("gcp_project_id"),
        service_account_name=data.get("service_account_name"),
        role=ownership.COLLABORATOR,
    )
    services.remove_workbench_collaborator(
        workspace_project_id=workbench.workspace_name,
        service_account_name=workbench.service_account_name,
        collaborator_email=request.user.cloud_identity.email,
        user=request.user,
    )
    return JsonResponse({})


@require_PATCH
@login_required
@cloud_identity_required
@ownership.json_target_errors
def stop_running_environment(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_name")
    )
    services.stop_running_environment(
        workbench_type=workbench.type.value,
        workbench_resource_id=workbench.gcp_identifier,
        user=request.user,
        workspace_project_id=workbench.workspace_name,
    )
    return JsonResponse({})


@require_PATCH
@login_required
@cloud_identity_required
@ownership.json_target_errors
def start_stopped_environment(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_name")
    )
    services.start_stopped_environment(
        user=request.user,
        workbench_type=workbench.type.value,
        workbench_resource_id=workbench.gcp_identifier,
        workspace_project_id=workbench.workspace_name,
        dataset_identifier=workbench.dataset_identifier,
    )
    return JsonResponse({})


@require_PATCH
@login_required
@cloud_identity_required
@ownership.json_target_errors
def change_environment_machine_type(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_name")
    )
    services.change_environment_machine_type(
        user=request.user,
        workspace_project_id=workbench.workspace_name,
        machine_type=data.get("machine_type"),
        workbench_type=workbench.type.value,
        workbench_resource_id=workbench.gcp_identifier,
    )
    return JsonResponse({})


@require_DELETE
@login_required
@cloud_identity_required
@ownership.json_target_errors
def delete_environment(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_name")
    )
    services.delete_environment(
        user=request.user,
        workspace_project_id=workbench.workspace_name,
        workbench_type=workbench.type.value,
        workbench_resource_id=workbench.gcp_identifier,
    )
    return JsonResponse({})


@require_PATCH
@login_required
@cloud_identity_required
@ownership.json_target_errors
def renew_environment_certificate(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_name")
    )
    services.renew_environment_certificate(
        user=request.user,
        workspace_project_id=workbench.workspace_name,
        workbench_resource_id=workbench.gcp_identifier,
    )
    return JsonResponse({})


@login_required
@cloud_identity_required
def manage_collaborative_environment(
    request,
    workspace_project_id,
    environment_name,
    workbench_owner_username,
    service_account_name,
    project_id,
):
    # The workbench comes from the user's own workspace list, never from the
    # owner name or dataset in the URL.
    try:
        workbench = ownership.workbench(
            request,
            workspace_project_id,
            service_account_name=service_account_name,
            role=ownership.OWNER,
        )
    except (ownership.TargetNotFound, ownership.OwnershipListsUnavailable):
        messages.error(
            request,
            f"Failed to access {environment_name} management panel",
        )
        return redirect("research_environments")
    workspace_project_id = workbench.workspace_name
    service_account_name = workbench.service_account_name

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add_collaborator":
            collaborator_email = request.POST.get("collaborator_email")
            if collaborator_email:
                try:
                    if workbench.project is None:
                        raise services.PublishedProjectAccessFailed(
                            "Collaborators cannot be added to this workbench."
                        )
                    services.check_collaborator_project_access(
                        collaborator_email, str(workbench.project.id)
                    )
                    services.add_workbench_collaborator(
                        workspace_project_id=workspace_project_id,
                        service_account_name=service_account_name,
                        collaborator_email=collaborator_email,
                        user=request.user,
                    )
                    return redirect(request.path)
                except services.PublishedProjectAccessFailed as e:
                    messages.error(request, str(e))

        elif action == "remove_collaborator":
            collaborator_email = request.POST.get("collaborator_email")
            if collaborator_email:
                services.remove_workbench_collaborator(
                    workspace_project_id=workspace_project_id,
                    service_account_name=service_account_name,
                    collaborator_email=collaborator_email,
                    user=request.user,
                )
                return redirect(request.path)

        elif action == "mark_notification_viewed":
            notification_id = request.POST.get("notification_id")
            if notification_id:
                try:
                    is_own = services.is_workbench_notification(
                        workspace_project_id,
                        service_account_name,
                        notification_id,
                        user=request.user,
                    )
                except WorkbenchCollaborationUnavailable as error:
                    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                        return JsonResponse(
                            {"success": False, "error": str(error)}, status=503
                        )
                    messages.error(request, str(error))
                    return redirect(request.path)
                if not is_own:
                    raise Http404()
                success = services.mark_notification_as_viewed(
                    notification_id, user=request.user
                )
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return JsonResponse({"success": success})
                return redirect(request.path)

        elif action == "clear_all_notifications":
            success = services.clear_all_notifications(
                workspace_project_id=workspace_project_id,
                service_account_name=service_account_name,
                user=request.user,
            )
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"success": success})
            return redirect(request.path)

    collaborators, collaborators_error = [], None
    try:
        collaborators = services.get_workbench_collaborators(
            workspace_project_id=workspace_project_id,
            service_account_name=service_account_name,
            user=request.user,
        )
    except WorkbenchCollaborationUnavailable as error:
        collaborators_error = str(error)

    notifications, notifications_error = [], None
    try:
        notifications = services.get_workbench_notifications(
            workspace_project_id=workspace_project_id,
            service_account_name=service_account_name,
            user=request.user,
        )
    except WorkbenchCollaborationUnavailable as error:
        notifications_error = str(error)

    context = {
        "collaborators_error": collaborators_error,
        "notifications_error": notifications_error,
        "workspace_project_id": workspace_project_id,
        "environment_name": workbench.gcp_identifier,
        "collaborators": collaborators,
        "notifications": notifications,
        "workbench_owner_username": workbench.workbench_owner_username,
    }

    return render(request, "environment/manage_collaborative_environment.html", context)


@require_DELETE
@login_required
@cloud_identity_required
@ownership.json_target_errors
def delete_workspace(request):
    data = ownership.json_body(request)
    workspace = ownership.workspace(request, data.get("gcp_project_id"))
    services.delete_workspace(
        user=request.user,
        gcp_project_id=workspace.gcp_project_id,
        billing_account_id=workspace.gcp_billing_id,
    )
    return JsonResponse({})


@require_DELETE
@login_required
@cloud_identity_required
@ownership.json_target_errors
def delete_shared_workspace(request):
    data = ownership.json_body(request)
    shared_workspace = ownership.shared_workspace(request, data.get("gcp_project_id"))
    services.delete_shared_workspace(
        user=request.user,
        gcp_project_id=shared_workspace.gcp_project_id,
        billing_account_id=shared_workspace.gcp_billing_id,
    )
    return JsonResponse({})


@require_DELETE
@login_required
@cloud_identity_required
@ownership.json_target_errors
def delete_shared_bucket(request):
    data = json.loads(request.body)
    bucket_name = data.get("bucket_name")
    shared_workspaces_list = services.get_shared_workspaces_list(request.user)
    if not services.is_shared_bucket_owner(shared_workspaces_list, bucket_name):
        raise Http404()
    services.delete_shared_bucket(bucket_name=bucket_name, user=request.user)
    return JsonResponse({})


@require_GET
@login_required
@cloud_identity_required
@ownership.json_target_errors
def check_execution_status(request):
    workflow = ownership.execution(request, request.GET.get("execution_resource_name"))
    execution = services.get_execution(
        execution_resource_name=workflow.execution_resource_name, user=request.user
    )
    finished = execution.status != WorkflowStatus.IN_PROGRESS
    if finished:
        services.mark_workflow_as_finished(
            execution_resource_name=workflow.execution_resource_name,
        )
    return JsonResponse({"finished": finished})


@require_POST
@login_required
@cloud_identity_required
def generate_signed_url(request, bucket_name):
    filename = request.POST.get("filename")
    try:
        size = int(request.POST.get("size"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid file size."}, status=400)
    if not filename:
        return JsonResponse({"error": "Missing file name."}, status=400)
    if size <= 0:
        return JsonResponse({"error": services.EMPTY_FILE_MESSAGE}, status=400)

    try:
        signed_url = services.generate_signed_url(
            bucket_name=bucket_name,
            size=size,
            filename=filename,
            user=request.user,
        )
    except GenerateSignedUrlFailed as error:
        message, status = services.upload_link_refusal(error)
        return JsonResponse({"error": message}, status=status)

    return JsonResponse({"signed_url": signed_url})


@login_required
@cloud_identity_required
def get_shared_bucket_content(request, bucket_name):
    subdir = services.parse_bucket_folder(request.GET.get("subdir"))
    if subdir is None:
        return HttpResponse("Invalid folder.", status=400)
    bucket_content = services.get_shared_bucket_content(
        bucket_name=bucket_name, subdir=subdir, user=request.user
    )
    parent_subbed_dir = re.subn("/[^/]*/$", "/", subdir or "")
    context = {
        "shared_bucket_name": bucket_name,
        "bucket_content": bucket_content,
        "current_dir_path": subdir,
        "parent_dir": parent_subbed_dir[0] if parent_subbed_dir[1] else "",
        "can_write": services.can_write_shared_bucket(bucket_name, request.user),
        **services.export_help_context(),
    }
    return render(request, "environment/shared_bucket_files.html", context=context)


@require_POST
@login_required
@cloud_identity_required
def export_shared_bucket_file(request, bucket_name):
    """Ask the API for a download link to one file, like the upload link above."""
    full_path, generation = services.parse_export_request(
        request.POST.get("full_path"), request.POST.get("generation")
    )
    if full_path is None:
        return JsonResponse(
            {
                "error": "not_found",
                "message": services.export_refusal_message("not_found"),
                "export_id": None,
            },
            status=400,
        )
    result = services.request_shared_bucket_export(
        bucket_name=bucket_name,
        full_path=full_path,
        user=request.user,
        generation=generation,
    )
    payload, status = services.export_result_payload(result)
    return JsonResponse(payload, status=status)


@require_POST
@login_required
@cloud_identity_required
def create_shared_bucket_directory(request, bucket_name):
    data = ownership.json_body(request)
    parent_path = services.parse_bucket_folder(data.get("parent_path"))
    if parent_path is None:
        return JsonResponse({"error": "Invalid folder."}, status=400)
    if not isinstance(data.get("directory_name"), str) or not data["directory_name"]:
        return JsonResponse({"error": "Missing folder name."}, status=400)
    services.create_shared_bucket_directory(
        bucket_name=bucket_name,
        parent_path=parent_path,
        directory_name=data["directory_name"],
        user=request.user,
    )
    return JsonResponse({})


@require_DELETE
@login_required
@cloud_identity_required
def delete_shared_bucket_content(request, bucket_name):
    data = json.loads(request.body)
    services.delete_shared_bucket_content(
        bucket_name=bucket_name, full_path=data["full_path"], user=request.user
    )
    return JsonResponse({})


@require_http_methods(["GET"])
@login_required
@cloud_identity_required
def get_quotas(request, workspace_project_id):
    # The workspace list links quotas only for workspaces the user owns.
    workspace_project_id = ownership.workspace(
        request, workspace_project_id, role=ownership.OWNER
    ).gcp_project_id
    quotas_data_list = services.list_quotas_data(
        workspace_project_id, user=request.user
    )
    context = {"quotas": quotas_data_list, "workspace_project_id": workspace_project_id}

    return render(request, "environment/quotas_list.html", context, status=200)


@login_required
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def add_user_to_cloud_group(request, user_id):
    user = User.objects.get(id=user_id)
    cloud_group_list = list(CloudGroup.objects.all())
    form = AddUserToCloudGroupForm(user=user, cloud_group_list=cloud_group_list)

    if request.method == "POST":
        form = AddUserToCloudGroupForm(
            request.POST, user=user, cloud_group_list=cloud_group_list
        )
        if form.is_valid():
            services.add_user_to_cloud_group(user, form.cleaned_data["cloud_group"])
            return redirect("cloud_groups")
    context = {"form": form, "user_id": user_id}
    return render(
        request, "environment/admin/add_user_to_cloud_groups.html", context=context
    )


@login_required
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def remove_user_from_cloud_group(request, user_id):
    user = User.objects.get(id=user_id)
    form = RemoveUserFromCloudGroupForm(user=user)

    if request.method == "POST":
        form = RemoveUserFromCloudGroupForm(request.POST, user=user)
        if form.is_valid():
            services.remove_user_from_cloud_group(
                user, form.cleaned_data["cloud_group"]
            )
            return redirect("cloud_groups")
    context = {"form": form, "user_id": user_id}
    return render(
        request, "environment/admin/remove_user_from_cloud_groups.html", context=context
    )


@login_required
@try_except_context_decorator
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def create_cloud_group(request):
    form = AddCloudGroupForm()

    if request.method == "POST":
        form = AddCloudGroupForm(request.POST)
        if form.is_valid():
            services.create_cloud_group(
                form.cleaned_data["name"], form.cleaned_data["description"]
            )
            return redirect("cloud_groups")

    context = {"form": form}
    return render(
        request, "environment/admin/create_cloud_user_group.html", context=context
    )


@login_required
@try_except_context_decorator
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def delete_cloud_group(request):
    data = json.loads(request.body)
    services.delete_cloud_group(group_name=data["group_name"])
    return JsonResponse({})


@login_required
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def cloud_groups(request):
    q = request.GET.get("q")
    cloud_identity_list = (
        CloudIdentity.objects.filter(user__username__icontains=q)
        if q
        else CloudIdentity.objects.all()
    )

    context = {"cloud_identity_list": cloud_identity_list}
    return render(
        request, "environment/admin/cloud_user_group_panel.html", context=context
    )


@login_required
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def cloud_groups_management(request):
    q = request.GET.get("q")
    cloud_group_list = (
        CloudGroup.objects.prefetch_related("cloudidentity_set__user").filter(
            name__icontains=q
        )
        if q
        else CloudGroup.objects.prefetch_related("cloudidentity_set__user").all()
    )
    groups_with_roles = services.match_groups_with_roles(cloud_group_list)

    context = {"cloud_group_roles_dict": groups_with_roles}
    return render(
        request,
        "environment/admin/cloud_user_group_management_panel.html",
        context=context,
    )


@login_required
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def cloud_groups_management_partial(request):
    q = request.GET.get("q")
    cloud_group_list = (
        CloudGroup.objects.prefetch_related("cloudidentity_set__user").filter(
            name__icontains=q
        )
        if q
        else CloudGroup.objects.prefetch_related("cloudidentity_set__user").all()
    )
    groups_with_roles = services.match_groups_with_roles(cloud_group_list)

    context = {"cloud_group_roles_dict": groups_with_roles}
    return render(
        request,
        "environment/admin/cloud_user_group_management_table.html",
        context=context,
    )


@login_required
@try_except_context_decorator
@cloud_identity_required
@console_permission_required("user.can_view_admin_console")
def add_roles_to_cloud_group(request, cloud_group_id):
    cloud_group = CloudGroup.objects.get(id=cloud_group_id)

    with concurrent.futures.ThreadPoolExecutor() as executor:
        cloud_list_future = executor.submit(services.list_cloud_group_roles)
        available_roles_list_future = executor.submit(
            services.get_cloud_group_iam_roles, cloud_group.name
        )

    cloud_roles = cloud_list_future.result()
    owned_cloud_roles = available_roles_list_future.result()
    available_roles = [
        role for role in cloud_roles if role.full_name not in owned_cloud_roles
    ]

    form = AddRolesToCloudGroupForm(
        cloud_group_name=cloud_group.name, available_roles=available_roles
    )

    if request.method == "POST":
        form = AddRolesToCloudGroupForm(
            request.POST,
            cloud_group_name=cloud_group.name,
            available_roles=available_roles,
        )
        if form.is_valid():
            services.add_roles_to_cloud_group(
                cloud_group.name, form.cleaned_data["roles_list"]
            )
            return redirect("cloud_groups_management")
    context = {"form": form, "cloud_group_id": cloud_group_id}
    return render(
        request, "environment/admin/add_roles_to_cloud_group.html", context=context
    )


@login_required
@cloud_identity_required
@try_except_context_decorator
@console_permission_required("user.can_view_admin_console")
def remove_roles_from_cloud_group(request, cloud_group_id):
    cloud_group = CloudGroup.objects.get(id=cloud_group_id)

    available_roles = services.get_cloud_group_iam_roles(cloud_group.name)

    form = RemoveRolesFromCloudGroupForm(
        cloud_group_name=cloud_group.name, available_roles=available_roles
    )

    if request.method == "POST":
        form = RemoveRolesFromCloudGroupForm(
            request.POST,
            cloud_group_name=cloud_group.name,
            available_roles=available_roles,
        )
        if form.is_valid():
            services.remove_roles_from_cloud_group(
                cloud_group.name, form.cleaned_data["roles_list"]
            )
            return redirect("cloud_groups_management")
    context = {"form": form, "cloud_group_id": cloud_group_id}
    return render(
        request, "environment/admin/remove_roles_from_cloud_group.html", context=context
    )


@login_required
@cloud_identity_required
@try_except_context_decorator
@console_permission_required("user.can_view_admin_console")
def get_datasets_monitoring_data(request):
    monitoring_data = services.get_datasets_monitoring_data()
    context = {"monitoring_data": monitoring_data}
    return render(
        request, "environment/admin/get_datasets_monitoring_data.html", context=context
    )


@login_required
@try_except_context_decorator
@cloud_identity_required
@billing_account_required
def update_workspace_billing_account(
    request, workspace_project_id, current_billing_account_id
):
    try:
        # A workspace the user owns, or a member's workspace without billing.
        billable = ownership.billable_workspace(request, workspace_project_id)
        workspace_project_id = billable.gcp_project_id
    except (ownership.TargetNotFound, ownership.OwnershipListsUnavailable):
        # Raised errors are rendered by try_except_context_decorator; redirect
        # with a message instead so the refusal is explicit.
        messages.error(
            request, "You cannot change the billing account of this workspace."
        )
        return redirect("research_environments")
    billing_accounts_list = services.get_billing_accounts_list(request.user)

    if request.method == "POST":
        form = UpdateWorkspaceBillingAccountForm(
            request.POST,
            workspace_project_id=workspace_project_id,
            billing_accounts_list=billing_accounts_list,
        )
        if form.is_valid():
            try:
                services.update_workspace_billing_account(
                    form.cleaned_data["workspace_project_id"],
                    form.cleaned_data["billing_account_id"],
                    user=ownership.billing_check_user(request, billable),
                )
            except UpdateWorkspaceBillingAccountFailed as error:
                messages.error(request, str(error))
                return redirect("research_environments")
            messages.success(
                request,
                f"Billing account updated for workspace {workspace_project_id}",
            )
            return redirect("research_environments")
    else:
        form = UpdateWorkspaceBillingAccountForm(
            workspace_project_id=workspace_project_id,
            billing_accounts_list=billing_accounts_list,
        )

    current_billing_account = None
    if current_billing_account_id and current_billing_account_id != "none":
        current_billing_account_matches = [
            acc
            for acc in billing_accounts_list
            if acc["id"] == current_billing_account_id
        ]
        current_billing_account = (
            current_billing_account_matches[0]
            if current_billing_account_matches
            else None
        )

    context = {
        "form": form,
        "workspace_project_id": workspace_project_id,
        "current_billing_account": current_billing_account,
    }
    return render(request, "environment/update_workspace_billing_account.html", context)


@require_GET
@login_required
@cloud_identity_required
def get_available_machine_types_and_gpus_partial(request):
    region = request.GET.get("region")
    machine_types = VMInstance.objects.filter(region__region=region)
    response = {
        "machine_types": [
            {"id": machine_type.id, "name": str(machine_type)}
            for machine_type in machine_types
        ],
        "gpu_accelerators_by_machine_type": {
            str(machine_type.id): [
                {"name": gpu_accelerator.name, "label": str(gpu_accelerator)}
                for gpu_accelerator in machine_type.gpu_accelerators.all()
            ]
            for machine_type in machine_types
        },
    }
    return JsonResponse(response)


@require_GET
@login_required
@cloud_identity_required
def get_available_gpu_accelerators_partial(request):
    vm_instance_id = request.GET.get("vm_instance")
    gpu_accelerators = VMInstance.objects.get(id=vm_instance_id).gpu_accelerators.all()
    context = {"gpu_accelerators": gpu_accelerators}
    return render(request, "environment/gpu_accelerator_partial.html", context=context)


@require_GET
@login_required
@cloud_identity_required
def validate_collaborator_project_access(request):
    collaborator_email = request.GET.get("collaborator_email")
    project_id = request.GET.get("project_id")

    try:
        services.check_collaborator_project_access(collaborator_email, project_id)
        return JsonResponse({"valid": True})
    except services.PublishedProjectAccessFailed as e:
        return JsonResponse({"valid": False, "error": str(e)})
