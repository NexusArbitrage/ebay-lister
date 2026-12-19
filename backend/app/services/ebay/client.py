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
* **eBay's own reason is carried up**, never just the status code: a non-2xx answer is turned
  into an :class:`~app.services.ebay.errors.EbayApiError` whose message names the ``errorId``,
  ``message``, ``longMessage`` and the offending ``parameters`` (or quotes the body when eBay
  sent no ``errors[]`` at all) — that is what makes a "HTTP 400" from ``bulk_create_offer``
  actionable instead of a guessing game.
* **Headers are centralised**: bearer token from the auth manager plus the marketplace and
  ``Content-Language`` headers eBay rejects a mismatch on.
* **The transport is IPv4-pinned** (see :mod:`app.services.ebay.transport`): macOS otherwise
  stalls for the full socket timeout on eBay's IPv6 records. Tests bypass it by injecting their
  own ``httpx.Client``.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.ebay.auth import EbayAuthManager
from app.services.ebay.errors import EbayApiError
from app.services.ebay.metering import CallTracker
from app.services.ebay.transport import build_http_client

logger = get_logger("ebay.client")

#: Status codes worth another attempt (rate limiting plus transient upstream failures).
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

#: Never sleep longer than this, even if eBay asks for it (a hung job is worse than a failure).
MAX_BACKOFF_SECONDS = 30.0

#: eBay can return a dozen ``errors[]`` entries; the message shows this many and counts the rest.
MAX_ERRORS_IN_MESSAGE = 3

#: How much of an undescribed error body is quoted back in the message.
MAX_BODY_EXCERPT_CHARS = 400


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
        self._http = http_client or build_http_client(
            timeout_seconds=self._settings.ebay_request_timeout_seconds,
            follow_redirects=True,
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
    def finances_base_url(self) -> str:
        """Root of the Sell Finances API (``apiz.*`` — a different host from ``base_url``)."""
        return self._settings.ebay_finances_api_base_url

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
        base: str | None = None,
    ) -> httpx.Response:
        """Perform one metered request, retrying 429/5xx with exponential backoff.

        ``base`` overrides :attr:`base_url` for the one API family that lives on another host
        (Sell Finances is served from ``apiz``); the meter key is host-independent either way.
        """
        root = base or self.base_url
        url = path if path.startswith("http") else f"{root}{path}"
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
            payload = decode_json(response)
            errors = errors_from_payload(payload)
            raise EbayApiError(
                describe_api_failure(method, endpoint, response, errors),
                endpoint=endpoint,
                http_status=response.status_code,
                errors=errors,
                details=None if errors else _body_details(response),
                payload=payload,
            )

        raise EbayApiError(
            f"eBay {method} {endpoint} failed after {attempts} attempt(s): {last_error}",
            endpoint=endpoint,
            http_status=None,
            errors=[],
        )

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        base: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """``GET`` with the standard headers (read-only cache syncs).

        ``extra_headers`` is how a caller layers per-request headers on top — the Sell Finances
        API uses it for the RFC 9421 signature (see :mod:`app.services.ebay.signing`).
        """
        return self.request("GET", path, params=params, base=base, extra_headers=extra_headers)

    def post(self, path: str, body: Any | None = None) -> httpx.Response:
        """``POST`` a JSON body (bulk endpoints, aspect lookups)."""
        return self.request("POST", path, json_body=body)

    def put(self, path: str, body: Any | None = None) -> httpx.Response:
        """``PUT`` a JSON body (replacing an offer a previous run already created)."""
        return self.request("PUT", path, json_body=body)

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        base: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """``GET`` and decode JSON (``{}`` for an empty body / a ``204``)."""
        return decode_json(
            self.get(path, params=params, base=base, extra_headers=extra_headers)
        )

    def post_json(self, path: str, body: Any | None = None) -> dict[str, Any]:
        """``POST`` and decode JSON (``{}`` for an empty body)."""
        return decode_json(self.post(path, body))

    def put_json(self, path: str, body: Any | None = None) -> dict[str, Any]:
        """``PUT`` and decode JSON (``{}`` for the ``204`` eBay answers an update with)."""
        return decode_json(self.put(path, body))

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
    """Stable name for the meter: the path without scheme/host, query string or leading slash.

    A full URL and a bare path meter under the same key (``sell/finances/v1/payout``), so the
    ``apiz`` host never splits one endpoint's count in two.
    """
    candidate = urlparse(path).path if "://" in path else path.split("?", 1)[0]
    return candidate.strip("/") or path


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


def errors_from_payload(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every ``errors[]`` entry in an error body — top level **or** inside ``responses[]``.

    The bulk endpoints answer a rejected batch with ``400`` and the *per-item* envelope
    (``{"responses": [{"statusCode": 400, "sku": …, "errors": [...]}]}``) rather than a
    top-level ``errors[]``. Reading only the top level is what turned a precise
    "errorId 25016 — invalid currency (paramPath=USD)" into a useless "failed with HTTP 400".
    """
    errors: list[dict[str, Any]] = []
    top_level = payload.get("errors")
    if isinstance(top_level, dict):
        # Some gateways answer with a single error object instead of a one-element array.
        errors.append(top_level)
    elif isinstance(top_level, list):
        errors.extend(error for error in top_level if isinstance(error, dict))

    entries = payload.get("responses")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            nested = entry.get("errors")
            if isinstance(nested, list):
                errors.extend(error for error in nested if isinstance(error, dict))
    return errors


def describe_api_failure(
    method: str,
    endpoint: str,
    response: httpx.Response,
    errors: Sequence[Mapping[str, Any]],
) -> str:
    """The error message: HTTP status **plus eBay's own reason**, never just the status.

    ``bulk_create_offer`` failing with a bare "HTTP 400" is unusable — eBay tells you exactly
    which field it rejected in ``errors[]`` (``errorId``, ``message``, ``longMessage`` and the
    offending ``parameters``), so every one of those is folded into the message. When the body
    carries no ``errors[]`` at all (a gateway page, a truncated body), its text is quoted
    instead of being thrown away.
    """
    base = f"eBay {method} {endpoint} failed with HTTP {response.status_code}"
    summary = format_ebay_errors(errors) or body_excerpt(response)
    return f"{base}: {summary}" if summary else f"{base}."


def format_ebay_errors(errors: Sequence[Mapping[str, Any]]) -> str:
    """``errors[]`` → ``"25002: Invalid condition — The item condition … [categoryId=15687]"``."""
    described = [text for text in (_describe_error(error) for error in errors) if text]
    if not described:
        return ""
    shown = described[:MAX_ERRORS_IN_MESSAGE]
    remaining = len(described) - len(shown)
    suffix = f" (+{remaining} more)" if remaining > 0 else ""
    return "; ".join(shown) + suffix


def _describe_error(error: Mapping[str, Any]) -> str:
    """One ``errorId``/``message``/``longMessage``/``parameters`` quad as a single line."""
    label = str(error.get("errorId") or error.get("code") or "").strip()
    message = str(error.get("message") or "").strip()
    long_message = str(error.get("longMessage") or "").strip()
    if long_message and long_message != message:
        text = f"{message} — {long_message}" if message else long_message
    else:
        text = message or long_message
    summary = f"{label}: {text}" if label and text else (label or text)
    parameters = _describe_parameters(error.get("parameters"))
    return f"{summary} [{parameters}]" if summary and parameters else summary


def _describe_parameters(raw: Any) -> str:
    """``[{"name": "categoryId", "value": "15687"}]`` → ``"categoryId=15687"``."""
    if not isinstance(raw, list | tuple):
        return ""
    pairs: list[str] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        value = str(entry.get("value") or "").strip()
        if name and value:
            pairs.append(f"{name}={value}")
        elif name:
            pairs.append(name)
    return ", ".join(pairs)


def body_excerpt(response: httpx.Response) -> str:
    """The first :data:`MAX_BODY_EXCERPT_CHARS` of a body, whitespace collapsed."""
    try:
        text = response.text
    except Exception:  # noqa: BLE001 - a body that cannot be decoded must not mask the error
        return ""
    collapsed = " ".join(text.split())
    if len(collapsed) <= MAX_BODY_EXCERPT_CHARS:
        return collapsed
    return f"{collapsed[:MAX_BODY_EXCERPT_CHARS]}…"


def _body_details(response: httpx.Response) -> dict[str, Any] | None:
    """``{"body": …}`` for an error body eBay did not describe with ``errors[]``."""
    excerpt = body_excerpt(response)
    return {"body": excerpt} if excerpt else None


__all__ = [
    "MAX_BACKOFF_SECONDS",
    "MAX_BODY_EXCERPT_CHARS",
    "MAX_ERRORS_IN_MESSAGE",
    "RETRYABLE_STATUS_CODES",
    "EbayClient",
    "body_excerpt",
    "decode_json",
    "describe_api_failure",
    "errors_from_payload",
    "format_ebay_errors",
]
