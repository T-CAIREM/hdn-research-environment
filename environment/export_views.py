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
from environment.decorators import cloud_identity_required, console_permission_required
from environment.export_requests import ExportRequestFailed
from environment.forms import ExportDenyForm, ExportReleaseForm

REVIEW_PERMISSION = "environment.review_model_exports"


# Requester -----------------------------------------------------------------


@require_GET
@login_required
@cloud_identity_required
def export_requests_list(request):
    """The signed-in user's download requests."""
    error = None
    try:
        records = export_requests.list_requests(request.user)
    except ExportRequestFailed as failure:
        records, error = [], str(failure)
    else:
        export_requests.notify_decisions(request.user, records)
    return render(
        request,
        "environment/export_requests.html",
        {
            "requests": [export_requests.describe(record) for record in records],
            "error": error,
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
    error = None
    try:
        records = export_requests.list_reviews(request.user, state)
    except ExportRequestFailed as failure:
        records, error = [], str(failure)
    return render(
        request,
        "environment/admin/export_review_queue.html",
        {
            "requests": [export_requests.describe(record) for record in records],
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
        if failure.status == 404:
            raise Http404()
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
            "release_form": ExportReleaseForm(),
            "deny_form": ExportDenyForm(),
            "deny_labels": dict(export_requests.DENY_REASONS),
        },
    )


def _review_failure(request, failure: ExportRequestFailed, export_id) -> None:
    """Show why a review action was not done. When another reviewer already
    decided, say who and when."""
    if failure.code == "not_pending":
        try:
            record = export_requests.get_review(request.user, export_id)
        except ExportRequestFailed:
            messages.error(request, "This request has already been decided.")
            return
        when = (
            date_format(localtime(record.reviewed_at), "j F Y, H:i")
            if record.reviewed_at
            else "an unknown time"
        )
        messages.error(
            request,
            "This request was already decided: "
            f"{export_requests.STATE_LABELS.get(record.state, record.state)} "
            f"by {record.reviewed_by or 'another reviewer'} on {when}.",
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
        export_requests.release(request.user, export_id, form.cleaned_data["note"])
    except ExportRequestFailed as failure:
        _review_failure(request, failure, export_id)
    else:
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
        export_requests.deny(
            request.user,
            export_id,
            form.cleaned_data["deny_reason"],
            form.cleaned_data["note"],
        )
    except ExportRequestFailed as failure:
        _review_failure(request, failure, export_id)
    else:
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
