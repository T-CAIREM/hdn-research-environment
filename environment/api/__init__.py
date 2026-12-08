import uuid
from typing import Optional

from requests import Request

from environment.api.decorators import api_request


@api_request
def create_cloud_identity(
    gcp_user_id: str,
    given_name: str,
    family_name: str,
    password: str,
    recovery_email: str,
) -> Request:
    json = {
        "user_name": gcp_user_id,
        "password": password,
        "given_name": given_name,
        "family_name": family_name,
        "recovery_email": recovery_email,
    }
    return Request("POST", url="/identity/create", json=json)


@api_request
def list_billing_accounts(email: str) -> Request:
    return Request("GET", url=f"/billing/{email}")


@api_request
def share_billing_account(
    owner_email: str,
    user_email: str,
    billing_account_id: str,
) -> Request:
    json = {
        "owner_email": owner_email,
        "user_email": user_email,
        "billing_account_id": billing_account_id,
    }
    return Request("POST", url="/billing/share", json=json)


@api_request
def revoke_billing_account_access(
    owner_email: str,
    user_email: str,
    billing_account_id: str,
) -> Request:
    json = {
        "owner_email": owner_email,
        "user_email": user_email,
        "billing_account_id": billing_account_id,
    }
    return Request("POST", url="/billing/revoke_access", json=json)


@api_request
def create_workspace(
    email: str, billing_account_id: str, user_groups: list[str]
) -> Request:
    json = {
        "user_email": email,
        "user_groups": user_groups,
        "billing_account_id": billing_account_id,
    }
    return Request("POST", url="/workspace/create", json=json)


@api_request
def delete_workspace(
    email: str, billing_account_id: str, gcp_project_id: str
) -> Request:
    json = {
        "user_email": email,
        "billing_account_id": billing_account_id,
        "workspace_project_id": gcp_project_id,
    }
    return Request("DELETE", url=f"/workspace/delete", json=json)


@api_request
def get_workspace_list(email: str) -> Request:
    return Request("GET", url=f"/workspace/{email}")


@api_request
def list_quotas_data(
    workspace_project_id: str, user_email: Optional[str] = None
) -> Request:
    params = {"user_email": user_email} if user_email else None
    return Request(
        "GET", url=f"/workspace/quotas/{workspace_project_id}", params=params
    )


@api_request
def get_datasets_monitoring_data() -> Request:
    return Request("GET", url=f"/monitoring/datasets")


@api_request
def create_workbench(
    user_email: str,
    workbench_type: str,
    machine_type: str,
    memory: float,
    cpu: int,
    dataset_identifier: str,
    disk_size: str,
    region: str,
    bucket_name: str,
    workspace_project_id: str,
    user_groups: list[str],
    gpu_accelerator_type: Optional[str] = None,
    sharing_bucket_identifiers: Optional[list[str]] = None,
    collaborators: Optional[list[str]] = None,
    object_prefix: str = "",
    writable: bool = False,
):
    json = {
        "workbench_type": workbench_type,
        "machine_type": machine_type,
        "memory": memory,
        "cpu": cpu,
        "workspace_project_id": workspace_project_id,
        "dataset_identifier": dataset_identifier,
        "user_email": user_email,
        "bucket_name": bucket_name,
        "object_prefix": object_prefix,
        "disk_size": disk_size,
        "region": region,
        "user_groups": user_groups,
        "gpu_accelerator_type": gpu_accelerator_type,
        "sharing_bucket_identifiers": sharing_bucket_identifiers,
        "collaborators": collaborators,
    }
    # Only the draft (active project) path is writable. The key is omitted
    # entirely otherwise, so published request bodies are unchanged.
    if writable:
        json["writable"] = True

    return Request("POST", url="/workbench/create", json=json)


@api_request
def stop_workbench(
    workbench_type: str,
    workbench_resource_id: str,
    user_email: str,
    workspace_project_id: str,
) -> Request:
    json = {
        "workbench_type": workbench_type,
        "workspace_project_id": workspace_project_id,
        "user_email": user_email,
        "workbench_resource_id": workbench_resource_id,
    }
    return Request("PUT", url="/workbench/stop", json=json)


@api_request
def start_workbench(
    workbench_type: str,
    workbench_resource_id: str,
    user_email: str,
    workspace_project_id: str,
) -> Request:
    json = {
        "workbench_type": workbench_type,
        "workspace_project_id": workspace_project_id,
        "user_email": user_email,
        "workbench_resource_id": workbench_resource_id,
    }
    return Request("PUT", url="/workbench/start", json=json)


@api_request
def change_workbench_machine_type(
    workbench_type: str,
    machine_type: str,
    user_email: str,
    workspace_project_id: str,
    workbench_resource_id: str,
) -> Request:
    json = {
        "workbench_type": workbench_type,
        "workspace_project_id": workspace_project_id,
        "user_email": user_email,
        "workbench_resource_id": workbench_resource_id,
        "machine_type": machine_type,
    }
    return Request("PUT", url="/workbench/update", json=json)


@api_request
def delete_workbench(
    workbench_type: str,
    user_email: str,
    workspace_project_id: str,
    workbench_resource_id: str,
) -> Request:
    json = {
        "workbench_type": workbench_type,
        "workspace_project_id": workspace_project_id,
        "user_email": user_email,
        "workbench_resource_id": workbench_resource_id,
    }
    return Request("DELETE", url="/workbench/destroy", json=json)


@api_request
def renew_environment_certificate(
    user_email: str,
    workspace_project_id: str,
    workbench_resource_id: str,
) -> Request:
    json = {
        "workspace_project_id": workspace_project_id,
        "user_email": user_email,
        "workbench_resource_id": workbench_resource_id,
    }
    return Request("PUT", url="/workbench/renew-ssl-certificate", json=json)


@api_request
def get_workflow(workflow_id: str, user_email: Optional[str] = None) -> Request:
    params = {"user_email": user_email} if user_email else None
    return Request("GET", url=f"/workflow/{workflow_id}", params=params)


@api_request
def create_shared_workspace(
    user_email: str,
    billing_account_id: str,
) -> Request:
    json = {
        "user_email": user_email,
        "billing_account_id": billing_account_id,
    }
    return Request("POST", url="/workspace/shared/create", json=json)


@api_request
def delete_shared_workspace(
    workspace_project_id: str, billing_account_id: str, user_email: str
) -> Request:
    json = {
        "user_email": user_email,
        "billing_account_id": billing_account_id,
        "workspace_project_id": workspace_project_id,
    }
    return Request("DELETE", url="/workspace/shared/delete", json=json)


@api_request
def get_shared_workspaces(
    email: str,
) -> Request:
    return Request("GET", url=f"/workspace/shared/{email}")


@api_request
def create_shared_bucket(
    region: str,
    workspace_project_id: str,
    user_defined_bucket_name: str,
    user_email: str,
) -> Request:
    json = {
        "region": region,
        "workspace_project_id": workspace_project_id,
        "user_defined_bucket_name": user_defined_bucket_name,
        "user_email": user_email,
    }
    return Request("POST", url="/sharing/bucket/create", json=json)


@api_request
def delete_shared_bucket(bucket_name: str, user_email: Optional[str] = None) -> Request:
    json = {"bucket_name": bucket_name}
    if user_email:
        json["user_email"] = user_email
    return Request("DELETE", url="/sharing/bucket/delete", json=json)


@api_request
def share_bucket(
    owner_email: str,
    user_email: str,
    workspace_project_id: str,
    bucket_name: str,
    permissions: str,
) -> Request:
    json = {
        "sharer_email": owner_email,
        "accessor_email": user_email,
        "bucket_name": bucket_name,
        "project_id": workspace_project_id,
        "permissions": permissions,
    }
    return Request("POST", url="/sharing/bucket/share", json=json)


@api_request
def revoke_shared_bucket_access(
    owner_email: str, user_email: str, bucket_name: str
) -> Request:
    json = {
        "sharer_email": owner_email,
        "accessor_email": user_email,
        "bucket_name": bucket_name,
    }
    return Request("POST", url="/sharing/bucket/revoke_access", json=json)


@api_request
def generate_signed_url(
    filename: str, size: int, bucket_name: str, user_email: str
) -> Request:
    json = {
        "filename": filename,
        "size": size,
        "bucket_name": bucket_name,
        "user_email": user_email,
    }
    return Request("POST", url="/sharing/bucket/generate_signed_url", json=json)


@api_request
def export_shared_bucket_file(
    bucket_name: str,
    full_path: str,
    user_email: str,
    generation: Optional[int] = None,
) -> Request:
    json = {
        "bucket_name": bucket_name,
        "full_path": full_path,
        "user_email": user_email,
    }
    if generation is not None:
        json["generation"] = generation
    return Request("POST", url="/sharing/bucket/export", json=json)


def _export_id(export_id) -> str:
    """An export id as the API's paths take it; refuses anything but a UUID so
    no request path is built from other input."""
    return str(uuid.UUID(str(export_id)))


@api_request
def list_export_requests(user_email: str) -> Request:
    return Request(
        "GET", url="/sharing/export/requests", params={"user_email": user_email}
    )


@api_request
def get_export_request(export_id, user_email: str) -> Request:
    return Request(
        "GET",
        url=f"/sharing/export/requests/{_export_id(export_id)}",
        params={"user_email": user_email},
    )


@api_request
def get_export_request_link(export_id, user_email: str) -> Request:
    return Request(
        "POST",
        url=f"/sharing/export/requests/{_export_id(export_id)}/link",
        json={"user_email": user_email},
    )


@api_request
def list_export_reviews(
    staff_email: str,
    state: str = "pending_release",
    limit: int = 50,
    cursor: Optional[str] = None,
) -> Request:
    params = {"staff_email": staff_email, "state": state, "limit": limit}
    if cursor:
        params["cursor"] = cursor
    return Request("GET", url="/sharing/export/review", params=params)


@api_request
def get_export_review(export_id, staff_email: str) -> Request:
    return Request(
        "GET",
        url=f"/sharing/export/review/{_export_id(export_id)}",
        params={"staff_email": staff_email},
    )


@api_request
def release_export(export_id, staff_email: str, note: Optional[str] = None) -> Request:
    json = {"staff_email": staff_email}
    if note:
        json["note"] = note
    return Request(
        "POST", url=f"/sharing/export/review/{_export_id(export_id)}/release", json=json
    )


@api_request
def deny_export(
    export_id,
    staff_email: str,
    deny_reason: str,
    note: Optional[str] = None,
    requester_note: Optional[str] = None,
) -> Request:
    """note stays with staff; requester_note is shown to the requester."""
    json = {"staff_email": staff_email, "deny_reason": deny_reason}
    if note:
        json["note"] = note
    if requester_note:
        json["requester_note"] = requester_note
    return Request(
        "POST", url=f"/sharing/export/review/{_export_id(export_id)}/deny", json=json
    )


@api_request
def inspect_export(export_id, staff_email: str) -> Request:
    return Request(
        "POST",
        url=f"/sharing/export/review/{_export_id(export_id)}/inspect",
        json={"staff_email": staff_email},
    )


@api_request
def get_export_settings() -> Request:
    return Request("GET", url="/sharing/export/settings")


@api_request
def get_shared_bucket_content(
    bucket_name: str, subdir: str, user_email: str
) -> Request:
    return Request(
        "GET",
        url=f"/sharing/{bucket_name}",
        params={"subdir": subdir, "user_email": user_email},
    )


@api_request
def create_shared_bucket_directory(
    bucket_name: str, parent_path: str, directory_name: str, user_email: str
) -> Request:
    json = {
        "directory_name": directory_name,
        "parent_path": parent_path,
        "bucket_name": bucket_name,
        "user_email": user_email,
    }
    return Request("POST", url="/sharing/bucket/content/create", json=json)


@api_request
def delete_shared_bucket_content(
    bucket_name: str, full_path: str, user_email: str
) -> Request:
    json = {
        "full_path": full_path,
        "bucket_name": bucket_name,
        "user_email": user_email,
    }
    return Request("DELETE", url="/sharing/bucket/content/delete", json=json)


@api_request
def create_cloud_user_group(group_name: str, description: str) -> Request:
    json = {
        "group_name": group_name,
        "description": description,
    }
    return Request("POST", url="/group/create", json=json)


@api_request
def delete_cloud_user_group(group_name: str) -> Request:
    json = {
        "group_name": group_name,
    }
    return Request("DELETE", url="/group/delete", json=json)


@api_request
def list_cloud_group_roles() -> Request:
    return Request("GET", url="/group/roles")


@api_request
def get_cloud_group_iam_roles(group_name: str) -> Request:
    return Request("GET", url=f"/group/roles/iam/{group_name}")


@api_request
def get_cloud_groups_iam_roles() -> Request:
    return Request("GET", url="/group/roles/iam")


@api_request
def add_roles_to_cloud_group(group_name: str, role_list: list) -> Request:
    json = {"group_name": group_name, "role_list": role_list}
    return Request("POST", url="/group/roles/add", json=json)


@api_request
def remove_roles_from_cloud_group(group_name: str, role_list: list) -> Request:
    json = {"group_name": group_name, "role_list": role_list}
    return Request("POST", url="/group/roles/remove", json=json)


@api_request
def update_workspace_billing_account(
    workspace_project_id: str,
    billing_account_id: str,
    user_email: Optional[str] = None,
) -> Request:
    json = {
        "workspace_project_id": workspace_project_id,
        "billing_account_id": billing_account_id,
    }
    if user_email:
        json["user_email"] = user_email
    return Request("POST", url="/workspace/update_billing", json=json)


@api_request
def get_workbench_collaborators(
    workspace_project_id: str,
    service_account_name: str,
    user_email: Optional[str] = None,
) -> Request:
    params = {
        "workspace_project_id": workspace_project_id,
        "service_account_name": service_account_name,
    }
    if user_email:
        params["user_email"] = user_email
    return Request("GET", url="/workbench/collaborators", params=params)


@api_request
def add_workbench_collaborators(
    workspace_project_id: str,
    service_account_name: str,
    collaborators: list[str],
    user_email: Optional[str] = None,
) -> Request:
    json = {
        "workspace_project_id": workspace_project_id,
        "service_account_name": service_account_name,
        "collaborators": collaborators,
    }
    if user_email:
        json["user_email"] = user_email
    return Request("POST", url="/workbench/collaborators", json=json)


@api_request
def remove_workbench_collaborators(
    workspace_project_id: str,
    service_account_name: str,
    collaborators: list[str],
    user_email: Optional[str] = None,
) -> Request:
    json = {
        "workspace_project_id": workspace_project_id,
        "service_account_name": service_account_name,
        "collaborators": collaborators,
    }
    if user_email:
        json["user_email"] = user_email
    return Request("DELETE", url="/workbench/collaborators", json=json)


@api_request
def get_workbench_notifications(
    workspace_project_id: str,
    service_account_name: str,
    user_email: Optional[str] = None,
) -> Request:
    params = {
        "workspace_project_id": workspace_project_id,
        "service_account_name": service_account_name,
    }
    if user_email:
        params["user_email"] = user_email
    return Request("GET", url="/workbench/notifications", params=params)


@api_request
def mark_notification_as_viewed(
    notification_id: int, user_email: Optional[str] = None
) -> Request:
    json = {
        "notification_id": notification_id,
    }
    if user_email:
        json["user_email"] = user_email
    return Request("POST", url="/workbench/mark-notification-viewed", json=json)


@api_request
def clear_all_notifications(
    workspace_project_id: str,
    service_account_name: str,
    user_email: Optional[str] = None,
) -> Request:
    json = {
        "workspace_project_id": workspace_project_id,
        "service_account_name": service_account_name,
    }
    if user_email:
        json["user_email"] = user_email
    return Request("DELETE", url="/workbench/notifications", json=json)


@api_request
def get_simplified_workspace(workspace_project_id: str, email: str) -> Request:
    return Request("GET", url=f"/workspace/{email}/{workspace_project_id}")


@api_request
def get_shared_bucket(bucket_name: str, email: str) -> Request:
    return Request("GET", url=f"/sharing/{email}/{bucket_name}")


@api_request
def get_simplified_workspace(workspace_project_id: str, email: str) -> Request:
    return Request("GET", url=f"/workspace/{email}/{workspace_project_id}")


@api_request
def get_shared_bucket(bucket_name: str, email: str) -> Request:
    return Request("GET", url=f"/sharing/{email}/{bucket_name}")
