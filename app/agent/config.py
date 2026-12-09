"""Translate Terraform-provided Function settings into runtime configuration.

Python does not read platform tfvars directly: Terraform turns them into app settings
and Key Vault references. This module checks that configuration is usable,
loads separate Azure DevOps and GitHub PATs, and fingerprints administrator
policy used to authorize generation and destination repositories.
"""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Mapping

from pydantic import TypeAdapter, ValidationError

from .models import DeploymentProfile

MODULE_REPOSITORY = "mathewsg/plat-terraform-modules"
NAMING_MODULE_PATH = "modules/naming"


def is_module_directory_selector(value: str) -> bool:
    """Accept an exact repository directory or one terminal child wildcard.

    Only a trailing /* is supported, not recursive globs, absolute paths, or
    traversal. The same grammar is enforced by Terraform's input validation.
    """
    return value == "." or (
        re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)*(?:/\*)?", value) is not None
        and ".." not in value
    )


@dataclass(frozen=True)
class Settings:
    """Hold the configuration snapshot shared by one Functions worker.

    The model receives only a selected deployment profile and module catalog,
    not this object with integration credentials and storage configuration.
    """

    client_id: str
    ado_url: str
    ado_project: str
    ado_token: str = field(repr=False)
    ready_tag: str
    work_item_type: str
    request_field: str
    module_commit: str | None
    module_directories: tuple[str, ...]
    allowed_repositories: frozenset[str]
    profiles: Mapping[str, DeploymentProfile]
    github_token: str = field(repr=False)
    foundry_endpoint: str
    model_deployment: str
    blob_endpoint: str
    queue_endpoint: str
    table_endpoint: str
    queue_name: str
    table_name: str
    catalog_container: str
    module_branch: str = "main"

    @property
    def policy_revision(self) -> str:
        """Hash generation policy without including credentials.

        Including organization/project prevents cross-project request identity
        collisions. Source policy, catalog selection, allowlist, and profile
        changes invalidate request fingerprints; token rotation alone does not
        redefine a request.
        """
        value = {
            # Root defaults, variable files, and explicit existing-module updates.
            "version": 7,
            "organization": self.ado_url.casefold(),
            "project": self.ado_project.casefold(),
            "request_field": self.request_field,
            "commit": self.module_commit,
            "branch": self.module_branch if self.module_commit is None else None,
            "directories": self.module_directories,
            "allowed_repositories": sorted(self.allowed_repositories),
            "profiles": {key: value.model_dump() for key, value in self.profiles.items()},
        }
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    @classmethod
    def from_environment(cls) -> "Settings":
        """Load required settings and reject unsafe or incomplete configuration.

        Fail before workflow processing if a Key Vault reference is unresolved,
        a configured commit is malformed, directories escape the repository, or
        publication could target the module repository. No dotenv file or
        alternate credential fallback is consulted.
        """
        def required(name: str) -> str:
            """Reject missing values and unresolved platform secret references."""
            value = os.environ.get(name, "").strip()
            if not value or value.startswith("@Microsoft.KeyVault("):
                raise ValueError(f"{name} is missing or its Key Vault reference is unresolved.")
            return value

        def access_token(name: str) -> str:
            """Load one opaque service token without echoing credentials in errors."""
            token = required(name)
            if any(character.isspace() for character in token):
                raise ValueError(f"{name} must contain a single token without whitespace.")
            return token

        commit = os.environ.get("MODULE_COMMIT", "").strip().lower() or None
        if commit is not None and not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("MODULE_COMMIT must be an approved full 40-character commit SHA.")
        branch = os.environ.get("MODULE_BRANCH", "main").strip()
        if not branch:
            raise ValueError("MODULE_BRANCH must name a branch when no explicit commit is configured.")
        directories = TypeAdapter(list[str]).validate_json(required("MODULE_DIRECTORIES_JSON"))
        if not directories or any(not is_module_directory_selector(path) for path in directories):
            raise ValueError(
                "MODULE_DIRECTORIES_JSON must list approved relative directories or trailing /* selectors."
            )
        repositories = TypeAdapter(list[str]).validate_json(required("ALLOWED_REPOSITORIES_JSON"))
        if not repositories or any(
            not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or repository.casefold() == MODULE_REPOSITORY.casefold()
            for repository in repositories
        ):
            raise ValueError("ALLOWED_REPOSITORIES_JSON must exclude the module repository.")
        try:
            profiles = TypeAdapter(dict[str, DeploymentProfile]).validate_json(
                required("DEPLOYMENT_PROFILES_JSON")
            )
        except ValidationError as error:
            raise ValueError("DEPLOYMENT_PROFILES_JSON is invalid.") from error
        if not profiles:
            raise ValueError("At least one deployment profile is required.")
        endpoint = required("FOUNDRY_ENDPOINT").rstrip("/")
        if not re.fullmatch(r"https://[a-zA-Z0-9-]+\.openai\.azure\.com/openai/v1", endpoint):
            raise ValueError("FOUNDRY_ENDPOINT must be an Azure OpenAI v1 HTTPS endpoint.")
        token = access_token("GITHUB_TOKEN")
        ado_token = access_token("ADO_TOKEN")
        if token == ado_token:
            raise ValueError("GitHub and Azure DevOps require different service-specific tokens.")
        return cls(
            client_id=required("AZURE_CLIENT_ID"),
            ado_url=required("ADO_ORGANIZATION_URL").rstrip("/"),
            ado_project=required("ADO_PROJECT"),
            ado_token=ado_token,
            ready_tag=required("ADO_READY_TAG"),
            work_item_type=required("ADO_WORK_ITEM_TYPE"),
            request_field=required("ADO_REQUEST_FIELD"),
            module_commit=commit,
            module_directories=tuple(sorted(set(directories))),
            allowed_repositories=frozenset(repository.casefold() for repository in repositories),
            profiles=profiles,
            github_token=token,
            foundry_endpoint=endpoint,
            model_deployment=required("FOUNDRY_MODEL_DEPLOYMENT"),
            blob_endpoint=required("AGENT_BLOB_ENDPOINT"),
            queue_endpoint=required("AGENT_QUEUE_ENDPOINT"),
            table_endpoint=required("AGENT_TABLE_ENDPOINT"),
            queue_name=required("WORK_QUEUE_NAME"),
            table_name=required("STATE_TABLE_NAME"),
            catalog_container=required("CATALOG_CONTAINER_NAME"),
            module_branch=branch,
        )
