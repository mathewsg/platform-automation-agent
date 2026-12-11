"""Define the contracts crossing the agent's trust boundaries.

WorkRequest represents user-authored task data; DeploymentProfile represents
administrator policy; GenerationPlan represents untrusted model output.
WorkItem wraps Azure DevOps responses, and QueueMessage identifies a specific
request snapshot. These contracts describe composition, never executable HCL.
"""

import hashlib
import json
import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .errors import RejectedRequest

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")]


# Keep schema-model explanations in comments: Pydantic class docstrings become
# JSON-schema descriptions, including the schema sent to the Foundry model.
class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


# Administrator-controlled workload defaults cannot be selected by arbitrary IDs.
class DeploymentProfile(StrictModel):
    subscription_id: Annotated[
        str, Field(pattern=r"^[0-9a-fA-F-]{36}$")
    ]
    location: str
    tags: dict[str, str] = Field(default_factory=dict)
    azurerm_version: str = "~> 4.0"


# User input chooses only an approved destination/profile and describes intent.
class WorkRequest(StrictModel):
    target_repository: Annotated[str, Field(max_length=256)]
    target_directory: Annotated[str, Field(max_length=512)] = "."
    deployment_profile: str
    location: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    capabilities: Annotated[list[str], Field(min_length=1, max_length=30)]
    requirements: Annotated[str, Field(min_length=1, max_length=20000)]
    base_branch: str | None = None
    required_module_paths: list[str] = Field(default_factory=list)
    operation: Literal["create", "update"] = "create"
    target_modules: Annotated[list[Identifier], Field(max_length=30)] = Field(default_factory=list)

    @field_validator("target_repository")
    @classmethod
    def repository_name(cls, value: str) -> str:
        """Check owner/repository syntax, leaving authorization to the allowlist."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
            raise ValueError("Use a GitHub owner/repository, not a URL.")
        return value

    @field_validator("target_directory")
    @classmethod
    def directory(cls, value: str) -> str:
        """Allow the repository root or a safe GitHub-relative directory.

        These are repository paths, not Windows filesystem paths. Rejecting
        traversal and hidden components also protects workflow/git directories.
        """
        if value == ".":
            return value
        parts = value.split("/")
        if (
            not value
            or "\\" in value
            or any(part in ("", ".", "..") or part.startswith(".") for part in parts)
            or PurePosixPath(value).is_absolute()
            or ":" in value
        ):
            raise ValueError("Use . for the root or a relative GitHub directory without hidden paths.")
        return value

    @field_validator("location")
    @classmethod
    def location_name(cls, value: str | None) -> str | None:
        """Allow Azure-style short location names, not natural-language labels."""
        if value is None:
            return None
        if not re.fullmatch(r"[A-Za-z0-9]+", value):
            raise ValueError("Use an Azure location short name such as swedencentral.")
        return value

    @model_validator(mode="after")
    def update_targets(self) -> "WorkRequest":
        if len(set(self.target_modules)) != len(self.target_modules):
            raise ValueError("target_modules must be unique.")
        if self.operation == "update" and not self.target_modules:
            raise ValueError("Update requests must explicitly list target_modules.")
        if self.operation == "create" and self.target_modules:
            raise ValueError("target_modules is only used with operation update.")
        return self

    @field_validator("capabilities")
    @classmethod
    def unique_capabilities(cls, value: list[str]) -> list[str]:
        """Make capability names unambiguous for exact coverage comparison."""
        if any(not entry.strip() or len(entry) > 200 for entry in value):
            raise ValueError("Capabilities must be nonempty and at most 200 characters.")
        if len(set(value)) != len(value):
            raise ValueError("Capabilities must be unique.")
        return value


# Discovery proposes paths, not module availability or Terraform input values.
class ModuleCandidates(StrictModel):
    module_paths: list[str]


# JSON text keeps arbitrary input values out of the model's structural schema.
# The renderer later decodes literals or a narrowly defined output-reference tag.
class Assignment(StrictModel):
    name: str
    value_json: str


# name is a local instance identifier; module_path must resolve in the catalog.
class ModuleSelection(StrictModel):
    name: Identifier
    module_path: str
    inputs: list[Assignment]


# Every requested capability must map to existing selected instance names.
class Coverage(StrictModel):
    capability: str
    module_names: list[str]


# Foundry returns this structure, not Terraform source or repository operations.
class GenerationPlan(StrictModel):
    modules: list[ModuleSelection]
    coverage: list[Coverage]
    unavailable_capabilities: list[str]
    clarification: str | None


# Carry a snapshot identifier rather than credentials, task text, or generated code.
class QueueMessage(StrictModel):
    task_id: Annotated[int, Field(gt=0)]
    fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


# Azure DevOps may include unrelated response fields, unlike our strict contracts.
class WorkItem(BaseModel):
    model_config = ConfigDict(strict=True)
    id: int
    rev: int
    fields: dict[str, object]

    def text(self, field: str) -> str:
        """Read a text field while turning non-text request data into a rejection."""
        value = self.fields.get(field, "")
        if not isinstance(value, str):
            raise RejectedRequest(f"Work-item field {field} must contain text.", "Needs information")
        return value

    def has_tag(self, tag: str) -> bool:
        """Match a whole tag, refining WIQL's broader substring search."""
        return tag.casefold() in {
            entry.strip().casefold() for entry in self.text("System.Tags").split(";")
        }

    def fingerprint(self, request_field: str, policy_revision: str) -> str:
        """Identify the raw request plus administrator policy, not task activity.

        Revision numbers, comments, and tags are deliberately excluded so the
        agent's own status updates do not manufacture a new generation request.
        """
        content = json.dumps(
            [self.id, self.text(request_field), policy_revision],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(content.encode()).hexdigest()


class _DescriptionText(HTMLParser):
    """Recover text from Boards rich-text HTML without interpreting its content.

    Block boundaries become whitespace so preformatted JSON remains readable.
    This parser extracts text only; it does not fetch links or execute markup.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("br", "p", "div", "pre"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("p", "div", "pre"):
            self.parts.append("\n")


def _normalize_html_json_whitespace(text: str) -> str:
    """Replace decoded HTML nbsp indentation without changing quoted JSON data.

    The editor uses U+00A0 to preserve indentation, but JSON permits only ASCII
    whitespace between tokens. Track strings/escapes so intentional nonbreaking
    spaces inside input values remain exactly as supplied.
    """
    normalized: list[str] = []
    in_string = False
    escaped = False
    for character in text:
        normalized.append(" " if character == "\u00a0" and not in_string else character)
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        elif character == '"':
            in_string = True
    return "".join(normalized)


def parse_request(description: str) -> WorkRequest:
    """Read direct, HTML-wrapped, or fenced JSON as a strict WorkRequest.

    Size/shape failures become Needs information rather than guessed defaults.
    Error reporting gives JSON positions or field names without echoing values.
    Code fences inside an already valid-looking JSON object remain input data.
    """
    if len(description) > 65536:
        raise RejectedRequest("The request field exceeds the 64 KiB limit.", "Needs information")
    text = description.strip()
    # Avoid interpreting literal markup inside a direct JSON request as HTML.
    html_input = not text.startswith(("{", "```"))
    if html_input:
        parser = _DescriptionText()
        parser.feed(text)
        text = "".join(parser.parts).strip()
    if not text.startswith("{") and "```" in text:
        blocks = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL)
        if len(blocks) != 1:
            raise RejectedRequest("Include exactly one JSON request block.", "Needs information")
        text = blocks[0]
    if html_input:
        text = _normalize_html_json_whitespace(text)
    try:
        return WorkRequest.model_validate_json(text)
    except ValidationError as error:
        details = error.errors(include_input=False)
        syntax_error = next((entry for entry in details if entry["type"] == "json_invalid"), None)
        if syntax_error is not None:
            diagnostic = str(syntax_error.get("ctx", {}).get("error", ""))
            position = re.search(r"\bline \d+ column \d+\b", diagnostic)
            location = f" at {position.group(0)}" if position is not None else ""
            raise RejectedRequest(
                f"Invalid request JSON{location}. Paste only one request JSON object "
                "into the configured description field.",
                "Needs information",
            ) from error
        locations = ", ".join(
            ".".join(str(part) for part in entry["loc"]) or "request JSON"
            for entry in details
        )
        raise RejectedRequest(
            f"Invalid request fields: {locations}. Follow the documented task JSON format.",
            "Needs information",
        ) from error
