"""Upload links for shared buckets: an empty file is refused before the API is
asked, and an API refusal is answered as JSON, never as a server error."""

import json
from unittest import skipIf
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

from environment.tests.test_workspace_ownership import create_user

API = "environment.api.generate_signed_url"


def api_answer(status_code, body):
    response = MagicMock()
    response.ok = 200 <= status_code < 300
    response.status_code = status_code
    response.content = json.dumps(body).encode()
    response.json.return_value = body
    response.text = json.dumps(body)
    response.headers = {}
    return response


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class UploadLinkTestCase(TestCase):
    def setUp(self):
        self.user = create_user("member")
        self.client.force_login(self.user)

    def form(self, size, filename="dir/model.pt"):
        return self.client.post(
            reverse("generate_bucket_signed_url", args=["bucket"]),
            {"size": size, "filename": filename},
        )

    def json(self, body):
        return self.client.post(
            reverse("react_views.generate_signed_url", args=["bucket"]),
            data=json.dumps(body) if not isinstance(body, str) else body,
            content_type="application/json",
        )

    def test_an_empty_file_is_refused_before_the_api(self):
        with patch(API) as api:
            for response in (
                self.form(0),
                self.json({"size": 0, "filename": "model.pt"}),
            ):
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json(), {"error": "Empty files cannot be uploaded."}
                )
        api.assert_not_called()

    def test_malformed_requests_are_400(self):
        with patch(API) as api:
            for response in (
                self.form("x"),
                self.form(5, filename=""),
                self.json({"filename": "model.pt"}),
                self.json({"size": "x", "filename": "model.pt"}),
                self.json({"size": 5}),
                self.json("not json"),
                self.json([1, 2]),
            ):
                self.assertEqual(response.status_code, 400, response.content)
        api.assert_not_called()

    def test_api_refusals_are_answered_as_json(self):
        for answer, status, message in (
            (
                api_answer(
                    400,
                    {"error": "ValidationError {'size': ['Must be greater than 0.']}"},
                ),
                400,
                "The upload was not accepted. Check the file and try again.",
            ),
            (
                api_answer(403, {"error": "not_authorized"}),
                403,
                "You do not have permission to upload to this bucket.",
            ),
            (
                api_answer(404, {"error": "not_found"}),
                404,
                "This bucket was not found.",
            ),
            (
                api_answer(500, {"error": "boom"}),
                503,
                "Uploading is not available right now. Please try again later.",
            ),
        ):
            with patch(API, return_value=answer):
                for response in (
                    self.form(5),
                    self.json({"size": 5, "filename": "model.pt"}),
                ):
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.json(), {"error": message})

    def test_an_issued_link_is_returned(self):
        with patch(
            API,
            return_value=api_answer(200, {"signed_url": "https://storage.example/u"}),
        ) as api:
            response = self.form(5)
        self.assertEqual(response.json(), {"signed_url": "https://storage.example/u"})
        self.assertEqual(api.call_args.kwargs["size"], 5)

    def test_the_dropzone_refuses_an_empty_file(self):
        page = render_to_string(
            "environment/shared_bucket_files.html",
            {
                "shared_bucket_name": "b",
                "bucket_content": [],
                "current_dir_path": "",
                "parent_dir": "",
                "can_write": True,
                "export_enabled": False,
            },
        )
        self.assertIn("if (file.size === 0) {", page)
        self.assertIn('done("Empty files cannot be uploaded.");', page)
        self.assertIn("answer.detail || answer.error ||", page)
