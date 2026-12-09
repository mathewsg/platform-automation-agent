"""Construct native Terraform HCL from an untrusted structured composition.

This is the module-only enforcement boundary: source URLs, provider settings,
and root block kinds come from application policy, not model-written HCL.
Checks concern request completeness and safe construction. Generated-code
validation, provider execution, and planning remain the GitHub workflow's job.
"""

import json
from itertools import groupby
from typing import Any

from .catalog import Catalog, module_source
from .errors import RejectedRequest
from .models import DeploymentProfile, GenerationPlan, WorkRequest

RESERVED_INPUTS = {"source", "version", "count", "for_each", "depends_on", "providers"}
HCL_ESCAPES = {
    **{code: f"\\u{code:04x}" for code in range(32)},
    ord("\\"): "\\\\", ord('"'): '\\"',
    ord("\n"): "\\n", ord("\r"): "\\r", ord("\t"): "\\t",
}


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


def render(
    task_id: int,
    request: WorkRequest,
    plan: GenerationPlan,
    catalog: Catalog,
    profile: DeploymentProfile,
) -> str:
    """Preflight a composition and return one standalone Terraform HCL root.

    Every requested capability and explicit module must be accounted for. Inputs
    must belong to catalog interfaces, required values must exist, and profile
    policy cannot be overridden. Only declared module outputs can become
    expressions; all other model-supplied strings remain escaped literals.
    Rejections happen before Publisher can create a branch or PR.
    """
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
    coverage = {item.capability: item.module_names for item in plan.coverage}
    if len(coverage) != len(plan.coverage) or set(coverage) != set(request.capabilities):
        raise RejectedRequest("The composition does not account for every requested capability.", "Needs information")
    if any(not names or any(name not in selected for name in names) for names in coverage.values()):
        raise RejectedRequest("A capability has no available selected module. Cannot proceed.")
    missing = {module.module_path for module in plan.modules} - catalog.modules.keys()
    missing.update(set(request.required_module_paths) - catalog.modules.keys())
    if missing:
        raise RejectedRequest(
            f"Module not available: {', '.join(sorted(missing))}, at approved commit {catalog.commit}. "
            "Cannot proceed; no branch or PR was created."
        )
    if set(request.required_module_paths) - {module.module_path for module in plan.modules}:
        raise RejectedRequest("The composition omitted an explicitly required module.", "Needs information")

    names = {name: f"ado_{task_id}_{name}" for name in selected}
    dependencies: dict[str, set[str]] = {name: set() for name in selected}

    def value(node: Any, owner: str, depth: int = 0, indent: int = 2) -> str:
        """Encode literals and construct only catalog-checked output expressions.

        The owner dependency set records only references built by this function,
        allowing cycle detection without evaluating arbitrary Terraform syntax.
        """
        if depth > 30:
            raise RejectedRequest("A module input exceeds the nesting limit.", "Needs information")
        if isinstance(node, dict):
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
            try:
                decoded = json.loads(
                    assignment.value_json,
                    parse_constant=_invalid_constant,
                )
            except (ValueError, RecursionError) as error:
                raise RejectedRequest(f"Input {key} must contain a JSON value.", "Needs information") from error
            arguments[key] = decoded
        # Inject policy defaults only when the module actually declares the input.
        for key, default in {
            "location": profile.location,
            "subscription_id": profile.subscription_id,
        }.items():
            if key in schema.variables:
                if key in arguments and arguments[key] != default:
                    raise RejectedRequest(f"Input {key} must match the administrator deployment profile.")
                arguments[key] = default
        if "tags" in schema.variables:
            tags = arguments.get("tags", {})
            if not isinstance(tags, dict) or "$module_output" in tags:
                raise RejectedRequest("Tags must be literal JSON so required profile tags can be enforced.")
            if any(key in tags and tags[key] != expected for key, expected in profile.tags.items()):
                raise RejectedRequest("Input tags conflict with the administrator deployment profile.")
            arguments["tags"] = {**tags, **profile.tags}
        required = {key for key, variable in schema.variables.items() if variable.required}
        if required - arguments.keys():
            raise RejectedRequest(
                f"Required inputs are missing for {selection.module_path}: "
                + ", ".join(sorted(required - arguments.keys())),
                "Needs information",
            )
        modules[names[name]] = {
            "source": _quoted(module_source(selection.module_path, catalog.commit)),
            **{key: value(node, name) for key, node in arguments.items()},
        }

    # Remove dependency-free instances until no graph remains or a cycle is found.
    remaining = set(dependencies)
    while remaining:
        ready = {name for name in remaining if not dependencies[name] & remaining}
        if not ready:
            raise RejectedRequest("Module output references contain a cycle.", "Needs information")
        remaining -= ready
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
        f"  subscription_id = {_quoted(profile.subscription_id)}\n"
        "}",
    ]
    blocks.extend(
        f'module "{name}" {{\n{_attributes(arguments, 2)}\n}}'
        for name, arguments in modules.items()
    )
    return "\n\n".join(blocks) + "\n"
