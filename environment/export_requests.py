"""Model export requests that wait for staff release.

The workbench API checks every requested model file, keeps a copy and, when it
holds exports for review, issues no download link until a staff member
releases the request. This module asks the API for a user's requests and for
the link of a released one, carries the staff review calls, and tells users in
the portal when a request of theirs is released or not.

The API confirms every export id against the acting user (`user_email`) or the
acting staff member (`staff_email`); the portal sends the signed-in person's
cloud identity email for both and never an identity taken from the request.
"""

import logging
import uuid
from typing import Optional

import requests
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.urls import reverse

from environment import api
from environment.entities import ExportLink, ExportRequest
from environment.models import ExportRequestNotice
from environment.services import (
    deny_reason_message,
    export_guidance,
    export_reason_message,
    format_byte_size,
    parse_api_datetime,
)

logger = logging.getLogger(__name__)

# What each state of a request means, for the user and for staff.
STATE_LABELS = {
    "checking": "Being checked",
    "refused": "Refused by the checks",
    "allowed": "Link issued",
    "reissued": "Link issued again",
    "pending_release": "Waiting for release by staff",
    "released": "Released",
    "denied": "Not released",
    "expired": "Expired without review",
}

# The states staff can list (the API accepts any).
REVIEW_STATES = (
    "pending_release",
    "released",
    "denied",
    "expired",
    "refused",
    "allowed",
)

# Why staff may decline a request (closed list from the API).
DENY_REASONS = (
    ("contains_data", "Contains data"),
    ("not_a_model", "Not a model"),
    ("excessive_text", "Excessive text"),
    ("policy", "Policy"),
    ("other", "Other"),
)

UNAVAILABLE_MESSAGE = (
    "Download requests are not available right now. Please try again later."
)

LINK_MESSAGES = {
    "object_changed": (
        "The file has changed since it was checked. Request the download again "
        "from the file manager."
    ),
    "not_authorized": "You no longer have access to this bucket.",
    "not_a_shared_bucket": "You no longer have access to this bucket.",
    "not_found": "This download request was not found.",
    "export_unavailable": (
        "The download link could not be issued right now. Please try again later."
    ),
}

REVIEW_MESSAGES = {
    "not_staff": (
        "Your account is not on the workbench API's list of export reviewers. "
        "Ask an administrator to add your cloud identity email to it."
    ),
    "self_release": (
        "You cannot release your own request; another reviewer must release it."
    ),
    "invalid_deny_reason": "Choose one of the listed reasons.",
    "staff_email_required": (
        "The request could not be completed. Please contact support."
    ),
    "not_found": "This export request was not found.",
    "export_unavailable": (
        "Export review is not available right now. Please try again later."
    ),
}

NOTIFY_STATES = ("released", "denied")
NOTIFICATION_POLL_SECONDS = 300
NOTIFICATION_POLL_CACHE_KEY = "environment:export-request-notices:{user_id}"


class ExportRequestFailed(Exception):
    """The API did not do what was asked. The message is for the person who
    asked; status is the HTTP status to answer with."""

    def __init__(self, code: str, message: str, status: int = 503, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra


def _email(person) -> str:
    return person.cloud_identity.email


def _send(call, messages: dict):
    """The JSON object the API answered with, or ExportRequestFailed."""
    try:
        response = call()
    except (requests.exceptions.RequestException, ValueError) as error:
        logger.warning("Export request call failed", exc_info=True)
        raise ExportRequestFailed(
            "export_unavailable", messages["export_unavailable"], 503
        ) from error
    try:
        data = response.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    if response.ok:
        return data
    code = data.get("error") if isinstance(data.get("error"), str) else None
    logger.warning(
        "Export request refused: status=%s code=%s", response.status_code, code
    )
    status = response.status_code if 400 <= response.status_code < 600 else 502
    raise ExportRequestFailed(
        code or "export_unavailable",
        messages.get(code) or messages["export_unavailable"],
        status,
        state=data.get("state"),
        deny_reason=data.get("deny_reason"),
    )


def _record(data) -> Optional[ExportRequest]:
    """An export request record from the API's answer; None when malformed."""
    if not isinstance(data, dict):
        return None
    try:
        export_id = str(uuid.UUID(str(data.get("export_id"))))
    except ValueError:
        return None

    def text(name):
        value = data.get(name)
        return value if isinstance(value, str) else None

    def number(name):
        value = data.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def mapping(name):
        value = data.get(name)
        return value if isinstance(value, dict) else None

    actions = data.get("actions")
    actions = [
        {
            "action": text_of(action, "action"),
            "actor": text_of(action, "actor"),
            "at": parse_api_datetime(action.get("at")),
            "deny_reason": text_of(action, "deny_reason"),
            "note": text_of(action, "note"),
        }
        for action in (actions if isinstance(actions, list) else [])
        if isinstance(action, dict)
    ]
    return ExportRequest(
        export_id=export_id,
        state=text("state") or "",
        filename=text("filename") or "",
        bucket_name=text("bucket_name") or "",
        object_name=text("object_name") or "",
        size=number("size"),
        format=text("format"),
        requested_at=parse_api_datetime(data.get("requested_at")),
        hold_expires_at=parse_api_datetime(data.get("hold_expires_at")),
        reviewed_at=parse_api_datetime(data.get("reviewed_at")),
        deny_reason=text("deny_reason"),
        error=text("error"),
        reason=text("reason"),
        user_email=text("user_email"),
        workspace_project_number=(
            str(data["workspace_project_number"])
            if isinstance(data.get("workspace_project_number"), (str, int))
            else None
        ),
        crc32c=text("crc32c"),
        md5_hash=text("md5_hash"),
        object_generation=number("object_generation"),
        check_summary=mapping("check_summary"),
        history=mapping("history"),
        reviewed_by=text("reviewed_by"),
        review_note=text("review_note"),
        actions=actions,
    )


def text_of(mapping: dict, name: str) -> Optional[str]:
    value = mapping.get(name)
    return value if isinstance(value, str) else None


def describe(record: ExportRequest) -> dict:
    """What to show for a record: labels and plain-word reasons."""
    return {
        "record": record,
        "state_label": STATE_LABELS.get(record.state, record.state or "Unknown"),
        "size_text": format_byte_size(record.size),
        "deny_text": (
            deny_reason_message(record.deny_reason)
            if record.state == "denied"
            else None
        ),
        "refusal_text": (
            export_reason_message(record.reason)
            or ("The file was refused by the checks." if record.error else None)
            if record.state == "refused"
            else None
        ),
        "guidance": export_guidance(
            record.reason, record.object_name or record.filename
        )
        if record.state == "refused"
        else None,
    }


# Requester side ------------------------------------------------------------


def list_requests(user) -> list:
    """The user's export requests of the last 30 days, newest first."""
    data = _send(
        lambda: api.list_export_requests(user_email=_email(user)),
        {"export_unavailable": UNAVAILABLE_MESSAGE},
    )
    exports = data.get("exports")
    if not isinstance(exports, list):
        raise ExportRequestFailed("export_unavailable", UNAVAILABLE_MESSAGE, 502)
    return [record for record in map(_record, exports) if record is not None]


def request_link(user, export_id) -> ExportLink:
    """A download link for a released request of the user's, issued now."""
    try:
        data = _send(
            lambda: api.get_export_request_link(export_id, user_email=_email(user)),
            LINK_MESSAGES,
        )
    except ExportRequestFailed as error:
        if error.code == "export_not_released":
            state = error.extra.get("state")
            message = (
                "A reviewer did not release this file "
                f"({deny_reason_message(error.extra.get('deny_reason'))})."
                if state == "denied"
                else "This request has not been released, so there is no "
                f"download link ({STATE_LABELS.get(state, 'not released')})."
            )
            raise ExportRequestFailed(error.code, message, error.status) from error
        raise
    signed_url = data.get("signed_url")
    if not isinstance(signed_url, str) or not signed_url.startswith("https://"):
        raise ExportRequestFailed(
            "export_unavailable", LINK_MESSAGES["export_unavailable"], 502
        )
    return ExportLink(
        signed_url=signed_url,
        filename=data.get("filename") or "",
        export_id=data.get("export_id"),
        size=data.get("size"),
        format=data.get("format"),
        expires_in=data.get("expires_in"),
    )


# Staff side ----------------------------------------------------------------


def list_reviews(staff, state: str = "pending_release") -> list:
    """Export requests in that state, oldest first, as staff see them."""
    data = _send(
        lambda: api.list_export_reviews(staff_email=_email(staff), state=state),
        REVIEW_MESSAGES,
    )
    exports = data.get("exports")
    if not isinstance(exports, list):
        raise ExportRequestFailed(
            "export_unavailable", REVIEW_MESSAGES["export_unavailable"], 502
        )
    return [record for record in map(_record, exports) if record is not None]


def get_review(staff, export_id) -> ExportRequest:
    data = _send(
        lambda: api.get_export_review(export_id, staff_email=_email(staff)),
        REVIEW_MESSAGES,
    )
    record = _record(data)
    if record is None:
        raise ExportRequestFailed(
            "export_unavailable", REVIEW_MESSAGES["export_unavailable"], 502
        )
    return record


def release(staff, export_id, note: str = "") -> ExportRequest:
    return _decided(
        lambda: api.release_export(export_id, staff_email=_email(staff), note=note)
    )


def deny(staff, export_id, deny_reason: str, note: str = "") -> ExportRequest:
    return _decided(
        lambda: api.deny_export(
            export_id,
            staff_email=_email(staff),
            deny_reason=deny_reason,
            note=note,
        )
    )


def _decided(call) -> ExportRequest:
    data = _send(call, REVIEW_MESSAGES)
    record = _record(data)
    if record is None:
        raise ExportRequestFailed(
            "export_unavailable", REVIEW_MESSAGES["export_unavailable"], 502
        )
    return record


def inspect(staff, export_id) -> str:
    """A short-lived link to the platform's copy of the requested file."""
    data = _send(
        lambda: api.inspect_export(export_id, staff_email=_email(staff)),
        REVIEW_MESSAGES,
    )
    signed_url = data.get("signed_url")
    if not isinstance(signed_url, str) or not signed_url.startswith("https://"):
        raise ExportRequestFailed(
            "export_unavailable", REVIEW_MESSAGES["export_unavailable"], 502
        )
    return signed_url


# Notifications -------------------------------------------------------------


def _decision_message(record: ExportRequest) -> str:
    name = (record.filename or record.object_name or "a file")[:200]
    if record.state == "released":
        return (
            f'Your download request for "{name}" was released. Get the download '
            "link from your download requests."
        )
    return (
        f'Your download request for "{name}" was not released: '
        f"{deny_reason_message(record.deny_reason)}."
    )


def _notify(user, message: str, url: str) -> None:
    try:
        from notification.models import NotificationType
        from notification.utility import create_notification
    except ImportError:
        logger.info(
            "No in-portal notifications on this site; export decision not shown"
        )
        return
    create_notification(user, NotificationType.GENERIC, message[:500], url=url)


def notify_decisions(user, records: Optional[list] = None) -> None:
    """Tell the user, in the portal's notifications, about each request of
    theirs that was released or not released since they were last told.

    The API sends the portal no events, so the user's requests are read when
    they view the portal's environment pages: at most every few minutes
    unless the records are passed in. Never raises.
    """
    try:
        if records is None:
            key = NOTIFICATION_POLL_CACHE_KEY.format(user_id=user.pk)
            if cache.get(key):
                return
            cache.set(key, True, NOTIFICATION_POLL_SECONDS)
            records = list_requests(user)
        url = reverse("shared_bucket_export_requests")
        for record in records:
            if record.state not in NOTIFY_STATES:
                continue
            try:
                with transaction.atomic():
                    ExportRequestNotice.objects.create(
                        user=user, export_id=record.export_id, state=record.state
                    )
            except IntegrityError:
                continue
            _notify(user, _decision_message(record), url)
    except Exception:
        logger.warning("Export decision notifications not refreshed", exc_info=True)
