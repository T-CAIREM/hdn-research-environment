"""Values reach the page's scripts as data, never as script source.

Templates put values in HTML attributes (data-*), where Django's escaping is
the right escaping, and scripts read them through `dataset`. No template
writes a value into an inline event handler or an inline <script>.
"""

import html
import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

import environment
from environment.entities import (
    EnvironmentStatus,
    EnvironmentType,
    Region,
    ResearchEnvironment,
    SharedBucketObject,
)
from environment.models import CloudIdentity
from environment.services import parse_bucket_folder
from environment.templatetags.action_buttons import (
    environment_renew_certificate_modal,
)

User = get_user_model()

TEMPLATE_ROOT = Path(environment.__file__).parent / "templates"

# Names that would run as script if a template wrote them into JavaScript.
CRAFTED_NAMES = (
    "x'+alert(document.domain)+'",
    'x"+alert(document.domain)+"',
    "x\\'+alert(document.domain)+\\'",
    "x</script><script>alert(document.domain)</script>",
    "x`+alert(document.domain)+`",
    "x&#x27;+alert(document.domain)+&#x27;",
)

EVENT_HANDLER = re.compile(r"\son[a-z]+=\"([^\"]*)\"")


def event_handlers(rendered: str) -> list:
    """Every inline event handler, as the browser decodes and runs it."""
    return [html.unescape(value) for value in EVENT_HANDLER.findall(rendered)]


def attribute_values(rendered: str, name: str) -> list:
    return [
        html.unescape(value)
        for value in re.findall(rf"\s{re.escape(name)}=\"([^\"]*)\"", rendered)
    ]


def inline_scripts(rendered: str) -> list:
    return re.findall(r"<script>(.*?)</script>", rendered, flags=re.S)


def make_workbench(gcp_identifier="workbench-1", workspace_name="workspace-1"):
    return ResearchEnvironment(
        gcp_identifier=gcp_identifier,
        dataset_identifier="dataset",
        url=None,
        workspace_name=workspace_name,
        status=EnvironmentStatus.RUNNING,
        cpu=2,
        memory=8,
        region=Region.US_CENTRAL,
        type=EnvironmentType.JUPYTER,
        project=None,
        machine_type="n1-standard-2",
        disk_size=0,
        gpu_accelerator_type=None,
        service_account_name="sa",
        workbench_owner_username="owner",
        rstudio_ssl_certificate_expiration_date=None,
    )


class FileManagerFolderNamesTestCase(SimpleTestCase):
    """A folder name chosen by anyone who can write to a shared bucket."""

    def render(self, name, can_write):
        return render_to_string(
            "environment/shared_bucket_files.html",
            {
                "shared_bucket_name": "bucket",
                "bucket_content": [
                    SharedBucketObject(
                        type="directory", name=name, full_path=name + "/"
                    ),
                    SharedBucketObject(
                        type="file",
                        name=name + ".pt",
                        full_path=name + "/" + name + ".pt",
                        exportable=True,
                        generation=5,
                    ),
                ],
                "current_dir_path": name + "/",
                "parent_dir": name + "/",
                "can_write": can_write,
                "export_enabled": True,
                "export_formats": ".pt",
                "export_max_size": "5 GB",
            },
        )

    def test_folder_names_cannot_end_the_script_string(self):
        for name in CRAFTED_NAMES:
            for can_write in (False, True):
                rendered = self.render(name, can_write)
                handlers = event_handlers(rendered)
                self.assertTrue(handlers, name)
                for handler in handlers:
                    self.assertNotIn("alert(", handler, (name, handler))
                for script in inline_scripts(rendered):
                    self.assertNotIn("alert(", script, name)
                self.assertNotIn("<script>alert", rendered)

    def test_folder_names_reach_the_script_unchanged_as_data(self):
        for name in CRAFTED_NAMES:
            rendered = self.render(name, can_write=True)
            self.assertIn(name + "/", attribute_values(rendered, "data-path"), name)
            self.assertEqual(
                attribute_values(rendered, "data-current-dir"), [name + "/"], name
            )
            self.assertIn(
                name + "/" + name + ".pt",
                attribute_values(rendered, "data-full-path"),
                name,
            )
            self.assertIn(name + "/", attribute_values(rendered, "value"), name)

    def test_directory_link_hands_the_attribute_to_the_navigation(self):
        rendered = self.render(CRAFTED_NAMES[0], can_write=False)
        match = re.search(
            r'onclick="(return navigateSharedBucketDir\([^"]*)"', rendered
        )
        self.assertEqual(
            html.unescape(match.group(1)),
            "return navigateSharedBucketDir(this.dataset.path)",
        )

    def test_page_urls_are_attributes_not_script(self):
        rendered = self.render("folder", can_write=True)
        for attribute, url_name in (
            ("data-content-url", "get_shared_bucket_content"),
            ("data-upload-url", "generate_bucket_signed_url"),
            ("data-export-url", "export_shared_bucket_file"),
            ("data-create-directory-url", "create_shared_bucket_directory"),
            ("data-delete-url", "delete_shared_bucket_content"),
        ):
            self.assertEqual(
                attribute_values(rendered, attribute),
                [reverse(url_name, args=("bucket",))],
            )
        for script in inline_scripts(rendered):
            self.assertNotIn("/environments/", script)


class ActionButtonValuesTestCase(SimpleTestCase):
    def test_workbench_action_request_is_data(self):
        for name in CRAFTED_NAMES:
            rendered = Template(
                "{% load action_buttons %}"
                "{% environment_action_button environment=environment button_type='destroy' %}"
            ).render(Context({"environment": make_workbench(gcp_identifier=name)}))
            for handler in event_handlers(rendered):
                self.assertNotIn("alert(", handler, name)
            (request,) = attribute_values(rendered, "data-request")
            self.assertEqual(json.loads(request)["instance_name"], name)

    def test_cloud_group_name_is_data(self):
        for name in CRAFTED_NAMES:
            rendered = Template(
                "{% load action_buttons %}"
                "{% delete_group_modal_button cloud_group_name=name %}"
            ).render(Context({"name": name}))
            for handler in event_handlers(rendered):
                self.assertNotIn("alert(", handler, name)
            self.assertEqual(attribute_values(rendered, "data-group-name"), [name])

    def test_certificate_date_from_the_api_is_escaped(self):
        environment = make_workbench()
        environment.rstudio_ssl_certificate_expiration_date = (
            "<img src=x onerror=alert(1)>"
        )
        context = environment_renew_certificate_modal(environment, "modal_renew")
        rendered = render_to_string(
            "tag/environment_renew_certificate_modal.html", context
        )
        self.assertNotIn("<img", rendered)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", rendered)


class TemplatesWriteNoValueIntoScriptTestCase(SimpleTestCase):
    """Every template of the app: inline handlers and inline scripts carry no
    template variable. A script may name a route ({% url 'name' %} without
    arguments), which is fixed by the URL conf."""

    CONSTANT_URL = re.compile(r"\{%\s*url\s+(['\"])[\w.:-]+\1\s*%\}")

    def templates(self):
        found = sorted(TEMPLATE_ROOT.rglob("*.html"))
        self.assertGreater(len(found), 40)
        return found

    def test_no_template_variable_in_event_handlers(self):
        offending = []
        for path in self.templates():
            source = path.read_text()
            for _quote, value in re.findall(
                r"\son[a-z]+\s*=\s*([\"'])(.*?)\1", source, flags=re.S
            ):
                if "{{" in value or "{%" in value:
                    offending.append(f"{path.relative_to(TEMPLATE_ROOT)}: {value}")
        self.assertEqual(offending, [])

    def test_no_template_variable_in_inline_scripts(self):
        offending = []
        for path in self.templates():
            source = path.read_text()
            for script in re.findall(
                r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", source, flags=re.S
            ):
                remainder = self.CONSTANT_URL.sub("", script)
                if "{{" in remainder or "{%" in remainder:
                    offending.append(str(path.relative_to(TEMPLATE_ROOT)))
        self.assertEqual(offending, [])

    def test_no_javascript_urls(self):
        offending = [
            str(path.relative_to(TEMPLATE_ROOT))
            for path in self.templates()
            if re.search(r"href\s*=\s*[\"']\s*javascript:", path.read_text(), re.I)
        ]
        self.assertEqual(offending, [])


class BucketFolderParameterTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="member@example.com", password="pw", username="member", is_active=True
        )
        CloudIdentity.objects.create(
            user=self.user, gcp_user_id="member", email="member@cloud.example.com"
        )
        self.client.force_login(self.user)

    def test_parse_bucket_folder(self):
        for value, expected in (
            (None, ""),
            ("", ""),
            ("runs/", "runs/"),
            ("runs/1/", "runs/1/"),
            ('it\'s a "folder" <b>/', 'it\'s a "folder" <b>/'),
            ("runs", None),
            ("runs/../", None),
            ("./", None),
            ("runs/\n/", None),
            ("runs\x00/", None),
            ("a" * 1024 + "/", None),
            (["runs/"], None),
            (5, None),
        ):
            self.assertEqual(parse_bucket_folder(value), expected, repr(value))

    @patch("environment.services.get_shared_bucket_content", return_value=[])
    def test_listing_refuses_an_invalid_folder(self, mock_content):
        for name in (
            "get_shared_bucket_content",
            "react_views.get_shared_bucket_content",
        ):
            response = self.client.get(
                reverse(name, args=("bucket",)), {"subdir": "runs/../"}
            )
            self.assertEqual(response.status_code, 400, name)
        mock_content.assert_not_called()

    @patch("environment.services.get_shared_bucket", return_value=None)
    @patch("environment.services.get_shared_bucket_content", return_value=[])
    def test_listing_passes_a_valid_folder(self, mock_content, _bucket):
        response = self.client.get(
            reverse("get_shared_bucket_content", args=("bucket",)),
            {"subdir": "it's/"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_content.call_args.kwargs["subdir"], "it's/")
        self.assertEqual(
            attribute_values(response.content.decode(), "data-current-dir"), ["it's/"]
        )

    @patch("environment.services.create_shared_bucket_directory")
    def test_folder_creation_refuses_an_invalid_parent(self, mock_create):
        for name in (
            "create_shared_bucket_directory",
            "react_views.create_shared_bucket_directory",
        ):
            response = self.client.post(
                reverse(name, args=("bucket",)),
                data=json.dumps({"parent_path": "../", "directory_name": "new"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400, name)
        mock_create.assert_not_called()
