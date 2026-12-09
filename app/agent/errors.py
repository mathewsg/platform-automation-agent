"""Distinguish rejected requests from infrastructure/integration failures.

Agent uses these exception types to decide whether to notify Boards and stop or
let Azure Queue Storage retry. Neither exception represents successful output;
both carry an actionable message for the workflow's failure path.
"""


class RejectedRequest(Exception):
    """Stop processing because the request cannot safely be published.

    The default status is Blocked; missing or ambiguous input commonly uses
    Needs information. Agent reports the message instead of retrying unchanged
    business input or substituting an unapproved module.
    """

    def __init__(self, message: str, status: str = "Blocked") -> None:
        super().__init__(message)
        self.status = status


class IntegrationError(Exception):
    """Describe an external-service or configuration failure.

    retryable distinguishes temporary transport/concurrency failures from
    permanent access/configuration errors. Messages should be safe to place in
    logs and Boards comments, without credentials or raw response payloads.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
