"""Index a reviewed repository snapshot into selectable module schemas.

Administrator-selected directories and immediate children matched by trailing /*
selectors become selectable. Discovery uses only the pinned archive and excludes
example/test/hidden folders and the internal naming module. Nested dependencies
remain part of the approved module implementation and are not checked. Indexing parses text without
executing Terraform/scripts or extracting repository files onto disk.
"""

import io
import json
import posixpath
import tarfile
from pathlib import PurePosixPath
from typing import Any

import hcl2
from hcl2.utils import SerializationOptions
from lark.exceptions import LarkError
from pydantic import Field

from .config import MODULE_REPOSITORY, NAMING_MODULE_PATH, is_module_directory_selector
from .errors import IntegrationError
from .github import GitHub
from .models import StrictModel

DISCOVERY_EXCLUDED_DIRECTORIES = {"example", "examples", "test", "tests"}
DISCOVERY_EXCLUDED_README_FILES = {"header.md", "footer.md", "_header.md", "_footer.md"}


# Types and validation expressions are retained as metadata, not evaluated here.
class Variable(StrictModel):
    required: bool
    type: str
    description: str
    default: Any = None
    validations: list[Any] = Field(default_factory=list)
    sensitive: bool = False


# README text aids discovery; declared variables/outputs define the interface.
class Module(StrictModel):
    path: str
    description: str
    variables: dict[str, Variable]
    outputs: list[str]
    provider_requirements: list[Any] = Field(default_factory=list)


# A catalog belongs to exactly one immutable module-repository commit.
class Catalog(StrictModel):
    commit: str
    modules: dict[str, Module]


def module_source(path: str, commit: str) -> str:
    """Construct a pinned source without accepting a model-supplied repository."""
    directory = "" if path == "." else f"//{path}"
    return f"git::https://github.com/{MODULE_REPOSITORY}.git{directory}?ref={commit}"


def _excluded_path_component(component: str) -> bool:
    return component.startswith(".") or component.casefold() in DISCOVERY_EXCLUDED_DIRECTORIES


def _excluded_directory(path: str) -> bool:
    if path == ".":
        return False
    return any(_excluded_path_component(part) for part in PurePosixPath(path).parts)


def _indexed_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if not parts or any(_excluded_path_component(part) for part in parts[:-1]):
        return False
    name = parts[-1]
    lower = name.casefold()
    if lower in DISCOVERY_EXCLUDED_README_FILES:
        return False
    return lower.endswith((".tf", ".tf.json")) or lower == "readme.md"


def resolve_module_directories(selectors: tuple[str, ...], available: set[str]) -> tuple[str, ...]:
    """Resolve configured selectors against directories with Terraform files.

    Wildcards select immediate children only. Every selector must match, even
    when another selector succeeds; otherwise a typo could silently omit modules.
    Sorting/deduplication keeps catalogs repeatable when exact/glob entries overlap.
    Cached catalogs use this helper too, to reject paths outside their selectors.
    The internal naming module cannot be selected, even by an exact selector.
    """
    if not selectors:
        raise IntegrationError("At least one approved module directory selector is required.")
    resolved: set[str] = set()
    for selector in selectors:
        if not is_module_directory_selector(selector):
            raise IntegrationError(
                f"Unsupported module directory selector {selector}. Use an exact directory or a trailing /*."
            )
        if selector == NAMING_MODULE_PATH:
            raise IntegrationError(
                f"Approved catalog directory {NAMING_MODULE_PATH} is internal to resource modules, "
                "not a selectable root module. Remove it from module_directories; "
                "this is a catalog configuration error."
            )
        if selector.endswith("/*"):
            parent = selector[:-2]
            matches = {
                directory for directory in available
                if directory != NAMING_MODULE_PATH
                and str(PurePosixPath(directory).parent) == parent
                and all(
                    not part.startswith(".") and part.casefold() not in DISCOVERY_EXCLUDED_DIRECTORIES
                    for part in PurePosixPath(directory).parts
                )
            }
            if not matches:
                raise IntegrationError(
                    f"Approved module selector {selector} matched no reusable child directories with "
                    "Terraform definitions at the pinned commit. Correct module_directories; "
                    "this is a catalog configuration error."
                )
            if any(
                not is_module_directory_selector(directory) or directory.endswith("/*")
                for directory in matches
            ):
                raise IntegrationError(
                    f"Module selector {selector} discovered an unsupported directory name. "
                    "Use supported relative module paths."
                )
        else:
            if _excluded_directory(selector):
                raise IntegrationError(
                    f"Approved catalog directory {selector} points to a hidden/test/example path. "
                    "Use reusable module directories only."
                )
            if selector not in available:
                raise IntegrationError(
                    f"Approved catalog directory {selector} has no Terraform definitions at the pinned commit. "
                    "Correct module_directories; this is a catalog configuration error."
                )
            matches = {selector}
        resolved.update(matches)
    return tuple(sorted(resolved))


def _blocks(document: dict[str, Any], kind: str) -> dict[str, Any]:
    """Normalize native JSON objects and parsed HCL lists of named blocks.

    Both source formats reach the same indexing path. Duplicate HCL block names
    within one document are rejected instead of silently replacing definitions.
    """
    result: dict[str, Any] = {}
    values = document.get(kind, [])
    if isinstance(values, dict):
        return values
    for value in values:
        for name, body in value.items():
            if name in result:
                raise IntegrationError(f"Duplicate {kind} name in approved module definitions.")
            result[name] = body
    return result


def build_catalog(github: GitHub, commit: str, directories: tuple[str, ...]) -> Catalog:
    """Download, bound, and parse the configured reusable-module snapshot.

    Paths, links, and archive size are checked before selected interfaces enter
    the catalog. Incorrect approved directories are configuration errors, not
    evidence that a workload-requested capability is unavailable. Successful
    results are cached by Agent, rather than by this repository-reading function.
    """
    files: dict[str, str] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(github.archive(MODULE_REPOSITORY, commit)), mode="r:gz") as archive:
            for index, member in enumerate(archive):
                total += member.size
                if index > 10000 or total > 100 * 1024 * 1024:
                    raise IntegrationError("Module repository exceeds the indexing size limit.")
                parts = member.name.split("/", 1)
                if len(parts) != 2 or not parts[1]:
                    continue
                path = parts[1]
                if path.startswith("/") or ".." in PurePosixPath(path).parts:
                    raise IntegrationError("Module archive contains an unsafe repository path.")
                if not _indexed_file(path):
                    continue
                if member.issym() or member.islnk():
                    raise IntegrationError("Indexed Terraform/documentation files cannot be archive links.")
                if not member.isfile():
                    continue
                if member.size > 2 * 1024 * 1024:
                    raise IntegrationError(f"Indexed file {path} exceeds the 2 MiB limit.")
                # Read member bytes in memory; never materialize repository paths.
                stream = archive.extractfile(member)
                if stream is None:
                    raise IntegrationError(f"Could not read indexed file {path}.")
                files[path] = stream.read().decode("utf-8-sig")
    except (tarfile.TarError, UnicodeDecodeError, EOFError) as error:
        raise IntegrationError("GitHub module archive could not be decoded.") from error

    available_directories = {
        str(PurePosixPath(path).parent)
        for path in files if path.endswith((".tf", ".tf.json"))
    }
    selected_directories = resolve_module_directories(directories, available_directories)

    def definitions(directory: str) -> list[dict[str, Any]]:
        """Parse only this selected directory's own Terraform files."""
        result: list[dict[str, Any]] = []
        for path, content in sorted(files.items()):
            if str(PurePosixPath(path).parent) != directory or not path.endswith((".tf", ".tf.json")):
                continue
            try:
                parsed = json.loads(content) if path.endswith(".tf.json") else hcl2.loads(
                    content,
                    # HCL2 v8 otherwise preserves quotes around labels/sources.
                    serialization_options=SerializationOptions(
                        strip_string_quotes=True,
                        explicit_blocks=False,
                        with_comments=False,
                        preserve_heredocs=False,
                    ),
                )
            except (ValueError, LarkError) as error:
                raise IntegrationError(f"Approved Terraform definitions could not be parsed: {path}.") from error
            if not isinstance(parsed, dict):
                raise IntegrationError(f"Approved Terraform definitions must be objects: {path}.")
            result.append(parsed)
        if not result:
            raise IntegrationError(
                f"Approved catalog directory {directory} has no Terraform definitions at {commit}. "
                "Correct module_directories; this is a catalog configuration error."
            )
        return result

    modules: dict[str, Module] = {}
    for directory in selected_directories:
        variables: dict[str, Variable] = {}
        outputs: list[str] = []
        providers: list[Any] = []
        for document in definitions(directory):
            for name, body in _blocks(document, "variable").items():
                if name in variables:
                    raise IntegrationError(f"Duplicate variable {name} in approved module {directory}.")
                variables[name] = Variable(
                    required="default" not in body,
                    type=str(body.get("type", "any")),
                    description=str(body.get("description", "")),
                    default=body.get("default"),
                    sensitive=body.get("sensitive", False),
                    validations=(
                        [body["validation"]] if isinstance(body.get("validation"), dict)
                        else body.get("validation", [])
                    ),
                )
            outputs.extend(_blocks(document, "output"))
            terraform = document.get("terraform", [])
            providers.extend([terraform] if isinstance(terraform, dict) else terraform)
        readme = posixpath.join(directory, "README.md") if directory != "." else "README.md"
        description = files.get(readme, "")
        modules[directory] = Module(
            path=directory,
            description=description[:8000],
            variables=variables,
            outputs=sorted(outputs),
            provider_requirements=providers,
        )
    return Catalog(commit=commit, modules=modules)
