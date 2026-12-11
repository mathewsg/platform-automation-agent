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
import re
import tarfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock, patch

import hcl2
import requests
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import UpdateMode
from hcl2.utils import SerializationOptions

from agent.boards import Boards
from agent.catalog import Catalog, Module, Variable, build_catalog, module_source
from agent.config import Settings, is_module_directory_selector
from agent.errors import IntegrationError, RejectedRequest
from agent.github import Publication, Publisher, RepositorySnapshot
from agent.models import (
    Assignment, Coverage, DeploymentProfile, GenerationPlan, ModuleSelection,
    QueueMessage, WorkItem, WorkRequest, parse_request,
)
from agent.planner import MAX_INPUT_CHARACTERS, Planner
from agent.render import render
from agent.service import Agent
from agent.storage import Claim, Storage
from agent.workspace import Workspace

COMMIT = "a" * 40
PROFILE = DeploymentProfile(
    subscription_id="00000000-0000-0000-0000-000000000000",
    location="uksouth", tags={"environment": "dev"},
)


def settings():
    """Provide isolated configuration with fictional service-specific PATs."""
    return Settings(
        client_id="test-client", ado_url="https://dev.azure.com/example",
        ado_project="Example", ado_token="test-only-azure-devops-token",
        ready_tag="Terraform-Ready", work_item_type="Task",
        request_field="System.Description", module_commit=COMMIT,
        module_directories=("modules/group",),
        allowed_repositories=frozenset({"example/workloads"}),
        profiles={"dev": PROFILE}, github_token="test-only-github-token",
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


def hcl_document(content):
    """Parse HCL blocks and decode the renderer's quoted string literals."""
    def unquote(value):
        if isinstance(value, dict):
            return {unquote(key): unquote(child) for key, child in value.items()}
        if isinstance(value, list):
            return [unquote(child) for child in value]
        if isinstance(value, str) and value.startswith('"') and value.endswith('"'):
            return json.loads(value)
        return value

    def parse(text):
        return unquote(hcl2.loads(text, serialization_options=SerializationOptions(
            strip_string_quotes=False, explicit_blocks=False,
            with_comments=False, preserve_heredocs=False,
        )))

    files = content if isinstance(content, dict) else None
    document = parse(files["main.tf"] if files else content)
    if files:
        values = parse(files["terraform.tfvars"])
        declarations = {
            name for block in parse(files["variables.tf"]).get("variable", []) for name in block
        }
        if declarations != values.keys():
            raise AssertionError("Variable declarations and tfvars keys must match.")

        def resolve(value):
            if isinstance(value, dict):
                return {key: resolve(child) for key, child in value.items()}
            if isinstance(value, list):
                return [resolve(child) for child in value]
            if isinstance(value, str) and value.startswith("${var.") and value.endswith("}"):
                return values[value[6:-1]]
            return value

        document = resolve(document)
    document["module"] = {
        name: body for block in document.get("module", []) for name, body in block.items()
    }
    return document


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


def boards_rich_text(request):
    """Mirror the editor's spans, block breaks, HTML quotes, and nbsp indentation."""
    lines = json.dumps(request.model_dump(), indent=2, ensure_ascii=False).splitlines()
    body = "".join(
        "<div>" + html.escape(line).replace("  ", "&nbsp; ", 1) + "<br> </div>"
        for line in lines[1:-1]
    )
    return "<span>{<br></span>" + body + "<span>}</span><br>"


class BoardsTokenTests(unittest.TestCase):
    """Verify PAT authentication on real Boards read/reporting code paths."""

    def setUp(self):
        self.settings = settings()
        self.http = Mock()
        self.boards = Boards(self.http, self.settings)

    def assert_devops_authorization(self, call):
        authorization = call.kwargs["headers"]["Authorization"]
        scheme, encoded = authorization.split(" ", 1)
        self.assertEqual(scheme, "Basic")
        self.assertEqual(
            base64.b64decode(encoded).decode("utf-8"), f":{self.settings.ado_token}"
        )
        self.assertNotEqual(
            base64.b64decode(encoded).decode("utf-8"), f":{self.settings.github_token}"
        )

    def test_query_and_batch_reads_use_the_devops_pat(self):
        self.http.request.side_effect = [
            response({"workItems": [{"id": 42}]}),
            response({"value": [item().model_dump()]}),
        ]
        self.assertEqual([entry.id for entry in self.boards.ready_items()], [42])
        self.assertEqual(self.http.request.call_count, 2)
        for call in self.http.request.call_args_list:
            self.assert_devops_authorization(call)
            self.assertEqual(call.args[0], "POST")

    def test_comment_and_tag_updates_keep_pat_auth_and_revision_protection(self):
        request = item()
        fingerprint = request.fingerprint(
            self.settings.request_field, self.settings.policy_revision
        )
        self.http.request.side_effect = [
            response(request.model_dump()),
            response({"comments": []}),
            response({"id": 1}, 201),
            response(request.model_dump()),
            response(request.model_dump()),
        ]
        self.assertTrue(self.boards.finish(42, fingerprint, "PR created", "Fixture PR"))
        calls = self.http.request.call_args_list
        self.assertEqual(len(calls), 5)
        for call in calls:
            self.assert_devops_authorization(call)
        self.assertNotIn("Content-Type", calls[0].kwargs["headers"])
        self.assertEqual(calls[-1].args[0], "PATCH")
        self.assertEqual(calls[-1].kwargs["headers"]["Content-Type"], "application/json-patch+json")
        self.assertEqual(calls[-1].kwargs["json"], [
            {"op": "test", "path": "/rev", "value": request.rev},
            {"op": "add", "path": "/fields/System.Tags", "value": "existing"},
        ])

    def test_rejected_pat_does_not_fall_back_to_managed_identity(self):
        self.http.request.side_effect = IntegrationError("Azure DevOps returned HTTP 401.")
        with self.assertRaisesRegex(IntegrationError, "HTTP 401"):
            self.boards.get(42)
        self.http.request.assert_called_once()


class RequestAndRenderingTests(unittest.TestCase):
    """Check construction/policy boundaries, not full Terraform semantic validity."""

    def test_request_from_boards_html_and_protected_path_rejection(self):
        request = work_request()
        parsed = parse_request("<pre>" + html.escape(request.model_dump_json()) + "</pre>")
        self.assertEqual(parsed, request)
        for directory in ("../escape", "/absolute", ".github/workflows", "stacks\\dev"):
            with self.subTest(directory=directory), self.assertRaises(RejectedRequest):
                parse_request(request.model_dump_json().replace("stacks/dev", directory.replace("\\", "\\\\")))

    def test_request_accepts_nonbreaking_indentation_from_the_boards_editor(self):
        request = work_request()
        self.assertEqual(parse_request(boards_rich_text(request)), request)

    def test_request_accepts_location_short_name_and_rejects_labels(self):
        parsed = parse_request(work_request(location="swedencentral").model_dump_json())
        self.assertEqual(parsed.location, "swedencentral")
        with self.assertRaisesRegex(RejectedRequest, "Invalid request fields: location"):
            parse_request(work_request(location="Sweden Central").model_dump_json())

    def test_fenced_rich_text_preserves_literal_nonbreaking_spaces_quotes_and_backslashes(self):
        request = work_request(
            requirements='Keep a\u00a0b, quoted "x\u00a0y", C:\\files\\a\u00a0b, and literal &nbsp; unchanged.'
        )
        description = (
            '<p>A note with an unmatched &quot; before the code.</p>'
            "<pre>```json<br>" + boards_rich_text(request) + "<br>```</pre>"
        )
        self.assertEqual(parse_request(description), request)

    def test_invalid_json_reports_a_position_without_echoing_input_values(self):
        with self.assertRaises(RejectedRequest) as raised:
            parse_request('{"requirements": "test-value-that-must-not-be-echoed",\n')
        self.assertEqual(raised.exception.status, "Needs information")
        self.assertRegex(str(raised.exception), r"Invalid request JSON.*line \d+ column \d+")
        self.assertNotIn("test-value-that-must-not-be-echoed", str(raised.exception))

    def test_module_only_rendering_pins_sources_and_escapes_expressions(self):
        composition = plan()
        composition.modules[0].inputs[0].value_json = '"${file(\\"secret\\")} %{ if true }"'
        content = render(42, work_request(), composition, catalog(), PROFILE)
        self.assertTrue(content["main.tf"].startswith("terraform {\n"))
        output = hcl_document(content)
        self.assertEqual(set(output), {"terraform", "provider", "module"})
        module = output["module"]["ado_42_group"]
        self.assertEqual(module["source"], module_source("modules/group", COMMIT))
        self.assertEqual(module["name"], '$${file("secret")} %%{ if true }')
        self.assertEqual(module["location"], "uksouth")
        self.assertEqual(module["tags"], {"environment": "dev"})

    def test_root_variable_declarations_tfvars_and_references_match(self):
        files = render(42, work_request(), plan(), catalog(), PROFILE)
        self.assertEqual(set(files), {"main.tf", "variables.tf", "terraform.tfvars"})
        declarations = hcl2.loads(files["variables.tf"])["variable"]
        names = {name.strip('"') for block in declarations for name in block}
        values = {name.strip('"') for name in hcl2.loads(files["terraform.tfvars"])}
        references = set(re.findall(r"\bvar\.([A-Za-z0-9_-]+)", files["main.tf"]))
        self.assertEqual(names, values)
        self.assertEqual(names, references)
        self.assertIn("var.ado_42_group_name", files["main.tf"])
        self.assertIn("description", files["variables.tf"])
        self.assertNotIn("$module_output", files["terraform.tfvars"])

    def test_create_requires_snake_case_module_instance_names(self):
        composition = plan()
        composition.modules[0].name = "Group-Primary"
        composition.coverage[0].module_names = ["Group-Primary"]
        with self.assertRaisesRegex(RejectedRequest, "snake_case"):
            render(42, work_request(), composition, catalog(), PROFILE)

    def test_standalone_naming_is_rejected_by_source_path_even_in_an_old_catalog(self):
        schemas = catalog()
        schemas.modules["modules/naming"] = Module(
            path="modules/naming", description="Internal naming helper",
            variables={}, outputs=["name"],
        )
        composition = plan()
        composition.modules.append(ModuleSelection(
            name="names", module_path="modules/naming", inputs=[],
        ))
        composition.modules[0].inputs[0].value_json = json.dumps({
            "$module_output": {"module": "names", "output": "name"}
        })
        cases = [
            (work_request(), composition),
            (work_request(required_module_paths=["modules/naming"]), plan()),
        ]
        for request, answer in cases:
            with self.subTest(required=request.required_module_paths):
                with self.assertRaisesRegex(RejectedRequest, "naming.*internal") as raised:
                    render(42, request, answer, schemas, PROFILE)
                self.assertEqual(raised.exception.status, "Needs information")

    def test_resource_naming_input_and_instance_name_remain_supported(self):
        schemas = catalog()
        schemas.modules["modules/group"].variables["naming"] = Variable(
            required=True, type="map(string)", description="Resource naming inputs",
        )
        naming = {"prefix": "demo", "suffix": "dev"}
        composition = plan()
        composition.modules[0].name = "naming"
        composition.modules[0].inputs.append(
            Assignment(name="naming", value_json=json.dumps(naming))
        )
        composition.coverage[0].module_names = ["naming"]
        output = hcl_document(render(42, work_request(), composition, schemas, PROFILE))
        self.assertEqual(set(output["module"]), {"ado_42_naming"})
        self.assertEqual(output["module"]["ado_42_naming"]["naming"], naming)
        self.assertEqual(
            output["module"]["ado_42_naming"]["source"], module_source("modules/group", COMMIT)
        )

    def test_hcl_preserves_literal_types_special_strings_and_object_keys(self):
        schemas = catalog()
        schemas.modules["modules/group"].variables["settings"] = Variable(
            required=True, type="any", description="Settings"
        )
        values = {
            'odd.key"\\\n': "line\n\t\r\b\f\u0000\\b",
            "unicode": "caf\u00e9 \U0001f600",
            "__is_block__": True,
            "values": [True, False, None, 7, 2.5, {}, []],
            "literal": '${file("secret")} %{ if true }',
        }
        composition = plan()
        composition.modules[0].inputs.append(
            Assignment(name="settings", value_json=json.dumps(values))
        )
        output = hcl_document(render(42, work_request(), composition, schemas, PROFILE))
        self.assertEqual(set(output), {"terraform", "provider", "module"})
        self.assertEqual(output["module"]["ado_42_group"]["settings"], {
            **values, "literal": '$${file("secret")} %%{ if true }',
        })

    def test_python_style_literals_from_model_are_coerced_to_json_values(self):
        schemas = catalog()
        schemas.modules["modules/group"].variables["private_endpoints_manage_dns_zone_group"] = Variable(
            required=False, type="bool", description="Manage private DNS zone group", default=True,
        )
        composition = plan()
        composition.modules[0].inputs.append(
            Assignment(name="private_endpoints_manage_dns_zone_group", value_json="False")
        )
        output = hcl_document(render(42, work_request(), composition, schemas, PROFILE))
        self.assertIs(output["module"]["ado_42_group"]["private_endpoints_manage_dns_zone_group"], False)

    def test_sensitive_string_inputs_require_reference_values(self):
        schemas = catalog()
        schemas.modules["modules/group"].variables["admin_password"] = Variable(
            required=True, type="string", description="Admin password", sensitive=True,
        )
        composition = plan()
        composition.modules[0].inputs.append(
            Assignment(name="admin_password", value_json='"test-only-password-value"')
        )
        with self.assertRaisesRegex(RejectedRequest, "Sensitive input admin_password"):
            render(42, work_request(), composition, schemas, PROFILE)

        composition.modules[0].inputs[-1].value_json = (
            '"https://kv-example.vault.azure.net/secrets/admin-password/1234567890abcdef"'
        )
        output = hcl_document(render(42, work_request(), composition, schemas, PROFILE))
        self.assertEqual(
            output["module"]["ado_42_group"]["admin_password"],
            "https://kv-example.vault.azure.net/secrets/admin-password/1234567890abcdef",
        )

    def test_non_json_expressions_still_require_valid_json_value(self):
        composition = plan()
        composition.modules[0].inputs[0].value_json = "module.group.id"
        with self.assertRaisesRegex(RejectedRequest, "must contain a JSON value"):
            render(42, work_request(), composition, catalog(), PROFILE)

    def test_invalid_hcl_attribute_names_are_rejected_before_publication(self):
        schemas = catalog()
        name = 'invalid\n}\nresource "unexpected" "value" {'
        schemas.modules["modules/group"].variables[name] = Variable(
            required=True, type="string", description="Invalid fixture identifier"
        )
        composition = plan()
        composition.modules[0].inputs.append(Assignment(name=name, value_json='"literal"'))
        with self.assertRaisesRegex(RejectedRequest, "HCL identifier"):
            render(42, work_request(), composition, schemas, PROFILE)

    def test_missing_module_or_incomplete_capability_blocks(self):
        composition = plan()
        composition.modules[0].module_path = "modules/not-available"
        with self.assertRaisesRegex(RejectedRequest, "Module not available"):
            render(42, work_request(), composition, catalog(), PROFILE)
        with self.assertRaisesRegex(IntegrationError, "capability-coverage mapping") as raised:
            render(42, work_request(), plan(coverage=[]), catalog(), PROFILE)
        self.assertTrue(raised.exception.retryable)

    def test_invalid_coverage_module_references_retry_instead_of_blocking(self):
        composition = plan(coverage=[Coverage(capability="resource-group", module_names=["missing"])])
        with self.assertRaisesRegex(IntegrationError, "missing selected modules") as raised:
            render(42, work_request(), composition, catalog(), PROFILE)
        self.assertTrue(raised.exception.retryable)

    def test_required_inputs_and_profile_location_are_enforced(self):
        composition = plan()
        composition.modules[0].inputs = []
        with self.assertRaisesRegex(RejectedRequest, "Required inputs"):
            render(42, work_request(), composition, catalog(), PROFILE)
        composition = plan()
        composition.modules[0].inputs.append(Assignment(name="location", value_json='"elsewhere"'))
        with self.assertRaisesRegex(RejectedRequest, "request or administrator deployment profile"):
            render(42, work_request(), composition, catalog(), PROFILE)
        composition = plan()
        composition.modules[0].inputs.append(
            Assignment(name="tags", value_json='{"environment": "prod"}')
        )
        with self.assertRaisesRegex(RejectedRequest, "tags conflict"):
            render(42, work_request(), composition, catalog(), PROFILE)

    def test_request_location_overrides_profile_default_for_create(self):
        output = hcl_document(render(
            42,
            work_request(location="northeurope"),
            plan(),
            catalog(),
            PROFILE,
        ))
        self.assertEqual(output["module"]["ado_42_group"]["location"], "northeurope")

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
        content = render(42, work_request(), composition, schemas, PROFILE)
        output = hcl_document(content)
        self.assertRegex(content["main.tf"], r"\bid\s*=\s*module\.ado_42_group\.id\b")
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
    """Verify selected interfaces and generated sources using actual parsing."""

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

    def test_indexes_actual_hcl_types_defaults_outputs_without_selecting_helpers(self):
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

    def test_external_dependencies_keep_generated_sources_in_platform_repository(self):
        github = Mock()
        for source in (
            "Azure/avm-utl-interfaces/azure",
            "git::https://github.com/example/shared-modules.git//interfaces?ref=main",
        ):
            github.archive.return_value = self.archive({
                "modules/group/main.tf": (
                    'variable "name" { type = string }\n'
                    f'module "external" {{ source = {json.dumps(source)} }}'
                ),
            })
            for selectors in (("modules/group",), ("modules/*",)):
                with self.subTest(source=source, selectors=selectors):
                    result = build_catalog(github, COMMIT, selectors)
                    output = hcl_document(render(42, work_request(), plan(), result, PROFILE))
                    self.assertEqual(output["module"], {
                        "ado_42_group": {
                            "source": (
                                "git::https://github.com/mathewsg/plat-terraform-modules.git"
                                f"//modules/group?ref={COMMIT}"
                            ),
                            "name": "demo",
                        },
                    })

    def test_nested_helper_dependencies_are_not_checked_or_made_selectable(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf": (
                'variable "name" { type = string }\n'
                'module "roles" { source = "./modules/role_assignments" }'
            ),
            "modules/group/modules/role_assignments/main.tf": (
                'module "interfaces" { source = "Azure/avm-utl-interfaces/azure" }'
            ),
        })
        result = build_catalog(github, COMMIT, ("modules/*",))
        self.assertEqual(set(result.modules), {"modules/group"})

    def test_naming_stays_internal_while_resource_naming_inputs_are_indexed(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf": (
                'variable "name" { type = string }\n'
                'variable "naming" { type = map(string) default = {} }\n'
                'module "names" { source = "../naming" }\n'
            ),
            "modules/naming/main.tf": 'variable "suffix" { type = list(string) }',
            "modules/naming-options/main.tf": 'output "id" { value = "fixture" }',
        })
        result = build_catalog(github, COMMIT, ("modules/*",))
        self.assertEqual(set(result.modules), {"modules/group", "modules/naming-options"})
        self.assertEqual(set(result.modules["modules/group"].variables), {"name", "naming"})
        self.assertFalse(result.modules["modules/group"].variables["naming"].required)
        self.assertEqual(result.modules["modules/group"].variables["naming"].default, {})

    def test_explicit_or_only_naming_selection_cannot_create_a_catalog(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/naming/main.tf": 'output "name" { value = "fixture" }',
        })
        for selectors, reason in (
            (("modules/naming",), "naming.*internal"),
            (("modules/*",), "matched no reusable child"),
        ):
            with self.subTest(selectors=selectors):
                with self.assertRaisesRegex(IntegrationError, reason):
                    build_catalog(github, COMMIT, selectors)

    def test_wildcard_discovers_only_immediate_reusable_children_and_deduplicates(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf": 'module "helper" { source = "./internal" }',
            "modules/group/internal/main.tf": 'output "id" { value = "fixture" }',
            "modules/network/main.tf.json": '{"output": {"id": {"value": "fixture"}}}',
            "modules/zgroup/main.tf": 'variable "name" { type = string }',
            "modules/main.tf": 'variable "parent_only" {}',
            "modules/documentation/README.md": "Not a Terraform module",
            "modules/container/deep/main.tf": 'variable "nested_only" {}',
            "modules/examples/main.tf": "Not parsed as Terraform",
            "modules/example/main.tf": "Not parsed as Terraform",
            "modules/tests/main.tf": "Not parsed as Terraform",
            "modules/Test/main.tf": "Not parsed as Terraform",
            "modules/.hidden/main.tf": "Not parsed as Terraform",
            "other/main.tf": 'variable "unapproved" {}',
        })
        result = build_catalog(
            github, COMMIT, ("modules/zgroup", "modules/*", "modules/group")
        )
        self.assertEqual(list(result.modules), [
            "modules/group", "modules/network", "modules/zgroup"
        ])
        self.assertEqual(result.modules["modules/network"].outputs, ["id"])
        self.assertEqual(github.archive.call_args.args[1], COMMIT)

    def test_wildcard_without_matches_fails_even_alongside_an_exact_directory(self):
        cases = [
            (("modules/*",), {
                "modules/main.tf": 'variable "parent_only" {}',
                "modules/container/deep/main.tf": 'variable "nested_only" {}',
                "modules/tests/main.tf": 'variable "excluded" {}',
                "modules/.hidden/main.tf": 'variable "excluded" {}',
            }),
            (("modules/group", "missing/*"), {
                "modules/group/main.tf": 'variable "name" {}',
            }),
        ]
        for selectors, files in cases:
            with self.subTest(selectors=selectors):
                github = Mock()
                github.archive.return_value = self.archive(files)
                with self.assertRaisesRegex(IntegrationError, "matched no reusable child"):
                    build_catalog(github, COMMIT, selectors)

    def test_explicit_test_or_hidden_directories_are_rejected(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf": 'variable "name" { type = string }',
            "modules/tests/main.tf": 'variable "fixture" { type = string }',
            "modules/.hidden/main.tf": 'variable "fixture" { type = string }',
        })
        for selectors in (("modules/tests",), ("modules/.hidden",)):
            with self.subTest(selectors=selectors):
                with self.assertRaisesRegex(IntegrationError, "hidden/test/example"):
                    build_catalog(github, COMMIT, selectors)

    def test_bad_directory_is_configuration_error_not_missing_workload_module(self):
        github = Mock()
        github.archive.return_value = self.archive({"README.md": "test fixture"})
        with self.assertRaisesRegex(IntegrationError, "catalog configuration error"):
            build_catalog(github, COMMIT, ("modules/group",))

    def test_root_directory_selector_remains_supported(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "main.tf": 'variable "name" { type = string }',
            "README.md": "Root module docs",
        })
        result = build_catalog(github, COMMIT, (".",))
        self.assertEqual(list(result.modules), ["."])

    def test_native_terraform_json_module_schema_is_indexed(self):
        github = Mock()
        github.archive.return_value = self.archive({
            "modules/group/main.tf.json": json.dumps({
                "module": {"interfaces": {"source": "Azure/avm-utl-interfaces/azure"}},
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


    def test_full_catalog_can_exceed_one_model_prompt_without_losing_modules(self):
        github = Mock()
        files = {}
        for index in range(22):
            path = f"modules/module-{index}"
            files[f"{path}/main.tf"] = 'variable "name" { type = string }\noutput "id" { value = "fixture" }'
            files[f"{path}/README.md"] = "Module documentation. " * 400
        github.archive.return_value = self.archive(files)
        result = build_catalog(github, COMMIT, ("modules/*",))
        self.assertEqual(len(result.modules), 22)
        self.assertGreater(len(result.model_dump_json()), MAX_INPUT_CHARACTERS)
        for module in result.modules.values():
            self.assertTrue(module.variables["name"].required)
            self.assertEqual(module.outputs, ["id"])


class PlannerTests(unittest.TestCase):
    """Keep full contracts while bounding discovery and composition requests."""

    def setUp(self):
        self.http = Mock()
        self.credential = Mock()
        self.credential.get_token.return_value.token = "test-only-model-token"
        self.planner = Planner(self.http, self.credential, settings())

    @staticmethod
    def answer(value, usage=None):
        body = {
            "status": "completed",
            "output": [{
                "type": "message",
                "content": [{"type": "output_text", "text": json.dumps(value)}],
            }],
        }
        if usage is not None:
            body["usage"] = usage
        return response(body)

    @staticmethod
    def large_catalog():
        result = catalog()
        for index in range(8):
            path = f"modules/other-{index}"
            result.modules[path] = Module(
                path=path, description="Another approved resource module.",
                variables={
                    "settings": Variable(
                        required=False, type="map(string)",
                        description="Complete variable contract. " * 1200,
                        default={"mode": "fixture"},
                        validations=[{"condition": "length(var.settings) > 0", "error_message": "Required"}],
                    ),
                },
                outputs=["id"],
            )
        return result

    def test_small_catalog_needs_one_call_and_keeps_complete_metadata(self):
        approved = catalog()
        self.http.request.return_value = self.answer(plan().model_dump())
        self.assertEqual(self.planner.compose(work_request(), approved, PROFILE), plan())
        self.http.request.assert_called_once()
        sent = self.http.request.call_args.kwargs["json"]
        self.assertFalse(sent["store"])
        self.assertEqual(json.loads(sent["input"])["catalog"], approved.model_dump())

    def test_readme_compaction_keeps_all_contracts_without_extra_inference(self):
        approved = catalog()
        for index in range(22):
            path = f"modules/documented-{index}"
            approved.modules[path] = approved.modules["modules/group"].model_copy(update={
                "path": path, "description": "Documentation. " * 550,
            })
        before = approved.model_dump_json()
        self.assertGreater(len(before), MAX_INPUT_CHARACTERS)
        self.http.request.return_value = self.answer(plan().model_dump())
        self.planner.compose(work_request(), approved, PROFILE)
        self.http.request.assert_called_once()
        sent = self.http.request.call_args.kwargs["json"]["input"]
        self.assertLessEqual(len(sent), MAX_INPUT_CHARACTERS)
        modules = json.loads(sent)["catalog"]["modules"]
        self.assertEqual(set(modules), set(approved.modules))
        for path, module in approved.modules.items():
            self.assertEqual(modules[path]["variables"], module.model_dump()["variables"])
            self.assertEqual(modules[path]["outputs"], module.outputs)
        self.assertEqual(approved.model_dump_json(), before)

    def test_large_contract_catalog_selects_candidates_from_the_complete_index(self):
        approved = self.large_catalog()
        self.assertGreater(len(approved.model_dump_json()), MAX_INPUT_CHARACTERS)
        self.http.request.side_effect = [
            self.answer({"module_paths": ["modules/group"]}),
            self.answer(plan().model_dump()),
        ]
        self.assertEqual(self.planner.compose(work_request(), approved, PROFILE), plan())
        discovery, composition = [
            call.kwargs["json"] for call in self.http.request.call_args_list
        ]
        for sent in (discovery, composition):
            self.assertLessEqual(len(sent["input"]), MAX_INPUT_CHARACTERS)
        index = json.loads(discovery["input"])["catalog_index"]["modules"]
        self.assertEqual(set(index), set(approved.modules))
        for path, module in approved.modules.items():
            self.assertEqual(index[path]["inputs"], sorted(module.variables))
            self.assertEqual(index[path]["outputs"], module.outputs)
        context = json.loads(composition["input"])
        self.assertEqual(set(context["catalog"]["modules"]), {"modules/group"})
        self.assertEqual(context["catalog"]["modules"]["modules/group"], approved.modules["modules/group"].model_dump())
        self.assertEqual(set(context["catalog_index"]["modules"]), set(approved.modules))

    def test_explicit_required_paths_are_kept_even_if_discovery_omits_them(self):
        approved = self.large_catalog()
        self.http.request.side_effect = [
            self.answer({"module_paths": ["modules/group"]}),
            self.answer(plan().model_dump()),
        ]
        self.planner.compose(
            work_request(required_module_paths=["modules/other-0"]), approved, PROFILE,
        )
        context = json.loads(self.http.request.call_args.kwargs["json"]["input"])
        self.assertEqual(set(context["catalog"]["modules"]), {"modules/group", "modules/other-0"})
        self.assertEqual(
            context["catalog"]["modules"]["modules/other-0"]["variables"],
            approved.modules["modules/other-0"].model_dump()["variables"],
        )

    def test_unapproved_or_duplicate_discovery_paths_retry_before_composition(self):
        for paths in (["modules/unapproved"], ["modules/group", "modules/group"]):
            with self.subTest(paths=paths):
                self.http.reset_mock()
                self.http.request.return_value = self.answer({"module_paths": paths})
                with self.assertRaises(IntegrationError) as raised:
                    self.planner.compose(work_request(), self.large_catalog(), PROFILE)
                self.assertTrue(raised.exception.retryable)
                self.http.request.assert_called_once()

    def test_empty_discovery_requests_clarification_not_false_unavailability(self):
        self.http.request.return_value = self.answer({"module_paths": []})
        with self.assertRaises(RejectedRequest) as raised:
            self.planner.compose(work_request(), self.large_catalog(), PROFILE)
        self.assertEqual(raised.exception.status, "Needs information")
        self.http.request.assert_called_once()

    def test_composition_retries_once_with_additional_approved_interface(self):
        self.http.request.side_effect = [
            self.answer({"module_paths": ["modules/group"]}),
            self.answer(plan(modules=[
                ModuleSelection(name="other", module_path="modules/other-0", inputs=[]),
            ]).model_dump()),
            self.answer(plan(modules=[
                ModuleSelection(name="other", module_path="modules/other-0", inputs=[]),
            ]).model_dump()),
        ]
        result = self.planner.compose(work_request(), self.large_catalog(), PROFILE)
        self.assertEqual(result.modules[0].module_path, "modules/other-0")
        self.assertEqual(len(self.http.request.call_args_list), 3)
        retried = json.loads(self.http.request.call_args_list[-1].kwargs["json"]["input"])
        self.assertEqual(set(retried["catalog"]["modules"]), {"modules/group", "modules/other-0"})

    def test_composition_still_fails_if_retry_selects_another_unprovided_interface(self):
        self.http.request.side_effect = [
            self.answer({"module_paths": ["modules/group"]}),
            self.answer(plan(modules=[
                ModuleSelection(name="other0", module_path="modules/other-0", inputs=[]),
            ]).model_dump()),
            self.answer(plan(modules=[
                ModuleSelection(name="other1", module_path="modules/other-1", inputs=[]),
            ]).model_dump()),
        ]
        with self.assertRaises(IntegrationError) as raised:
            self.planner.compose(work_request(), self.large_catalog(), PROFILE)
        self.assertTrue(raised.exception.retryable)
        self.assertIn("interface was not provided", str(raised.exception))

    def test_candidate_omission_cannot_be_reported_as_a_missing_module(self):
        self.http.request.side_effect = [
            self.answer({"module_paths": ["modules/group"]}),
            self.answer(plan(
                modules=[], coverage=[], unavailable_capabilities=["resource-group"],
            ).model_dump()),
        ]
        with self.assertRaises(RejectedRequest) as raised:
            self.planner.compose(work_request(), self.large_catalog(), PROFILE)
        self.assertEqual(raised.exception.status, "Needs information")
        self.assertIn("Other approved modules may be available", str(raised.exception))

    def test_oversized_selected_contracts_stop_before_composition_without_truncation(self):
        approved = self.large_catalog()
        self.http.request.return_value = self.answer({"module_paths": list(approved.modules)})
        with self.assertRaises(RejectedRequest) as raised:
            self.planner.compose(work_request(), approved, PROFILE)
        self.assertEqual(raised.exception.status, "Needs information")
        self.assertIn("complete module interfaces", str(raised.exception))
        self.http.request.assert_called_once()

    def test_updates_need_only_authorized_existing_interfaces_without_discovery(self):
        approved = self.large_catalog()
        existing = {"group": {"module_path": "modules/group", "inputs": {"name": {"expression": '"demo"'}}}}
        self.http.request.return_value = self.answer(plan().model_dump())
        self.planner.compose(
            work_request(operation="update", target_modules=["group"]),
            approved, PROFILE, existing,
        )
        self.http.request.assert_called_once()
        sent = json.loads(self.http.request.call_args.kwargs["json"]["input"])
        self.assertEqual(set(sent["catalog"]["modules"]), {"modules/group"})
        self.assertEqual(sent["existing_modules"], existing)

    def test_usage_checkpoint_accumulates_tokens_across_discovery_and_composition(self):
        approved = self.large_catalog()
        snapshots: list[dict[str, int]] = []
        self.http.request.side_effect = [
            self.answer(
                {"module_paths": ["modules/group"]},
                usage={
                    "input_tokens": 120,
                    "output_tokens": 30,
                    "total_tokens": 150,
                    "input_tokens_details": {"cached_tokens": 40},
                },
            ),
            self.answer(
                plan().model_dump(),
                usage={"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
            ),
        ]
        self.planner.compose(
            work_request(),
            approved,
            PROFILE,
            usage_checkpoint=lambda values: snapshots.append(values),
        )
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(snapshots[0]["FoundryCalls"], 1)
        self.assertEqual(snapshots[1]["FoundryCalls"], 2)
        self.assertEqual(snapshots[1]["FoundryUsageSamples"], 2)
        self.assertEqual(snapshots[1]["FoundryInputTokens"], 200)
        self.assertEqual(snapshots[1]["FoundryOutputTokens"], 50)
        self.assertEqual(snapshots[1]["FoundryTotalTokens"], 250)
        self.assertEqual(snapshots[1]["FoundryCachedInputTokens"], 40)

    def test_usage_checkpoint_handles_missing_usage_without_failing(self):
        snapshots: list[dict[str, int]] = []
        self.http.request.return_value = self.answer(plan().model_dump())
        self.planner.compose(
            work_request(),
            catalog(),
            PROFILE,
            usage_checkpoint=lambda values: snapshots.append(values),
        )
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0], {
            "FoundryCalls": 1,
            "FoundryUsageSamples": 0,
            "FoundryInputTokens": 0,
            "FoundryOutputTokens": 0,
            "FoundryTotalTokens": 0,
            "FoundryCachedInputTokens": 0,
        })


class ModuleSelectorTests(unittest.TestCase):
    """Keep the runtime selector boundary narrow and compatible with exact paths."""

    def test_exact_paths_and_single_terminal_wildcards_are_supported(self):
        for selector in (".", "modules/group", "modules/*", "modules/network/*"):
            with self.subTest(selector=selector):
                self.assertTrue(is_module_directory_selector(selector))

    def test_recursive_embedded_and_escaping_patterns_are_rejected(self):
        for selector in (
            "*", "modules/**", "modules/*/child", "modules/g*", "modules/?",
            "modules/[ab]", "../modules/*", "modules/../*", "/modules/*",
            "modules\\*", "modules//group", "modules/*/",
        ):
            with self.subTest(selector=selector):
                self.assertFalse(is_module_directory_selector(selector))


class CatalogCacheTests(unittest.TestCase):
    """Check that wildcard caches retain concrete paths without widening policy."""

    def setUp(self):
        self.storage = Mock()
        self.agent = Agent(
            replace(settings(), module_directories=("modules/*",)),
            Mock(), self.storage, Mock(), Mock(), Mock(),
        )

    def test_wildcard_cache_reuses_resolved_paths_without_downloading_again(self):
        cached = catalog()
        self.storage.read_blob.return_value = cached.model_dump_json().encode()
        with patch("agent.service.build_catalog") as builder:
            self.assertEqual(self.agent._catalog(COMMIT), cached)
        builder.assert_not_called()
        self.storage.write_blob.assert_not_called()

    def test_cache_rejects_unselected_nested_hidden_or_test_modules(self):
        for extra in (
            "unapproved/group", "modules/group/internal", "modules/tests", "modules/.hidden",
            "modules/naming",
        ):
            with self.subTest(extra=extra):
                cached = catalog()
                cached.modules[extra] = cached.modules["modules/group"].model_copy(
                    update={"path": extra}
                )
                self.storage.read_blob.return_value = cached.model_dump_json().encode()
                with self.assertRaisesRegex(IntegrationError, "Persisted catalog does not match"):
                    self.agent._catalog(COMMIT)

    def test_legacy_catalog_with_naming_is_rebuilt_instead_of_reused(self):
        legacy = catalog()
        legacy.modules["modules/naming"] = Module(
            path="modules/naming", description="Internal naming helper",
            variables={}, outputs=["name"],
        )
        self.storage.read_blob.side_effect = (
            lambda key: legacy.model_dump_json().encode() if key.startswith(("v1/catalog/", "v2/catalog/")) else None
        )
        current = catalog()
        with patch("agent.service.build_catalog", return_value=current) as builder:
            self.assertEqual(self.agent._catalog(COMMIT), current)
        builder.assert_called_once_with(
            self.agent.catalog_github, COMMIT, self.agent.settings.module_directories
        )
        self.storage.write_blob.assert_called_once_with(
            self.storage.read_blob.call_args.args[0], current.model_dump_json().encode()
        )

    def test_exact_directory_cache_still_rejects_other_direct_children(self):
        self.agent.settings = settings()
        cached = catalog()
        cached.modules["modules/other"] = cached.modules["modules/group"].model_copy(
            update={"path": "modules/other"}
        )
        self.storage.read_blob.return_value = cached.model_dump_json().encode()
        with self.assertRaisesRegex(IntegrationError, "Persisted catalog does not match"):
            self.agent._catalog(COMMIT)


class ModuleRevisionTests(unittest.TestCase):
    """Keep branch resolution stable across retries without freezing new requests."""

    def setUp(self):
        self.message = QueueMessage(task_id=42, fingerprint="b" * 64)
        self.claim = Claim(self.message, "owner", {})
        self.storage = Mock()
        self.storage.checkpoint.side_effect = lambda claim, values: claim.record.update(values)
        self.github = Mock()
        self.github.branch_commit.side_effect = [COMMIT, "c" * 40]
        self.agent = Agent(
            replace(settings(), module_commit=None), Mock(), self.storage,
            self.github, Mock(), Mock(),
        )

    def test_branch_head_is_checkpointed_once_per_request_not_once_per_attempt(self):
        self.assertEqual(self.agent._module_commit(self.claim), COMMIT)
        self.assertEqual(self.agent._module_commit(self.claim), COMMIT)
        self.github.branch_commit.assert_called_once_with("mathewsg/plat-terraform-modules", "main")
        self.assertEqual(self.claim.record["ModuleFingerprint"], self.message.fingerprint)
        self.assertEqual(self.claim.record["ModuleCommit"], COMMIT)
        self.message.fingerprint = "d" * 64
        self.assertEqual(self.agent._module_commit(self.claim), "c" * 40)
        self.assertEqual(self.github.branch_commit.call_count, 2)

    def test_explicit_pin_bypasses_branch_lookup(self):
        self.agent.settings = replace(self.agent.settings, module_commit=COMMIT)
        self.assertEqual(self.agent._module_commit(self.claim), COMMIT)
        self.github.branch_commit.assert_not_called()
        self.assertEqual(self.claim.record["ModuleCommit"], COMMIT)

    def test_existing_module_input_updates_keep_the_existing_pin(self):
        self.assertEqual(self.agent._module_commit(self.claim, COMMIT), COMMIT)
        self.github.branch_commit.assert_not_called()
        self.assertEqual(self.claim.record["ModuleCommit"], COMMIT)
        self.agent.settings = replace(self.agent.settings, module_commit="d" * 40)
        with self.assertRaisesRegex(RejectedRequest, "administrator"):
            self.agent._module_commit(self.claim, COMMIT)

    def test_corrupt_saved_pin_does_not_silently_track_a_newer_commit(self):
        self.claim.record.update({
            "ModuleFingerprint": self.message.fingerprint,
            "ModuleCommit": "main",
        })
        with self.assertRaisesRegex(IntegrationError, "Persisted request module commit is invalid"):
            self.agent._module_commit(self.claim)
        self.github.branch_commit.assert_not_called()

    def test_pin_must_be_saved_successfully_before_processing_can_continue(self):
        self.storage.checkpoint.side_effect = IntegrationError("Storage unavailable.", retryable=True)
        with self.assertRaises(IntegrationError):
            self.agent._module_commit(self.claim)
        self.assertNotIn("ModuleCommit", self.claim.record)


class SettingsRevisionTests(unittest.TestCase):
    """Exercise Terraform-style environment configuration for both revision modes."""

    def setUp(self):
        config = settings()
        self.environment = {
            "AZURE_CLIENT_ID": config.client_id,
            "ADO_ORGANIZATION_URL": config.ado_url,
            "ADO_PROJECT": config.ado_project,
            "ADO_TOKEN": config.ado_token,
            "ADO_READY_TAG": config.ready_tag,
            "ADO_WORK_ITEM_TYPE": config.work_item_type,
            "ADO_REQUEST_FIELD": config.request_field,
            "MODULE_BRANCH": "main",
            "MODULE_DIRECTORIES_JSON": '["modules/*"]',
            "ALLOWED_REPOSITORIES_JSON": '["example/workloads"]',
            "DEPLOYMENT_PROFILES_JSON": json.dumps({"dev": PROFILE.model_dump()}),
            "FOUNDRY_ENDPOINT": config.foundry_endpoint,
            "FOUNDRY_MODEL_DEPLOYMENT": config.model_deployment,
            "AGENT_BLOB_ENDPOINT": config.blob_endpoint,
            "AGENT_QUEUE_ENDPOINT": config.queue_endpoint,
            "AGENT_TABLE_ENDPOINT": config.table_endpoint,
            "WORK_QUEUE_NAME": config.queue_name,
            "STATE_TABLE_NAME": config.table_name,
            "CATALOG_CONTAINER_NAME": config.catalog_container,
            "GITHUB_TOKEN": config.github_token,
        }

    def test_branch_configuration_works_without_a_commit_and_keeps_wildcards(self):
        with patch.dict("os.environ", self.environment, clear=True):
            loaded = Settings.from_environment()
        self.assertIsNone(loaded.module_commit)
        self.assertEqual(loaded.module_branch, "main")
        self.assertEqual(loaded.module_directories, ("modules/*",))
        pinned_environment = {**self.environment, "MODULE_COMMIT": COMMIT}
        with patch.dict("os.environ", pinned_environment, clear=True):
            pinned = Settings.from_environment()
        self.assertEqual(pinned.module_commit, COMMIT)
        self.assertNotEqual(pinned.policy_revision, loaded.policy_revision)

    def test_invalid_commit_is_not_interpreted_as_a_branch(self):
        with patch.dict("os.environ", {**self.environment, "MODULE_COMMIT": "main"}, clear=True):
            with self.assertRaisesRegex(ValueError, "full 40-character commit SHA"):
                Settings.from_environment()

    def test_service_tokens_must_be_nonempty_resolved_and_service_specific(self):
        cases = [
            {name: value}
            for name in ("GITHUB_TOKEN", "ADO_TOKEN")
            for value in ("", "@Microsoft.KeyVault(SecretUri=unresolved)", "test-only-token\ntest-only-extra")
        ] + [{"ADO_TOKEN": self.environment["GITHUB_TOKEN"]}]
        for overrides in cases:
            with self.subTest(fields=list(overrides)):
                with patch.dict("os.environ", {**self.environment, **overrides}, clear=True):
                    with self.assertRaises(ValueError) as raised:
                        Settings.from_environment()
                for token in overrides.values():
                    if token:
                        self.assertNotIn(token, str(raised.exception))

    def test_token_rotation_does_not_change_policy_or_expose_credentials_in_repr(self):
        configured = settings()
        rotated = replace(
            configured, github_token="test-only-rotated-github-token",
            ado_token="test-only-rotated-devops-token",
        )
        self.assertEqual(configured.policy_revision, rotated.policy_revision)
        self.assertNotIn(configured.github_token, repr(configured))
        self.assertNotIn(configured.ado_token, repr(configured))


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
        self.publisher.prepare.return_value = RepositorySnapshot(
            "example/workloads", "stacks/dev", "main", "automation/test", "base", "create", {},
        )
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

    def test_root_default_and_handwritten_update_flow_publish_matching_files(self):
        from test_publishing import MemoryGitHub

        github = MemoryGitHub()
        self.agent.publisher = Publisher(github, self.settings.allowed_repositories)
        self.storage.checkpoint.side_effect = lambda claim, values: claim.record.update(values)
        request = work_request().model_dump()
        del request["target_directory"]
        self.item.fields["System.Description"] = json.dumps(request)
        self.message.fingerprint = self.item.fingerprint(
            self.settings.request_field, self.settings.policy_revision
        )
        self.agent.process(self.message)
        first = self.claim.record["Head"]
        first_files = {
            entry["path"]: github.blobs[entry["sha"]].decode()
            for entry in github.trees[github.commits[first]["tree"]["sha"]]
        }
        self.assertEqual(set(first_files), {"main.tf", "variables.tf", "terraform.tfvars"})
        self.assertEqual(self.boards.finish.call_args.args[2], "PR created")

        github.seed_files({
            "main.tf": (
                '# Hand-written module; preserve this comment.\nmodule "group" {\n'
                f'  source = "{module_source("modules/group", COMMIT)}"\n'
                '  name = var.group_name # preserve this too\n  location = "uksouth"\n}\n'
            ),
            "variables.tf": 'variable "group_name" { type = string }\n',
            "terraform.tfvars": 'group_name = "before" # keep this comment\n',
            "unrelated.tf": 'resource "terraform_data" "keep" { input = "unchanged" }\n',
            "README.md": "Keep this file byte-for-byte.\n",
        })
        self.claim.record.clear()
        self.storage.read_blob.return_value = None
        self.item.fields["System.Description"] = work_request(
            target_directory=".", operation="update", target_modules=["group"],
            requirements="Change only the group name to after.",
        ).model_dump_json()
        self.message.fingerprint = self.item.fingerprint(
            self.settings.request_field, self.settings.policy_revision
        )
        self.planner.compose.return_value = plan(modules=[ModuleSelection(
            name="group", module_path="modules/group",
            inputs=[Assignment(name="name", value_json='"after"')],
        )])
        original_main = github.blobs[github.trees["seed"][0]["sha"]]
        self.agent.process(self.message)
        result = {
            entry["path"]: github.blobs[entry["sha"]]
            for entry in github.trees[github.commits[self.claim.record["Head"]]["tree"]["sha"]]
        }
        self.assertEqual(result["main.tf"], original_main)
        self.assertEqual(result["terraform.tfvars"], b'group_name = "after" # keep this comment\n')
        self.assertEqual(result["unrelated.tf"], b'resource "terraform_data" "keep" { input = "unchanged" }\n')
        self.assertEqual(result["README.md"], b"Keep this file byte-for-byte.\n")
        self.assertEqual(github.branches["main"], "base")
        self.assertEqual(self.boards.finish.call_args.args[2], "PR created")
        self.assertEqual(
            self.planner.compose.call_args.args[3]["group"]["inputs"]["name"]["expression"], '"before"'
        )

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

    def test_explicit_naming_requirement_stops_before_pin_model_and_publication(self):
        self.item.fields["System.Description"] = work_request(
            required_module_paths=["modules/naming"]
        ).model_dump_json()
        self.message.fingerprint = self.item.fingerprint(
            self.settings.request_field, self.settings.policy_revision
        )
        with patch.object(self.agent, "_module_commit") as pin:
            self.agent.process(self.message)
        pin.assert_not_called()
        self.planner.compose.assert_not_called()
        self.publisher.publish.assert_not_called()
        self.assertEqual(self.boards.finish.call_args.args[2], "Needs information")
        self.assertIn("naming inputs", self.boards.finish.call_args.args[3])

    def test_cached_composition_cannot_publish_a_standalone_naming_module(self):
        composition = plan()
        composition.modules.append(ModuleSelection(
            name="names", module_path="modules/naming", inputs=[],
        ))
        self.storage.read_blob.return_value = composition.model_dump_json().encode()
        self.agent.process(self.message)
        self.planner.compose.assert_not_called()
        self.publisher.publish.assert_not_called()
        self.storage.write_blob.assert_not_called()
        self.assertEqual(self.boards.finish.call_args.args[2], "Needs information")
        self.assertIn("naming inputs", self.boards.finish.call_args.args[3])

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

    def test_branch_retry_reuses_both_the_pinned_commit_and_saved_composition(self):
        self.settings = replace(self.settings, module_commit=None)
        self.agent.settings = self.settings
        self.message.fingerprint = self.item.fingerprint(
            self.settings.request_field, self.settings.policy_revision
        )
        self.agent.catalog_github.branch_commit.side_effect = [COMMIT, "c" * 40]
        self.storage.checkpoint.side_effect = lambda claim, values: claim.record.update(values)
        self.storage.read_blob.side_effect = [None, plan().model_dump_json().encode()]
        self.publisher.publish.side_effect = [
            IntegrationError("GitHub unavailable.", retryable=True),
            Publication("https://github.com/example/workloads/pull/1", "automation/test", "head", "digest"),
        ]
        with self.assertRaises(IntegrationError):
            self.agent.process(self.message)
        self.agent.process(self.message)
        self.agent.catalog_github.branch_commit.assert_called_once()
        self.planner.compose.assert_called_once()
        self.assertEqual(self.claim.record["ModuleCommit"], COMMIT)
        plan_blob_key = self.storage.write_blob.call_args.args[0]
        self.assertTrue(plan_blob_key.endswith(f"/{self.message.fingerprint}/base/{COMMIT}.json"))
        first, retry = self.publisher.publish.call_args_list
        self.assertEqual(first.kwargs["files"], retry.kwargs["files"])
        self.assertIn(f"?ref={COMMIT}", retry.kwargs["files"]["main.tf"])
        self.assertEqual(self.boards.finish.call_args.args[2], "PR created")


class WorkspaceUpdateTests(unittest.TestCase):
    """Keep edits scoped to authorized module inputs and their actual variables."""

    def setUp(self):
        self.files = {
            "main.tf": (
                '# Preserve the module and its comments.\nmodule "group-one" {\n'
                f'  source = "{module_source("modules/group", COMMIT)}"\n'
                '  name = var.group_name # keep this\n'
                '  location = "uksouth"\n'
                '  tags = var.group_tags\n}\n'
            ),
            "variables.tf": (
                'variable "group_name" {\n  type = string\n'
                '  validation {\n    condition = length(var.group_name) > 0\n'
                '    error_message = "Required"\n  }\n}\n'
                'variable "group_tags" { type = map(string) }\n'
            ),
            "terraform.tfvars": (
                '# Keep existing values and comments.\n'
                'group_name = "before" # keep this too\n'
                'group_tags = { environment = "dev", owner = "existing", cost = "keep" }\n'
            ),
            "unrelated.tf": 'resource "terraform_data" "keep" { input = "unchanged" }\n',
        }
        self.request = work_request(operation="update", target_modules=["group-one"])

    def render_patch(self, **inputs):
        return render(
            42, self.request,
            plan(
                modules=[ModuleSelection(
                    name="group-one", module_path="modules/group",
                    inputs=[Assignment(name=name, value_json=json.dumps(value)) for name, value in inputs.items()],
                )],
                coverage=[Coverage(capability="resource-group", module_names=["group-one"])],
            ),
            catalog(), PROFILE, Workspace(self.files),
        )

    def test_update_reuses_the_existing_variable_and_preserves_every_other_byte(self):
        original = dict(self.files)
        for bom, newline in (("", "\n"), ("\ufeff", "\r\n")):
            with self.subTest(bom=bool(bom), newline=repr(newline)):
                self.files = {name: bom + content.replace("\n", newline) for name, content in original.items()}
                result = self.render_patch(name="after")
                self.assertEqual(result, {
                    "terraform.tfvars": self.files["terraform.tfvars"].replace('"before"', '"after"'),
                })

    def test_literal_input_is_replaced_by_a_matching_new_variable(self):
        self.files["main.tf"] = self.files["main.tf"].replace("var.group_name", '"before"')
        result = self.render_patch(name="after")
        self.assertIn("name = var.group-one_name # keep this", result["main.tf"])
        self.assertTrue(result["variables.tf"].startswith(self.files["variables.tf"]))
        self.assertIn('variable "group-one_name"', result["variables.tf"])
        self.assertTrue(result["terraform.tfvars"].startswith(self.files["terraform.tfvars"]))
        self.assertIn('group-one_name = "after"', result["terraform.tfvars"])
        self.assertNotIn("unrelated.tf", result)

    def test_object_patch_preserves_unspecified_map_entries(self):
        result = self.render_patch(tags={"owner": "new"})
        self.assertNotIn("main.tf", result)
        tags = hcl2.loads(result["terraform.tfvars"], serialization_options=SerializationOptions(
            strip_string_quotes=True, explicit_blocks=False, with_comments=False, preserve_heredocs=False,
        ))["group_tags"]
        self.assertEqual(tags, {"environment": "dev", "owner": "new", "cost": "keep"})
        result = self.render_patch(tags={"cost": {"$remove": True}})
        self.assertNotIn("cost", result["terraform.tfvars"])
        self.assertIn('owner', result["terraform.tfvars"])
        with self.assertRaisesRegex(RejectedRequest, "profile tags cannot be removed"):
            self.render_patch(tags={"environment": {"$remove": True}})
        with self.assertRaisesRegex(RejectedRequest, "does not exist"):
            self.render_patch(tags={"missing": {"$remove": True}})

    def test_effective_auto_tfvars_value_is_updated_without_changing_lower_precedence(self):
        self.files["z.auto.tfvars"] = 'group_name = "effective"\n'
        result = self.render_patch(name="after")
        self.assertEqual(result, {"z.auto.tfvars": 'group_name = "after"\n'})
        context = Workspace(self.files).context(["group-one"], catalog())
        self.assertEqual(context["group-one"]["inputs"]["name"]["expression"], '"effective"')

    def test_shared_variable_cannot_change_unrelated_code_indirectly(self):
        self.files["unrelated.tf"] += 'output "shared" { value = var.group_name }\n'
        with self.assertRaisesRegex(RejectedRequest, "shared"):
            self.render_patch(name="after")

    def test_expression_backed_object_cannot_be_silently_stringified_or_replaced(self):
        for expression in (
            'merge({ owner = "old" }, var.extra)', '{ owner = var.owner }',
            '{ owner = 1 + 2 }', '{ (1 + 2) = "value" }',
        ):
            with self.subTest(expression=expression):
                self.files["terraform.tfvars"] = f'group_name = "before"\ngroup_tags = {expression}\n'
                with self.assertRaisesRegex(RejectedRequest, "cannot be merged safely"):
                    self.render_patch(tags={"owner": "new"})

    def test_sensitive_values_are_redacted_from_model_context(self):
        self.files["variables.tf"] += 'variable "private_value" {\n  type = string\n  sensitive = true\n}\n'
        self.files["main.tf"] = self.files["main.tf"].replace("var.group_name", "var.private_value")
        self.files["terraform.tfvars"] += 'private_value = "test-only-private-value"\n'
        context = Workspace(self.files).context(["group-one"], catalog())
        self.assertEqual(context["group-one"]["inputs"]["name"], {"redacted": True})
        self.assertNotIn("test-only-private-value", json.dumps(context))
        schemas = catalog()
        schemas.modules["modules/group"].variables["tags"].sensitive = True
        self.assertEqual(
            Workspace(self.files).context(["group-one"], schemas)["group-one"]["inputs"]["tags"],
            {"redacted": True},
        )

    def test_missing_targets_sources_and_unrequested_modules_are_rejected(self):
        workspace = Workspace(self.files)
        self.assertEqual(workspace.target_commit(["group-one"]), COMMIT)
        with self.assertRaisesRegex(RejectedRequest, "does not exist"):
            workspace.target_commit(["typo"])
        with self.assertRaisesRegex(RejectedRequest, "exactly"):
            render(42, self.request, plan(), catalog(), PROFILE, workspace)
        self.files["main.tf"] = self.files["main.tf"].replace(COMMIT, "main")
        with self.assertRaisesRegex(RejectedRequest, "full-commit"):
            Workspace(self.files).target_commit(["group-one"])

    def test_dependency_changes_remove_old_edges_before_checking_for_cycles(self):
        self.files["main.tf"] += (
            '\nmodule "other" {\n'
            f'  source = "{module_source("modules/group", COMMIT)}"\n'
            '  name = module.group-one.id\n  location = "uksouth"\n}\n'
        )
        self.request.target_modules.append("other")
        result = render(
            42, self.request,
            plan(
                modules=[
                    ModuleSelection(
                        name="group-one", module_path="modules/group",
                        inputs=[Assignment(name="name", value_json=json.dumps({
                            "$module_output": {"module": "other", "output": "id"}
                        }))],
                    ),
                    ModuleSelection(
                        name="other", module_path="modules/group",
                        inputs=[Assignment(name="name", value_json='"independent"')],
                    ),
                ],
                coverage=[Coverage(capability="resource-group", module_names=["group-one", "other"])],
            ),
            catalog(), PROFILE, Workspace(self.files),
        )
        self.assertIn("name = module.other.id", result["main.tf"])
        self.assertIn("name = var.other_name", result["main.tf"])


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
