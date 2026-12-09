"""Use a scoped GitHub PAT and publish recoverable, restricted Terraform PRs.

GitHub sends the shared token supplied through Key Vault. Publisher
uses the Git data API instead of a local clone, protects dedicated destination
paths and human edits, and records mutation proofs through a storage callback.
Neither component merges PRs or checks GitHub validation results.
"""

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

import requests

from .errors import IntegrationError, RejectedRequest
from .http import Http, json_object
from .models import WorkRequest

API = "https://api.github.com"


class GitHub:
    """Use one PAT whose repository permissions are configured in GitHub.

    The application cannot reduce a PAT's server-side scopes. The shared token
    must select both module and target repositories; write=False constrains the
    reader client, not the credential outside this application.
    Expired/revoked tokens fail explicitly; there is no broader credential fallback.
    """

    def __init__(self, http: Http, token: str, *, write: bool) -> None:
        self.http = http
        self._token = token
        self.write = write

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "platform-automation-agent",
        }

    def request(
        self, method: str, repository: str, path: str = "", **kwargs: Any
    ) -> requests.Response:
        """Call a repository endpoint without granting reader clients mutations.

        The reader guard rejects mutations even if its PAT was accidentally
        granted excessive permissions. GitHub enforces repository/token access.
        """
        if method != "GET" and not self.write:
            raise IntegrationError("The module-reader client cannot modify repositories.")
        return self.http.request(
            method,
            f"{API}/repos/{repository}{path}",
            service="GitHub",
            headers=self._headers(self._token),
            **kwargs,
        )

    def get(self, repository: str, path: str = "", **kwargs: Any) -> dict[str, Any]:
        """Read object endpoints; list endpoints must use their own shape handling."""
        return json_object(self.request("GET", repository, path, **kwargs), "GitHub")

    def branch_commit(self, repository: str, branch: str) -> str:
        """Resolve a branch once; callers persist the full SHA before using it.

        A missing/inaccessible branch is an integration error, never a reason to
        fall back to another revision. Encoding keeps branch names inside the
        reference path rather than allowing request-URL parameters.
        """
        reference = self.get(repository, f"/git/ref/heads/{quote(branch, safe='/')}")
        target = reference.get("object")
        if not isinstance(target, dict) or target.get("type") != "commit":
            raise IntegrationError("GitHub module branch did not resolve to a commit reference.")
        commit = target.get("sha")
        if not isinstance(commit, str) or re.fullmatch(r"[0-9a-fA-F]{40}", commit) is None:
            raise IntegrationError("GitHub module branch returned an invalid full commit SHA.")
        return commit.lower()

    def archive(self, repository: str, commit: str) -> bytes:
        """Stream a bounded pinned snapshot without saving a checkout to disk.

        Download failures remain retryable and omit signed redirect URLs from
        error context. Uncompressed size/path checks happen in the catalog reader.
        """
        chunks: list[bytes] = []
        size = 0
        try:
            with self.request("GET", repository, f"/tarball/{commit}", stream=True) as response:
                for chunk in response.iter_content(chunk_size=65536):
                    size += len(chunk)
                    if size > 25 * 1024 * 1024:
                        raise IntegrationError("Approved module repository archive exceeds the 25 MiB limit.")
                    chunks.append(chunk)
        except requests.RequestException:
            raise IntegrationError("GitHub module archive download was interrupted.", retryable=True) from None
        return b"".join(chunks)


@dataclass(frozen=True)
class Publication:
    """Return the PR link plus commit/content proofs, never a validation verdict."""

    url: str
    branch: str
    head: str
    content_hash: str


@dataclass(frozen=True)
class RepositorySnapshot:
    repository: str
    directory: str
    base: str
    branch: str
    head: str
    operation: str
    files: dict[str, str]


@dataclass(frozen=True)
class _Target:
    base: str
    base_sha: str
    branch: str
    head: str
    exists: bool
    pull: dict[str, Any] | None


class Publisher:
    """Publish a bounded file set while preserving the surrounding Git tree."""

    def __init__(self, github: GitHub, allowed_repositories: frozenset[str]) -> None:
        self.github = github
        self.allowed_repositories = allowed_repositories

    def _target(
        self,
        *,
        task_id: int,
        fingerprint: str,
        repository: str,
        directory: str,
        base_branch: str | None,
        previous: dict[str, Any],
    ) -> _Target:
        if repository.casefold() not in self.allowed_repositories:
            raise RejectedRequest("The destination repository is not in the administrator allowlist.")
        try:
            WorkRequest.directory(directory)
        except ValueError as error:
            raise RejectedRequest("The destination directory is unsafe.", "Needs information") from error
        metadata = self.github.get(repository)
        base = base_branch or metadata.get("default_branch")
        if not isinstance(base, str) or not base:
            raise RejectedRequest("The destination repository needs an initialized base branch.", "Needs information")
        marker = f"platform-automation-agent work-item:{task_id}"
        old_branch = previous.get("Branch")
        old_pr: dict[str, Any] | None = None
        if isinstance(old_branch, str) and previous.get("Repository", "").casefold() == repository.casefold():
            response = self.github.request(
                "GET", repository, "/pulls",
                params={"state": "open", "head": f"{repository.split('/')[0]}:{old_branch}", "per_page": 10},
            )
            old_pr = self._find_pr(response, marker)
        branch = str(old_pr["head"]["ref"]) if old_pr else f"automation/ado-{task_id}-{fingerprint[:10]}"
        if old_pr and (
            previous.get("Directory") != directory or old_pr["base"]["ref"] != base
        ):
            raise RejectedRequest(
                "An automation PR is already open for a different directory/base. Close it before redirecting the task.",
                "Needs information",
            )
        base_ref = self.github.get(repository, f"/git/ref/heads/{quote(base, safe='/')}")
        base_sha = str(base_ref["object"]["sha"])
        ref_response = self.github.request(
            "GET", repository, f"/git/ref/heads/{quote(branch, safe='/')}", accepted=(200, 404)
        )
        branch_exists = ref_response.status_code == 200
        if branch_exists:
            head = str(json_object(ref_response, "GitHub")["object"]["sha"])
        else:
            ref_response.close()
            head = base_sha
        return _Target(base, base_sha, branch, head, branch_exists, old_pr)

    def _tree(self, repository: str, head: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        commit = self.github.get(repository, f"/git/commits/{head}")
        tree = self.github.get(repository, f"/git/trees/{commit['tree']['sha']}", params={"recursive": "1"})
        if tree.get("truncated"):
            raise RejectedRequest("Repository tree is too large to safely inspect the destination.", "Needs information")
        return commit, {str(entry["path"]): entry for entry in tree.get("tree", [])}

    @staticmethod
    def _path(directory: str, filename: str) -> str:
        return filename if directory == "." else f"{directory}/{filename}"

    @staticmethod
    def _relative(directory: str, path: str) -> str | None:
        prefix = "" if directory == "." else f"{directory}/"
        if not path.startswith(prefix):
            return None
        filename = path[len(prefix):]
        return filename if "/" not in filename else None

    @staticmethod
    def _terraform_file(filename: str) -> bool:
        return not filename.startswith((".", "~")) and (
            filename.endswith((".tf", ".tf.json", ".auto.tfvars", ".auto.tfvars.json"))
            or filename in ("terraform.tfvars", "terraform.tfvars.json")
        )

    @staticmethod
    def _owned(previous: dict[str, Any], repository: str, directory: str, task_id: int) -> dict[str, str]:
        if previous.get("Repository", "").casefold() != repository.casefold() or previous.get("Directory") != directory:
            return {}
        if previous.get("PublicationOperation") == "update":
            return {}
        saved = previous.get("FileHashes")
        if saved is not None:
            try:
                hashes = json.loads(saved)
            except (TypeError, ValueError) as error:
                raise IntegrationError("Persisted file ownership is invalid.") from error
            if not isinstance(hashes, dict) or any(
                not isinstance(name, str) or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                for name, digest in hashes.items()
            ):
                raise IntegrationError("Persisted file ownership is invalid.")
            return hashes
        digest = previous.get("ContentHash")
        if isinstance(digest, str):
            return {f"agent-task-{task_id}.tf": digest, f"agent-task-{task_id}.tf.json": digest}
        return {}

    def prepare(
        self,
        *,
        task_id: int,
        fingerprint: str,
        repository: str,
        directory: str,
        base_branch: str | None,
        operation: str,
        previous: dict[str, Any],
        checkpoint: Callable[[dict[str, Any]], None],
    ) -> RepositorySnapshot:
        if operation not in ("create", "update"):
            raise RejectedRequest("Unsupported Terraform operation.", "Needs information")
        target = self._target(
            task_id=task_id, fingerprint=fingerprint, repository=repository, directory=directory,
            base_branch=base_branch, previous=previous,
        )
        if target.exists and target.head not in (
            previous.get("Head"), previous.get("PendingCommit"), target.base_sha
        ):
            raise RejectedRequest("The automation branch has unrecognized or human changes. No files were overwritten.")
        if previous.get("SourceFingerprint") == fingerprint:
            head = previous.get("SourceHead")
            if not isinstance(head, str) or not head:
                raise IntegrationError("Persisted target-repository snapshot is invalid.")
        else:
            head = target.head
            checkpoint({"SourceFingerprint": fingerprint, "SourceHead": head})
        _, tree = self._tree(repository, head)
        files: dict[str, str] = {}
        total = 0
        for entry in tree.values():
            path = str(entry["path"])
            filename = self._relative(directory, path)
            ancestor = directory != "." and (directory == path or directory.startswith(f"{path}/"))
            selected = filename is not None and self._terraform_file(filename)
            if (selected or ancestor) and entry["mode"] in ("120000", "160000"):
                raise RejectedRequest("Destination paths cannot contain symlinks or submodules.")
            if not selected or filename is None:
                continue
            if len(files) >= 60 or entry.get("size", 0) > 256 * 1024:
                raise RejectedRequest("The Terraform workspace exceeds the safe inspection limit.", "Needs information")
            blob_content = self._blob_content(repository, str(entry["sha"]))
            total += len(blob_content)
            if len(blob_content) > 256 * 1024 or total > 512 * 1024:
                raise RejectedRequest("The Terraform workspace exceeds the safe inspection limit.", "Needs information")
            try:
                files[filename] = blob_content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise RejectedRequest(f"Terraform file {filename} must be UTF-8.", "Needs information") from error
        old_names = (f"agent-task-{task_id}.tf", f"agent-task-{task_id}.tf.json")
        if all(name in files for name in old_names):
            raise RejectedRequest(
                "Both HCL and legacy JSON task files exist. Resolve them before retrying; no files were overwritten.",
                "Needs information",
            )
        if operation == "create" and previous.get("SourceApproved") != fingerprint:
            owned = self._owned(previous, repository, directory, task_id)
            for name, content in files.items():
                if name not in owned:
                    raise RejectedRequest(
                        "Existing Terraform is not owned by this task. Use operation update with explicit target_modules.",
                        "Needs information",
                    )
                if hashlib.sha256(content.encode()).hexdigest() != owned[name]:
                    raise RejectedRequest("The destination file has changed outside this agent. No files were overwritten.")
        checkpoint({"SourceApproved": fingerprint})
        return RepositorySnapshot(repository, directory, target.base, target.branch, head, operation, files)

    def publish(
        self,
        *,
        task_id: int,
        fingerprint: str,
        snapshot: RepositorySnapshot,
        files: dict[str, str],
        previous: dict[str, Any],
        checkpoint: Callable[[dict[str, Any]], None],
    ) -> Publication:
        """Atomically publish inspected files; reconcile lost replies by content proof."""
        repository, directory = snapshot.repository, snapshot.directory
        if not files or any(
            "/" in name or "\\" in name or name.startswith(".") or not self._terraform_file(name)
            for name in files
        ):
            raise RejectedRequest("Publication requires safe Terraform filenames.", "Needs information")
        target = self._target(
            task_id=task_id, fingerprint=fingerprint, repository=repository, directory=directory,
            base_branch=snapshot.base, previous=previous,
        )
        if target.branch != snapshot.branch:
            raise RejectedRequest("The task PR changed while composing the request. Retry with a new request.", "Needs information")
        branch, head, old_pr, base = target.branch, target.head, target.pull, target.base
        current_commit, tree_entries = self._tree(repository, head)
        deletions = (
            {f"agent-task-{task_id}.tf", f"agent-task-{task_id}.tf.json"} & snapshot.files.keys()
            if snapshot.operation == "create" else set()
        ) - files.keys()
        file_hashes = {name: hashlib.sha256(content.encode()).hexdigest() for name, content in files.items()}
        content_hash = hashlib.sha256(json.dumps(file_hashes, sort_keys=True).encode()).hexdigest()
        commit_message = f"Generate Terraform for ADO {task_id}\n\nplatform-agent-request:{fingerprint}"
        if current_commit.get("message") == commit_message:
            if head not in (previous.get("Head"), previous.get("PendingCommit")):
                raise RejectedRequest("The automation branch has an unrecognized commit. No files were overwritten.")
            for name, content in files.items():
                entry = tree_entries.get(self._path(directory, name))
                if entry is None or self._blob_content(repository, str(entry["sha"])) != content.encode():
                    raise RejectedRequest("The existing automation commit differs from the requested content.")
            if any(self._path(directory, name) in tree_entries for name in deletions):
                raise RejectedRequest("The existing automation commit has an incomplete file migration.")
            commit_sha = head
        else:
            if head != snapshot.head:
                raise RejectedRequest("The target branch changed while composing. No files were overwritten.", "Needs information")
            if target.exists and previous.get("Head") not in (None, head) and head != target.base_sha:
                raise RejectedRequest("The automation branch has unrecognized or human changes. No files were overwritten.")
            checkpoint({
                "Repository": repository,
                "Directory": directory,
                "Branch": branch,
                "Head": head,
            })
            if not target.exists:
                created = self.github.request(
                    "POST", repository, "/git/refs", accepted=(201,),
                    json={"ref": f"refs/heads/{branch}", "sha": head},
                )
                created.close()
            changes: list[dict[str, Any]] = [
                {
                    "path": self._path(directory, name),
                    "mode": tree_entries.get(self._path(directory, name), {}).get("mode", "100644"),
                    "type": "blob", "content": content,
                }
                for name, content in files.items()
            ]
            for name in sorted(deletions):
                changes.append({
                    "path": self._path(directory, name), "mode": "100644", "type": "blob", "sha": None,
                })
            tree = json_object(
                self.github.request(
                    "POST", repository, "/git/trees", accepted=(201,),
                    json={
                        "base_tree": current_commit["tree"]["sha"],
                        "tree": changes,
                    },
                ),
                "GitHub",
            )
            commit = json_object(
                self.github.request(
                    "POST", repository, "/git/commits", accepted=(201,),
                    json={"message": commit_message, "tree": tree["sha"], "parents": [head]},
                ),
                "GitHub",
            )
            commit_sha = str(commit["sha"])
            # Persist the intended commit before moving a ref whose reply may be lost.
            checkpoint({"PendingCommit": commit_sha})
            self.github.request(
                "PATCH", repository, f"/git/refs/heads/{quote(branch, safe='/')}",
                json={"sha": commit_sha, "force": False},
            ).close()
        checkpoint({
            "Repository": repository, "Directory": directory, "Branch": branch,
            "Head": commit_sha, "ContentHash": content_hash, "PendingCommit": "",
            "FileHashes": json.dumps(file_hashes, sort_keys=True),
            "PublicationOperation": snapshot.operation,
        })
        marker = f"platform-automation-agent work-item:{task_id}"
        body = (
            f"<!-- {marker} -->\n"
            f"Request fingerprint: `{fingerprint}`\n\n"
            "Requested module changes are constrained to the approved catalog; unrelated existing code is preserved. "
            "The agent has not validated or applied this Terraform. "
            "Repository workflows and reviewers own validation, planning, and approval."
        )
        if old_pr is None:
            response = self.github.request(
                "GET", repository, "/pulls",
                params={"state": "all", "head": f"{repository.split('/')[0]}:{branch}", "per_page": 10},
            )
            existing = self._find_pr(response, marker)
            if existing is not None and existing.get("state") != "open":
                # Respect an explicit close/merge instead of reopening it on retry.
                raise RejectedRequest(
                    "The PR for this exact request was already closed. Use a new task or change the request to start another PR.",
                    "Needs information",
                )
            old_pr = existing
        if old_pr is None:
            old_pr = json_object(
                self.github.request(
                    "POST", repository, "/pulls", accepted=(201,),
                    json={
                        "title": f"ADO {task_id}: module-only Terraform",
                        "head": branch,
                        "base": base,
                        "draft": True,
                        "body": body,
                    },
                ),
                "GitHub",
            )
        else:
            self.github.request(
                "PATCH", repository, f"/pulls/{old_pr['number']}",
                json={"body": body},
            ).close()
        return Publication(str(old_pr["html_url"]), branch, commit_sha, content_hash)

    def _blob_content(self, repository: str, sha: str) -> bytes:
        """Read exact Git blob bytes for content-integrity comparisons."""
        blob = self.github.get(repository, f"/git/blobs/{sha}")
        if blob.get("encoding") != "base64":
            raise IntegrationError("GitHub returned an unsupported blob encoding.")
        return base64.b64decode(blob["content"])

    @staticmethod
    def _find_pr(response: requests.Response, marker: str) -> dict[str, Any] | None:
        """Resolve a task-marked PR from a list response and reject ambiguity.

        Missing is a valid result; multiple marked PRs require human resolution.
        The HTTP response is closed even when JSON decoding fails.
        """
        try:
            values = response.json()
        except requests.exceptions.JSONDecodeError as error:
            raise IntegrationError("GitHub returned invalid pull-request JSON.", retryable=True) from error
        finally:
            response.close()
        if not isinstance(values, list):
            raise IntegrationError("GitHub returned an unexpected pull-request list.")
        matches = [value for value in values if marker in (value.get("body") or "")]
        if len(matches) > 1:
            raise RejectedRequest("Multiple automation PRs exist for this task; resolve them before retrying.")
        return matches[0] if matches else None
