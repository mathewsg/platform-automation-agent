"""Construct native Terraform HCL from an untrusted structured composition.

This is the module-only enforcement boundary: source URLs, provider settings,
and root block kinds come from application policy, not model-written HCL.
Checks concern request completeness and safe construction. Generated-code
validation, provider execution, and planning remain the GitHub workflow's job.
"""

import ast
import json
import hashlib
import math
import re
from collections.abc import Iterable
from itertools import chain, groupby
from typing import Any

from .catalog import Catalog, module_source
from .config import NAMING_MODULE_PATH
from .errors import IntegrationError, RejectedRequest
from .models import DeploymentProfile, GenerationPlan, WorkRequest
from .workspace import Workspace

RESERVED_INPUTS = {"source", "version", "count", "for_each", "depends_on", "providers"}
HCL_ESCAPES = {
    **{code: f"\\u{code:04x}" for code in range(32)},
    ord("\\"): "\\\\", ord('"'): '\\"',
    ord("\n"): "\\n", ord("\r"): "\\r", ord("\t"): "\\t",
}
SNAKE_CASE_INSTANCE = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
REFERENCE_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://\S+$")


def _identifier(value: str) -> bool:
    return value.replace("-", "_").isidentifier()


def _quoted(value: str) -> str:
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise RejectedRequest("Input strings must contain valid Unicode.", "Needs information")
    value = value.replace("${", "$${").replace("%{", "%%{")
    # HCL does not support JSON's short \b and \f string escapes.
    return '"' + value.translate(HCL_ESCAPES) + '"'


def _attributes(values: dict[str, str], indent: int) -> str:
    lines: list[str] = []
    # Terraform aligns contiguous single-line assignments, not multiline values.
    for multiline, group in groupby(values.items(), key=lambda item: "\n" in item[1]):
        entries = list(group)
        width = 0 if multiline else max(len(key) for key, _ in entries)
        lines.extend(f"{' ' * indent}{key:<{width}} = {value}" for key, value in entries)
    return "\n".join(lines)


def _invalid_constant(constant: str) -> None:
    """Reject NaN/Infinity, which Python's JSON decoder otherwise accepts."""
    raise ValueError(f"Non-JSON numeric constant: {constant}")


def _json_literal(node: Any, depth: int = 0) -> bool:
    """Allow only finite JSON-compatible values after tolerant fallback parsing."""
    if depth > 30:
        return False
    if node is None or isinstance(node, (bool, str)):
        return True
    if isinstance(node, int):
        return True
    if isinstance(node, float):
        return math.isfinite(node)
    if isinstance(node, list):
        return all(_json_literal(child, depth + 1) for child in node)
    if isinstance(node, dict):
        return all(
            isinstance(key, str) and _json_literal(child, depth + 1)
            for key, child in node.items()
        )
    return False


def _decode_assignment(value_json: str, key: str) -> Any:
    """Decode JSON first, then tolerate Python-style literals from model drift."""
    try:
        return json.loads(value_json, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        try:
            literal = ast.literal_eval(value_json)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
            raise RejectedRequest(f"Input {key} must contain a JSON value.", "Needs information") from error
        if not _json_literal(literal):
            raise RejectedRequest(f"Input {key} must contain a JSON value.", "Needs information")
        return literal


def _variable_description(module_name: str, argument: str, description: str, sensitive: bool) -> str:
    detail = " ".join(description.split())
    prefix = f"Input {argument} for module {module_name}."
    text = f"{prefix} {detail}" if detail else prefix
    if sensitive:
        text += " Treat this value as sensitive."
    return text


def check_root_module_paths(paths: Iterable[str]) -> None:
    if NAMING_MODULE_PATH in paths:
        raise RejectedRequest(
            f"{NAMING_MODULE_PATH} is internal to the Azure resource modules and must not be "
            "called separately in generated code. Remove any explicit requirement for it and "
            "use the resource modules' declared naming inputs or defaults instead. "
            "Cannot proceed; no branch or PR was created.",
            "Needs information",
        )


def render(
    task_id: int,
    request: WorkRequest,
    plan: GenerationPlan,
    catalog: Catalog,
    profile: DeploymentProfile,
    workspace: Workspace | None = None,
) -> dict[str, str]:
    """Preflight a composition and construct matching native HCL files.

    Every requested capability and explicit module must be accounted for. Inputs
    must belong to catalog interfaces, required values must exist, and profile
    policy cannot be overridden. Only declared module outputs can become
    expressions; all other model-supplied strings remain escaped literals.
    Rejections happen before Publisher can create a branch or PR.
    """
    check_root_module_paths(chain(
        request.required_module_paths, (module.module_path for module in plan.modules)
    ))
    if plan.clarification:
        raise RejectedRequest(plan.clarification[:2000], "Needs information")
    if plan.unavailable_capabilities:
        raise RejectedRequest(
            "Required module capability is not available in the approved catalog: "
            + ", ".join(plan.unavailable_capabilities)
            + f". Catalog commit: {catalog.commit}. Cannot proceed; no branch or PR was created."
        )
    selected = {module.name: module for module in plan.modules}
    if not selected or len(selected) != len(plan.modules):
        raise RejectedRequest("The module composition is empty or has duplicate names.", "Needs information")
    if request.operation == "create":
        invalid = sorted(name for name in selected if not SNAKE_CASE_INSTANCE.fullmatch(name))
        if invalid:
            raise RejectedRequest(
                "For create operations, module instance names must be lowercase snake_case "
                "(letters, digits, underscores).",
                "Needs information",
            )
    coverage = {item.capability: item.module_names for item in plan.coverage}
    if len(coverage) != len(plan.coverage) or set(coverage) != set(request.capabilities):
        raise IntegrationError(
            "Foundry returned an incomplete capability-coverage mapping.", retryable=True,
        )
    if any(not names or any(name not in selected for name in names) for names in coverage.values()):
        raise IntegrationError(
            "Foundry returned capability coverage that references missing selected modules.", retryable=True,
        )
    missing = {module.module_path for module in plan.modules} - catalog.modules.keys()
    missing.update(set(request.required_module_paths) - catalog.modules.keys())
    if missing:
        raise RejectedRequest(
            f"Module not available: {', '.join(sorted(missing))}, at approved commit {catalog.commit}. "
            "Cannot proceed; no branch or PR was created."
        )
    if set(request.required_module_paths) - {module.module_path for module in plan.modules}:
        raise RejectedRequest("The composition omitted an explicitly required module.", "Needs information")
    if request.operation == "update":
        if workspace is None or set(selected) != set(request.target_modules):
            raise RejectedRequest("The update must account for exactly the requested target_modules.", "Needs information")
        for name, selection in selected.items():
            if selection.module_path != workspace.module_path(name):
                raise RejectedRequest("An input update cannot replace an existing module source.", "Needs information")
    elif workspace is not None:
        raise RejectedRequest("Existing-code edits require operation update.", "Needs information")
    expected_location = request.location or profile.location

    names = {name: name if workspace else f"ado_{task_id}_{name}" for name in selected}
    dependencies: dict[str, set[str]] = (
        workspace.dependencies({name: {assignment.name for assignment in module.inputs} for name, module in selected.items()})
        if workspace else {name: set() for name in selected}
    )
    declarations: dict[str, str] = {}
    variable_values: dict[str, str] = {}
    variable_origins: dict[str, tuple[str, str, tuple[str | int, ...]]] = {}

    def value(node: Any, owner: str, depth: int = 0, indent: int = 2) -> str:
        """Encode literals and construct only catalog-checked output expressions.

        The owner dependency set records only references built by this function,
        allowing cycle detection without evaluating arbitrary Terraform syntax.
        """
        if depth > 30:
            raise RejectedRequest("A module input exceeds the nesting limit.", "Needs information")
        if isinstance(node, dict):
            if "$remove" in node:
                raise RejectedRequest("Removal markers are only valid in existing-object update patches.", "Needs information")
            if "$module_output" in node:
                reference = node["$module_output"]
                if (
                    set(node) != {"$module_output"}
                    or not isinstance(reference, dict)
                    or set(reference) != {"module", "output"}
                ):
                    raise RejectedRequest("Module output reference has an invalid shape.", "Needs information")
                target = reference["module"]
                output = reference["output"]
                if (
                    not isinstance(target, str)
                    or not isinstance(output, str)
                    or target not in selected
                    or output not in catalog.modules[selected[target].module_path].outputs
                ):
                    raise RejectedRequest("A module output reference is not available in the catalog.", "Needs information")
                if not _identifier(output):
                    raise RejectedRequest("A module output name is not a valid HCL identifier.", "Needs information")
                dependencies[owner].add(target)
                return "module." + names[target] + "." + output
            if not node:
                return "{}"
            entries = {
                key if _identifier(key) else _quoted(key): value(child, owner, depth + 1, indent + 2)
                for key, child in node.items()
            }
            return "{\n" + _attributes(entries, indent + 2) + "\n" + " " * indent + "}"
        if isinstance(node, list):
            if not node:
                return "[]"
            items = [
                " " * (indent + 2) + value(child, owner, depth + 1, indent + 2) + ","
                for child in node
            ]
            return "[\n" + "\n".join(items) + "\n" + " " * indent + "]"
        if isinstance(node, str):
            return _quoted(node)
        try:
            return json.dumps(node, allow_nan=False)
        except ValueError as error:
            raise RejectedRequest("Module inputs must use finite JSON numbers.", "Needs information") from error

    def contains_reference(node: Any, depth: int = 0) -> bool:
        if depth > 30:
            raise RejectedRequest("A module input exceeds the nesting limit.", "Needs information")
        if isinstance(node, dict):
            return "$module_output" in node or any(contains_reference(child, depth + 1) for child in node.values())
        return isinstance(node, list) and any(contains_reference(child, depth + 1) for child in node)

    def bind(node: Any, owner: str, argument: str, path: tuple[str | int, ...] = (), indent: int = 2) -> str:
        if len(path) > 30:
            raise RejectedRequest("A module input exceeds the nesting limit.", "Needs information")
        if not contains_reference(node):
            name = workspace.variable_for(owner, argument) if workspace and not path else None
            if name is None:
                name = f"{names[owner]}_{argument}"
                if path:
                    name += "_" + hashlib.sha256(json.dumps(path).encode()).hexdigest()[:12]
                if workspace and name in workspace.variables:
                    raise RejectedRequest(
                        f"Variable {name} already exists outside this input; use a dedicated variable.",
                        "Needs information",
                    )
            origin = owner, argument, path
            if name in variable_origins and variable_origins[name] != origin:
                raise RejectedRequest("Generated variable names collide; use distinct module/input names.", "Needs information")
            variable_origins[name] = origin
            kind = (
                "bool" if isinstance(node, bool) else
                "number" if isinstance(node, (int, float)) else
                "string" if isinstance(node, str) else "any"
            )
            variable_schema = catalog.modules[selected[owner].module_path].variables[argument]
            sensitive = variable_schema.sensitive
            declaration = {
                "description": _quoted(
                    _variable_description(names[owner], argument, variable_schema.description, sensitive)
                ),
                "type": kind,
                **({"sensitive": "true"} if sensitive else {}),
            }
            declarations[name] = f'variable "{name}" {{\n{_attributes(declaration, 2)}\n}}'
            variable_values[name] = value(node, owner, indent=0)
            return f"var.{name}"
        if isinstance(node, dict):
            if "$module_output" in node:
                return value(node, owner)
            entries = {
                key if _identifier(key) else _quoted(key): bind(child, owner, argument, (*path, key), indent + 2)
                for key, child in node.items()
            }
            return "{\n" + _attributes(entries, indent + 2) + "\n" + " " * indent + "}"
        items = [
            " " * (indent + 2) + bind(child, owner, argument, (*path, index), indent + 2) + ","
            for index, child in enumerate(node)
        ]
        return "[\n" + "\n".join(items) + "\n" + " " * indent + "]"

    modules: dict[str, dict[str, str]] = {}
    for name, selection in selected.items():
        schema = catalog.modules[selection.module_path]
        assignments = {assignment.name: assignment for assignment in selection.inputs}
        if len(assignments) != len(selection.inputs):
            raise RejectedRequest("A module has duplicate input assignments.", "Needs information")
        unknown = set(assignments) - schema.variables.keys()
        if unknown or set(assignments) & RESERVED_INPUTS:
            raise RejectedRequest("A selected module has unavailable or reserved inputs.", "Needs information")
        if any(not _identifier(key) for key in assignments):
            raise RejectedRequest("A module input name is not a valid HCL identifier.", "Needs information")
        arguments: dict[str, Any] = {}
        for key, assignment in assignments.items():
            decoded = _decode_assignment(assignment.value_json, key)
            if (
                schema.variables[key].sensitive
                and isinstance(decoded, str)
                and not REFERENCE_URI.fullmatch(decoded)
            ):
                raise RejectedRequest(
                    f"Sensitive input {key} must use a reference string (for example a URI) "
                    "or a module output reference, not a literal secret value.",
                    "Needs information",
                )
            if key == "tags" and isinstance(decoded, dict) and any(
                tag in profile.tags and isinstance(child, dict) and "$remove" in child
                for tag, child in decoded.items()
            ):
                raise RejectedRequest("Required deployment-profile tags cannot be removed.", "Needs information")
            arguments[key] = (
                workspace.merge_input(name, key, decoded, schema.variables[key].default)
                if workspace else decoded
            )
        # Inject policy defaults only when the module actually declares the input.
        for key, default in {
            "location": expected_location,
            "subscription_id": profile.subscription_id,
        }.items():
            if key in schema.variables and (workspace is None or key in arguments):
                if key in arguments and arguments[key] != default:
                    raise RejectedRequest(
                        f"Input {key} must match the request or administrator deployment profile."
                    )
                arguments[key] = default
        if "tags" in schema.variables and (workspace is None or "tags" in arguments):
            tags = arguments.get("tags", {})
            if not isinstance(tags, dict) or "$module_output" in tags:
                raise RejectedRequest("Tags must be literal JSON so required profile tags can be enforced.")
            if any(key in tags and tags[key] != expected for key, expected in profile.tags.items()):
                raise RejectedRequest("Input tags conflict with the administrator deployment profile.")
            arguments["tags"] = {**tags, **profile.tags}
        required = {key for key, variable in schema.variables.items() if variable.required}
        present = arguments.keys() | (workspace.modules[name].attributes.keys() if workspace else set())
        if required - present:
            raise RejectedRequest(
                f"Required inputs are missing for {selection.module_path}: "
                + ", ".join(sorted(required - present)),
                "Needs information",
            )
        modules[names[name]] = {
            **({"source": _quoted(module_source(selection.module_path, catalog.commit))} if workspace is None else {}),
            **{key: bind(node, name, key) for key, node in arguments.items()},
        }

    # Remove dependency-free instances until no graph remains or a cycle is found.
    remaining = set(dependencies)
    while remaining:
        ready = {name for name in remaining if not dependencies[name] & remaining}
        if not ready:
            raise RejectedRequest("Module output references contain a cycle.", "Needs information")
        remaining -= ready
    if workspace is not None:
        return workspace.apply(modules, declarations, variable_values)
    declarations["subscription_id"] = (
        'variable "subscription_id" {\n'
        '  description = "Azure subscription ID from the administrator deployment profile."\n'
        "  type        = string\n}"
    )
    variable_values["subscription_id"] = _quoted(profile.subscription_id)
    # This fixed root shape offers no resource, data, or provisioner entry point.
    blocks = [
        "terraform {\n"
        '  required_version = ">= 1.5"\n\n'
        "  required_providers {\n"
        "    azurerm = {\n"
        '      source  = "hashicorp/azurerm"\n'
        f"      version = {_quoted(profile.azurerm_version)}\n"
        "    }\n"
        "  }\n"
        "}",
        'provider "azurerm" {\n'
        "  features {}\n\n"
        "  subscription_id = var.subscription_id\n"
        "}",
    ]
    blocks.extend(
        f'module "{name}" {{\n{_attributes(arguments, 2)}\n}}'
        for name, arguments in modules.items()
    )
    return {
        "main.tf": "\n\n".join(blocks) + "\n",
        "variables.tf": "\n\n".join(declarations.values()) + "\n",
        "terraform.tfvars": _attributes(variable_values, 0) + "\n",
    }
