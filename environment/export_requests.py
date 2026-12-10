"""File export requests that wait for staff release.

The workbench API checks every requested file whose type it has a check for
and, when it holds exports for review, copies the file for review in the
background and issues no download link until a staff member releases the
request. A file type with no automatic check is held just the same, with
nothing having looked at its content. This module asks the API for a user's
requests (all of them, or one while it is being checked and
copied) and for the link of a released one, carries the staff review calls,
and tells users in the portal when a request of theirs is released, not
released, or could not be copied for review; a reviewer's decision made in the
portal is also sent to the requester by e-mail.

The API confirms every export id against the acting user (`user_email`) or the
acting staff member (`staff_email`); the portal sends the signed-in person's
cloud identity email for both and never an identity taken from the request.
"""

import logging
import uuid
from datetime import timedelta
from typing import List, Optional

import requests
from django.contrib.sites.shortcuts import get_current_site
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils.timezone import now

from environment import api, mailers
from environment.entities import ExportLink, ExportRequest
from environment.models import CloudIdentity, ExportRequestNotice
from environment.services import (
    CHECKING_MESSAGE,
    EXPORT_LIMIT_CODES,
    EXPORT_REFUSAL_CODES,
    date_format,
    deny_reason_message,
    export_code_guidance,
    export_guidance,
    export_link_from,
    export_refusal_message,
    format_byte_size,
    format_duration,
    get_export_settings,
    localtime,
    parse_api_datetime,
    reviewer_note_text,
)

logger = logging.getLogger(__name__)

# What each state of a request means, for the user and for staff.
STATE_LABELS = {
    "checking": "Being checked",
    "refused": "Refused or not accepted",
    "allowed": "Link issued",
    "reissued": "Link issued again",
    "pending_release": "Waiting for release by staff",
    "released": "Released",
    "denied": "Not released",
    "expired": "Expired",
}

# The colour of a state's badge on the requester's page, where the states are
# mixed: green when the file may be taken, amber while it waits, red when it
# was not released, grey when nothing more will happen.
STATE_TONES = {
    "checking": "info",
    "pending_release": "warning",
    "allowed": "success",
    "reissued": "success",
    "released": "success",
    "denied": "danger",
    "refused": "danger",
    "expired": "secondary",
}
STATE_TONE_DEFAULT = "secondary"

# The requester's last 30 days, counted by state: the API's keys in the order
# a request passes through them, named as the rest of the pages name them. A
# key we do not know is still shown, under its own name.
HISTORY_LABELS = (
    ("checking", "Being checked"),
    ("pending_release", "Waiting"),
    ("released", "Released"),
    ("allowed", "Link issued"),
    ("reissued", "Link issued again"),
    ("denied", "Not released"),
    ("refused", "Refused"),
    ("expired", "Expired"),
)

# What a refused request's `error` means: a refused file, a limit, a check
# that could not run, or the service being unavailable.
REFUSED_LABELS = {
    "format_not_allowed": "Refused by the checks",
    "signature_mismatch": "Refused by the checks",
    "content_refused": "Refused by the checks",
    "too_large": "Refused: file too large",
    "not_found": "File changed or removed",
    "not_authorized": "No access to the bucket",
    "not_a_shared_bucket": "No access to the bucket",
    "too_many_pending": "Not accepted: you already have the most requests waiting",
    "quota_exceeded": "Not accepted: download limit reached",
    "validation_failures_exceeded": (
        "Not accepted: too many files could not be checked recently"
    ),
    "not_checkable": "Could not be checked",
    "validator_failed": "Could not be checked",
    "check_did_not_finish": "Could not be checked",
    "export_busy": "Not available right now",
    "export_unavailable": "Not available right now",
    "copy_not_completed": "Copy for review did not finish",
}
REFUSED_OTHER_LABEL = "Not completed"

# The states staff can list (the API accepts any).
REVIEW_STATES = (
    "pending_release",
    "checking",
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
    "copy_deleted": (
        "The platform's copy of this file no longer exists. Request the download "
        "again from the file manager."
    ),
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
        "You cannot release your own request. Ask another reviewer to release it; "
        "if you are the only reviewer, an administrator must first add another "
        "reviewer to the workbench API's list."
    ),
    "invalid_deny_reason": "Choose one of the listed reasons.",
    "staff_email_required": (
        "The portal did not send your reviewer identity. Make sure your account "
        "has a cloud identity email, then contact support."
    ),
    # A 400 without a code: the API's own request check.
    "bad_request": (
        "The workbench API did not accept this request: the reviewer identity "
        "must be a full email address and notes at most 1,000 characters. "
        "Contact support if this persists."
    ),
    "not_found": "This export request was not found.",
    "not_inspectable": (
        "The copy can be inspected only while the request is waiting for release "
        "or released."
    ),
    "copy_deleted": "The review copy of this file no longer exists.",
    "export_unavailable": (
        "Export review is not available right now. Please try again later."
    ),
}

# What the staff action log's entries mean.
ACTION_LABELS = {
    "release": "Released",
    "deny": "Denied",
    "inspect": "Inspected (link issued to staff)",
    "link": "Download link issued to the requester",
    "expire_hold": "Expired without review",
    "expire_link_window": "Link window ended",
    "requeue_copy": "Review copy queued again",
    "copy_failed": "Review copy failed",
    "delete_copy": "Review copy deleted",
    "delete_copy_refused": "Review copy deletion refused by storage",
    "copy_unattached": "Review copy finished after the request had moved on (kept)",
    "check_not_finished": "Check did not finish; request refused",
}

# What the automatic checks did not read, by the API's stable code.
UNCHECKED_LABELS = {
    "payload_partly_read": "The numeric payload was read in part only",
    "zip_crc_tensor_members": (
        "The zip checksums (CRC) of the tensor data members were not verified"
    ),
    "zip_crc_weights_member": (
        "The zip checksum (CRC) of the weights member was not verified"
    ),
}

# What the content check found, by the API's stable finding code: a short
# label for the queue and a sentence for the request page. The list is closed;
# an unknown code falls back to the API's own sentence.
CHECK_LABELS = {
    "passed": ("Nothing unusual", "The checks found nothing unusual in the file."),
    "type_mismatch": (
        "Content does not match the type",
        "The file's content does not match its type.",
    ),
    "looks_like_data": (
        "Looks like data",
        "The file looks like data rather than a trained model.",
    ),
    "keeps_training_data": (
        "Carries a data table",
        "The file carries a data table beside the model.",
    ),
    "too_much_text": (
        "More text than usual",
        "The file carries more text than a model file of this type usually does.",
    ),
    "rows_of_text": (
        "Rows of values in the text",
        "The file's text holds rows of values.",
    ),
    "text_in_weights": (
        "Text in the numeric data",
        "The file's numeric data holds text.",
    ),
    "not_checkable": ("Could not be checked", "The file could not be checked."),
    "check_did_not_finish": ("Check did not finish", "The check did not finish."),
    "not_checked": ("Not checked", "No content check ran on this file."),
    "no_checker_for_type": (
        "No check for this type",
        "There is no automatic check for this file type, so nothing has looked "
        "at this file. Judging what it holds is entirely yours.",
    ),
}

# Findings that mean nothing automatic looked at the file's content. For these
# there is no coverage to report, so the coverage notices are left out.
CHECK_NOTHING_RAN = ("not_checked", "no_checker_for_type")

# The reviewer's cue for a finding: green when the checks found nothing, grey
# when no check was asked for, amber for anything else (a file type with no
# check, and a code we do not know, included).
CHECK_TONES = {"passed": "success", "not_checked": "secondary"}

# Said with every advisory finding: the check decided nothing.
CHECK_ADVISORY_NOTE = (
    "The automatic check did not decide anything about this file: the system "
    "only refuses a file type it does not accept or a file over the size limit. "
    "Judge the content yourself before releasing it."
)

# Said when the API reports that the format runs code on load but gives no
# sentence of its own.
CHECK_LOAD_WARNING = (
    "Opening this file can run code it carries. Open it only where running that "
    "code does no harm."
)

# The check summary's figures shown to staff, in this order.
CHECK_FACTS = (
    ("text_bytes", "text bytes"),
    ("text_budget", "text budget"),
    ("row_lines_max", "longest run of row-like lines"),
    ("payload_result", "payload"),
    ("payload_windows", "payload windows read"),
    ("payload_checked_bytes", "payload bytes read"),
    ("payload_bytes", "payload bytes"),
    ("fully_checked", "read in full"),
)

REVIEW_PAGE_SIZE = 50

NOTIFY_STATES = ("released", "denied")
# A refusal is told when the user was told the request was being checked:
# the copy for review failed after they left the page.
NOTIFY_AFTER_CHECKING = ("refused",)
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
        # The class only: these messages carry the request URL, and the GET
        # routes take the acting person's address as a query parameter.
        logger.warning("Export request call failed: %s", type(error).__name__)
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
    if code is None and response.status_code == 400 and "bad_request" in messages:
        code = "bad_request"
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
        decided_at=data.get("decided_at"),
        reviewed_by=data.get("reviewed_by"),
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
        check=mapping("check"),
        history=mapping("history"),
        reviewed_by=text("reviewed_by"),
        review_note=text("review_note"),
        actions=actions,
        deny_note=text("deny_note"),
        link_window_ends_at=parse_api_datetime(data.get("link_window_ends_at")),
        expired_reason=text("expired_reason"),
        state_changed_at=parse_api_datetime(data.get("state_changed_at")),
    )


def text_of(mapping: dict, name: str) -> Optional[str]:
    value = mapping.get(name)
    return value if isinstance(value, str) else None


def status_message(record: ExportRequest) -> str:
    """What the request's state means for the requester, in plain words."""
    state = record.state
    if state == "checking":
        return CHECKING_MESSAGE
    if state == "pending_release":
        expires = (
            " If it is not reviewed by "
            f"{date_format(localtime(record.hold_expires_at), 'j F Y')}, the request "
            "expires."
            if record.hold_expires_at
            else ""
        )
        return (
            "Copied for review and waiting for a staff member to release it: a "
            "reviewer decides whether the file may leave the platform. There is "
            f"no download link yet.{expires}"
        )
    if state == "released":
        until = (
            f" by {_day(record.link_window_ends_at)}"
            if record.link_window_ends_at
            else ""
        )
        return f"Released. Get the download link from your download requests{until}."
    if state == "denied":
        return (
            "A reviewer did not release this file "
            f"({deny_reason_message(record.deny_reason)})."
            f"{reviewer_note_text(record.deny_note)}"
        )
    if state == "expired":
        link_window = (
            record.expired_reason == "link_window"
            if record.expired_reason in ("unreviewed", "link_window")
            else bool(record.reviewed_at)
        )
        if link_window:
            # Released, and the time to get links for it ended.
            return (
                "The time to get download links for this released file has ended. "
                "Request the download again if you need it."
            )
        return (
            "No staff member reviewed the request in time, so it expired. Request "
            "the download again."
        )
    if state == "refused":
        if record.error == "not_found":
            return (
                "The file changed or was removed before it could be checked and "
                "copied. Request the download again."
            )
        if record.error == "export_unavailable":
            return (
                "The file could not be checked or copied for review. Request the "
                "download again."
            )
        if record.error == "check_did_not_finish":
            return "The check of this file did not finish. Request the download again."
        if record.error == "copy_not_completed":
            return (
                "The copy for review did not finish in time. Request the download "
                "again."
            )
        return (
            export_refusal_message(record.error)
            if record.error in EXPORT_REFUSAL_CODES
            else "The request was not completed."
        )
    if state in ("allowed", "reissued"):
        return "A download link was issued for this file."
    return ""


def _day(value) -> str:
    return date_format(localtime(value), "j F Y")


def state_label(record: ExportRequest) -> str:
    """The request's state in words; a refusal is named by its cause."""
    if record.state == "refused":
        return REFUSED_LABELS.get(record.error, REFUSED_OTHER_LABEL)
    return STATE_LABELS.get(record.state, record.state or "Unknown")


def state_badge(record: ExportRequest) -> str:
    """The badge class for a request's state, for a page that lists several."""
    return f"badge-{STATE_TONES.get(record.state, STATE_TONE_DEFAULT)}"


def history_facts(record: ExportRequest) -> List[tuple]:
    """The requester's 30-day counts, named and in order. Keys the API adds
    later are kept, after the ones we know, so nothing is hidden."""
    history = record.history if isinstance(record.history, dict) else {}
    named = [(label, history[key]) for key, label in HISTORY_LABELS if key in history]
    known = {key for key, _label in HISTORY_LABELS}
    return named + [(key, value) for key, value in history.items() if key not in known]


def is_limit_refusal(record: ExportRequest) -> bool:
    """Not accepted because of a limit (asking again later can work)."""
    return record.state == "refused" and record.error in EXPORT_LIMIT_CODES


def status_payload(record: ExportRequest) -> dict:
    """The JSON a page polls while a request is being checked and copied."""
    payload = {
        "export_id": record.export_id,
        "state": record.state,
        "state_label": state_label(record),
        "message": status_message(record),
        "done": record.state != "checking",
    }
    if record.state == "refused":
        guidance = request_guidance(record)
        if guidance:
            payload["guidance"] = guidance
    return payload


def _percent(part: int, whole: int) -> str:
    value = 100 * part / whole
    if value >= 99.995:
        return "100%"
    if value < 0.01:
        return "under 0.01%"
    return f"{value:.2f}".rstrip("0").rstrip(".") + "%"


def check_coverage(summary) -> dict:
    """How much of the file the automatic checks read, for staff: on a large
    file the numeric payload is read only in part, and that is the
    reviewer's main cue."""
    summary = summary if isinstance(summary, dict) else {}
    fully_checked = summary.get("fully_checked")
    if not isinstance(fully_checked, bool):
        fully_checked = None
    unchecked: List[str] = [
        text
        for text in map(
            _unchecked_text,
            summary.get("unchecked")
            if isinstance(summary.get("unchecked"), list)
            else [],
        )
        if text
    ][:20]

    def number(name):
        value = summary.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    payload_bytes = number("payload_bytes")
    checked_bytes = number("payload_checked_bytes")
    payload_text = None
    if payload_bytes and checked_bytes is not None:
        payload_text = (
            f"{format_byte_size(checked_bytes)} of {format_byte_size(payload_bytes)} "
            f"({_percent(checked_bytes, payload_bytes)})"
        )
    return {
        # True: read in full; False: read in part; None: not reported.
        "fully_checked": fully_checked,
        "partial": fully_checked is False or bool(unchecked),
        "known": fully_checked is not None,
        "unchecked": unchecked,
        "payload_text": payload_text,
    }


def _unchecked_text(item) -> Optional[str]:
    """One part the checks did not read: worded from its code, else the API's
    text."""
    if isinstance(item, dict):
        code, text = item.get("code"), item.get("text")
        if isinstance(code, str) and code in UNCHECKED_LABELS:
            return UNCHECKED_LABELS[code]
        return text[:300] if isinstance(text, str) and text else None
    return item[:300] if isinstance(item, str) and item else None


def request_guidance(record: ExportRequest) -> Optional[str]:
    """Which extra help to show with a request's outcome, if any.

    A file the checks refused on its content is chosen by the refusal code,
    which is all a record carries. A file a reviewer did not release because
    it contains data gets the same help: with the checks advisory, that
    decision takes the place of the refusal.
    """
    name = record.object_name or record.filename
    if record.state == "refused":
        return export_code_guidance(record.error, name)
    if record.state == "denied" and record.deny_reason == "contains_data":
        return export_guidance("keeps_training_data", name)
    return None


def check_info(record: ExportRequest) -> dict:
    """What the content check said about the file, for a reviewer.

    The check decides nothing while it is advisory: the file is held either
    way and the reviewer judges the content. An API that does not report the
    check (an older one) leaves nothing to show, never an error, and a finding
    code we do not know falls back to the API's own sentence.
    """
    check = record.check if isinstance(record.check, dict) else None
    if check is None:
        return {"present": False, "nothing_ran": False}
    finding = text_of(check, "finding")
    message = text_of(check, "message")
    label, own_message = CHECK_LABELS.get(finding, (None, None))
    tone = CHECK_TONES.get(finding, "warning")
    runs_code = check.get("runs_code_on_load") is True
    detail = text_of(check, "detail")
    return {
        "present": True,
        "finding": finding,
        "advisory": check.get("advisory") is True,
        # An unknown code: the API's own label and sentence.
        "label": label or (message[:120] if message else None),
        "message": own_message or message,
        "detail": detail[:500] if detail else None,
        "style": f"alert-{tone}",
        "badge": f"badge-{tone}",
        # Nothing automatic looked at the content, so there is no coverage to
        # report and the pages leave the coverage notices out.
        "nothing_ran": finding in CHECK_NOTHING_RAN,
        "advisory_note": CHECK_ADVISORY_NOTE,
        "runs_code_on_load": runs_code,
        "load_warning": (
            (text_of(check, "load_warning") or CHECK_LOAD_WARNING)[:500]
            if runs_code
            else None
        ),
    }


def describe(record: ExportRequest) -> dict:
    """What to show for a record: labels and plain-word reasons."""
    return {
        "record": record,
        "state_label": state_label(record),
        "state_badge": state_badge(record),
        "size_text": format_byte_size(record.size),
        "message": status_message(record),
        "deny_text": (
            deny_reason_message(record.deny_reason)
            if record.state == "denied"
            else None
        ),
        "guidance": request_guidance(record),
        "coverage": check_coverage(record.check_summary),
        "check": check_info(record),
        "check_facts": [
            (label, record.check_summary[key])
            for key, label in CHECK_FACTS
            if isinstance(record.check_summary, dict)
            and isinstance(record.check_summary.get(key), (str, int, float, bool))
        ],
        "history_facts": history_facts(record),
        "actions": [
            dict(action, label=ACTION_LABELS.get(action["action"], action["action"]))
            for action in record.actions or []
        ],
    }


def describe_link(link: ExportLink) -> dict:
    """What to show with a download link: its lifetime and checksums."""
    expires_at = link.expires_at
    if expires_at is None and isinstance(link.expires_in, int) and link.expires_in > 0:
        expires_at = now() + timedelta(seconds=link.expires_in)
    return {
        "link": link,
        "size_text": format_byte_size(link.size),
        "lifetime_text": format_duration(link.expires_in),
        "expires_at": expires_at,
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


def get_request(user, export_id) -> ExportRequest:
    """One of the user's requests, as the API has it now."""
    data = _send(
        lambda: api.get_export_request(export_id, user_email=_email(user)),
        {
            "not_found": "This download request was not found.",
            "export_unavailable": UNAVAILABLE_MESSAGE,
        },
    )
    record = _record(data)
    if record is None:
        raise ExportRequestFailed("export_unavailable", UNAVAILABLE_MESSAGE, 502)
    return record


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
            if state == "denied":
                message = (
                    "A reviewer did not release this file "
                    f"({deny_reason_message(error.extra.get('deny_reason'))})."
                )
            elif state == "expired":
                message = (
                    "This request has expired, so no download link can be issued. "
                    "Request the download again from the file manager."
                )
            else:
                message = (
                    "This request has not been released, so there is no download "
                    f"link ({STATE_LABELS.get(state, 'not released')})."
                )
            raise ExportRequestFailed(error.code, message, error.status) from error
        raise
    signed_url = data.get("signed_url")
    if not isinstance(signed_url, str) or not signed_url.startswith("https://"):
        raise ExportRequestFailed(
            "export_unavailable", LINK_MESSAGES["export_unavailable"], 502
        )
    return export_link_from(data)


# Staff side ----------------------------------------------------------------


def list_reviews(
    staff, state: str = "pending_release", cursor: Optional[str] = None
) -> dict:
    """One page of export requests in that state, oldest first, as staff see
    them: {"records", "total", "next_cursor"}. The cursor is the API's own,
    passed back as it gave it."""
    data = _send(
        lambda: api.list_export_reviews(
            staff_email=_email(staff),
            state=state,
            limit=REVIEW_PAGE_SIZE,
            cursor=cursor,
        ),
        REVIEW_MESSAGES,
    )
    exports = data.get("exports")
    if not isinstance(exports, list):
        raise ExportRequestFailed(
            "export_unavailable", REVIEW_MESSAGES["export_unavailable"], 502
        )
    total = data.get("total")
    next_cursor = data.get("next_cursor")
    return {
        "records": [record for record in map(_record, exports) if record is not None],
        "total": total
        if isinstance(total, int) and not isinstance(total, bool)
        else None,
        "next_cursor": next_cursor
        if isinstance(next_cursor, str) and next_cursor
        else None,
    }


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


def deny(
    staff, export_id, deny_reason: str, note: str = "", requester_note: str = ""
) -> ExportRequest:
    """note stays with staff; requester_note is shown to the requester."""
    return _decided(
        lambda: api.deny_export(
            export_id,
            staff_email=_email(staff),
            deny_reason=deny_reason,
            note=note,
            requester_note=requester_note,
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


def inspect(staff, export_id) -> ExportLink:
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
    return export_link_from(data)


# Notifications -------------------------------------------------------------


def _decision_message(record: ExportRequest) -> str:
    name = (record.filename or record.object_name or "a file")[:200]
    if record.state == "released":
        return (
            f'Your download request for "{name}" was released. Get the download '
            "link from your download requests."
        )
    if record.state == "refused":
        return (
            f'Your download request for "{name}" could not be completed: '
            f"{status_message(record)}"
        )
    return (
        f'Your download request for "{name}" was not released: '
        f"{deny_reason_message(record.deny_reason)}."
        f"{reviewer_note_text((record.deny_note or '')[:200])}"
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


def _first_notice(user, record: ExportRequest) -> bool:
    """Note that the user is told about the record's state; False when they
    were told before."""
    try:
        with transaction.atomic():
            ExportRequestNotice.objects.create(
                user=user, export_id=record.export_id, state=record.state
            )
    except IntegrityError:
        return False
    return True


def _notify_once(user, record: ExportRequest, url: str) -> None:
    """Tell the user about the record's state unless they were told before."""
    if _first_notice(user, record):
        _notify(user, _decision_message(record), url)


def _mail_decision(user, record: ExportRequest, request) -> None:
    """E-mail the user the decision on their request, at their portal account
    address. Never raises: the address is kept out of the log."""
    try:
        if not user.email:
            return
        released = record.state == "released"
        mailers.send_export_decision(
            get_current_site(request).domain,
            user,
            released=released,
            filename=record.filename or record.object_name or "a file",
            message=_decision_message(record),
            get_link_by=(
                _day(record.link_window_ends_at)
                if released and record.link_window_ends_at
                else ""
            ),
        )
    except Exception as error:
        logger.warning("Export decision e-mail not sent: %s", type(error).__name__)


def notify_decision(record: ExportRequest, request) -> None:
    """Tell the requester, in the portal's notifications and by e-mail, that a
    reviewer has just released or not released this request: `record` is the
    API's answer to the review call.

    The requester is the one portal user whose cloud identity email is the
    record's (case aside). When there is none, or more than one, nothing is
    done here and they are told when they next view the portal's environment
    pages, as is anyone already told. The e-mail is sent only here, with the
    first notice, so a repeated review and the page views send none; either of
    the two can fail without stopping the other. Never raises.
    """
    try:
        if record.state not in NOTIFY_STATES or not record.user_email:
            return
        identities = list(
            CloudIdentity.objects.filter(
                email__iexact=record.user_email
            ).select_related("user")[:2]
        )
        if len(identities) != 1:
            return
        user = identities[0].user
        if not _first_notice(user, record):
            return
        try:
            _notify(
                user,
                _decision_message(record),
                reverse("shared_bucket_export_requests"),
            )
        finally:
            _mail_decision(user, record, request)
    except Exception:
        logger.warning("Export decision not notified at review", exc_info=True)


def notify_decisions(user, records: Optional[list] = None) -> None:
    """Tell the user, in the portal's notifications, about each request of
    theirs that was released or not released since they were last told, and
    about a request they were told was being checked that was then refused
    (the copy for review failed).

    A reviewer's decision made in the portal is told at once, and by e-mail
    (notify_decision). The API sends the portal no events, so the user's
    requests are also read when they view the portal's environment pages: at
    most every few minutes unless the records are passed in. Never raises.
    """
    try:
        if records is None:
            key = NOTIFICATION_POLL_CACHE_KEY.format(user_id=user.pk)
            if cache.get(key):
                return
            cache.set(key, True, NOTIFICATION_POLL_SECONDS)
            records = list_requests(user)
        url = reverse("shared_bucket_export_requests")
        seen_checking = {
            str(export_id)
            for export_id in ExportRequestNotice.objects.filter(
                user=user, state="checking"
            ).values_list("export_id", flat=True)
        }
        for record in records:
            if record.state not in NOTIFY_STATES and not (
                record.state in NOTIFY_AFTER_CHECKING
                and record.export_id in seen_checking
            ):
                continue
            _notify_once(user, record, url)
    except Exception as error:
        # The class only: the failure can carry a call that names the user.
        logger.warning(
            "Export decision notifications not refreshed: %s", type(error).__name__
        )


def notify_decisions_if_enabled(user) -> None:
    """notify_decisions on a page that is not about downloads at all.

    Only where download is switched on: the settings are cached and fail
    closed, so a site with download off makes no export call from these
    pages.
    """
    if get_export_settings().enabled:
        notify_decisions(user)
