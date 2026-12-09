"""Download (export) of model files from the shared-bucket file manager."""

import json
from unittest import skipIf

import requests
from unittest.mock import Mock, patch

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from environment.deserializers import deserialize_shared_bucket_objects
from environment.entities import (
    ExportLink,
    ExportRefusal,
    ExportSettings,
    SharedBucket,
    SharedBucketObject,
)
from environment.services import (
    DEFAULT_EXPORT_EXTENSIONS,
    EXPORT_REFUSAL_CODES,
    EXPORT_SETTINGS_CACHE_KEY,
    can_write_shared_bucket,
    export_refusal_message,
    export_result_payload,
    format_byte_size,
    get_export_settings,
    parse_export_request,
    request_shared_bucket_export,
)
from environment.tests.test_acting_user import (
    create_user_with_cloud_identity,
    make_shared_workspaces,
)

BUCKET = "owner-bucket"
SETTINGS = ExportSettings(
    enabled=True, allowed_extensions=[".pt", ".rds"], max_bytes=5 * 1024**3
)


def api_response(status_code, body):
    response = Mock()
    response.status_code = status_code
    response.ok = 200 <= status_code < 400
    if isinstance(body, Exception):
        response.json.side_effect = body
    else:
        response.json.return_value = body
    return response


def listing(exportable=True, export_refusal=None, name="model.pt"):
    return [
        SharedBucketObject(
            type="file",
            name=name,
            full_path=f"runs/{name}",
            size="1 MB",
            modification_time="2026-12-08",
            size_bytes=1048576,
            generation=1765200000000000,
            exportable=exportable,
            export_refusal=export_refusal,
        ),
        SharedBucketObject(type="directory", name="runs", full_path="runs/"),
    ]


class FormatByteSizeTestCase(TestCase):
    def test_sizes(self):
        self.assertEqual(format_byte_size(5 * 1024**3), "5 GB")
        self.assertEqual(format_byte_size(1536 * 1024), "1.5 MB")
        self.assertEqual(format_byte_size(512), "512 bytes")
        self.assertEqual(format_byte_size(None), "")


class ParseExportRequestTestCase(TestCase):
    def test_valid_and_invalid_values(self):
        self.assertEqual(parse_export_request("a/model.pt", "12"), ("a/model.pt", 12))
        self.assertEqual(parse_export_request("model.pt", None), ("model.pt", None))
        self.assertEqual(parse_export_request("model.pt", ""), ("model.pt", None))
        self.assertEqual(parse_export_request("model.pt", 5), ("model.pt", 5))
        for full_path, generation in (
            ("", None),
            (None, None),
            ("dir/", None),
            (["model.pt"], None),
            ("model.pt", "abc"),
            ("model.pt", "-1"),
        ):
            self.assertEqual(
                parse_export_request(full_path, generation),
                (None, None),
                (full_path, generation),
            )


class DeserializeListingTestCase(TestCase):
    def test_export_fields_are_read(self):
        objects = deserialize_shared_bucket_objects(
            [
                {
                    "type": "file",
                    "name": "model.pt",
                    "full_path": "model.pt",
                    "size": "1 MB",
                    "modification_time": "2026-12-08",
                    "size_bytes": 1048576,
                    "generation": 17,
                    "exportable": True,
                    "export_refusal": None,
                }
            ]
        )
        self.assertTrue(objects[0].exportable)
        self.assertEqual(objects[0].generation, 17)
        self.assertEqual(objects[0].size_bytes, 1048576)

    def test_older_listing_marks_nothing_downloadable(self):
        objects = deserialize_shared_bucket_objects(
            [
                {
                    "type": "file",
                    "name": "model.pt",
                    "full_path": "model.pt",
                    "size": "1 MB",
                    "modification_time": "2026-12-08",
                },
                {"type": "directory", "name": "runs", "full_path": "runs/"},
            ]
        )
        self.assertFalse(objects[0].exportable)
        self.assertIsNone(objects[0].generation)
        self.assertFalse(objects[1].exportable)

    def test_only_a_true_flag_counts(self):
        objects = deserialize_shared_bucket_objects(
            [
                {
                    "type": "file",
                    "name": "m.pt",
                    "full_path": "m.pt",
                    "exportable": "yes",
                }
            ]
        )
        self.assertFalse(objects[0].exportable)


class ExportSettingsTestCase(TestCase):
    def setUp(self):
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)

    def tearDown(self):
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)

    @patch("environment.api.get_export_settings")
    def test_reads_settings_from_the_api_and_caches_them(self, mock_get):
        mock_get.return_value = api_response(
            200,
            {
                "enabled": True,
                "allowed_extensions": [".pt", ".onnx"],
                "max_bytes": 1024**3,
                "link_expiry_seconds": 900,
            },
        )
        first = get_export_settings()
        second = get_export_settings()
        self.assertEqual(first.allowed_extensions, [".pt", ".onnx"])
        self.assertEqual(first.max_bytes, 1024**3)
        self.assertTrue(first.enabled)
        self.assertEqual(second, first)
        mock_get.assert_called_once()

    @patch("environment.api.get_export_settings")
    def test_settings_that_cannot_be_read_report_download_unavailable(self, mock_get):
        for response in (
            api_response(404, {"error": "not found"}),
            api_response(503, {"error": "export_unavailable"}),
            api_response(200, ["unexpected"]),
            api_response(200, ValueError("not json")),
        ):
            cache.delete(EXPORT_SETTINGS_CACHE_KEY)
            mock_get.return_value = response
            result = get_export_settings()
            self.assertFalse(result.enabled)
            self.assertEqual(result.allowed_extensions, list(DEFAULT_EXPORT_EXTENSIONS))
            self.assertEqual(result.max_bytes, 5 * 1024**3)

    @patch("environment.api.get_export_settings", side_effect=ConnectionError())
    def test_api_error_reports_download_unavailable(self, _mock_get):
        result = get_export_settings()
        self.assertFalse(result.enabled)
        self.assertEqual(result.max_bytes, 5 * 1024**3)

    @patch("environment.api.get_export_settings")
    def test_api_reporting_export_off(self, mock_get):
        mock_get.return_value = api_response(
            200,
            {
                "enabled": False,
                "allowed_extensions": [".pt"],
                "max_bytes": 1024,
                "link_expiry_seconds": 900,
            },
        )
        self.assertFalse(get_export_settings().enabled)


class RequestSharedBucketExportTestCase(TestCase):
    def setUp(self):
        self.user = Mock()
        self.user.cloud_identity.email = "owner@example.com"
        cache.set(EXPORT_SETTINGS_CACHE_KEY, SETTINGS, 60)

    def tearDown(self):
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)

    @patch("environment.api.export_shared_bucket_file")
    def test_success_returns_the_link(self, mock_export):
        mock_export.return_value = api_response(
            200,
            {
                "export_id": "e-1",
                "signed_url": "https://storage.example/copy",
                "expires_in": 900,
                "filename": "model.pt",
                "size": 10,
                "format": "pytorch",
            },
        )
        result = request_shared_bucket_export(
            BUCKET, "runs/model.pt", self.user, generation=7
        )
        self.assertIsInstance(result, ExportLink)
        self.assertEqual(result.signed_url, "https://storage.example/copy")
        self.assertEqual(result.export_id, "e-1")
        mock_export.assert_called_once_with(
            bucket_name=BUCKET,
            full_path="runs/model.pt",
            user_email="owner@example.com",
            generation=7,
        )

    @patch("environment.api.export_shared_bucket_file")
    def test_each_refusal_code_has_its_own_message(self, mock_export):
        messages = set()
        for code, status in (
            ("not_authorized", 403),
            ("not_a_shared_bucket", 403),
            ("not_found", 404),
            ("format_not_allowed", 422),
            ("signature_mismatch", 422),
            ("content_refused", 422),
            ("too_large", 413),
            ("not_checkable", 422),
            # Only ever stored on a record, but worded like the rest.
            ("validator_failed", 422),
            ("quota_exceeded", 429),
            ("validation_failures_exceeded", 429),
            ("too_many_pending", 429),
            ("export_denied", 409),
            ("export_busy", 503),
            ("export_unavailable", 503),
        ):
            mock_export.return_value = api_response(
                status, {"error": code, "message": "api text", "export_id": "e-2"}
            )
            result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
            self.assertIsInstance(result, ExportRefusal)
            self.assertEqual(result.code, code)
            self.assertEqual(result.status, status)
            self.assertEqual(result.export_id, "e-2")
            self.assertTrue(result.message)
            messages.add(result.message)
        self.assertEqual(len(messages), len(EXPORT_REFUSAL_CODES))

    def test_messages_name_the_formats_and_size(self):
        self.assertIn(
            ".pt, .rds", export_refusal_message("format_not_allowed", SETTINGS)
        )
        self.assertIn("5 GB", export_refusal_message("too_large", SETTINGS))
        self.assertIn(
            "3 minutes",
            export_refusal_message("quota_exceeded", SETTINGS, retry_after_seconds=150),
        )
        self.assertIn("later", export_refusal_message("quota_exceeded", SETTINGS))

    @patch("environment.api.export_shared_bucket_file")
    def test_quota_refusal_carries_retry_after(self, mock_export):
        mock_export.return_value = api_response(
            429,
            {"error": "quota_exceeded", "export_id": "e", "retry_after_seconds": 60},
        )
        result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.retry_after_seconds, 60)
        payload, status = export_result_payload(result)
        self.assertEqual(status, 429)
        self.assertEqual(payload["retry_after_seconds"], 60)

    @patch("environment.api.export_shared_bucket_file")
    def test_unknown_or_malformed_answers_are_unavailable(self, mock_export):
        for response in (
            api_response(403, {"error": "caller_not_allowed"}),
            api_response(400, {"error": "ValidationError, {...}"}),
            api_response(502, ValueError("html error page")),
            api_response(200, {"no_link": True}),
        ):
            mock_export.return_value = response
            result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
            self.assertIsInstance(result, ExportRefusal)
            self.assertEqual(result.code, "export_unavailable")
            self.assertGreaterEqual(result.status, 400)

    @patch("environment.api.export_shared_bucket_file", side_effect=OSError())
    def test_transport_error_is_unavailable(self, _mock_export):
        result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.code, "export_unavailable")
        self.assertEqual(result.status, 503)
        self.assertIn("not available right now", result.message)
        self.assertIsNone(result.retry_after_seconds)
        self.assertNotIn("retry", export_result_payload(result)[0])

    @patch("environment.api.export_shared_bucket_file")
    def test_file_still_being_prepared(self, mock_export):
        mock_export.return_value = api_response(
            503,
            {
                "error": "export_unavailable",
                "message": "x",
                "export_id": "e",
                "retry_after_seconds": 30,
            },
        )
        with self.assertLogs("environment.services", level="INFO") as logs:
            result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.code, "export_unavailable")
        self.assertEqual(
            result.message,
            "The file is being prepared for download. Try again in a moment "
            "(about 30 seconds).",
        )
        payload, status = export_result_payload(result)
        self.assertEqual(status, 503)
        self.assertEqual(payload["retry_after_seconds"], 30)
        self.assertEqual(payload["export_id"], "e")
        self.assertIs(payload["retry"], True)
        # Logged as a wait, not as a refusal.
        self.assertTrue(all("INFO" in line for line in logs.output))
        self.assertNotIn("refused", "\n".join(logs.output))

    @patch(
        "environment.api.export_shared_bucket_file",
        side_effect=requests.exceptions.ReadTimeout(),
    )
    def test_timeout_asks_to_try_again(self, _mock_export):
        result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.code, "export_unavailable")
        self.assertEqual(result.status, 503)
        self.assertEqual(result.retry_after_seconds, 60)
        self.assertIn("being prepared", result.message)
        self.assertIn("about a minute", result.message)
        self.assertIs(export_result_payload(result)[0]["retry"], True)

    @patch("environment.api.export_shared_bucket_file")
    def test_busy_answer_is_a_notice_to_try_again(self, mock_export):
        mock_export.return_value = api_response(
            503,
            {
                "error": "export_busy",
                "message": "x",
                "export_id": "e",
                "retry_after_seconds": 5,
            },
        )
        with self.assertLogs("environment.services", level="INFO") as logs:
            result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.code, "export_busy")
        self.assertEqual(
            result.message,
            "Exports are busy right now; try again in a moment (about 5 seconds).",
        )
        payload, status = export_result_payload(result)
        self.assertEqual(status, 503)
        self.assertIs(payload["retry"], True)
        self.assertEqual(payload["retry_after_seconds"], 5)
        self.assertTrue(all("INFO" in line for line in logs.output))
        self.assertNotIn("refused", "\n".join(logs.output))

    @patch("environment.api.export_shared_bucket_file")
    def test_file_that_could_not_be_checked_is_a_refusal(self, mock_export):
        mock_export.return_value = api_response(
            422, {"error": "not_checkable", "message": "x", "export_id": "e"}
        )
        result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.code, "not_checkable")
        self.assertEqual(result.status, 422)
        self.assertEqual(
            result.message,
            "This file could not be checked for export; contact support if it is "
            "a model you need.",
        )
        self.assertNotIn("retry", export_result_payload(result)[0])

    @patch("environment.api.export_shared_bucket_file")
    def test_busy_answer_without_a_wait(self, mock_export):
        response = api_response(503, {"error": "export_busy", "export_id": "e"})
        response.headers = {}
        mock_export.return_value = response
        result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.code, "export_busy")
        self.assertEqual(
            result.message, "Exports are busy right now; try again in a moment."
        )
        payload, _status = export_result_payload(result)
        self.assertIs(payload["retry"], True)
        self.assertNotIn("retry_after_seconds", payload)

    @patch("environment.api.export_shared_bucket_file")
    def test_busy_wait_read_from_the_retry_after_header(self, mock_export):
        response = api_response(503, {"error": "export_busy", "export_id": "e"})
        response.headers = {"Retry-After": "7"}
        mock_export.return_value = response
        result = request_shared_bucket_export(BUCKET, "model.pt", self.user)
        self.assertEqual(result.retry_after_seconds, 7)
        self.assertIn("about 7 seconds", result.message)

    def test_refusals_are_not_marked_for_retry(self):
        for code in ("content_refused", "quota_exceeded", "export_unavailable"):
            refusal = ExportRefusal(code=code, message="m", status=422)
            self.assertNotIn("retry", export_result_payload(refusal)[0], code)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class ExportViewsTestCase(TestCase):
    def setUp(self):
        self.user = create_user_with_cloud_identity("sharee", "sharee@example.com")
        self.other = create_user_with_cloud_identity("other", "other@example.com")
        self.client.force_login(self.user)
        cache.set(EXPORT_SETTINGS_CACHE_KEY, SETTINGS, 60)
        self.html_url = reverse("export_shared_bucket_file", args=[BUCKET])
        self.json_url = reverse("react_views.export_shared_bucket_file", args=[BUCKET])

    def tearDown(self):
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)

    @patch("environment.services.request_shared_bucket_export")
    def test_html_success_returns_link_for_session_user(self, mock_export):
        mock_export.return_value = ExportLink(
            signed_url="https://storage.example/copy",
            filename="model.pt",
            export_id="e",
        )
        response = self.client.post(
            self.html_url, {"full_path": "runs/model.pt", "generation": "17"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["signed_url"], "https://storage.example/copy")
        mock_export.assert_called_once_with(
            bucket_name=BUCKET,
            full_path="runs/model.pt",
            user=self.user,
            generation=17,
        )

    @patch("environment.api.export_shared_bucket_file")
    def test_html_preparing_answer_is_marked_for_retry(self, mock_export):
        mock_export.return_value = api_response(
            503,
            {
                "error": "export_unavailable",
                "message": "x",
                "export_id": "e",
                "retry_after_seconds": 30,
            },
        )
        response = self.client.post(
            self.html_url, {"full_path": "model.pt", "generation": "5"}
        )
        self.assertEqual(response.status_code, 503)
        self.assertIs(response.json()["retry"], True)
        self.assertIn("Try again in a moment", response.json()["message"])

    @patch("environment.services.request_shared_bucket_export")
    def test_html_refusal_returns_code_and_message(self, mock_export):
        mock_export.return_value = ExportRefusal(
            code="content_refused",
            message="Looks like data.",
            export_id="e",
            status=422,
        )
        response = self.client.post(self.html_url, {"full_path": "data.pkl"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json(),
            {
                "error": "content_refused",
                "message": "Looks like data.",
                "export_id": "e",
            },
        )

    @patch("environment.services.request_shared_bucket_export")
    def test_html_rejects_directories_and_bad_generation(self, mock_export):
        for data in (
            {"full_path": "runs/"},
            {"full_path": ""},
            {"full_path": "m.pt", "generation": "x"},
        ):
            response = self.client.post(self.html_url, data)
            self.assertEqual(response.status_code, 400, data)
        mock_export.assert_not_called()

    def test_html_requires_post_and_login(self):
        self.assertEqual(self.client.get(self.html_url).status_code, 405)
        self.client.logout()
        response = self.client.post(self.html_url, {"full_path": "m.pt"})
        self.assertEqual(response.status_code, 302)

    @patch("environment.services.request_shared_bucket_export")
    def test_json_view_refuses_another_users_id(self, mock_export):
        response = self.client.post(
            self.json_url,
            data=json.dumps({"user_id": self.other.id, "full_path": "m.pt"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        mock_export.assert_not_called()

    @patch("environment.api.export_shared_bucket_file")
    def test_busy_answer_in_html_and_json_views(self, mock_export):
        mock_export.return_value = api_response(
            503,
            {
                "error": "export_busy",
                "message": "x",
                "export_id": "e",
                "retry_after_seconds": 5,
            },
        )
        html = self.client.post(self.html_url, {"full_path": "m.pt", "generation": "3"})
        json_answer = self.client.post(
            self.json_url,
            data=json.dumps({"full_path": "m.pt", "generation": 3}),
            content_type="application/json",
        )
        for response in (html, json_answer):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"], "export_busy")
            self.assertIs(response.json()["retry"], True)
            self.assertIn("Exports are busy right now", response.json()["message"])

    @patch("environment.services.request_shared_bucket_export")
    def test_json_view_refuses_a_body_that_is_not_a_json_object(self, mock_export):
        for body in ("not json at all", "[1, 2]", '"m.pt"', ""):
            response = self.client.post(
                self.json_url, data=body, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.json()["error"], "not_found")
        mock_export.assert_not_called()

    @patch("environment.services.request_shared_bucket_export")
    def test_json_view_exports_as_session_user(self, mock_export):
        mock_export.return_value = ExportLink(
            signed_url="https://storage.example/copy", filename="m.pt"
        )
        response = self.client.post(
            self.json_url,
            data=json.dumps({"full_path": "m.pt", "generation": 3}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_export.call_args.kwargs["user"], self.user)
        self.assertEqual(mock_export.call_args.kwargs["generation"], 3)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class FileManagerPageTestCase(TestCase):
    """What the file manager offers to owners, read-write and read-only sharees."""

    def setUp(self):
        self.user = create_user_with_cloud_identity("sharee", "sharee@example.com")
        self.client.force_login(self.user)
        cache.set(EXPORT_SETTINGS_CACHE_KEY, SETTINGS, 60)
        self.url = reverse(
            "manage_shared_bucket_files",
            kwargs={
                "shared_workspace_name": "sharing-workspace",
                "shared_bucket_name": BUCKET,
            },
        )

    def tearDown(self):
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)

    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_read_only_sharee_can_list_and_download_but_not_write(
        self, mock_shared_workspaces, mock_content
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces(
            is_owner=False, is_admin=False
        )
        mock_content.return_value = listing()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("export-file-button", content)
        self.assertIn('data-full-path="runs/model.pt"', content)
        self.assertIn('data-generation="1765200000000000"', content)
        self.assertIn("read-only-notice", content)
        self.assertIn("Accepted formats: .pt, .rds", content)
        self.assertIn("Up to 5 GB per file", content)
        self.assertNotIn('id="upload-files-button"', content)
        self.assertNotIn('id="delete-items-button"', content)
        self.assertNotIn('id="create-folder-button"', content)
        self.assertNotIn('type="checkbox" name="items"', content)

    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_read_write_sharee_keeps_upload_and_delete(
        self, mock_shared_workspaces, mock_content
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces(
            is_owner=False, is_admin=True
        )
        mock_content.return_value = listing()
        response = self.client.get(self.url)
        content = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="upload-files-button"', content)
        self.assertIn('id="delete-items-button"', content)
        self.assertIn("export-file-button", content)
        self.assertNotIn("read-only-notice", content)

    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_files_not_eligible_have_no_download_button(
        self, mock_shared_workspaces, mock_content
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces()
        mock_content.return_value = listing(
            exportable=False, export_refusal="format_not_allowed", name="data.csv"
        )
        content = self.client.get(self.url).content.decode()
        self.assertNotIn("export-file-button", content)
        self.assertIn("File type not accepted", content)

    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_user_without_a_share_gets_404(self, mock_shared_workspaces, mock_content):
        mock_shared_workspaces.return_value = make_shared_workspaces(
            bucket_name="another-bucket"
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 404)
        mock_content.assert_not_called()

    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_owner_is_sent_to_the_manage_page(
        self, mock_shared_workspaces, mock_content
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces(is_owner=True)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)

    @patch("environment.services.get_owned_shares_of_bucket")
    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_owner_page_offers_download_and_writes(
        self, mock_shared_workspaces, mock_content, mock_shares
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces(is_owner=True)
        mock_content.return_value = listing()
        mock_shares.return_value = []
        response = self.client.get(
            reverse(
                "manage_shared_bucket",
                kwargs={
                    "shared_workspace_name": "sharing-workspace",
                    "shared_bucket_name": BUCKET,
                },
            )
        )
        content = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("export-file-button", content)
        self.assertIn('id="upload-files-button"', content)
        self.assertIn("download-help", content)

    @patch("environment.api.list_export_requests")
    @patch("environment.services.get_owned_shares_of_bucket")
    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_the_bucket_pages_make_no_export_call_when_download_is_off(
        self, mock_shared_workspaces, mock_content, mock_shares, mock_requests
    ):
        """A page that is not about downloads refreshes the download
        notifications only where download is switched on."""
        mock_content.return_value = listing()
        mock_shares.return_value = []
        owner_url = reverse(
            "manage_shared_bucket",
            kwargs={
                "shared_workspace_name": "sharing-workspace",
                "shared_bucket_name": BUCKET,
            },
        )
        for enabled in (False, True):
            cache.clear()
            cache.set(
                EXPORT_SETTINGS_CACHE_KEY,
                ExportSettings(
                    enabled=enabled,
                    allowed_extensions=[".pt", ".rds"],
                    max_bytes=5 * 1024**3,
                ),
                60,
            )
            mock_requests.reset_mock()
            mock_requests.return_value = api_response(200, {"exports": []})
            with patch("environment.api.get_export_settings") as settings_call:
                mock_shared_workspaces.return_value = make_shared_workspaces(
                    is_owner=False, is_admin=False
                )
                self.assertEqual(self.client.get(self.url).status_code, 200)
                mock_shared_workspaces.return_value = make_shared_workspaces(
                    is_owner=True
                )
                self.assertEqual(self.client.get(owner_url).status_code, 200)
            # The settings came from the cache, so with download off the two
            # pages made no export call of any kind.
            settings_call.assert_not_called()
            if enabled:
                # Switched on: one call for both views (throttled per user).
                self.assertEqual(mock_requests.call_count, 1)
            else:
                mock_requests.assert_not_called()

    @patch("environment.services.get_shared_bucket")
    @patch("environment.services.get_shared_bucket_content")
    def test_directory_partial_reads_write_permission_from_the_api(
        self, mock_content, mock_bucket
    ):
        mock_content.return_value = listing()
        url = reverse("get_shared_bucket_content", args=[BUCKET])
        mock_bucket.return_value = SharedBucket(
            name=BUCKET, is_owner=False, is_admin=False
        )
        content = self.client.get(url, {"subdir": "runs/"}).content.decode()
        self.assertNotIn('id="upload-files-button"', content)
        self.assertIn("export-file-button", content)
        mock_bucket.return_value = SharedBucket(
            name=BUCKET, is_owner=False, is_admin=True
        )
        content = self.client.get(url, {"subdir": "runs/"}).content.decode()
        self.assertIn('id="upload-files-button"', content)

    @patch("environment.services.get_shared_bucket", side_effect=RuntimeError())
    def test_can_write_fails_closed(self, _mock_bucket):
        self.assertFalse(can_write_shared_bucket(BUCKET, self.user))

    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_help_line_when_export_is_off(self, mock_shared_workspaces, mock_content):
        cache.set(
            EXPORT_SETTINGS_CACHE_KEY,
            ExportSettings(enabled=False, allowed_extensions=[], max_bytes=0),
            60,
        )
        mock_shared_workspaces.return_value = make_shared_workspaces()
        mock_content.return_value = listing(
            exportable=False, export_refusal="export_unavailable"
        )
        content = self.client.get(self.url).content.decode()
        self.assertIn("not available right now", content)
        self.assertNotIn("export-file-button", content)
        self.assertNotIn("<th>Download</th>", content)

    @patch("environment.api.get_export_settings", side_effect=ConnectionError())
    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_no_download_buttons_when_settings_cannot_be_read(
        self, mock_shared_workspaces, mock_content, _mock_settings
    ):
        cache.delete(EXPORT_SETTINGS_CACHE_KEY)
        mock_shared_workspaces.return_value = make_shared_workspaces()
        # The listing still marks the file exportable.
        mock_content.return_value = listing()
        content = self.client.get(self.url).content.decode()
        self.assertIn("not available right now", content)
        self.assertNotIn("export-file-button", content)
        self.assertNotIn("Accepted formats", content)

    @patch("environment.services.get_shared_bucket_content")
    @patch("environment.services.get_shared_workspaces_list")
    def test_help_text_describes_checks_records_and_policy(
        self, mock_shared_workspaces, mock_content
    ):
        mock_shared_workspaces.return_value = make_shared_workspaces()
        mock_content.return_value = listing()
        content = self.client.get(self.url).content.decode()
        self.assertIn("Accepted formats: .pt, .rds. Up to 5 GB per file.", content)
        self.assertIn("Each file is checked before the download starts", content)
        self.assertIn("keeps a copy of every downloaded file and records", content)
        self.assertIn("Downloading data", content)
        self.assertIn("is not permitted", content)
        self.assertIn("Downloads are reviewed.", content)
        self.assertNotIn("cannot be downloaded this way", content)
