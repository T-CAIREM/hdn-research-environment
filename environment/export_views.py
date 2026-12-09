"""Pages for model export requests held for staff release.

Requesters list their own requests, follow one while it is checked and
copied for review (pages ask for its state now and then; nothing is held
open), and get the link of a released one: a page with the link, its lifetime
and checksums, which the browser or a download tool fetches from storage
directly. Staff with the `environment.review_model_exports` permission review
held requests in the console: inspect the platform's copy, release or deny.
Every action is a POST with CSRF protection; export ids come from the URL as
UUIDs and the API confirms each one against the signed-in person.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils.dateformat import format as date_format
from django.utils.timezone import localtime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

import environment.export_requests as export_requests
from environment.services import parse_api_datetime
from environment.decorators import cloud_identity_required, console_permission_required
from environment.export_requests import ExportRequestFailed
from environment.forms import ExportDenyForm, ExportReleaseForm

REVIEW_PERMISSION = "environment.review_model_exports"

# Said of a state the portal has no words for, in place of the API's own
# string: the messages framework renders a message as it came.
DECIDED_LABEL = "already decided"


# Requester -----------------------------------------------------------------


@require_GET
@login_required
@cloud_identity_required
def export_requests_list(request):
    """The signed-in user's download requests. Requests not accepted because
    of a limit (each repeat makes one) are counted, and listed only on
    request, so they do not bury the others."""
    error = None
    try:
        records = export_requests.list_requests(request.user)
    except ExportRequestFailed as failure:
        records, error = [], str(failure)
    else:
        export_requests.notify_decisions(request.user, records)
    show_all = request.GET.get("show") == "all"
    limited = [record for record in records if export_requests.is_limit_refusal(record)]
    if not show_all:
        records = [
            record for record in records if not export_requests.is_limit_refusal(record)
        ]
    return render(
        request,
        "environment/export_requests.html",
        {
            "requests": [export_requests.describe(record) for record in records],
            "error": error,
            "show_all": show_all,
            "limited_count": len(limited),
        },
    )


@never_cache
@require_GET
@login_required
@cloud_identity_required
def export_request_status(request, export_id):
    """The state of one of the user's requests, for a page that follows it
    while it is being checked and copied."""
    try:
        record = export_requests.get_request(request.user, export_id)
    except ExportRequestFailed as failure:
        return JsonResponse(
            {
                "error": failure.code,
                "message": str(failure),
                "done": failure.status == 404,
            },
            status=failure.status,
        )
    return JsonResponse(export_requests.status_payload(record))


@never_cache
@require_POST
@login_required
@cloud_identity_required
def export_request_link(request, export_id):
    """Ask the API for the download link of a released request, now, and show
    it with its lifetime. The file comes from storage, not through the
    portal."""
    try:
        link = export_requests.request_link(request.user, export_id)
    except ExportRequestFailed as failure:
        messages.error(request, str(failure))
        return redirect("shared_bucket_export_requests")
    return render(
        request, "environment/export_link.html", export_requests.describe_link(link)
    )


# Staff ---------------------------------------------------------------------


@require_GET
@login_required
@cloud_identity_required
@console_permission_required(REVIEW_PERMISSION)
def export_review_queue(request):
    state = request.GET.get("state") or "pending_release"
    if state not in export_requests.REVIEW_STATES:
        state = "pending_release"
    # The API's paging cursor, passed back as the API gave it; the API checks it.
    cursor = request.GET.get("cursor") or None
    if cursor is not None and (len(cursor) > 500 or not cursor.isprintable()):
        cursor = None
    error = None
    page = {"records": [], "total": None, "next_cursor": None}
    try:
        page = export_requests.list_reviews(request.user, state, cursor)
    except ExportRequestFailed as failure:
        error = (
            "That page of the queue no longer exists. Start again from the first "
            "page."
            if failure.code == "not_found" and cursor
            else str(failure)
        )
    return render(
        request,
        "environment/admin/export_review_queue.html",
        {
            "requests": [
                export_requests.describe(record) for record in page["records"]
            ],
            "total": page["total"],
            "next_cursor": page["next_cursor"],
            "paged": cursor is not None,
            "state": state,
            "states": [
                (name, export_requests.STATE_LABELS[name])
                for name in export_requests.REVIEW_STATES
            ],
            "error": error,
        },
    )


@require_GET
@login_required
@cloud_identity_required
@console_permission_required(REVIEW_PERMISSION)
def export_review_detail(request, export_id):
    try:
        record = export_requests.get_review(request.user, export_id)
    except ExportRequestFailed as failure:
        if failure.code == "not_found":
            raise Http404()
        # Anything else, an API without the export routes included, degrades
        # with a message, as the queue and the requester's pages do.
        return render(
            request,
            "environment/admin/export_review_detail.html",
            {"error": str(failure)},
        )
    return render(
        request,
        "environment/admin/export_review_detail.html",
        {
            "request_info": export_requests.describe(record),
            # Both forms have a `note` field: give each its own element ids so
            # the labels point at the right box.
            "release_form": ExportReleaseForm(auto_id="id_release_%s"),
            "deny_form": ExportDenyForm(auto_id="id_deny_%s"),
            "deny_labels": dict(export_requests.DENY_REASONS),
        },
    )


def _review_failure(request, failure: ExportRequestFailed, export_id) -> None:
    """Show why a review action was not done. When another reviewer already
    decided, say when; the request page names the reviewer."""
    if failure.code == "not_pending":
        state = failure.extra.get("state")
        decided_at = parse_api_datetime(failure.extra.get("decided_at"))
        if not isinstance(state, str):
            # An answer without the decision: read the record.
            try:
                record = export_requests.get_review(request.user, export_id)
            except ExportRequestFailed:
                messages.error(request, "This request has already been decided.")
                return
            state, decided_at = record.state, record.reviewed_at
        when = (
            date_format(localtime(decided_at), "j F Y, H:i")
            if decided_at
            else "an unknown time"
        )
        messages.error(
            request,
            "This request is no longer waiting for release: "
            f"{export_requests.STATE_LABELS.get(state) or DECIDED_LABEL} on {when}.",
        )
        return
    if failure.code == "not_inspectable":
        state = failure.extra.get("state")
        messages.error(
            request,
            f"{failure} This request is "
            f"{export_requests.STATE_LABELS.get(state, 'in another state').lower()}.",
        )
        return
    messages.error(request, str(failure))


@require_POST
@login_required
@cloud_identity_required
@console_permission_required(REVIEW_PERMISSION)
def export_review_release(request, export_id):
    form = ExportReleaseForm(request.POST)
    if not form.is_valid():
        messages.error(request, "The note is too long.")
        return redirect("export_review_detail", export_id=export_id)
    try:
        record = export_requests.release(
            request.user, export_id, form.cleaned_data["note"]
        )
    except ExportRequestFailed as failure:
        _review_failure(request, failure, export_id)
    else:
        export_requests.notify_decision(record, request)
        messages.success(
            request,
            "Released. The requester can now get the download link and is told "
            "in the portal.",
        )
    return redirect("export_review_detail", export_id=export_id)


@require_POST
@login_required
@cloud_identity_required
@console_permission_required(REVIEW_PERMISSION)
def export_review_deny(request, export_id):
    form = ExportDenyForm(request.POST)
    if not form.is_valid():
        messages.error(request, export_requests.REVIEW_MESSAGES["invalid_deny_reason"])
        return redirect("export_review_detail", export_id=export_id)
    try:
        record = export_requests.deny(
            request.user,
            export_id,
            form.cleaned_data["deny_reason"],
            note=form.cleaned_data["note"],
            requester_note=form.cleaned_data["requester_note"],
        )
    except ExportRequestFailed as failure:
        _review_failure(request, failure, export_id)
    else:
        export_requests.notify_decision(record, request)
        messages.success(request, "Not released. The requester is told in the portal.")
    return redirect("export_review_detail", export_id=export_id)


@never_cache
@require_POST
@login_required
@cloud_identity_required
@console_permission_required(REVIEW_PERMISSION)
def export_review_inspect(request, export_id):
    """Show the reviewer a short-lived link to the platform's copy. The API
    records the issue; the portal keeps nothing."""
    try:
        link = export_requests.inspect(request.user, export_id)
    except ExportRequestFailed as failure:
        _review_failure(request, failure, export_id)
        return redirect("export_review_detail", export_id=export_id)
    return render(
        request,
        "environment/admin/export_review_inspect.html",
        dict(export_requests.describe_link(link), export_id=export_id),
    )
