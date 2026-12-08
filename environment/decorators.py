import json
import logging
from functools import wraps
from typing import Callable

import requests
from django.contrib import messages
from django.shortcuts import render

from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.db.models import Model
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_http_methods

from environment.exceptions import InvalidApiResponse
from environment.utilities import (
    _handle_api_error,
    user_has_access_billing_account,
    user_has_cloud_identity,
)

View = Callable[[HttpRequest], HttpResponse]

User = Model


def _redirect_view_if_user(
    predicate: Callable[[User], bool], redirect_url: str, message: str = None
):
    def wrapper(view: View) -> View:
        @wraps(view)
        def wrapped_view(request: HttpRequest, *args, **kwargs) -> HttpResponse:
            if predicate(request.user):
                if message:
                    messages.info(request, message)
                return redirect(redirect_url)
            return view(request, *args, **kwargs)

        return wrapped_view

    return wrapper


def console_permission_required(perm):
    # decorator from physionet to add  required permissions to views -
    # they are needed to properly handle admin console views
    def wrapper(view):
        view = permission_required(perm, raise_exception=True)(view)
        view.required_permission = perm
        return view

    return wrapper


def try_except_context_wrapper():
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            try:
                return view(request, *args, **kwargs)
            except Exception as error:
                context = {"error_massage": error, "last_path": request.path}
                return render(request, "environment/error_template.html", context)

        return wrapper

    return decorator


try_except_context_decorator = try_except_context_wrapper()

cloud_identity_required = _redirect_view_if_user(
    lambda u: not user_has_cloud_identity(u), "identity_provisioning"
)


def _user_has_billing_account_access(user):
    """Check if user has billing account access. Local import to avoid circular dependency."""
    from environment.services import get_billing_accounts_list

    return user_has_access_billing_account(get_billing_accounts_list(user))


billing_account_required = _redirect_view_if_user(
    lambda u: not _user_has_billing_account_access(u),
    "research_environments",
    "You have to have access to at least one billing account in order to create a workspace. Visit the Billing tab for more information.",
)


CLIENT_USER_ID_FIELD = "user_id"


def _client_supplied_user_ids(request: HttpRequest) -> list:
    """Every `user_id` the client sent, in the query string or a JSON body."""
    supplied = request.GET.getlist(CLIENT_USER_ID_FIELD)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        try:
            body = json.loads(request.body or b"null")
        except (ValueError, UnicodeDecodeError):
            body = None
        if isinstance(body, dict) and CLIENT_USER_ID_FIELD in body:
            supplied.append(body[CLIENT_USER_ID_FIELD])
        if request.content_type in (
            "application/x-www-form-urlencoded",
            "multipart/form-data",
        ):
            supplied.extend(request.POST.getlist(CLIENT_USER_ID_FIELD))
    return [value for value in supplied if value not in (None, "")]


def session_user_only(view: View) -> View:
    """The acting user is always the signed-in user (`request.user`).

    A client may still send `user_id`, but only its own: any other value is
    refused with 403 before the view runs, so no view can act for someone else.
    """

    @wraps(view)
    def wrapped_view(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        own_id = str(getattr(request.user, "pk", None))
        if any(str(value) != own_id for value in _client_supplied_user_ids(request)):
            return JsonResponse(
                {"error": "user_id does not match the signed-in user"}, status=403
            )
        return view(request, *args, **kwargs)

    wrapped_view.session_user_only = True
    return wrapped_view


require_PATCH = require_http_methods(["PATCH"])


require_DELETE = require_http_methods(["DELETE"])


require_POST = require_http_methods(["POST"])


logger = logging.getLogger(__name__)


def handle_api_error(
    operation_name: str,
    exception_class,
    additional_context_func: Callable = None,
):
    """
    Decorator that handles API errors automatically.

    IMPORTANT: This decorator ONLY handles errors. It always returns the raw Response object.
    The decorated function is responsible for calling response.json() when needed.

    Args:
        operation_name: Human-readable name of the operation
        exception_class: The exception class to raise on error
        additional_context_func: Optional function that takes function args/kwargs and returns additional context dict

    The decorated function must return a response object with .ok attribute.
    """

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            def build_additional_context():
                additional_context = {}
                if additional_context_func:
                    try:
                        additional_context = additional_context_func(*args, **kwargs)
                    except Exception as e:
                        logger.warning(
                            f"Failed to generate additional context for {operation_name}: {e}"
                        )
                return additional_context

            try:
                response = func(*args, **kwargs)
            except requests.exceptions.JSONDecodeError as e:
                # A non-JSON body means the response didn't come from the API itself
                # (e.g. the load balancer's HTML error page while the API restarts).
                logger.exception(
                    f"{operation_name} received a non-JSON response from the API"
                )
                raise exception_class(
                    f"{operation_name} failed because the service was temporarily "
                    "unavailable. Please try again."
                ) from e
            except InvalidApiResponse as e:
                # Raised by validated_json inside the function, before it parses
                # the body: either an error status (route through the standard
                # error handler, which raises exception_class with the API's own
                # message) or a success status whose body has the wrong shape.
                if e.response is not None and not e.response.ok:
                    _handle_api_error(
                        e.response,
                        operation_name,
                        exception_class,
                        build_additional_context(),
                    )
                logger.error(
                    f"{operation_name} received an unexpected response shape: {e.reason}"
                )
                raise exception_class(
                    f"{operation_name} failed because the service returned an "
                    "unexpected response. Please try again."
                ) from e

            # Check if response indicates an error
            if hasattr(response, "ok") and not response.ok:
                # Use existing error handler
                _handle_api_error(
                    response,
                    operation_name,
                    exception_class,
                    build_additional_context(),
                )

            # Always return the raw response - function handles JSON parsing
            return response

        return wrapper

    return decorator
