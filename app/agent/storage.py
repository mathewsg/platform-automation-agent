"""Persist ownership, recovery checkpoints, immutable artifacts, and queue work.

Table rows provide application-level leases using owner tokens and ETags; these
are not Azure Table service locks. Queue/table writes are separate operations,
so enqueue timestamps support reconciliation after a partial failure. Blob
artifacts preserve the exact catalog/composition used by subsequent retries.
"""

import hashlib
import json
import logging
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from azure.core import MatchConditions
from azure.core.credentials import TokenCredential
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import TableClient, TableEntity, UpdateMode
from azure.storage.blob import BlobServiceClient
from azure.storage.queue import QueueClient, TextBase64EncodePolicy

from .config import Settings
from .errors import IntegrationError
from .models import QueueMessage

LOG = logging.getLogger(__name__)


@dataclass
class Claim:
    """Bind one queue snapshot to its owner token and mutable checkpoint view."""

    message: QueueMessage
    owner: str
    record: dict[str, Any]


class Storage:
    """Access agent data storage with managed identity, separately from host storage."""

    def __init__(
        self, settings: Settings, credential: TokenCredential,
        *, clock: Callable[[], float] = time.time,
    ) -> None:
        """Create data clients and a project-specific table partition.

        The injectable clock makes lease/recovery behavior testable without
        waiting. Queue encoding matches the host's base64 message configuration.
        """
        self.clock = clock
        self.partition = hashlib.sha256(
            f"{settings.ado_url}/{settings.ado_project}".encode()
        ).hexdigest()
        self.table = TableClient(
            endpoint=settings.table_endpoint,
            table_name=settings.table_name,
            credential=credential,
        )
        self.blobs = BlobServiceClient(settings.blob_endpoint, credential=credential).get_container_client(
            settings.catalog_container
        )
        self.queue = QueueClient(
            account_url=settings.queue_endpoint,
            queue_name=settings.queue_name,
            credential=credential,
            message_encode_policy=TextBase64EncodePolicy(),
        )

    def _get(self, task_id: int) -> TableEntity | None:
        """Treat an absent state row as new work, not as a service failure."""
        try:
            return self.table.get_entity(self.partition, str(task_id))
        except ResourceNotFoundError:
            LOG.debug("No processing record exists for task %s.", task_id)
            return None

    def schedule(self, message: QueueMessage) -> bool:
        """Atomically record eligible work, then send its compact queue message.

        Active ownership blocks rescheduling, including changed requests. Recent
        queued/retrying records suppress duplicate sends; stale enqueue records
        become eligible for repair. Existing publication checkpoints survive a
        new fingerprint so an open task PR can be reused safely.
        """
        now = int(self.clock())
        current = self._get(message.task_id)
        if current:
            if current.get("LeaseUntil", 0) > now:
                return False
            if current.get("Fingerprint") == message.fingerprint:
                if current.get("Status") in ("Queued", "Retrying", "Processing"):
                    # Do not keep adding fresh messages that reset retry exhaustion.
                    recovery_delay = 300 if current.get("Status") == "Queued" else 1800
                    if now - current.get("EnqueuedAt", 0) < recovery_delay:
                        return False
            update = dict(current)
            update.update({
                "Fingerprint": message.fingerprint, "Status": "Queued",
                "EnqueuedAt": now, "LeaseUntil": 0, "Owner": "", "LastError": "",
            })
            try:
                self.table.update_entity(
                    update, mode=UpdateMode.REPLACE,
                    etag=current.metadata["etag"], match_condition=MatchConditions.IfNotModified,
                )
            except ResourceModifiedError:
                LOG.info("Another poller scheduled task %s.", message.task_id)
                return False
        else:
            try:
                self.table.create_entity({
                    "PartitionKey": self.partition, "RowKey": str(message.task_id),
                    "Fingerprint": message.fingerprint, "Status": "Queued",
                    "EnqueuedAt": now, "LeaseUntil": 0, "Owner": "", "LastError": "",
                })
            except ResourceExistsError:
                LOG.info("Another poller created task %s.", message.task_id)
                return False
        # If sending fails, the saved Queued timestamp permits later reconciliation.
        self.queue.send_message(message.model_dump_json())
        return True

    @contextmanager
    def claim(self, message: QueueMessage) -> Iterator[Claim | None]:
        """Acquire a fifteen-minute ownership window or yield None for a no-op.

        Fingerprints reject stale messages and ETags select one winning worker.
        A completed path clears its owner through complete(); otherwise cleanup
        releases ownership and leaves Retrying so the host can redeliver.
        """
        current = self._get(message.task_id)
        now = int(self.clock())
        if (
            current is None
            or current.get("Fingerprint") != message.fingerprint
            or current.get("LeaseUntil", 0) > now
            or current.get("Status") not in ("Queued", "Retrying", "Processing")
        ):
            LOG.info("Skipping duplicate, completed, stale, or leased task %s.", message.task_id)
            yield None
            return
        owner = uuid.uuid4().hex
        update = dict(current)
        update.update({"Status": "Processing", "Owner": owner, "LeaseUntil": now + 900})
        try:
            self.table.update_entity(
                update, mode=UpdateMode.REPLACE,
                etag=current.metadata["etag"], match_condition=MatchConditions.IfNotModified,
            )
        except ResourceModifiedError:
            LOG.info("Another worker claimed task %s.", message.task_id)
            yield None
            return
        claim = Claim(message, owner, update)
        try:
            yield claim
        finally:
            latest = self._get(message.task_id)
            # Terminal completion already cleared Owner and must not become Retrying.
            if latest and latest.get("Owner") == owner:
                self._update_owned(
                    claim,
                    {"Owner": "", "LeaseUntil": 0, "Status": "Retrying"},
                )

    def _update_owned(self, claim: Claim, values: dict[str, Any]) -> None:
        """Merge a checkpoint only while owner, fingerprint, and ETag still agree.

        Updating the in-memory record too lets Publisher immediately use proofs
        saved by its checkpoint callback during the same invocation.
        """
        current = self._get(claim.message.task_id)
        if (
            current is None
            or current.get("Owner") != claim.owner
            or current.get("Fingerprint") != claim.message.fingerprint
        ):
            raise IntegrationError("Processing ownership changed; publication was interrupted.", retryable=True)
        try:
            self.table.update_entity(
                {
                    "PartitionKey": self.partition, "RowKey": str(claim.message.task_id),
                    **values,
                },
                mode=UpdateMode.MERGE,
                etag=current.metadata["etag"],
                match_condition=MatchConditions.IfNotModified,
            )
        except ResourceModifiedError as error:
            raise IntegrationError("Processing state changed concurrently.", retryable=True) from error
        claim.record.update(values)

    def checkpoint(self, claim: Claim, values: dict[str, Any]) -> None:
        """Save intermediate publication/retry evidence without ending ownership."""
        self._update_owned(claim, values)

    def complete(self, claim: Claim, status: str) -> None:
        """Persist the terminal outcome and release ownership in one row update."""
        self._update_owned(
            claim,
            {"Status": status, "Owner": "", "LeaseUntil": 0, "CompletedAt": int(self.clock())},
        )

    def read_blob(self, name: str) -> bytes | None:
        """Read a bounded artifact; only a genuinely missing blob is a cache miss.

        Permission/service errors propagate instead of being mistaken for an
        empty catalog or a reason to silently regenerate a different result.
        """
        blob = self.blobs.get_blob_client(name)
        try:
            properties = blob.get_blob_properties()
            if properties.size > 512 * 1024:
                raise IntegrationError("A persisted agent artifact exceeds the size limit.")
            return blob.download_blob(max_concurrency=1).readall()
        except ResourceNotFoundError:
            LOG.debug("No cached artifact exists for %s.", name)
            return None

    def write_blob(self, name: str, content: bytes) -> None:
        """Create an immutable artifact, tolerating an identical concurrent write.

        Different bytes under one snapshot key are an explicit conflict rather
        than a last-writer-wins replacement of the plan used for recovery.
        """
        blob = self.blobs.get_blob_client(name)
        try:
            blob.upload_blob(content, overwrite=False)
        except ResourceExistsError as error:
            if self.read_blob(name) != content:
                raise IntegrationError("A conflicting immutable agent artifact already exists.") from error
            LOG.info("Reusing an identical persisted agent artifact.")

