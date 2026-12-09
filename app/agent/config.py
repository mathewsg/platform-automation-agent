"""Translate Terraform-provided Function settings into runtime configuration.

Python does not read tfvars directly: Terraform turns them into app settings
and Key Vault references. This module checks that configuration is usable,
decodes the two signing keys, and fingerprints the administrator-controlled
policy used to authorize generation and destination repositories.
"""

import base64
import binascii
import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Mapping

from pydantic import TypeAdapter, ValidationError

from .models import DeploymentProfile

MODULE_REPOSITORY = "mathewsg/plat-terraform-modules"


@dataclass(frozen=True)
class GitHubApp:
    """Keep one App's signing material separate from its installation identity.

    The reader and publisher receive different instances. This object contains
    a private key and must not be logged or included in model input.
    """

    app_id: int
    installation_id: int
    private_key: str


@dataclass(frozen=True)
class Settings:
    """Hold the configuration snapshot shared by one Functions worker.

    The model receives only a selected deployment profile and module catalog,
    not this object with integration credentials and storage configuration.
    """

    client_id: str
    ado_url: str
    ado_project: str
    ready_tag: str
    work_item_type: str
    request_field: str
    module_commit: str
    module_directories: tuple[str, ...]
    allowed_repositories: frozenset[str]
    profiles: Mapping[str, DeploymentProfile]
    catalog_app: GitHubApp
    publisher_app: GitHubApp
    foundry_endpoint: str
    model_deployment: str
    blob_endpoint: str
    queue_endpoint: str
    table_endpoint: str
    queue_name: str
    table_name: str
    catalog_container: str

    @property
    def policy_revision(self) -> str:
        """Hash generation policy without including credentials.

        Including organization/project prevents cross-project request identity
        collisions. Catalog, allowlist, and profile changes invalidate request
        fingerprints, while secret rotation alone does not redefine a request.
        """
        value = {
            "version": 1,
            "organization": self.ado_url.casefold(),
            "project": self.ado_project.casefold(),
            "request_field": self.request_field,
            "commit": self.module_commit,
            "directories": self.module_directories,
            "allowed_repositories": sorted(self.allowed_repositories),
            "profiles": {key: value.model_dump() for key, value in self.profiles.items()},
        }
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    @classmethod
    def from_environment(cls) -> "Settings":
        """Load required settings and reject unsafe or incomplete configuration.

        Fail before workflow processing if a Key Vault reference is unresolved,
        a module revision is mutable, directories escape the repository, or
        publication could target the module repository. No dotenv file or
        alternate credential fallback is consulted.
        """
        def required(name: str) -> str:
            """Reject missing values and unresolved platform secret references."""
            value = os.environ.get(name, "").strip()
            if not value or value.startswith("@Microsoft.KeyVault("):
                raise ValueError(f"{name} is missing or its Key Vault reference is unresolved.")
            return value

        def github_app(prefix: str) -> GitHubApp:
            """Decode the PEM that Terraform base64-encodes before vault storage.

            Base64 preserves PEM line breaks across Key Vault/app settings.
            Reader and publisher prefixes select independent credentials.
            """
            try:
                key = base64.b64decode(required(f"{prefix}_PRIVATE_KEY_BASE64"), validate=True).decode()
            except (binascii.Error, UnicodeDecodeError) as error:
                raise ValueError(f"{prefix} private key is not valid base64 UTF-8.") from error
            return GitHubApp(
                app_id=int(required(f"{prefix}_APP_ID")),
                installation_id=int(required(f"{prefix}_INSTALLATION_ID")),
                private_key=key,
            )

        commit = required("MODULE_COMMIT").lower()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("MODULE_COMMIT must be an approved full 40-character commit SHA.")
        directories = TypeAdapter(list[str]).validate_json(required("MODULE_DIRECTORIES_JSON"))
        if not directories or any(
            path != "." and (
                path.startswith("/")
                or "\\" in path
                or any(part in ("", ".", "..") for part in path.split("/"))
            )
            for path in directories
        ):
            raise ValueError("MODULE_DIRECTORIES_JSON must list approved relative module directories.")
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
        return cls(
            client_id=required("AZURE_CLIENT_ID"),
            ado_url=required("ADO_ORGANIZATION_URL").rstrip("/"),
            ado_project=required("ADO_PROJECT"),
            ready_tag=required("ADO_READY_TAG"),
            work_item_type=required("ADO_WORK_ITEM_TYPE"),
            request_field=required("ADO_REQUEST_FIELD"),
            module_commit=commit,
            module_directories=tuple(sorted(set(directories))),
            allowed_repositories=frozenset(repository.casefold() for repository in repositories),
            profiles=profiles,
            catalog_app=github_app("GITHUB_CATALOG"),
            publisher_app=github_app("GITHUB_PUBLISHER"),
            foundry_endpoint=endpoint,
            model_deployment=required("FOUNDRY_MODEL_DEPLOYMENT"),
            blob_endpoint=required("AGENT_BLOB_ENDPOINT"),
            queue_endpoint=required("AGENT_QUEUE_ENDPOINT"),
            table_endpoint=required("AGENT_TABLE_ENDPOINT"),
            queue_name=required("WORK_QUEUE_NAME"),
            table_name=required("STATE_TABLE_NAME"),
            catalog_container=required("CATALOG_CONTAINER_NAME"),
        )
