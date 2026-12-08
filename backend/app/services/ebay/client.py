"""Call-metered, retrying HTTP client for the eBay Sell & Commerce APIs.

Design points the plan depends on:

* **Synchronous** ``httpx.Client``. Publish runs execute in a background thread and the cache
  syncs run inside a normal route, so a sync client is the one shape that fits both.
* **The meter lives here** (PLAN.md §4: "Every eBay call is metered in ``ebay/client.py``").
  Each attempt — retries included — is recorded on the shared
  :class:`~app.services.ebay.metering.CallTracker`, which is what
  ``publish_runs.actual_ebay_calls`` is written from.
* **Retries only on 429/5xx**, with exponential backoff and ``Retry-After`` honoured: a 400
  from a bulk endpoint is a payload problem and must surface immediately so the per-item
  error can be recorded.
* **Headers are centralised**: bearer token from the auth manager plus the marketplace and
  ``Content-Language`` headers eBay rejects a mismatch on.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.ebay.auth import EbayAuthManager
from app.services.ebay.errors import EbayApiError
from app.services.ebay.metering import CallTracker

logger = get_logger("ebay.client")

#: Status codes worth another attempt (rate limiting plus transient upstream failures).
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

#: Never sleep longer than this, even if eBay asks for it (a hung job is worse than a failure).
MAX_BACKOFF_SECONDS = 30.0


class EbayClient:
    """Thin wrapper around ``httpx.Client`` with auth, retries and call metering."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        http_client: httpx.Client | None = None,
        auth: EbayAuthManager | None = None,
        tracker: CallTracker | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http = http_client or httpx.Client(
            timeout=self._settings.ebay_request_timeout_seconds, follow_redirects=True
        )
        self._owns_http = http_client is None

        if auth is not None and tracker is not None:
            # A caller-supplied tracker always wins: it is the run's ledger.
            auth.tracker = tracker
        self.tracker = tracker or (auth.tracker if auth is not None else CallTracker())
        self._auth = auth or EbayAuthManager(
            self._settings, http_client=self._http, tracker=self.tracker
        )

    # -- state ----------------------------------------------------------- #
    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def auth(self) -> EbayAuthManager:
        return self._auth

    @property
    def base_url(self) -> str:
        return self._settings.ebay_api_base_url

    @property
    def marketplace_id(self) -> str:
        return self._settings.ebay_marketplace_id

    def close(self) -> None:
        """Release the underlying connection pool when this client owns it."""
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> EbayClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- requests -------------------------------------------------------- #
    def request_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Bearer + marketplace headers, with ``extra`` layered on top."""
        headers = {
            "Authorization": f"Bearer {self._auth.token()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Content-Language": self._settings.ebay_content_language,
            "X-EBAY-C-MARKETPLACE-ID": self._settings.ebay_marketplace_id,
        }
        if extra:
            headers.update(extra)
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Perform one metered request, retrying 429/5xx with exponential backoff."""
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        endpoint = _endpoint_key(path)
        attempts = max(1, int(self._settings.ebay_max_retries) + 1)
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            # Headers are built first: an auth/credential failure must not be metered as a
            # call, because no request is attempted.
            headers = self.request_headers(extra_headers)
            self.tracker.record(endpoint)
            try:
                response = self._http.request(
                    method,
                    url,
                    json=json_body,
                    params=params,
                    headers=headers,
                    timeout=self._settings.ebay_request_timeout_seconds,
                )
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                self._backoff(attempt, endpoint, retry_after=None)
                continue

            if response.status_code < 400:
                return response

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < attempts:
                self._backoff(attempt, endpoint, retry_after=_retry_after_seconds(response))
                continue

            if response.status_code == 401:
                # The token was rejected mid-run: drop it so the next call re-exchanges.
                self._auth.invalidate()
            raise EbayApiError(
                f"eBay {method} {endpoint} failed with HTTP {response.status_code}.",
                endpoint=endpoint,
                http_status=response.status_code,
                errors=_error_list(response),
            )

        raise EbayApiError(
            f"eBay {method} {endpoint} failed after {attempts} attempt(s): {last_error}",
            endpoint=endpoint,
            http_status=None,
            errors=[],
        )

    def get(self, path: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
        """``GET`` with the standard headers (read-only cache syncs)."""
        return self.request("GET", path, params=params)

    def post(self, path: str, body: Any | None = None) -> httpx.Response:
        """``POST`` a JSON body (bulk endpoints, aspect lookups)."""
        return self.request("POST", path, json_body=body)

    def get_json(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """``GET`` and decode JSON (``{}`` for an empty body)."""
        return decode_json(self.get(path, params=params))

    def post_json(self, path: str, body: Any | None = None) -> dict[str, Any]:
        """``POST`` and decode JSON (``{}`` for an empty body)."""
        return decode_json(self.post(path, body))

    # -- internals ------------------------------------------------------- #
    def _backoff(self, attempt: int, endpoint: str, *, retry_after: float | None) -> None:
        """Sleep before the next attempt: ``max(Retry-After, base * 2**(attempt-1))``."""
        base = max(float(self._settings.ebay_retry_backoff_seconds), 0.0)
        delay = min(base * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)
        if retry_after is not None:
            delay = max(delay, min(retry_after, MAX_BACKOFF_SECONDS))
        logger.warning(
            "eBay %s rate-limited/failed (attempt %s); retrying in %.1fs",
            endpoint,
            attempt,
            delay,
        )
        if delay > 0:
            time.sleep(delay)


def _endpoint_key(path: str) -> str:
    """Stable name for the meter: the path without query string or leading slash."""
    return path.split("?", 1)[0].lstrip("/") or path


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """``Retry-After`` in seconds, when eBay sends a numeric one."""
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return None


def decode_json(response: httpx.Response) -> dict[str, Any]:
    """Decode a JSON object body; empty/non-object bodies become ``{}``."""
    if not response.content:
        return {}
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _error_list(response: httpx.Response) -> list[dict[str, Any]]:
    """Pull eBay's ``errors[]`` array out of an error body for verbatim storage."""
    errors = decode_json(response).get("errors")
    if isinstance(errors, list):
        return [error for error in errors if isinstance(error, dict)]
    return []


__all__ = [
    "MAX_BACKOFF_SECONDS",
    "RETRYABLE_STATUS_CODES",
    "EbayClient",
    "decode_json",
]
