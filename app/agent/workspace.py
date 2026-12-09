"""Inspect native HCL and apply bounded, source-position-based input edits."""

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

import hcl2
from hcl2.api import parses_to_tree
from hcl2.utils import SerializationOptions
from lark import Tree
from lark.exceptions import LarkError

from .catalog import Catalog
from .config import MODULE_REPOSITORY, NAMING_MODULE_PATH
from .errors import RejectedRequest

VARIABLE_REFERENCE = re.compile(r"var\.([A-Za-z_][A-Za-z0-9_-]*)")
PLATFORM_SOURCE = re.compile(
    rf"git::https://github\.com/{re.escape(MODULE_REPOSITORY)}\.git"
    r"(?://(?P<path>[A-Za-z0-9_./-]+))?\?ref=(?P<commit>[0-9a-fA-F]{40})"
)


@dataclass(frozen=True)
class Attribute:
    start: int
    end: int
    value: str


@dataclass(frozen=True)
class Block:
    filename: str
    end: int
    attributes: dict[str, Attribute]


def _trees(tree: Tree[Any], kind: str) -> list[Tree[Any]]:
    return [child for child in tree.children if isinstance(child, Tree) and child.data == kind]


def _attributes(tree: Tree[Any], content: str) -> dict[str, Attribute]:
    attributes: dict[str, Attribute] = {}
    for attribute in _trees(tree, "attribute"):
        key, _, expression = attribute.children
        name = content[key.meta.start_pos:key.meta.end_pos]
        if name in attributes:
            raise RejectedRequest("Existing Terraform has duplicate attributes.", "Needs information")
        attributes[name] = Attribute(
            expression.meta.start_pos, expression.meta.end_pos,
            content[expression.meta.start_pos:expression.meta.end_pos],
        )
    return attributes


class Workspace:
    """Keep original text so unrelated formatting, blocks, and comments survive."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.modules: dict[str, Block] = {}
        self.variables: dict[str, Block] = {}
        self.values: dict[str, tuple[str, Attribute]] = {}
        self.references: Counter[str] = Counter()
        self.module_references: dict[str, dict[str, set[str]]] = {}
        for filename, content in sorted(
            files.items(), key=lambda item: (
                item[0].endswith(".tfvars"), item[0] != "terraform.tfvars", item[0]
            )
        ):
            if filename.endswith((".tf.json", ".tfvars.json")):
                raise RejectedRequest(
                    "Existing-code updates require native .tf and .tfvars files, not JSON Terraform.",
                    "Needs information",
                )
            try:
                tree = parses_to_tree(" " + content[1:] if content.startswith("\ufeff") else content)
            except LarkError as error:
                raise RejectedRequest(
                    f"Existing Terraform could not be parsed safely: {filename}.", "Needs information"
                ) from error
            bodies = _trees(tree, "body")
            if len(bodies) != 1:
                raise RejectedRequest(f"Existing Terraform has an unsupported shape: {filename}.", "Needs information")
            body = bodies[0]
            if filename.endswith(".tfvars"):
                if filename != "terraform.tfvars" and not filename.endswith(".auto.tfvars"):
                    continue
                for name, attribute in _attributes(body, content).items():
                    self.values[name] = filename, attribute
                continue
            for node in tree.iter_subtrees_topdown():
                if node.data == "get_attr_expr_term":
                    expression = content[node.meta.start_pos:node.meta.end_pos]
                    match = VARIABLE_REFERENCE.fullmatch(expression)
                    if match:
                        self.references[match[1]] += 1
            for block in _trees(body, "block"):
                identifiers = _trees(block, "identifier")
                if not identifiers:
                    continue
                kind = content[identifiers[0].meta.start_pos:identifiers[0].meta.end_pos]
                if kind not in ("module", "variable"):
                    continue
                labels = _trees(block, "string")
                if len(labels) != 1:
                    raise RejectedRequest("Existing module/variable labels must be literal names.", "Needs information")
                label = content[labels[0].meta.start_pos:labels[0].meta.end_pos]
                try:
                    name = json.loads(label)
                except ValueError as error:
                    raise RejectedRequest("Existing labels must be literal names.", "Needs information") from error
                target = self.modules if kind == "module" else self.variables
                if name in target:
                    raise RejectedRequest(f"Existing Terraform declares {kind} {name} more than once.", "Needs information")
                block_body = _trees(block, "body")
                if len(block_body) != 1:
                    raise RejectedRequest("Existing Terraform has an unsupported block.", "Needs information")
                target[name] = Block(filename, block.meta.end_pos - 1, _attributes(block_body[0], content))
                if kind == "variable":
                    for node in block.iter_subtrees_topdown():
                        if node.data == "get_attr_expr_term":
                            expression = content[node.meta.start_pos:node.meta.end_pos]
                            if expression == f"var.{name}":
                                self.references[name] -= 1
                if kind == "module":
                    self.module_references[name] = {}
                    for argument, attribute in target[name].attributes.items():
                        self.module_references[name][argument] = {
                            content[node.meta.start_pos:node.meta.end_pos].split(".")[1]
                            for node in block.iter_subtrees_topdown()
                            if node.data == "get_attr_expr_term"
                            and attribute.start <= node.meta.start_pos < node.meta.end_pos <= attribute.end
                            and re.fullmatch(
                                r"module\.[A-Za-z_][A-Za-z0-9_-]*",
                                content[node.meta.start_pos:node.meta.end_pos],
                            )
                        }

    def dependencies(self, changed_inputs: dict[str, set[str]]) -> dict[str, set[str]]:
        return {
            name: {
                target for argument, references in inputs.items()
                if argument not in changed_inputs.get(name, set()) for target in references
            }
            for name, inputs in self.module_references.items()
        }

    def target_commit(self, targets: list[str]) -> str:
        commits: set[str] = set()
        for name in targets:
            block = self.modules.get(name)
            if block is None:
                raise RejectedRequest(f"Update target module {name} does not exist.", "Needs information")
            source = block.attributes.get("source")
            try:
                value = json.loads(source.value) if source else None
            except ValueError as error:
                raise RejectedRequest(f"Module {name} needs a literal approved Git source.", "Needs information") from error
            match = PLATFORM_SOURCE.fullmatch(value) if isinstance(value, str) else None
            if match is None:
                raise RejectedRequest(
                    f"Module {name} must use a full-commit Git source in {MODULE_REPOSITORY} before input updates.",
                    "Needs information",
                )
            path = match["path"] or "."
            if path == NAMING_MODULE_PATH:
                raise RejectedRequest("modules/naming is internal to resource modules.", "Needs information")
            commits.add(match["commit"].lower())
        if len(commits) != 1:
            raise RejectedRequest(
                "Update targets use different module commits; submit a separate task for each commit.",
                "Needs information",
            )
        return commits.pop()

    def module_path(self, name: str) -> str:
        source = self.modules[name].attributes["source"].value
        match = PLATFORM_SOURCE.fullmatch(json.loads(source))
        if match is None:
            raise RejectedRequest("An update target has an unapproved module source.", "Needs information")
        return match["path"] or "."

    def variable_for(self, module: str, argument: str) -> str | None:
        attribute = self.modules[module].attributes.get(argument)
        match = VARIABLE_REFERENCE.fullmatch(attribute.value.strip()) if attribute else None
        if match is None:
            return None
        name = match[1]
        if name not in self.variables:
            raise RejectedRequest(f"Existing variable {name} is not declared.", "Needs information")
        if self.references[name] != 1:
            raise RejectedRequest(
                f"Variable {name} is shared outside this input. Give the input a dedicated variable before updating.",
                "Needs information",
            )
        return name

    def expression_for(self, module: str, argument: str) -> str | None:
        attribute = self.modules[module].attributes.get(argument)
        if attribute is None:
            return None
        match = VARIABLE_REFERENCE.fullmatch(attribute.value.strip())
        if match:
            if match[1] in self.values:
                return self.values[match[1]][1].value
            variable = self.variables.get(match[1])
            if variable and "default" in variable.attributes:
                return variable.attributes["default"].value
        return attribute.value

    def merge_input(self, module: str, argument: str, patch: Any, default: Any) -> Any:
        if not isinstance(patch, dict) or "$module_output" in patch:
            return patch
        if "$remove" in patch:
            raise RejectedRequest("Removal markers apply only to object entries, not entire inputs.", "Needs information")
        expression = self.expression_for(module, argument)
        existing = default
        if expression is not None:
            try:
                text = f"value = {expression}\n"
                tree = parses_to_tree(text)
                if any(node.data in (
                    "interpolation", "get_attr_expr_term", "index_expr_term",
                    "function_call", "for_object_expr", "for_tuple_expr",
                ) for node in tree.iter_subtrees_topdown()):
                    raise RejectedRequest(
                        f"Object input {module}.{argument} uses existing expressions; it cannot be merged safely.",
                        "Needs information",
                    )
                parsed = hcl2.loads(text, serialization_options=SerializationOptions(
                    strip_string_quotes=False, explicit_blocks=False,
                    with_comments=False, preserve_heredocs=False,
                ))["value"]

                def literal(value: Any, depth: int = 0) -> Any:
                    if depth > 30:
                        raise RejectedRequest("An existing object exceeds the input nesting limit.", "Needs information")
                    if isinstance(value, dict):
                        result: dict[str, Any] = {}
                        for key, child in value.items():
                            if key.startswith("${"):
                                raise RejectedRequest(
                                    f"Existing object input {module}.{argument} cannot be merged safely.",
                                    "Needs information",
                                )
                            name = json.loads(key) if key.startswith('"') and key.endswith('"') else key
                            result[name] = literal(child, depth + 1)
                        return result
                    if isinstance(value, list):
                        return [literal(child, depth + 1) for child in value]
                    if isinstance(value, str):
                        if value.startswith('"') and value.endswith('"'):
                            return json.loads(value).replace("$${", "${").replace("%%{", "%{")
                        raise RejectedRequest(
                            f"Existing object input {module}.{argument} cannot be merged safely.",
                            "Needs information",
                        )
                    return value

                existing = literal(parsed)
            except (ValueError, LarkError) as error:
                raise RejectedRequest(
                    f"Existing object input {module}.{argument} cannot be merged safely.", "Needs information"
                ) from error
        if existing is None:
            existing = {}
        if not isinstance(existing, dict):
            raise RejectedRequest(
                f"Existing input {module}.{argument} is not a literal object; an object patch is unsafe.",
                "Needs information",
            )

        def merge(current: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
            result = dict(current)
            for key, value in changes.items():
                if isinstance(value, dict) and "$remove" in value:
                    if set(value) != {"$remove"} or value["$remove"] is not True:
                        raise RejectedRequest("An object-entry removal marker has an invalid shape.", "Needs information")
                    if key not in current:
                        raise RejectedRequest(f"Object entry {key} does not exist; cannot remove it.", "Needs information")
                    del result[key]
                    continue
                result[key] = (
                    merge(current[key], value)
                    if isinstance(value, dict) and "$module_output" not in value and isinstance(current.get(key), dict)
                    else value
                )
            return result

        return merge(existing, patch)

    def context(self, targets: list[str], catalog: Catalog) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name in targets:
            path = self.module_path(name)
            if path not in catalog.modules:
                raise RejectedRequest(f"Module not available: {path}. Cannot proceed.")
            inputs: dict[str, Any] = {}
            for argument, attribute in self.modules[name].attributes.items():
                if argument in ("source", "version", "providers", "depends_on", "count", "for_each"):
                    continue
                schema = catalog.modules[path].variables.get(argument)
                references = VARIABLE_REFERENCE.findall(attribute.value)
                sensitive = schema is not None and schema.sensitive
                for reference in references:
                    variable = self.variables.get(reference)
                    sensitive_attribute = variable.attributes.get("sensitive") if variable else None
                    sensitive |= sensitive_attribute is not None and sensitive_attribute.value.strip() != "false"
                if sensitive:
                    inputs[argument] = {"redacted": True}
                    continue
                expression = self.expression_for(name, argument)
                inputs[argument] = {"expression": expression}
            result[name] = {"module_path": path, "inputs": inputs}
        if len(json.dumps(result)) > 80000:
            raise RejectedRequest("Existing target-module context exceeds the safe size limit.", "Needs information")
        return result

    def apply(
        self,
        assignments: dict[str, dict[str, str]],
        declarations: dict[str, str],
        values: dict[str, str],
    ) -> dict[str, str]:
        edits: dict[str, list[tuple[int, int, str]]] = {}
        additions: dict[str, list[str]] = {}
        for name, arguments in assignments.items():
            block = self.modules[name]
            for argument, expression in arguments.items():
                current = block.attributes.get(argument)
                if current:
                    edits.setdefault(block.filename, []).append((current.start, current.end, expression))
                else:
                    edits.setdefault(block.filename, []).append((
                        block.end, block.end, f"\n  {argument} = {expression}\n",
                    ))
        for name, declaration in declarations.items():
            if name not in self.variables:
                additions.setdefault("variables.tf", []).append(declaration)
        for name, expression in values.items():
            current_value = self.values.get(name)
            if current_value:
                filename, attribute = current_value
                edits.setdefault(filename, []).append((attribute.start, attribute.end, expression))
            else:
                additions.setdefault("terraform.tfvars", []).append(f"{name} = {expression}")
        result: dict[str, str] = {}
        for filename in edits.keys() | additions.keys():
            original = self.files.get(filename, "")
            content = original
            newline = "\r\n" if "\r\n" in original else "\n"
            for start, end, replacement in sorted(edits.get(filename, []), reverse=True):
                content = content[:start] + replacement.replace("\n", newline) + content[end:]
            if filename in additions:
                if content:
                    content += newline if content.endswith("\n") else newline * 2
                content += (("\n\n".join(additions[filename]) + "\n").replace("\n", newline))
            if content != original:
                result[filename] = content
        if not result:
            raise RejectedRequest("The requested update makes no changes to the existing Terraform.", "Needs information")
        return result
