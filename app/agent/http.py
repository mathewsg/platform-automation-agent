"""Provide bounded HTTP access and safe integration-error classification.

Read requests can retry at the transport layer. Writes are reconciled by the
workflow instead, because blindly replaying a successful-but-unacknowledged
GitHub mutation could create duplicate state.
"""

from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .errors import IntegrationError


class Http:
    """Reuse HTTPS connections and expose a common failure contract to clients."""

    def __init__(self) -> None:
        self.session = requests.Session()
        # Restrict automatic replay to GET; business-level retries own all writes.
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=(429, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def request(
        self,
        method: str,
        url: str,
        *,
        service: str,
        accepted: tuple[int, ...] = (200,),
        **kwargs: Any,
    ) -> requests.Response:
        """Return an accepted response or raise a classified IntegrationError.

        Callers explicitly allow meaningful alternatives such as a missing
        branch's 404. Transport errors omit original URLs/exception context,
        which may contain signed download credentials. The caller must consume
        or close successful responses; json_object handles ordinary JSON calls.
        """
        kwargs.setdefault("timeout", (10, 60))
        try:
            response = self.session.request(method, url, **kwargs)
        except requests.RequestException as error:
            raise IntegrationError(
                f"{service} request could not complete ({type(error).__name__}).", retryable=True
            ) from None
        if response.status_code not in accepted:
            status = response.status_code
            rate_limited = response.headers.get("X-RateLimit-Remaining") == "0"
            response.close()
            raise IntegrationError(
                f"{service} returned HTTP {status}. Check its access, configuration, and availability.",
                retryable=status in (408, 409, 412, 429) or status >= 500 or rate_limited,
            )
        return response


def json_object(response: requests.Response, service: str) -> dict[str, Any]:
    """Consume and close an object-shaped JSON response, including on failure.

    Malformed/non-object responses are integration failures, not empty success
    values, allowing the queue workflow to retry an incomplete service response.
    """
    try:
        value = response.json()
    except requests.exceptions.JSONDecodeError as error:
        raise IntegrationError(f"{service} returned invalid JSON.", retryable=True) from error
    finally:
        response.close()
    if not isinstance(value, dict):
        raise IntegrationError(f"{service} returned an unexpected response.", retryable=True)
    return value
