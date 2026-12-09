"""Read authorized Azure DevOps requests and report publication outcomes.

The runtime uses a dedicated Azure DevOps PAT over HTTPS Basic authentication,
queries a bounded batch of ready tasks, and rechecks project/type before processing
an individual ID.
Completion comments are deduplicated and task revisions protect tag updates;
standard Boards process states are deliberately left unchanged.
"""

import base64
import html
from urllib.parse import quote

from .config import Settings
from .errors import IntegrationError
from .http import Http, json_object
from .models import WorkItem

class Boards:
    """Encapsulate Work Item Tracking REST calls for one configured project."""

    def __init__(self, http: Http, settings: Settings) -> None:
        self.http = http
        self.settings = settings
        self.base = f"{settings.ado_url}/{quote(settings.ado_project, safe='')}/_apis/wit"

    def _headers(self) -> dict[str, str]:
        """Encode an empty username and the DevOps PAT as required by its REST API.

        Base64 is transport formatting, not encryption; requests use HTTPS.
        This credential is separate from the GitHub PAT and Azure managed identity.
        """
        encoded = base64.b64encode(f":{self.settings.ado_token}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}

    def ready_items(self) -> list[WorkItem]:
        """Fetch up to 50 candidate tasks, then batch-load required request fields.

        WIQL narrows by project, type, and tag text. Agent.poll applies exact tag
        matching before scheduling because CONTAINS can also match longer tags.
        """
        tag = self.settings.ready_tag.replace("'", "''")
        kind = self.settings.work_item_type.replace("'", "''")
        result = json_object(
            self.http.request(
                "POST", f"{self.base}/wiql",
                service="Azure DevOps",
                headers=self._headers(),
                params={"api-version": "7.1", "$top": 50},
                json={"query": (
                    "SELECT [System.Id] FROM WorkItems "
                    f"WHERE [System.TeamProject] = @project AND [System.WorkItemType] = '{kind}' "
                    f"AND [System.Tags] CONTAINS '{tag}' ORDER BY [System.ChangedDate] ASC"
                )},
            ),
            "Azure DevOps",
        )
        matches = result.get("workItems")
        if not isinstance(matches, list):
            raise IntegrationError("Azure DevOps query response is missing workItems.")
        if not matches:
            return []
        batch = json_object(
            self.http.request(
                "POST", f"{self.base}/workitemsbatch",
                service="Azure DevOps",
                headers=self._headers(),
                params={"api-version": "7.1"},
                json={
                    "ids": [item["id"] for item in matches],
                    "fields": list(dict.fromkeys([
                        "System.Tags", "System.TeamProject", "System.WorkItemType",
                        self.settings.request_field,
                    ])),
                },
            ),
            "Azure DevOps",
        )
        values = batch.get("value")
        if not isinstance(values, list):
            raise IntegrationError("Azure DevOps batch response is missing work items.")
        return [WorkItem.model_validate(value) for value in values]

    def get(self, task_id: int) -> WorkItem:
        """Re-read a task and enforce project/type boundaries for queued IDs."""
        item = WorkItem.model_validate(json_object(
            self.http.request(
                "GET", f"{self.base}/workitems/{task_id}",
                service="Azure DevOps", headers=self._headers(),
                params={"api-version": "7.1"},
            ),
            "Azure DevOps",
        ))
        if item.text("System.TeamProject").casefold() != self.settings.ado_project.casefold():
            raise IntegrationError("Work item is outside the configured project.")
        if item.text("System.WorkItemType") != self.settings.work_item_type:
            raise IntegrationError("Work item is not the configured request type.")
        return item

    def finish(self, task_id: int, fingerprint: str, status: str, message: str) -> bool:
        """Post an idempotent outcome and remove only this request's ready tag.

        Return False if newer request text/policy supersedes this snapshot.
        Comments use a fingerprint/status marker to survive retries after a
        successful POST. A final revision-tested PATCH preserves concurrent
        edits and unrelated tags without closing the work item.
        """
        item = self.get(task_id)
        if item.fingerprint(self.settings.request_field, self.settings.policy_revision) != fingerprint:
            return False
        marker = f"[platform-agent:{fingerprint}:{status}]"
        token: str | None = None
        found = False
        # Do not risk a duplicate comment if the bounded search cannot complete.
        for _ in range(100):
            params: dict[str, str | int] = {"api-version": "7.1-preview.4", "$top": 100}
            if token:
                params["continuationToken"] = token
            result = json_object(
                self.http.request(
                    "GET", f"{self.base}/workitems/{task_id}/comments",
                    service="Azure DevOps", headers=self._headers(), params=params,
                ),
                "Azure DevOps",
            )
            if any(marker in comment.get("text", "") for comment in result.get("comments", [])):
                found = True
                break
            token = result.get("continuationToken")
            if not token:
                break
        else:
            raise IntegrationError("Too many work-item comments to safely deduplicate a status update.")
        if not found:
            self.http.request(
                "POST", f"{self.base}/workitems/{task_id}/comments",
                service="Azure DevOps", accepted=(200, 201),
                headers=self._headers(), params={"api-version": "7.1-preview.4"},
                json={"text": f"<p><strong>{html.escape(status)}</strong>: {html.escape(message)}</p><p>{marker}</p>"},
            ).close()
        # Comment creation and tag mutation are separate API operations.
        current = self.get(task_id)
        if current.fingerprint(self.settings.request_field, self.settings.policy_revision) != fingerprint:
            return False
        tags = [
            tag.strip() for tag in current.text("System.Tags").split(";")
            if tag.strip() and tag.strip().casefold() != self.settings.ready_tag.casefold()
        ]
        headers = self._headers()
        headers["Content-Type"] = "application/json-patch+json"
        self.http.request(
            "PATCH", f"{self.base}/workitems/{task_id}",
            service="Azure DevOps", headers=headers, params={"api-version": "7.1"},
            json=[
                # Abort rather than overwrite tags changed after the final GET.
                {"op": "test", "path": "/rev", "value": current.rev},
                {"op": "add", "path": "/fields/System.Tags", "value": "; ".join(tags)},
            ],
        ).close()
        return True
