from datetime import datetime
from dataclasses import dataclass, field as dataclasses_field
from enum import Enum
from typing import Iterable, List, Optional, Union

from django.apps import apps
from environment.models import GCPRegion

PublishedProject = apps.get_model("project", "PublishedProject")


class Region(Enum):
    US_CENTRAL = "us-central1"
    NORTHAMERICA_NORTHEAST = "northamerica-northeast1"
    EUROPE_WEST = "europe-west3"
    AUSTRALIA_SOUTHEAST = "australia-southeast1"


class BucketObjectType(Enum):
    DIRECTORY = "directory"
    FILE = "file"


class EnvironmentStatus(Enum):
    CREATING = "creating"

    RUNNING = "running"
    STARTING = "starting"

    UPDATING = "updating"

    STOPPED = "stopped"
    STOPPING = "stopping"

    DESTROYING = "destroying"


class EnvironmentType(Enum):
    UNKNOWN = "unknown"
    JUPYTER = "jupyter"
    RSTUDIO = "rstudio"
    COLLABORATIVE = "collaborative"

    @classmethod
    def from_string_or_none(cls, maybe_string: Optional[str]) -> "EnvironmentType":
        if not maybe_string:
            return cls.UNKNOWN
        return cls(maybe_string)


class WorkspaceStatus(Enum):
    CREATED = "created"
    CREATING = "creating"
    DESTROYING = "destroying"


class WorkflowStatus(Enum):
    IN_PROGRESS = "in_progress"
    FAILURE = "failure"
    SUCCESS = "success"


class WorkspaceType(Enum):
    SHARED_WORKSPACE = "SharedWorkspace"
    WORKSPACE = "Workspace"
    ENTITY_SCAFFOLDING = "EntityScaffolding"


class WorkflowType(Enum):
    WORKSPACE_CREATION = "workspace_creation"
    WORKSPACE_DELETION = "workspace_deletion"
    SHARED_WORKSPACE_CREATION = "shared_workspace_creation"
    SHARED_WORKSPACE_DELETION = "shared_workspace_deletion"
    WORKBENCH_CREATION = "workbench_creation"
    WORKBENCH_DESTROY = "workbench_destroy"
    WORKBENCH_STOP = "workbench_stop"
    WORKBENCH_START = "workbench_start"
    WORKBENCH_UPDATE = "workbench_update"


@dataclass
class Workflow:
    id: str
    type: WorkflowType
    status: WorkflowStatus
    error_information: str
    workspace_id: str

    def display_type(self) -> str:
        action_string = self.type.value.replace("_", " ")
        return action_string.capitalize()


@dataclass
class ResearchEnvironment:
    gcp_identifier: str
    dataset_identifier: str
    url: Optional[str]
    workspace_name: str
    status: EnvironmentStatus
    cpu: float
    memory: float
    region: Region
    type: EnvironmentType
    project: Optional[PublishedProject]
    machine_type: Optional[str]
    disk_size: Optional[int]
    gpu_accelerator_type: Optional[str]
    service_account_name: str
    workbench_owner_username: Optional[str]
    rstudio_ssl_certificate_expiration_date: Optional[str]
    service_errors: Optional[List["ServiceError"]] = None
    # False when the user has lost access to the dataset (workbench stopped, pending deletion).
    has_dataset_access: bool = True
    is_draft: bool = False
    # True when the mount is read-write (draft workbenches only). Reported by the
    # API; absent on workbenches created before writable draft mounts shipped.
    writable: bool = False

    @property
    def is_running(self):
        return self.status in [EnvironmentStatus.RUNNING, EnvironmentStatus.UPDATING]

    @property
    def is_paused(self):
        return self.status == EnvironmentStatus.STOPPED

    @property
    def is_in_progress(self):
        return self.status in [
            EnvironmentStatus.CREATING,
            EnvironmentStatus.STARTING,
            EnvironmentStatus.STOPPING,
            EnvironmentStatus.UPDATING,
            EnvironmentStatus.DESTROYING,
        ]

    @property
    def is_active(self):
        return self.is_running or self.is_paused or self.is_in_progress


@dataclass(frozen=True, eq=True)
class ResearchWorkspace:
    gcp_project_id: str
    gcp_billing_id: str
    status: WorkspaceStatus
    is_owner: bool
    workbenches: Iterable[ResearchEnvironment]
    is_accessible: bool = True
    access_denial_reason: Optional[str] = None
    service_errors: Optional[List["ServiceError"]] = None


@dataclass(frozen=True, eq=True)
class SimplifiedResearchWorkspace:
    gcp_project_id: str
    status: WorkspaceStatus
    owner: str
    region: Optional[Region] = None


@dataclass
class SharedBucket:
    name: str
    is_owner: bool
    is_admin: bool


@dataclass(frozen=True)
class SharedWorkspace:
    gcp_project_id: str
    gcp_billing_id: str
    is_owner: bool
    status: WorkspaceStatus
    buckets: Iterable[SharedBucket]
    is_accessible: bool = True
    access_denial_reason: Optional[str] = None
    service_errors: Optional[List["ServiceError"]] = None


@dataclass
class EntityScaffolding:
    status: Union[WorkspaceStatus, EnvironmentStatus]
    gcp_project_id: str
    region: Optional[Region] = Region.US_CENTRAL
    gcp_billing_id: Optional[str] = None
    is_owner: bool = False
    is_accessible: bool = True
    access_denial_reason: Optional[str] = None
    workbenches: Iterable[ResearchEnvironment] = None
    service_errors: Optional[List["ServiceError"]] = None

    def __post_init__(self):
        if self.workbenches is None:
            self.workbenches = []


@dataclass
class ServiceError:
    error_type: str
    message: str
    resource_id: str
    service_name: str
    details: Optional[str] = None
    can_retry: bool = False


@dataclass
class SharedBucketObject:
    type: BucketObjectType
    name: str
    full_path: str
    size: str = None
    modification_time: str = None
    # Export fields from the API listing. Absent from older API versions, in
    # which case nothing is marked as downloadable.
    size_bytes: Optional[int] = None
    generation: Optional[int] = None
    exportable: bool = False
    export_refusal: Optional[str] = None


@dataclass
class ExportSettings:
    enabled: bool
    # The file types a client that reads only this field may offer: the ones
    # an automatic check covers.
    allowed_extensions: List[str]
    max_bytes: int
    link_expiry_seconds: Optional[int] = None
    # "hold_all" (every export waits for staff release) or "auto"; None when
    # the API does not say. The portal follows each answer, not this value.
    release_mode: Optional[str] = None
    # The file types an automatic content check covers. An API that does not
    # report them leaves this as allowed_extensions.
    checked_extensions: List[str] = dataclasses_field(default_factory=list)
    # Whether a file of any type is accepted, those no automatic check covers
    # included. An API that does not report it leaves this False, which is
    # what every API before it meant.
    every_type_accepted: bool = False


@dataclass
class ExportLink:
    signed_url: str
    filename: str
    export_id: Optional[str] = None
    size: Optional[int] = None
    format: Optional[str] = None
    expires_in: Optional[int] = None
    expires_at: Optional[datetime] = None
    crc32c: Optional[str] = None
    md5_hash: Optional[str] = None


@dataclass
class ExportRefusal:
    code: str
    message: str
    export_id: Optional[str] = None
    retry_after_seconds: Optional[int] = None
    status: int = 400
    # The check's reason for a refused file (closed list from the API).
    reason: Optional[str] = None
    # Extra help to show with the message, e.g. "r_training_data".
    guidance: Optional[str] = None


@dataclass
class ExportHeld:
    """An export request for a file of an accepted type that is being copied
    for review, waits for staff release, or has been released; it carries no
    link."""

    export_id: str
    state: str  # "checking", "pending_release" or "released"
    filename: str
    size: Optional[int] = None
    format: Optional[str] = None
    hold_expires_at: Optional[datetime] = None
    # Released: links can be obtained until then.
    link_window_ends_at: Optional[datetime] = None


@dataclass
class ExportRequest:
    """An export request record as the API reports it (requester view; the
    staff fields are filled for the staff view)."""

    export_id: str
    state: str
    filename: str = ""
    bucket_name: str = ""
    object_name: str = ""
    size: Optional[int] = None
    format: Optional[str] = None
    requested_at: Optional[datetime] = None
    hold_expires_at: Optional[datetime] = None
    reviewed_at: Optional[datetime] = None
    deny_reason: Optional[str] = None
    # Why the request was refused, by the API's code. The record views carry
    # this code and not the check's own finding; the finding reaches the portal
    # only on the answer to the request itself (ExportRefusal.reason).
    error: Optional[str] = None
    user_email: Optional[str] = None
    workspace_project_number: Optional[str] = None
    crc32c: Optional[str] = None
    md5_hash: Optional[str] = None
    object_generation: Optional[int] = None
    check_summary: Optional[dict] = None
    # What the API's content check said about the file (staff view only, and
    # only from an API that reports it): mode, finding, message, detail and
    # whether the format runs code when the file is opened.
    check: Optional[dict] = None
    history: Optional[dict] = None
    reviewed_by: Optional[str] = None
    review_note: Optional[str] = None
    actions: Optional[list] = None
    # The reviewer's note to the requester (review_note stays with staff).
    deny_note: Optional[str] = None
    link_window_ends_at: Optional[datetime] = None
    # expired: "unreviewed" (nobody reviewed it in time) or "link_window"
    # (released; the time to obtain links ended).
    expired_reason: Optional[str] = None
    # When the request entered its state (staff views); the queue's order.
    state_changed_at: Optional[datetime] = None


@dataclass
class CloudRole:
    full_name: str
    title: str
    description: str

    def __str__(self):
        return self.title


@dataclass
class QuotaInfo:
    metric_name: str
    limit: int
    usage: int
    usage_percentage: float


@dataclass
class RegionQuotas:
    region: str
    quotas: List[QuotaInfo]


@dataclass
class DatasetsMonitoringEntry:
    dataset_identifier: str
    instance_type: str
    total_time: str
    user_email: str
