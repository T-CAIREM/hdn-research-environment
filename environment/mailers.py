from typing import Iterable

from django.apps import apps
from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Model
from django.template import loader
from django.urls import reverse
from django.utils.html import strip_tags

from environment.models import BillingAccountSharingInvite, BucketSharingInvite

PublishedProject = apps.get_model("project", "PublishedProject")

User = Model


def _one_line(value, limit: int) -> str:
    """The text on one line, without control characters, at most `limit`
    characters: file names and notes are written by users, and a subject must
    not carry a line break."""
    printable = "".join(char if char.isprintable() else " " for char in str(value))
    return " ".join(printable.split())[:limit]


def send_billing_sharing_confirmation(
    site_domain: str, invite: BillingAccountSharingInvite
):
    confirmation_path = (
        reverse("confirm_billing_account_sharing") + f"?token={invite.token}"
    )
    subject = f"{settings.SITE_NAME} Billing Account Shared"
    email_context = {
        "site_name": settings.SITE_NAME,
        "signature": settings.EMAIL_SIGNATURE,
        "confirmation_url": f"https://{site_domain}{confirmation_path}",
    }
    html_body = loader.render_to_string(
        "environment/email/billing_sharing_confirmation.html", email_context
    )
    text_body = strip_tags(html_body)
    return send_mail(
        subject,
        text_body,
        settings.DEFAULT_FROM_EMAIL,
        [invite.user_contact_email],
        fail_silently=False,
        html_message=html_body,
    )


def send_bucket_sharing_confirmation(site_domain: str, invite: BucketSharingInvite):
    confirmation_path = reverse("confirm_bucket_sharing") + f"?token={invite.token}"
    subject = f"{settings.SITE_NAME}  GCP Bucket Shared"
    email_context = {
        "site_name": settings.SITE_NAME,
        "signature": settings.EMAIL_SIGNATURE,
        "confirmation_url": f"https://{site_domain}{confirmation_path}",
    }
    html_body = loader.render_to_string(
        "environment/email/bucket_sharing_confirmation.html", email_context
    )
    text_body = strip_tags(html_body)
    return send_mail(
        subject,
        text_body,
        settings.DEFAULT_FROM_EMAIL,
        [invite.user_contact_email],
        fail_silently=False,
        html_message=html_body,
    )


def send_environment_access_expired(
    user: User,
    projects: Iterable[PublishedProject],
    removed_collaboration_projects: Iterable[PublishedProject] = (),
):
    """Tell the user which of their workbenches were stopped, and which shared
    workbenches they were removed from, because their data access expired."""
    subject = f"{settings.SITE_NAME} Environment Access Expired"
    email_context = {
        "signature": settings.EMAIL_SIGNATURE,
        "projects": projects,
        "removed_collaboration_projects": removed_collaboration_projects,
    }
    body = loader.render_to_string(
        "environment/email/environment_access_expired.html", email_context
    )
    send_mail(
        subject, body, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False
    )


def send_export_decision(
    site_domain: str,
    user: User,
    released: bool,
    filename: str,
    message: str,
    get_link_by: str = "",
):
    """Tell the user by e-mail that a reviewer released or did not release
    their download request. The e-mail names the page of their download
    requests; it never carries a download link."""
    requests_path = reverse("shared_bucket_export_requests")
    outcome = "Released" if released else "Not Released"
    subject = (
        f"{settings.SITE_NAME} Download Request {outcome}: "
        f"{_one_line(filename, 100)}"
    )
    email_context = {
        "signature": settings.EMAIL_SIGNATURE,
        "message": _one_line(message, 700),
        "get_link_by": get_link_by,
        "requests_url": f"https://{site_domain}{requests_path}",
    }
    body = loader.render_to_string(
        "environment/email/export_decision.html", email_context
    )
    send_mail(
        subject, body, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False
    )
