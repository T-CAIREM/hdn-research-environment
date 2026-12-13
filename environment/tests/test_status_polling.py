"""The environments page keeps polling while a workbench reports progress.

A workbench can report progress on its own -- "Starting" while its machine
comes up -- with no workflow behind it. The page's script needs a marker for
that, or the cards stand still until the page is reloaded by hand.
"""

import re
from unittest import skipIf
from unittest.mock import patch

from django.conf import settings
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

from environment.entities import (
    EnvironmentStatus,
    EnvironmentType,
    Region,
    ResearchEnvironment,
    ResearchWorkspace,
    WorkspaceStatus,
)
from environment.tests.helpers import create_user_with_cloud_identity

WORKBENCH_MARKER = 'class="in-progress-workbench"'
EXECUTION_MARKER = 'class="in-progress-execution"'


def make_workbench(status=EnvironmentStatus.STARTING, gcp_identifier="workbench-1"):
    return ResearchEnvironment(
        gcp_identifier=gcp_identifier,
        dataset_identifier="dataset",
        url=None,
        workspace_name="workspace-1",
        status=status,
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


def make_workspace(workbenches):
    return ResearchWorkspace(
        gcp_project_id="workspace-1",
        gcp_billing_id="billing-1",
        status=WorkspaceStatus.CREATED,
        is_owner=True,
        workbenches=workbenches,
    )


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class InProgressWorkbenchMarkerTestCase(TestCase):
    """The marker the page's script polls on, rendered from the statuses."""

    def render(self, workbenches, workflows=()):
        return render_to_string(
            "environment/_environment_tabs.html",
            {
                "workspaces_with_workbenches": [make_workspace(workbenches)],
                "shared_workspaces": [],
                "billing_accounts_list": [],
                "billing_account_id_to_name_map": {},
                "workflows": list(workflows),
            },
        )

    def test_marker_for_a_workbench_in_progress_without_a_workflow(self):
        for status in (
            EnvironmentStatus.CREATING,
            EnvironmentStatus.STARTING,
            EnvironmentStatus.STOPPING,
            EnvironmentStatus.UPDATING,
            EnvironmentStatus.DESTROYING,
        ):
            with self.subTest(status=status):
                rendered = self.render([make_workbench(status=status)])
                self.assertIn(WORKBENCH_MARKER, rendered)
                self.assertNotIn(EXECUTION_MARKER, rendered)

    def test_no_marker_when_nothing_is_in_progress(self):
        for status in (EnvironmentStatus.RUNNING, EnvironmentStatus.STOPPED):
            with self.subTest(status=status):
                rendered = self.render([make_workbench(status=status)])
                self.assertNotIn(WORKBENCH_MARKER, rendered)
                self.assertNotIn(EXECUTION_MARKER, rendered)

    def test_no_marker_without_workbenches(self):
        self.assertNotIn(WORKBENCH_MARKER, self.render([]))

    def test_one_marker_per_workbench_in_progress(self):
        rendered = self.render(
            [
                make_workbench(
                    status=EnvironmentStatus.STARTING, gcp_identifier="workbench-1"
                ),
                make_workbench(
                    status=EnvironmentStatus.STARTING, gcp_identifier="workbench-2"
                ),
                make_workbench(
                    status=EnvironmentStatus.RUNNING, gcp_identifier="workbench-3"
                ),
            ]
        )
        self.assertEqual(rendered.count(WORKBENCH_MARKER), 2)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class EnvironmentTabsRefreshTestCase(TestCase):
    """What the page relies on when it swaps the refreshed partial in."""

    def render(self):
        return render_to_string(
            "environment/_environment_tabs.html",
            {
                "workspaces_with_workbenches": [make_workspace([make_workbench()])],
                "shared_workspaces": [],
                "billing_accounts_list": [],
                "billing_account_id_to_name_map": {},
                "workflows": [],
            },
        )

    def test_partial_binds_no_document_listeners(self):
        # The partial's script runs again on every refresh, so listeners on
        # the document belong to the page, which binds them once.
        rendered = self.render()
        self.assertNotIn("bs.modal", rendered)
        self.assertNotIn("addEventListener", rendered)

    def test_every_tab_link_names_a_pane(self):
        # The page keeps the person on their tab by matching the active
        # link's href to a pane's id in the refreshed partial.
        rendered = self.render()
        links = re.findall(r'data-toggle="tab"\s+href="#([\w-]+)"', rendered)
        panes = re.findall(r'class="tab-pane[^"]*"\s+id="([\w-]+)"', rendered)
        self.assertEqual(links, ["environments", "bucket_sharing", "billing_accounts"])
        self.assertEqual(panes, links)


@skipIf(
    not settings.ENABLE_CLOUD_RESEARCH_ENVIRONMENTS,
    "Research environments are disabled",
)
class EnvironmentsPartialMarkerTestCase(TestCase):
    """The refresh the script fetches carries the marker too, so a workbench
    still starting keeps the refresh going."""

    def setUp(self):
        self.user = create_user_with_cloud_identity()
        self.client.force_login(user=self.user)

    def get_partial(self, status):
        patchers = (
            patch(
                "environment.services.get_workspaces_list",
                return_value=[make_workspace([make_workbench(status=status)])],
            ),
            patch("environment.services.get_billing_accounts_list", return_value=[]),
            patch("environment.services.get_shared_workspaces_list", return_value=[]),
            patch("environment.services.get_running_workflows", return_value=[]),
        )
        with patchers[0], patchers[1], patchers[2], patchers[3]:
            return self.client.get(reverse("research_environments_partial"))

    def test_marker_present_while_starting_without_a_workflow(self):
        response = self.get_partial(EnvironmentStatus.STARTING)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(WORKBENCH_MARKER, content)
        self.assertNotIn(EXECUTION_MARKER, content)

    def test_marker_gone_once_the_workbench_runs(self):
        response = self.get_partial(EnvironmentStatus.RUNNING)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(WORKBENCH_MARKER, response.content.decode())
