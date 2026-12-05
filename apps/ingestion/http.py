"""Small JSON-over-HTTPS client shared by the ingestion adapters (standard library only).

Network errors, HTTP 429 and 5xx raise :class:`TransientError` (retried by Adapter.run);
anything else raises :class:`FeedError`. Messages never include the URL or headers,
because they can carry an API key.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .base import TransientError

TIMEOUT = 20  # seconds
USER_AGENT = "AFRIMAPESA-ingestion/1.0"


class FeedError(Exception):
    """A non-retryable feed failure (bad key, plan limit, unexpected payload)."""


def get_json(url: str, *, headers: dict[str, str] | None = None) -> Any:
    """GET a JSON document from a fixed https:// feed URL."""
    return _request(url, headers=headers)


def post_json(url: str, body: Any, *, headers: dict[str, str] | None = None) -> Any:
    """POST a JSON body to a fixed https:// API URL and return the JSON response."""
    return _request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )


def _request(url: str, *, data: bytes | None = None, headers: dict[str, str] | None) -> Any:
    request = urllib.request.Request(  # noqa: S310 - feed URLs are constants, not user input
        url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = _error_detail(exc)
        if exc.code == 429 or exc.code >= 500:
            raise TransientError(f"HTTP {exc.code}{detail}") from None
        raise FeedError(f"HTTP {exc.code}{detail}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        reason = getattr(exc, "reason", exc)
        raise TransientError(f"Network error: {reason}") from None
    except json.JSONDecodeError:
        raise FeedError("Response was not JSON") from None


def _error_detail(exc: urllib.error.HTTPError) -> str:
    """The feed's own error message, if it sent one (these never echo the key)."""
    try:
        body = json.load(exc)
    except Exception:  # noqa: BLE001 - best effort only
        return ""
    for field in ("description", "message", "error-type", "error"):
        value = body.get(field) if isinstance(body, dict) else None
        if isinstance(value, str) and value:
            return f": {value[:200]}"
        if isinstance(value, dict) and value.get("message"):
            return f": {str(value['message'])[:200]}"
    return ""
