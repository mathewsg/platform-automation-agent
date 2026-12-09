"""Use a scoped GitHub PAT and publish recoverable, restricted Terraform PRs.

GitHub sends the shared token supplied through Key Vault. Publisher
uses the Git data API instead of a local clone, protects dedicated destination
paths and human edits, and records mutation proofs through a storage callback.
Neither component merges PRs or checks GitHub validation results.
"""

import base64
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

import requests

from .errors import IntegrationError, RejectedRequest
from .http import Http, json_object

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


class Publisher:
    """Publish only an allowed task file while preserving the surrounding Git tree."""

    def __init__(self, github: GitHub, allowed_repositories: frozenset[str]) -> None:
        self.github = github
        self.allowed_repositories = allowed_repositories

    def publish(
        self,
        *,
        task_id: int,
        fingerprint: str,
        repository: str,
        directory: str,
        base_branch: str | None,
        content: str,
        previous: dict[str, Any],
        checkpoint: Callable[[dict[str, Any]], None],
    ) -> Publication:
        """Create or update a task PR without force pushes or guessed ownership.

        Reuse the task's open PR when possible; otherwise choose a deterministic
        snapshot branch. Inspect paths and expected file/head hashes before
        mutation. The checkpoint callback must persist state before irreversible
        reference updates, enabling recovery when GitHub succeeds but its reply
        is lost. A successful return means publication only, not validated code.
        """
        if repository.casefold() not in self.allowed_repositories:
            raise RejectedRequest("The destination repository is not in the administrator allowlist.")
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
        # Changed requests reuse an open PR; fresh snapshots get reproducible names.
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
        filename = f"{directory}/agent-task-{task_id}.tf"
        legacy_filename = f"{filename}.json"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        commit_message = f"Generate Terraform for ADO {task_id}\n\nplatform-agent-request:{fingerprint}"
        current_commit = self.github.get(repository, f"/git/commits/{head}")
        current_tree = self.github.get(
            repository, f"/git/trees/{current_commit['tree']['sha']}", params={"recursive": "1"}
        )
        if current_tree.get("truncated"):
            raise RejectedRequest("Repository tree is too large to safely inspect the destination.", "Needs information")
        # Path checks protect a standalone root without interpreting Terraform code.
        current_file: dict[str, Any] | None = None
        legacy_file: dict[str, Any] | None = None
        for entry in current_tree.get("tree", []):
            path = str(entry["path"])
            within = path == directory or path.startswith(f"{directory}/")
            ancestor = directory.startswith(f"{path}/")
            if (within or ancestor) and entry["mode"] in ("120000", "160000"):
                raise RejectedRequest("Destination paths cannot contain symlinks or submodules.")
            if within and path.endswith((".tf", ".tf.json")) and path not in (filename, legacy_filename):
                raise RejectedRequest(
                    "Use a dedicated Terraform directory without other Terraform files. Existing code will not be overwritten.",
                    "Needs information",
                )
            if path == filename:
                current_file = entry
            elif path == legacy_filename:
                legacy_file = entry
        if current_file and legacy_file:
            raise RejectedRequest(
                "Both HCL and legacy JSON task files exist. Resolve them before retrying; no files were overwritten.",
                "Needs information",
            )
        if legacy_file and (
            previous.get("Repository", "").casefold() != repository.casefold()
            or previous.get("Directory") != directory
        ):
            raise RejectedRequest("The legacy JSON file is not owned by this task's publication record.")
        if current_commit.get("message") == commit_message and current_file:
            # A matching message alone is insufficient proof of an agent-owned write.
            if head not in (previous.get("Head"), previous.get("PendingCommit")):
                raise RejectedRequest("The automation branch has an unrecognized commit. No files were overwritten.")
            actual = self._blob_content(repository, str(current_file["sha"]))
            if actual != content.encode():
                raise RejectedRequest("The existing automation commit differs from the requested content.")
            commit_sha = head
        else:
            if branch_exists and previous.get("Head") != head and head != base_sha:
                raise RejectedRequest("The automation branch has unrecognized or human changes. No files were overwritten.")
            owned_file = current_file or legacy_file
            if owned_file:
                actual_hash = hashlib.sha256(
                    self._blob_content(repository, str(owned_file["sha"]))
                ).hexdigest()
                if previous.get("ContentHash") != actual_hash:
                    raise RejectedRequest("The destination file has changed outside this agent. No files were overwritten.")
            checkpoint({
                "Repository": repository,
                "Directory": directory,
                "Branch": branch,
                "Head": head,
            })
            if not branch_exists:
                created = self.github.request(
                    "POST", repository, "/git/refs", accepted=(201,),
                    json={"ref": f"refs/heads/{branch}", "sha": base_sha},
                )
                created.close()
            changes: list[dict[str, Any]] = [
                {"path": filename, "mode": "100644", "type": "blob", "content": content}
            ]
            if legacy_file:
                changes.append({
                    "path": legacy_filename, "mode": legacy_file["mode"], "type": "blob", "sha": None,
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
        })
        body = (
            f"<!-- {marker} -->\n"
            f"Request fingerprint: `{fingerprint}`\n\n"
            "Generated exclusively from the approved module catalog. "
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
