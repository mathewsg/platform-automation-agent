"""Exercise request, catalog, rendering, orchestration, and state safeguards.

Fixtures describe artificial modules, not the private repository's real module
inventory. Catalog tests use the real text parser on in-memory archives; workflow
tests replace network services; state tests emulate ETag-based table updates.
Nothing in this module contacts Azure, GitHub, or a Terraform executable.
"""

import base64
import hashlib
import html
import io
import json
import tarfile
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import requests
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import UpdateMode

from agent.catalog import Catalog, Module, Variable, build_catalog, module_source
from agent.config import GitHubApp, Settings
from agent.errors import IntegrationError, RejectedRequest
from agent.github import Publication, Publisher
from agent.models import (
    Assignment, Coverage, DeploymentProfile, GenerationPlan, ModuleSelection,
    QueueMessage, WorkItem, WorkRequest, parse_request,
)
from agent.render import render
from agent.service import Agent
from agent.storage import Claim, Storage

COMMIT = "a" * 40
PROFILE = DeploymentProfile(
    subscription_id="00000000-0000-0000-0000-000000000000",
    location="uksouth", tags={"environment": "dev"},
)


def settings():
    """Provide isolated configuration whose dummy keys never reach authentication."""
    return Settings(
        client_id="test-client", ado_url="https://dev.azure.com/example",
        ado_project="Example", ready_tag="Terraform-Ready", work_item_type="Task",
        request_field="System.Description", module_commit=COMMIT,
        module_directories=("modules/group",),
        allowed_repositories=frozenset({"example/workloads"}),
        profiles={"dev": PROFILE}, catalog_app=GitHubApp(1, 1, "test-only"),
        publisher_app=GitHubApp(2, 2, "test-only"),
        foundry_endpoint="https://example.openai.azure.com/openai/v1",
        model_deployment="planner", blob_endpoint="https://example.blob.core.windows.net",
        queue_endpoint="https://example.queue.core.windows.net",
        table_endpoint="https://example.table.core.windows.net",
        queue_name="requests", table_name="AgentRuns", catalog_container="catalog",
    )


def work_request(**changes):
    """Build a valid baseline request so a test can vary one policy condition."""
    return WorkRequest.model_validate({
        "target_repository": "example/workloads",
        "target_directory": "stacks/dev",
        "deployment_profile": "dev",
        "capabilities": ["resource-group"],
        "requirements": "Create a group named demo in the profile location.",
        **changes,
    })


def catalog():
    """Expose the minimal interface needed to test defaults and output references.

    The fixture's required name/location, optional tags, and id output exercise
    application construction rules without claiming a real module exists.
    """
    return Catalog(commit=COMMIT, modules={
        "modules/group": Module(
            path="modules/group", description="Test-only resource group module",
            variables={
                "name": Variable(required=True, type="string", description="Name"),
                "location": Variable(required=True, type="string", description="Region"),
                "tags": Variable(required=False, type="map(string)", description="Tags", default={}),
            },
            outputs=["id"],
        )
    })


def plan(**changes):
    """Represent a model answer without making a Foundry inference request."""
    values = {
        "modules": [ModuleSelection(
            name="group", module_path="modules/group",
            inputs=[Assignment(name="name", value_json='"demo"')],
        )],
        "coverage": [Coverage(capability="resource-group", module_names=["group"])],
        "unavailable_capabilities": [], "clarification": None,
        **changes,
    }
    return GenerationPlan(**values)


def item(request=None):
    """Wrap request JSON in the same Boards field shape used for fingerprinting."""
    return WorkItem(id=42, rev=3, fields={
        "System.TeamProject": "Example", "System.WorkItemType": "Task",
        "System.Tags": "Terraform-Ready; existing",
        "System.Description": (request or work_request()).model_dump_json(),
    })


def response(value, status=200):
    """Build an already-consumed HTTP response without any underlying socket."""
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(value).encode()
    result._content_consumed = True
    result.headers["Content-Type"] = "application/json"
    return result


class RequestAndRenderingTests(unittest.TestCase):
    """Check construction/policy boundaries, not full Terraform semantic validity."""

    def test_request_from_boards_html_and_protected_path_rejection(self):
        request = work_request()
        parsed = parse_request("<pre>" + html.escape(request.model_dump_json()) + "</pre>")
        self.assertEqual(parsed, request)
        for directory in ("../escape", "/absolute", ".github/workflows", "stacks\\dev"):
            with self.subTest(directory=directory), self.assertRaises(RejectedRequest):
                parse_request(request.model_dump_json().replace("stacks/dev", directory.replace("\\", "\\\\")))

    def test_module_only_rendering_pins_sources_and_escapes_expressions(self):
        composition = plan()
        composition.modules[0].inputs[0].value_json = '"${file(\\"secret\\")} %{ if true }"'
        output = json.loads(render(42, work_request(), composition, catalog(), PROFILE))
        self.assertEqual(set(output), {"terraform", "provider", "module"})
        module = output["module"]["ado_42_group"]
        self.assertEqual(module["source"], module_source("modules/group", COMMIT))
        self.assertEqual(module["name"], '$${file("secret")} %%{ if true }')
        self.assertEqual(module["location"], "uksouth")
        self.assertEqual(module["tags"], {"environment": "dev"})

    def test_missing_module_or_incomplete_capability_blocks(self):
        composition = plan()
        composition.modules[0].module_path = "modules/not-available"
        with self.assertRaisesRegex(RejectedRequest, "Module not available"):
            render(42, work_request(), composition, catalog(), PROFILE)
        with self.assertRaisesRegex(RejectedRequest, "every requested capability"):
            render(42, work_request(), plan(coverage=[]), catalog(), PROFILE)

    def test_required_inputs_and_profile_location_are_enforced(self):
        composition = plan()
        composition.modules[0].inputs = []
        with self.assertRaisesRegex(RejectedRequest, "Required inputs"):
            render(42, work_request(), composition, catalog(), PROFILE)
        composition = plan()
        composition.modules[0].inputs.append(Assignment(name="location", value_json='"elsewhere"'))
        with self.assertRaisesRegex(RejectedRequest, "deployment profile"):
            render(42, work_request(), composition, catalog(), PROFILE)
        composition = plan()
        composition.modules[0].inputs.append(
            Assignment(name="tags", value_json='{"environment": "prod"}')
        )
        with self.assertRaisesRegex(RejectedRequest, "tags conflict"):
            render(42, work_request(), composition, catalog(), PROFILE)

    def test_nested_output_references_are_resolved_without_raw_expressions(self):
        schemas = catalog()
        schemas.modules["modules/consumer"] = Module(
            path="modules/consumer", description="Test-only consumer",
            variables={"settings": Variable(required=True, type="any", description="Settings")},
            outputs=[],
        )
        composition = plan()
        composition.modules.append(ModuleSelection(
            name="consumer", module_path="modules/consumer",
            inputs=[Assignment(name="settings", value_json=json.dumps({
                "id": {"$module_output": {"module": "group", "output": "id"}},
                "literal": "${untrusted.expression}",
            }))],
        ))
        output = json.loads(render(42, work_request(), composition, schemas, PROFILE))
        self.assertEqual(
            output["module"]["ado_42_consumer"]["settings"],
            {"id": "${module.ado_42_group.id}", "literal": "$${untrusted.expression}"},
        )
        composition.modules[1].inputs[0].value_json = json.dumps({
            "$module_output": {"module": "group", "output": "unknown"}
        })
        with self.assertRaisesRegex(RejectedRequest, "not available"):
            render(42, work_request(), composition, schemas, PROFILE)

    def test_output_reference_cycle_is_rejected(self):
        composition = plan()
        composition.modules[0].inputs[0].value_json = json.dumps({
            "$module_output": {"module": "group", "output": "id"}
        })
        with self.assertRaisesRegex(RejectedRequest, "cycle"):
            render(42, work_request(), composition, catalog(), PROFILE)


class CatalogTests(unittest.TestCase):
    """Verify interfaces and source restrictions using actual HCL/JSON parsing."""

    @staticmethod
    def archive(files):
        """Create a GitHub-style top-level snapshot directory entirely in memory."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, content in files.items():
                data = content.encode()
                member = tarfile.TarInfo("snapshot/" + name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        return buffer.getvalue()

    def test_indexes_actual_hcl_types_defaults_outputs_and_local_dependencies(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf": (
                'variable "name" { type = string }\n'
                'variable "tags" { type = map(string) default = {} }\n'
                'output "id" { value = "example" }\n'
                'module "helper" { source = "../helper" }\n'
            ),
            "modules/helper/main.tf": 'output "value" { value = "example" }',
            "modules/group/README.md": "Resource group documentation",
            "examples/not-a-module/main.tf": 'variable "unused" {}',
        })
        result = build_catalog(github, COMMIT, ("modules/group",))
        self.assertEqual(set(result.modules), {"modules/group"})
        schema = result.modules["modules/group"]
        self.assertTrue(schema.variables["name"].required)
        self.assertFalse(schema.variables["tags"].required)
        self.assertEqual(schema.variables["tags"].default, {})
        self.assertEqual(schema.outputs, ["id"])

    def test_external_nested_source_blocks_catalog_approval(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf": 'module "external" { source = "other/module/azurerm" }'
        })
        with self.assertRaisesRegex(IntegrationError, "outside the approved"):
            build_catalog(github, COMMIT, ("modules/group",))

    def test_bad_directory_is_configuration_error_not_missing_workload_module(self):
        github = Mock()
        github.archive.return_value = self.archive({"README.md": "test fixture"})
        with self.assertRaisesRegex(IntegrationError, "catalog configuration error"):
            build_catalog(github, COMMIT, ("modules/group",))

    def test_native_terraform_json_module_schema_is_indexed(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf.json": json.dumps({
                "variable": {
                    "name": {
                        "type": "string",
                        "validation": {"condition": "${length(var.name) > 0}", "error_message": "Required"},
                    }
                },
                "output": {"id": {"value": "fixture"}},
            })
        })
        result = build_catalog(github, COMMIT, ("modules/group",))
        self.assertTrue(result.modules["modules/group"].variables["name"].required)
        self.assertEqual(len(result.modules["modules/group"].variables["name"].validations), 1)
        self.assertEqual(result.modules["modules/group"].outputs, ["id"])


class AgentWorkflowTests(unittest.TestCase):
    """Test stage ordering and outcomes while external gateways are replaced."""

    def setUp(self):
        """Give each test an owned snapshot and independently observable gateways.

        Patching catalog loading keeps these tests about orchestration; separate
        CatalogTests cover parsing and repository-dependency policy.
        """
        self.settings = settings()
        self.item = item()
        self.message = QueueMessage(
            task_id=42,
            fingerprint=self.item.fingerprint(self.settings.request_field, self.settings.policy_revision),
        )
        self.claim = Claim(self.message, "owner", {})
        self.boards = Mock()
        self.boards.get.return_value = self.item
        self.boards.finish.return_value = True
        self.storage = Mock()
        self.storage.partition = "test"
        self.storage.claim.side_effect = lambda _: nullcontext(self.claim)
        self.storage.read_blob.return_value = None
        self.planner = Mock()
        self.planner.compose.return_value = plan()
        self.publisher = Mock()
        self.publisher.publish.return_value = Publication(
            "https://github.com/example/workloads/pull/1", "automation/test", "head", "digest"
        )
        self.agent = Agent(
            self.settings, self.boards, self.storage, Mock(), self.planner, self.publisher
        )
        self.catalog_patch = patch.object(Agent, "_catalog", return_value=catalog())
        self.catalog_patch.start()
        self.addCleanup(self.catalog_patch.stop)

    def test_supported_request_publishes_pr_without_claiming_validation(self):
        self.agent.process(self.message)
        self.publisher.publish.assert_called_once()
        self.boards.finish.assert_called_once()
        self.assertEqual(self.boards.finish.call_args.args[2], "PR created")
        self.assertIn("has not validated or applied", self.boards.finish.call_args.args[3])

    def test_explicit_missing_module_stops_before_model_and_publisher(self):
        self.item.fields["System.Description"] = work_request(
            required_module_paths=["modules/not-available"]
        ).model_dump_json()
        # Match the edited snapshot so the test reaches the missing-module gate.
        self.message.fingerprint = self.item.fingerprint(
            self.settings.request_field, self.settings.policy_revision
        )
        self.agent.process(self.message)
        self.planner.compose.assert_not_called()
        self.publisher.publish.assert_not_called()
        self.assertEqual(self.boards.finish.call_args.args[2], "Blocked")
        self.assertIn("Module not available", self.boards.finish.call_args.args[3])

    def test_repository_access_failure_is_failed_not_missing_module(self):
        with patch.object(Agent, "_catalog", side_effect=IntegrationError("GitHub returned HTTP 404.")):
            self.agent.process(self.message)
        self.publisher.publish.assert_not_called()
        self.assertEqual(self.boards.finish.call_args.args[2], "Failed")
        self.assertNotIn("Module not available", self.boards.finish.call_args.args[3])

    def test_stale_request_does_not_publish_or_change_boards(self):
        self.item.fields["System.Description"] = work_request(requirements="Changed requirements").model_dump_json()
        self.agent.process(self.message)
        self.publisher.publish.assert_not_called()
        self.boards.finish.assert_not_called()
        self.storage.complete.assert_called_once_with(self.claim, "Superseded")

    def test_transient_publication_failure_is_retried_not_reported_as_success(self):
        self.publisher.publish.side_effect = IntegrationError("GitHub unavailable.", retryable=True)
        with self.assertRaises(IntegrationError):
            self.agent.process(self.message)
        self.boards.finish.assert_not_called()
        self.storage.complete.assert_not_called()


class Entity(dict):
    """Mimic the SDK's separation of entity properties from ETag metadata."""

    def __init__(self, value, etag):
        super().__init__(value)
        self.metadata = {"etag": str(etag)}


class MemoryTable:
    """Emulate one versioned table row and optimistic concurrency failures.

    Returned entities are snapshots, and every write advances the ETag. This is
    intentionally smaller than the Azure service but preserves the state
    coordinator's required create/merge/replace and compare-and-swap behavior.
    """

    def __init__(self):
        self.value = None
        self.version = 0

    def get_entity(self, *_):
        if self.value is None:
            raise ResourceNotFoundError()
        return Entity(self.value, self.version)

    def create_entity(self, entity):
        if self.value is not None:
            raise ResourceExistsError()
        self.value = dict(entity)
        self.version += 1

    def update_entity(self, entity, *, mode, etag, match_condition):
        """Reject stale writes before applying the requested merge/replace mode."""
        if etag != str(self.version):
            raise ResourceModifiedError()
        if mode == UpdateMode.REPLACE:
            self.value = dict(entity)
        else:
            self.value.update(entity)
        self.version += 1


class StateTests(unittest.TestCase):
    """Use a controlled clock to test ownership/recovery without real waiting."""

    def setUp(self):
        """Bypass SDK client construction and inject a table, queue, and test clock."""
        self.now = 10000
        self.storage = Storage.__new__(Storage)
        self.storage.clock = lambda: self.now
        self.storage.partition = "test"
        self.storage.table = MemoryTable()
        self.storage.queue = Mock()
        self.message = QueueMessage(task_id=42, fingerprint="b" * 64)

    def test_duplicate_delivery_cannot_claim_active_or_completed_work(self):
        self.assertTrue(self.storage.schedule(self.message))
        self.assertFalse(self.storage.schedule(self.message))
        with self.storage.claim(self.message) as first:
            self.assertIsNotNone(first)
            with self.storage.claim(self.message) as second:
                self.assertIsNone(second)
            self.storage.complete(first, "PR created")
        with self.storage.claim(self.message) as duplicate:
            self.assertIsNone(duplicate)
        self.storage.queue.send_message.assert_called_once()

    def test_interruption_releases_ownership_without_resetting_queue_retry_budget(self):
        self.storage.schedule(self.message)
        with self.assertRaises(IntegrationError):
            with self.storage.claim(self.message):
                raise IntegrationError("Transient failure.", retryable=True)
        self.assertEqual(self.storage.table.value["Status"], "Retrying")
        self.assertEqual(self.storage.table.value["Owner"], "")
        # A normal queue retry may claim work, but the poller must not add a new
        # message that starts its dequeue counter over again.
        self.now += 120
        self.assertFalse(self.storage.schedule(self.message))
        with self.storage.claim(self.message) as retry:
            self.assertIsNotNone(retry)
            self.storage.complete(retry, "PR created")

    def test_lost_enqueue_is_recovered_by_the_poller(self):
        self.storage.queue.send_message.side_effect = [IntegrationError("Queue unavailable."), None]
        with self.assertRaises(IntegrationError):
            self.storage.schedule(self.message)
        self.now += 301
        self.assertTrue(self.storage.schedule(self.message))
        self.assertEqual(self.storage.queue.send_message.call_count, 2)


if __name__ == "__main__":
    unittest.main()
