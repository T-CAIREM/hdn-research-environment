import concurrent
from collections import namedtuple

from environment.entities import WorkspaceStatus, WorkflowStatus
from environment.exceptions import (
    GenerateSignedUrlFailed,
    ChangeEnvironmentInstanceTypeFailed,
    GetAvailableEnvironmentsFailed,
    GetBillingAccountsListFailed,
    InvitationNotAvailable,
    InvitedUserIsAccountOwner,
    UpdateWorkspaceBillingAccountFailed,
    WorkbenchCollaborationUnavailable,
    AccessRevocationFailed,
)
from environment.models import VMInstance, GPUAccelerator, BucketSharingInvite
import json
import re

from environment.utilities import user_has_cloud_identity
import environment.constants as constants
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, HttpResponse, Http404
from django.views.decorators.http import require_GET, require_POST
from environment.forms import (
    CreateWorkspaceForm,
    CreateSharedWorkspaceForm,
    CreateResearchEnvironmentForm,
    CreateSharedBucketForm,
    BucketSharingForm,
    ShareBillingAccountForm,
    UpdateWorkspaceBillingAccountForm,
    CloudIdentityPasswordForm,
)
from django.apps import apps
import environment.ownership as ownership
import environment.services as services
import environment.serializers as serializers
from environment.decorators import (
    cloud_identity_required,
    require_DELETE,
    require_PATCH,
    billing_account_required,
    session_user_only,
)
from physionet.models import StaticPage, FrontPageButton

CloudIdentity = apps.get_model("environment", "CloudIdentity")

ProjectedWorkbenchCost = namedtuple("ProjectedWorkbenchCost", "resource cost")


@require_GET
@login_required
@cloud_identity_required
@session_user_only
def get_workspaces_list(request):
    user = request.user
    try:
        workspaces = services.get_workspaces_list(user)
    except GetAvailableEnvironmentsFailed as e:
        # Contain an API failure to this request instead of an HTML 500.
        return JsonResponse({"error": str(e)}, status=503)
    return JsonResponse(
        {"code": 200, "workspaces": serializers.serialize_workspaces(workspaces)}
    )


@require_GET
@login_required
@cloud_identity_required
@session_user_only
def get_shared_workspaces_list(request):
    user = request.user
    try:
        shared_workspaces = services.get_shared_workspaces_list(user)
    except GetAvailableEnvironmentsFailed as e:
        return JsonResponse({"error": str(e)}, status=503)
    return JsonResponse(
        {
            "code": 200,
            "shared_workspaces": serializers.serialize_shared_workspaces(
                shared_workspaces
            ),
        }
    )


@require_GET
@login_required
@cloud_identity_required
@session_user_only
def get_billing_accounts_list(request):
    user = request.user
    try:
        billing_accounts = services.get_billing_accounts_list(user)
    except GetBillingAccountsListFailed as e:
        return JsonResponse({"error": str(e)}, status=503)
    return JsonResponse({"code": 200, "billing_accounts": billing_accounts})


@require_GET
@login_required
@session_user_only
def get_user(request):
    return JsonResponse({"code": 200, "user": serializers.serialize_user(request.user)})


@require_POST
@login_required
@cloud_identity_required
@session_user_only
def create_workspace(request):
    data = json.loads(request.body)
    user = request.user
    exceeded = services.exceeded_quotas(user)
    if exceeded:
        return JsonResponse({"error": exceeded[0]}, status=400)
    billing_accounts_list = services.get_billing_accounts_list(user)
    form = CreateWorkspaceForm(data, billing_accounts_list=billing_accounts_list)
    if form.is_valid():
        services.create_workspace(
            user=request.user,
            billing_account_id=form.cleaned_data["billing_account_id"],
        )
        return HttpResponse(status=202)
    else:
        return HttpResponse(status=400)


@require_DELETE
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def delete_workspace(request):
    data = ownership.json_body(request)
    workspace = ownership.workspace(request, data.get("gcp_project_id"))
    services.delete_workspace(
        user=request.user,
        gcp_project_id=workspace.gcp_project_id,
        billing_account_id=workspace.gcp_billing_id,
    )
    return HttpResponse(status=202)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
def create_shared_workspace(request):
    data = json.loads(request.body)
    user = request.user
    billing_accounts_list = services.get_billing_accounts_list(user)
    form = CreateSharedWorkspaceForm(data, billing_accounts_list=billing_accounts_list)
    if form.is_valid():
        services.create_shared_workspace(
            user=request.user,
            billing_account_id=form.cleaned_data["billing_account_id"],
        )
        return HttpResponse(status=202)
    else:
        return HttpResponse(status=400)


@require_DELETE
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def delete_shared_workspace(request):
    data = ownership.json_body(request)
    shared_workspace = ownership.shared_workspace(request, data.get("gcp_project_id"))
    services.delete_shared_workspace(
        user=request.user,
        gcp_project_id=shared_workspace.gcp_project_id,
        billing_account_id=shared_workspace.gcp_billing_id,
    )
    return HttpResponse(status=202)


@require_GET
@session_user_only
def get_environment_resource_options(request):
    serialized_available_instances = serializers.serialize_vm_instances(
        VMInstance.objects.all()
    )
    instance_projected_costs = serializers.serialize_instance_projected_costs(
        VMInstance.objects.all(), constants.ProjectedWorkbenchCost
    )
    gpu_projected_costs = serializers.serialize_gpu_projected_costs(
        GPUAccelerator.objects.all(), constants.ProjectedWorkbenchCost
    )
    data_storage_projected_costs = {
        str(region.value): cost._asdict()
        for region, cost in constants.DATA_STORAGE_PROJECTED_COSTS.items()
    }

    return JsonResponse(
        {
            "instances": serialized_available_instances,
            "instance_projected_costs": instance_projected_costs,
            "gpu_projected_costs": gpu_projected_costs,
            "data_storage_projected_costs": data_storage_projected_costs,
        }
    )


@require_GET
@login_required
@session_user_only
def get_available_projects(request):
    user = request.user
    projects = services.get_available_projects(user)
    return JsonResponse({"projects": serializers.serialize_projects(projects)})


@require_POST
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def create_research_environment(request, workspace_project_id):
    data = ownership.json_body(request)
    user = request.user

    # Workbenches are created only in a workspace the user owns, and only with
    # shared buckets the user's own list holds, as on the HTML form.
    workspace = ownership.workspace(request, workspace_project_id, role=ownership.OWNER)
    if not workspace.status == WorkspaceStatus.CREATED:
        return HttpResponse("Workspace is not available", status=406)
    shared_bucket = services.get_shared_buckets(ownership.shared_workspaces(request))

    # Only a dataset the user is entitled to, as on the HTML creation form
    # (whose choices come from the same accessible_by query).
    project_pk = str(data.get("project_id", "")).rpartition(":")[2]
    project = (
        services.get_available_projects(user).filter(id=project_pk).first()
        if project_pk.isascii() and project_pk.isdigit()
        else None
    )
    if project is None:
        return JsonResponse(
            {"error": "You do not have access to the selected dataset."}, status=403
        )

    form = CreateResearchEnvironmentForm(
        {**data, "project_id": f"published:{project_pk}"},
        selected_workspace=workspace,
        projects_list=[project],
        buckets_list=shared_bucket,
    )

    if form.is_valid():
        machine_type = form.cleaned_data["machine_type"]
        running_cpu = sum(
            workbench.cpu
            for listed in ownership.workspaces(request)
            if hasattr(listed, "workbenches")
            for workbench in listed.workbenches
            if hasattr(workbench, "is_running") and workbench.is_running
        )
        if running_cpu + machine_type.cpu > constants.MAX_CPU_USAGE:
            return JsonResponse(
                {
                    "error": (
                        f"CPU limit exceeded. You are currently using {running_cpu} vCPUs "
                        f"out of the {constants.MAX_CPU_USAGE} vCPU limit. "
                        f"Starting this environment requires {machine_type.cpu + running_cpu - constants.MAX_CPU_USAGE} additional vCPUs."
                    )
                },
                status=400,
            )
        collaborators = form.cleaned_data.get("users_list", [])
        try:
            services.check_collaborators_project_access(
                collaborators, f"published:{project.id}"
            )
        except services.PublishedProjectAccessFailed as e:
            return JsonResponse({"error": str(e)}, status=400)
        services.create_research_environment(
            user=user,
            project=project,
            workspace_project_id=workspace.gcp_project_id,
            machine_type=machine_type,
            workbench_type=form.cleaned_data["environment_type"],
            disk_size=form.cleaned_data.get("disk_size"),
            gpu_accelerator_type=form.cleaned_data.get("gpu_accelerator"),
            sharing_bucket_identifiers=form.cleaned_data.get("shared_bucket"),
            collaborators=collaborators,
            region=form.cleaned_data.get("region"),
        )
        return HttpResponse(status=202)
    else:
        return HttpResponse(status=400)


@require_DELETE
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def delete_research_environment(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_id")
    )
    services.delete_environment(
        user=request.user,
        workspace_project_id=workbench.workspace_name,
        workbench_type=workbench.type.value,
        workbench_resource_id=workbench.gcp_identifier,
    )
    return HttpResponse(status=202)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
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
    return HttpResponse(status=200)


@require_PATCH
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def stop_running_environment(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_id")
    )
    services.stop_running_environment(
        workbench_type=workbench.type.value,
        workbench_resource_id=workbench.gcp_identifier,
        user=request.user,
        workspace_project_id=workbench.workspace_name,
    )
    return HttpResponse(status=200)


@require_PATCH
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def start_stopped_environment(request):
    data = ownership.json_body(request)
    target_workbench = ownership.workbench(
        request, data.get("gcp_project_id"), instance_name=data.get("instance_id")
    )
    running_cpu = sum(
        workbench.cpu
        for listed in ownership.workspaces(request)
        if hasattr(listed, "workbenches")
        for workbench in listed.workbenches
        if hasattr(workbench, "is_running") and workbench.is_running
    )
    if running_cpu + target_workbench.cpu > constants.MAX_CPU_USAGE:
        return JsonResponse(
            {
                "error": (
                    f"CPU limit exceeded. You are currently using {running_cpu} vCPUs "
                    f"out of the {constants.MAX_CPU_USAGE} vCPU limit. "
                    f"Starting this environment requires {target_workbench.cpu + running_cpu - constants.MAX_CPU_USAGE} additional vCPUs."
                )
            },
            status=400,
        )
    services.start_stopped_environment(
        user=request.user,
        workbench_type=target_workbench.type.value,
        workbench_resource_id=target_workbench.gcp_identifier,
        workspace_project_id=target_workbench.workspace_name,
        # The draft state gate reads the identifier the API reported.
        dataset_identifier=target_workbench.dataset_identifier,
    )
    return HttpResponse(status=200)


@require_PATCH
@login_required
@cloud_identity_required
@session_user_only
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
    return HttpResponse(status=202)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def create_shared_bucket(request, workspace_id):
    data = ownership.json_body(request)
    user = request.user
    # Buckets are created only in a sharing workspace the user owns.
    shared_workspace = ownership.shared_workspace(
        request, workspace_id, role=ownership.OWNER
    )

    if not shared_workspace.status == WorkspaceStatus.CREATED:
        return HttpResponse("Workspace is not available", status=406)

    form = CreateSharedBucketForm(data, selected_shared_workspace=shared_workspace)
    if form.is_valid():
        services.create_shared_bucket(
            user=user,
            region=form.cleaned_data["region"],
            user_defined_bucket_name=form.cleaned_data["user_defined_bucket_name"],
            workspace_project_id=shared_workspace.gcp_project_id,
        )
        return HttpResponse(status=202)
    else:
        return HttpResponse(status=400)


@require_DELETE
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def delete_shared_bucket(request):
    data = json.loads(request.body)
    bucket_name = data.get("bucket_name")
    shared_workspaces = services.get_shared_workspaces_list(request.user)
    if not services.is_shared_bucket_owner(shared_workspaces, bucket_name):
        raise Http404()
    services.delete_shared_bucket(bucket_name=bucket_name, user=request.user)
    return HttpResponse(status=200)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def share_bucket(request, shared_workspace_name, shared_bucket_name):
    data = ownership.json_body(request)
    user = request.user
    # The user's own bucket, listed under the sharing workspace in the URL.
    ownership.shared_bucket(
        request, shared_workspace_name, shared_bucket_name, owner=True
    )

    bucket_sharing_form = BucketSharingForm(
        data,
        invitation_owner=user,
        shared_bucket_name=shared_bucket_name,
    )
    if bucket_sharing_form.is_valid():
        services.invite_user_to_shared_bucket(
            request=request,
            owner=user,
            user_email=bucket_sharing_form.cleaned_data["user_email"],
            shared_bucket_name=shared_bucket_name,
            shared_workspace_name=shared_workspace_name,
            permissions=bucket_sharing_form.cleaned_data["user_permissions"],
        )
        return HttpResponse(status=200)
    else:
        return HttpResponse(status=400)


@require_GET
@login_required
@cloud_identity_required
@session_user_only
def get_bucket_shares(request, shared_bucket_name):
    user = request.user
    bucket_shares = services.get_owned_shares_of_bucket(
        owner=user, shared_bucket_name=shared_bucket_name
    )
    return JsonResponse(
        {
            "bucket_sharing_invites": serializers.serialize_bucket_sharing_invitations(
                bucket_shares
            )
        },
        status=200,
    )


@require_POST
@login_required
@cloud_identity_required
@session_user_only
def revoke_shared_bucket_access(request, shared_bucket_name):
    data = json.loads(request.body)
    user = request.user
    shared_workspaces = services.get_shared_workspaces_list(user)
    if not services.is_shared_bucket_owner(shared_workspaces, shared_bucket_name):
        raise Http404()
    if not services.is_owned_bucket_share(
        user, shared_bucket_name, data.get("share_id")
    ):
        raise Http404()
    try:
        services.revoke_shared_bucket_access(data["share_id"])
    except AccessRevocationFailed as error:
        return JsonResponse({"error": str(error)}, status=error.status_code)

    return HttpResponse(status=200)


@require_POST
@login_required
@session_user_only
def confirm_bucket_sharing(request):
    data = json.loads(request.body)
    user = request.user
    token = data.get("token")
    if not token:
        return JsonResponse({"error": "Missing invitation token"}, status=400)
    try:
        services.consume_bucket_sharing_token(user=user, token=token)
    except InvitationNotAvailable:
        return JsonResponse(
            {"error": services.INVITATION_NOT_AVAILABLE_MESSAGE}, status=404
        )
    except InvitedUserIsAccountOwner:
        return JsonResponse({"error": "You own this shared bucket."}, status=400)
    return HttpResponse(status=200)


@require_GET
@login_required
@session_user_only
def get_bucket_sharing_invitation(request):
    token = request.GET.get("token")
    if not token:
        return JsonResponse(
            {"error": "The invitation is either invalid or expired."}, status=400
        )

    try:
        invite = services.get_sharing_invitation(
            BucketSharingInvite, request.user, token
        )
    except InvitationNotAvailable:
        return JsonResponse(
            {"error": services.INVITATION_NOT_AVAILABLE_MESSAGE}, status=404
        )
    return JsonResponse(
        {
            "bucket_sharing_invite": serializers.serialize_bucket_sharing_invitations(
                [invite]
            )[0]
        },
        status=200,
    )


@require_POST
@login_required
@cloud_identity_required
@session_user_only
def share_billing_account(request, billing_account_id):
    data = json.loads(request.body)
    user = request.user
    if not services.is_billing_account_owner(user, billing_account_id):
        raise Http404()

    billing_account_sharing_form = ShareBillingAccountForm(data)
    if billing_account_sharing_form.is_valid():
        services.invite_user_to_shared_billing_account(
            request=request,
            owner=user,
            user_email=billing_account_sharing_form.cleaned_data["user_email"],
            billing_account_id=billing_account_id,
        )
        return HttpResponse(status=200)
    else:
        return HttpResponse(status=400)


@require_GET
@login_required
@cloud_identity_required
@session_user_only
def get_billing_shares(request, billing_account_id):
    user = request.user
    billing_shares = services.get_owned_shares_of_billing_account(
        owner=user, billing_account_id=billing_account_id
    )
    return JsonResponse(
        {
            "billing_sharing_invites": serializers.serialize_billing_sharing_invitations(
                billing_shares
            )
        },
        status=200,
    )


@require_POST
@login_required
@cloud_identity_required
@session_user_only
def revoke_billing_account_access(request, billing_account_id):
    data = json.loads(request.body)
    user = request.user
    if not services.is_billing_account_owner(user, billing_account_id):
        raise Http404()
    if not services.is_owned_billing_account_share(
        user, billing_account_id, data.get("share_id")
    ):
        raise Http404()
    try:
        services.revoke_billing_account_access(data["share_id"])
    except AccessRevocationFailed as error:
        return JsonResponse({"error": str(error)}, status=error.status_code)

    return HttpResponse(status=200)


@require_POST
@login_required
@session_user_only
def confirm_billing_account_sharing(request):
    data = json.loads(request.body)
    user = request.user
    token = data.get("token")
    if not token:
        return JsonResponse({"error": "Missing invitation token"}, status=400)
    try:
        services.consume_billing_account_sharing_token(user=user, token=token)
    except InvitationNotAvailable:
        return JsonResponse(
            {"error": services.INVITATION_NOT_AVAILABLE_MESSAGE}, status=404
        )
    except InvitedUserIsAccountOwner:
        return JsonResponse({"error": "You own this billing account."}, status=400)
    return HttpResponse(status=200)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
def generate_signed_url(request, bucket_name):
    try:
        data = json.loads(request.body)
        size = int(data.get("size"))
    except (AttributeError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid file size."}, status=400)
    filename = data.get("filename")
    if not isinstance(filename, str) or not filename:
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


@require_GET
@login_required
@cloud_identity_required
@session_user_only
def get_shared_bucket_content(request, bucket_name):
    subdir = services.parse_bucket_folder(request.GET.get("subdir"))
    if subdir is None:
        return JsonResponse({"error": "Invalid folder."}, status=400)
    user = request.user
    bucket_content = services.get_shared_bucket_content(
        bucket_name=bucket_name, subdir=subdir, user=user
    )
    parent_subbed_dir = re.subn("/[^/]*/$", "/", subdir or "")
    context = {
        "shared_bucket_name": bucket_name,
        "bucket_content": serializers.serialize_shared_bucket_objects(bucket_content),
        "current_dir_path": subdir,
        "parent_dir": parent_subbed_dir[0] if parent_subbed_dir[1] else "",
    }
    return JsonResponse(context)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
def export_shared_bucket_file(request, bucket_name):
    try:
        data = json.loads(request.body)
    except (TypeError, ValueError):
        data = None
    # A body that is not a JSON object names no file: answered as such below,
    # not with a server error.
    data = data if isinstance(data, dict) else {}
    full_path, generation = services.parse_export_request(
        data.get("full_path"), data.get("generation")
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
@session_user_only
def create_shared_bucket_directory(request, bucket_name):
    data = json.loads(request.body)
    user = request.user
    parent_path = services.parse_bucket_folder(data.get("parent_path"))
    if parent_path is None:
        return JsonResponse({"error": "Invalid folder."}, status=400)
    services.create_shared_bucket_directory(
        bucket_name=bucket_name,
        parent_path=parent_path,
        directory_name=data["directory_name"],
        user=user,
    )
    return HttpResponse(status=200)


@require_DELETE
@login_required
@cloud_identity_required
@session_user_only
def delete_shared_bucket_content(request, bucket_name):
    data = json.loads(request.body)
    user = request.user
    services.delete_shared_bucket_content(
        bucket_name=bucket_name, full_path=data["full_path"], user=user
    )
    return HttpResponse(status=200)


@require_POST
@login_required
@cloud_identity_required
@billing_account_required
@session_user_only
@ownership.json_target_errors
def update_workspace_billing_account(request):
    data = ownership.json_body(request)
    user = request.user
    # A workspace the user owns, or a member's workspace without billing.
    workspace = ownership.billable_workspace(request, data.get("workspace_project_id"))
    billing_accounts_list = services.get_billing_accounts_list(user)

    form = UpdateWorkspaceBillingAccountForm(
        data,
        workspace_project_id=workspace.gcp_project_id,
        billing_accounts_list=billing_accounts_list,
    )
    if not form.is_valid():
        return JsonResponse(
            {"error": "Choose one of your billing accounts."}, status=400
        )
    try:
        services.update_workspace_billing_account(
            form.cleaned_data["workspace_project_id"],
            form.cleaned_data["billing_account_id"],
            user=ownership.billing_check_user(request, workspace),
        )
    except UpdateWorkspaceBillingAccountFailed as error:
        return JsonResponse({"error": str(error)}, status=error.status_code)
    return HttpResponse(status=200)


@require_GET
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def get_quotas(request, workspace_project_id):
    workspace = ownership.workspace(request, workspace_project_id, role=ownership.OWNER)
    quotas_data_list = services.list_quotas_data(
        workspace.gcp_project_id, user=request.user
    )

    return JsonResponse({"quotas": serializers.serialize_quotas(quotas_data_list)})


@require_POST
@login_required
@session_user_only
def identity_provisioning(request):
    data = json.loads(request.body)
    user = request.user
    if user_has_cloud_identity(user):
        return HttpResponse(status=302)

    # TODO: Handle the case where the user was created successfully, but the response was lost.
    form = CloudIdentityPasswordForm(data)
    if form.is_valid():
        services.create_cloud_identity(
            request.user,
            form.cleaned_data.get("password"),
            form.cleaned_data.get("recovery_email"),
        )

    return HttpResponse(status=201)


@require_GET
@login_required
@session_user_only
def static_pages(request):
    pages = StaticPage.objects.all().order_by("nav_order")
    data = [serializers.serialize_static_page(page) for page in pages]
    return JsonResponse({"static_pages": data})


@require_GET
@login_required
@session_user_only
def front_page_buttons(request):
    buttons = FrontPageButton.objects.all()
    data = [serializers.serialize_front_page_button(btn) for btn in buttons]
    return JsonResponse({"front_page_buttons": data})


@require_GET
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def get_collaborative_environment(
    request, workspace_project_id, environment_name, service_account_name
):
    workbench = ownership.workbench(
        request, workspace_project_id, service_account_name=service_account_name
    )

    try:
        collaborators = services.get_workbench_collaborators(
            workspace_project_id=workbench.workspace_name,
            service_account_name=workbench.service_account_name,
            user=request.user,
        )
        notifications = services.get_workbench_notifications(
            workspace_project_id=workbench.workspace_name,
            service_account_name=workbench.service_account_name,
            user=request.user,
        )
    except WorkbenchCollaborationUnavailable as error:
        return JsonResponse({"error": str(error)}, status=503)

    return JsonResponse(
        {
            "workspace_project_id": workbench.workspace_name,
            "environment_name": workbench.gcp_identifier,
            "collaborators": collaborators,
            "notifications": serializers.serialize_notifications(notifications),
            "workbench_owner_username": workbench.workbench_owner_username,
        }
    )


@require_POST
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def add_collaborator(request, workspace_project_id, service_account_name):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, workspace_project_id, service_account_name=service_account_name
    )

    collaborator_email = data.get("collaborator_email")
    if not collaborator_email:
        return HttpResponse("Missing collaborator email", status=400)

    # The dataset is the workbench's own, as the API reports it, not a value
    # from the request.
    if workbench.project is None:
        return JsonResponse(
            {"error": "Collaborators cannot be added to this workbench."}, status=400
        )
    try:
        services.check_collaborator_project_access(
            collaborator_email, str(workbench.project.id)
        )
    except services.PublishedProjectAccessFailed as e:
        return JsonResponse({"error": str(e)}, status=400)

    services.add_workbench_collaborator(
        workspace_project_id=workbench.workspace_name,
        service_account_name=workbench.service_account_name,
        collaborator_email=collaborator_email,
        user=request.user,
    )
    return HttpResponse(status=200)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def remove_collaborator(request, workspace_project_id, service_account_name):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request, workspace_project_id, service_account_name=service_account_name
    )

    collaborator_email = data.get("collaborator_email")
    if not collaborator_email:
        return HttpResponse("Missing collaborator email", status=400)

    services.remove_workbench_collaborator(
        workspace_project_id=workbench.workspace_name,
        service_account_name=workbench.service_account_name,
        collaborator_email=collaborator_email,
        user=request.user,
    )
    return HttpResponse(status=200)


@require_POST
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def mark_notification_viewed(request):
    data = ownership.json_body(request)
    workbench = ownership.workbench(
        request,
        data.get("workspace_project_id"),
        service_account_name=data.get("service_account_name"),
    )

    notification_id = data.get("notification_id")
    if not notification_id:
        return HttpResponse("Missing notification ID", status=400)
    try:
        is_own = services.is_workbench_notification(
            workbench.workspace_name,
            workbench.service_account_name,
            notification_id,
            user=request.user,
        )
    except WorkbenchCollaborationUnavailable as error:
        return JsonResponse({"error": str(error)}, status=503)
    if not is_own:
        raise ownership.TargetNotFound()

    success = services.mark_notification_as_viewed(notification_id, user=request.user)
    return JsonResponse({"success": success})


@require_POST
@login_required
@cloud_identity_required
@session_user_only
@ownership.json_target_errors
def clear_all_notifications(request, workspace_project_id, service_account_name):
    workbench = ownership.workbench(
        request, workspace_project_id, service_account_name=service_account_name
    )

    success = services.clear_all_notifications(
        workspace_project_id=workbench.workspace_name,
        service_account_name=workbench.service_account_name,
        user=request.user,
    )
    return JsonResponse({"success": success})


@require_GET
@login_required
@session_user_only
def search_users_by_cloud_email(request):
    collaborator_email = request.GET.get("email", "")
    project_id = request.GET.get("project_id")
    collaborator_email = collaborator_email.strip().lower()
    if not collaborator_email:
        return JsonResponse({"results": []})

    emails = CloudIdentity.objects.filter(
        email__icontains=collaborator_email
    ).values_list("email", flat=True)[:5]
    results = []
    for email in emails:
        try:
            if services.check_collaborator_project_access(email, project_id):
                results.append(email)
        except Exception:
            continue

    return JsonResponse({"results": results})


@require_GET
@login_required
@cloud_identity_required
@session_user_only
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


@require_GET
@login_required
@cloud_identity_required
@session_user_only
def get_workflows(request):
    user = request.user
    running_workflows = services.get_running_workflows(user)
    data = list(running_workflows.values())
    return JsonResponse({"workflows": data})
