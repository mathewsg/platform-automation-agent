"""Connect Azure Functions triggers to the agent's application services.

This is the deployment entry point and composition root, not the implementation
of the workflow. The timer discovers requests, the work queue processes them,
and the poison queue reports exhausted retries. Clients are created lazily so
the Functions host can discover triggers without contacting external services.
"""

from functools import lru_cache

import azure.functions as func
from azure.identity import ManagedIdentityCredential

from agent.boards import Boards
from agent.config import Settings
from agent.github import GitHub, Publisher
from agent.http import Http
from agent.models import QueueMessage
from agent.planner import Planner
from agent.service import Agent
from agent.storage import Storage

app = func.FunctionApp()


@lru_cache(maxsize=1)
def runtime() -> Agent:
    """Build and reuse one dependency graph per Python worker process.

    Terraform supplies environment settings and resolved Key Vault references.
    Azure services share the managed identity; Boards uses a separate DevOps PAT.
    GitHub clients share one PAT but keep separate read/write guards. This cache
    holds clients only; durable progress and duplicate prevention live in Storage.
    """
    settings = Settings.from_environment()
    credential = ManagedIdentityCredential(client_id=settings.client_id)
    http = Http()
    return Agent(
        settings=settings,
        boards=Boards(http, settings),
        storage=Storage(settings, credential),
        catalog_github=GitHub(http, settings.github_token, write=False),
        planner=Planner(http, credential, settings),
        publisher=Publisher(
            GitHub(http, settings.github_token, write=True), settings.allowed_repositories
        ),
    )


@app.function_name(name="PollBoards")
@app.timer_trigger(schedule="%POLL_SCHEDULE%", arg_name="timer", use_monitor=True)
def poll_boards(timer: func.TimerRequest) -> None:
    """Discover ready tasks on the configured schedule and enqueue their IDs.

    No model call or repository publication happens in this timer invocation.
    The host supplies the timer argument and manages schedule monitoring.
    """
    runtime().poll()


@app.function_name(name="GenerateTerraform")
@app.queue_trigger(arg_name="message", queue_name="%WORK_QUEUE_NAME%", connection="AgentStorage")
def generate_terraform(message: func.QueueMessage) -> None:
    """Process one fingerprinted request from the base64-decoded queue body.

    Exceptions intentionally reach the Functions host when processing should
    retry. Business rejections and permanent failures are handled by Agent.
    """
    runtime().process(QueueMessage.model_validate_json(message.get_body()))


@app.function_name(name="ReportFailedRequest")
@app.queue_trigger(arg_name="message", queue_name="%WORK_QUEUE_NAME%-poison", connection="AgentStorage")
def report_failed_request(message: func.QueueMessage) -> None:
    """Report a request that exhausted the work queue's delivery attempts.

    Agent reacquires processing ownership before reporting failure, preventing
    a stale poison message from changing newer or completed work.
    """
    runtime().poison(QueueMessage.model_validate_json(message.get_body()))
