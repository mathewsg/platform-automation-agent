"""Coordinate the complete request lifecycle independently of Azure triggers.

Agent orders authorization, module availability, model composition, rendering,
publication, and Boards feedback. Gateways are injected so the same control flow
can be tested with fake services. Typed failures determine terminal reporting
versus queue retries; the model never controls that decision.
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass

from pydantic import ValidationError

from .boards import Boards
from .catalog import Catalog, build_catalog, resolve_module_directories
from .config import MODULE_REPOSITORY, Settings
from .errors import IntegrationError, RejectedRequest
from .github import GitHub, Publisher
from .models import GenerationPlan, QueueMessage, parse_request
from .planner import Planner
from .render import check_root_module_paths, render
from .storage import Claim, Storage
from .workspace import Workspace

LOG = logging.getLogger(__name__)


@dataclass
class Agent:
    """Orchestrate one configured Boards project through narrow service clients."""

    settings: Settings
    boards: Boards
    storage: Storage
    catalog_github: GitHub
    planner: Planner
    publisher: Publisher

    def poll(self) -> None:
        """Schedule exact-tag matches using request/policy fingerprints.

        Messages contain only task ID and snapshot hash. Storage decides whether
        work is already queued/owned and whether an interrupted enqueue needs repair.
        """
        for item in self.boards.ready_items():
            if not item.has_tag(self.settings.ready_tag):
                continue
            message = QueueMessage(
                task_id=item.id,
                fingerprint=item.fingerprint(self.settings.request_field, self.settings.policy_revision),
            )
            if self.storage.schedule(message):
                LOG.info("Queued task %s request %s.", item.id, message.fingerprint[:12])

    def _module_commit(self, claim: Claim, existing_commit: str | None = None) -> str:
        """Pin a create revision, or preserve an update's existing module revision.

        Checkpoint before indexing or model calls. The request fingerprint marks
        which saved SHA belongs to this snapshot, so retries reuse it while an
        edited/new create request resolves the branch again. Input updates retain
        their existing full SHA rather than silently upgrading modules. Corrupt saved pins fail
        rather than silently drifting to a newer main commit.
        """
        fingerprint = claim.message.fingerprint
        if existing_commit is not None and self.settings.module_commit not in (None, existing_commit):
            raise RejectedRequest(
                "The update targets use a different commit from the administrator's MODULE_COMMIT pin.",
                "Needs information",
            )
        if claim.record.get("ModuleFingerprint") == fingerprint:
            commit = claim.record.get("ModuleCommit")
            if not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
                raise IntegrationError("Persisted request module commit is invalid.")
            if self.settings.module_commit is not None and commit != self.settings.module_commit:
                raise IntegrationError("Persisted request module commit differs from the configured pin.")
            if existing_commit is not None and commit != existing_commit:
                raise IntegrationError("Persisted request module commit differs from the existing Terraform.")
            return commit
        commit = existing_commit or self.settings.module_commit
        if commit is None:
            commit = self.catalog_github.branch_commit(MODULE_REPOSITORY, self.settings.module_branch)
        self.storage.checkpoint(claim, {
            "ModuleFingerprint": fingerprint,
            "ModuleCommit": commit,
        })
        return commit

    def _catalog(self, commit: str) -> Catalog:
        """Reuse only a catalog matching the request's commit and selector scope.

        The versioned blob key makes approved catalog changes explicit. Corrupt
        or mismatched cached data fails closed instead of silently falling back
        to another repository revision. Wildcards resolve to concrete module
        paths; cached keys must remain inside the original selector scope.
        """
        paths = hashlib.sha256(json.dumps(self.settings.module_directories).encode()).hexdigest()
        key = f"v3/catalog/{commit}/{paths}.json"
        cached = self.storage.read_blob(key)
        if cached is not None:
            try:
                catalog = Catalog.model_validate_json(cached)
            except ValidationError as error:
                raise IntegrationError("Persisted module catalog is invalid; administrator action is required.") from error
            if (
                catalog.commit != commit
                or set(catalog.modules) != set(resolve_module_directories(
                    self.settings.module_directories, set(catalog.modules)
                ))
            ):
                raise IntegrationError("Persisted catalog does not match the approved commit/directories.")
            return catalog
        catalog = build_catalog(
            self.catalog_github, commit, self.settings.module_directories
        )
        self.storage.write_blob(key, catalog.model_dump_json().encode())
        return catalog

    def process(self, message: QueueMessage) -> None:
        """Claim work and translate known failures into the correct outcome.

        Business rejections and permanent integration errors are posted to Boards.
        Retryable integration errors are checkpointed and re-raised for the queue
        host. Unexpected exceptions also propagate through ownership cleanup;
        there is deliberately no catch-all that pretends processing succeeded.
        """
        with self.storage.claim(message) as claim:
            if claim is None:
                return
            try:
                self._process_owned(claim)
            except RejectedRequest as error:
                current = self.boards.finish(message.task_id, message.fingerprint, error.status, str(error))
                self.storage.complete(claim, error.status if current else "Superseded")
                LOG.warning("Task %s was rejected with status %s.", message.task_id, error.status)
            except IntegrationError as error:
                self.storage.checkpoint(claim, {"LastError": str(error)[:2000]})
                if error.retryable:
                    LOG.exception("Transient integration failure for task %s.", message.task_id)
                    raise
                current = self.boards.finish(message.task_id, message.fingerprint, "Failed", str(error))
                self.storage.complete(claim, "Failed" if current else "Superseded")
                LOG.error("Task %s encountered a permanent integration/configuration failure.", message.task_id)

    def _process_owned(self, claim: Claim) -> None:
        """Run generation/publication only for the currently owned snapshot.

        Read the task, enforce destination/profile/module policy, obtain or reuse
        a composition, render it, re-read for changes, and publish. Successful
        compositions and GitHub mutation proofs are persisted separately so a
        retry can reuse model output and reconcile partial publication.
        """
        message = claim.message
        item = self.boards.get(message.task_id)
        actual = item.fingerprint(self.settings.request_field, self.settings.policy_revision)
        if actual != message.fingerprint or not item.has_tag(self.settings.ready_tag):
            self.storage.complete(claim, "Superseded")
            return
        request = parse_request(item.text(self.settings.request_field))
        if request.target_repository.casefold() not in self.settings.allowed_repositories:
            raise RejectedRequest("The destination repository is not in the administrator allowlist.")
        if request.deployment_profile not in self.settings.profiles:
            raise RejectedRequest("The deployment profile is not configured.", "Needs information")
        check_root_module_paths(request.required_module_paths)
        snapshot = self.publisher.prepare(
            task_id=message.task_id,
            fingerprint=message.fingerprint,
            repository=request.target_repository,
            directory=request.target_directory,
            base_branch=request.base_branch,
            operation=request.operation,
            previous=claim.record,
            checkpoint=lambda values: self.storage.checkpoint(claim, values),
        )
        workspace = Workspace(snapshot.files) if request.operation == "update" else None
        existing_commit = workspace.target_commit(request.target_modules) if workspace else None
        commit = self._module_commit(claim, existing_commit)
        catalog = self._catalog(commit)
        # Explicit missing paths can be reported without spending a model request.
        missing = set(request.required_module_paths) - catalog.modules.keys()
        if missing:
            raise RejectedRequest(
                f"Module not available: {', '.join(sorted(missing))}, at approved commit {catalog.commit}. "
                "Cannot proceed; no branch or PR was created."
            )
        profile = self.settings.profiles[request.deployment_profile]
        self.storage.checkpoint(claim, {
            "FoundryCalls": 0,
            "FoundryUsageSamples": 0,
            "FoundryInputTokens": 0,
            "FoundryOutputTokens": 0,
            "FoundryTotalTokens": 0,
            "FoundryCachedInputTokens": 0,
        })
        # Snapshot-keyed plans keep retry output stable even if the model varies.
        plan_key = (
            f"v3/requests/{self.storage.partition}/{message.task_id}/"
            f"{message.fingerprint}/{snapshot.head}/{commit}.json"
        )
        cached = self.storage.read_blob(plan_key)
        if cached is not None:
            try:
                plan = GenerationPlan.model_validate_json(cached)
            except ValidationError as error:
                raise IntegrationError("Persisted module composition is invalid.") from error
        else:
            context = workspace.context(request.target_modules, catalog) if workspace else None
            plan = self.planner.compose(
                request,
                catalog,
                profile,
                context,
                usage_checkpoint=lambda values: self.storage.checkpoint(claim, values),
            )
        LOG.info(
            "Foundry usage task=%s fingerprint=%s calls=%s usage_samples=%s input_tokens=%s "
            "output_tokens=%s total_tokens=%s cached_input_tokens=%s cache_hit=%s",
            message.task_id,
            message.fingerprint[:12],
            claim.record.get("FoundryCalls", 0),
            claim.record.get("FoundryUsageSamples", 0),
            claim.record.get("FoundryInputTokens", 0),
            claim.record.get("FoundryOutputTokens", 0),
            claim.record.get("FoundryTotalTokens", 0),
            claim.record.get("FoundryCachedInputTokens", 0),
            cached is not None,
        )
        files = render(message.task_id, request, plan, catalog, profile, workspace)
        if cached is None:
            self.storage.write_blob(plan_key, plan.model_dump_json().encode())
        # Avoid publishing work already known to be superseded after model latency.
        latest = self.boards.get(message.task_id)
        if (
            latest.fingerprint(self.settings.request_field, self.settings.policy_revision) != message.fingerprint
            or not latest.has_tag(self.settings.ready_tag)
        ):
            self.storage.complete(claim, "Superseded")
            return
        publication = self.publisher.publish(
            task_id=message.task_id,
            fingerprint=message.fingerprint,
            snapshot=snapshot,
            files=files,
            previous=claim.record,
            checkpoint=lambda values: self.storage.checkpoint(claim, values),
        )
        self.storage.checkpoint(claim, {"PullRequestUrl": publication.url})
        current = self.boards.finish(
            message.task_id,
            message.fingerprint,
            "PR created",
            f"{publication.url} . Module commit: {commit}. "
            "Publication succeeded; the agent has not validated or applied the code. "
            "GitHub workflows and reviewers own validation and approval.",
        )
        self.storage.complete(claim, "PR created" if current else "Superseded")
        LOG.info("Published task %s request %s.", message.task_id, message.fingerprint[:12])

    def poison(self, message: QueueMessage) -> None:
        """Report exhausted deliveries using the same ownership gate as workers.

        Completed, stale, or currently leased messages cannot mark another run
        failed. Reporting errors still propagate so the host can retry delivery.
        """
        with self.storage.claim(message) as claim:
            if claim is None:
                LOG.info("Ignoring obsolete, leased, or completed poison message for task %s.", message.task_id)
                return
            error = claim.record.get("LastError") or "Review Application Insights using the task ID."
            current = self.boards.finish(
                message.task_id, message.fingerprint, "Failed",
                f"{error} Processing stopped after bounded retries. Correct the issue and re-add the ready tag.",
            )
            self.storage.complete(claim, "Failed" if current else "Superseded")
            LOG.error("Task %s exhausted processing retries.", message.task_id)
