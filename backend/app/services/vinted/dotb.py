"""Dotb Public REST API v1 client — the only module that talks HTTP to ``dotb.io``.

Design points the plan depends on:

* **Synchronous** ``httpx.Client``: the sync runs inside a normal route *and* inside the
  optional background worker thread, so a sync client is the one shape that fits both.
* **Every request is counted** (:attr:`DotbVintedClient.calls`), retries included, so a sync
  can report the exact number of Dotb calls it spent. A blank token is refused *before* the
  meter and before any socket: a misconfiguration is not a call.
* **Retries only on 429/5xx** (and dropped connections), with exponential backoff and
  ``Retry-After`` honoured — a 400/422 is a request problem and surfaces immediately.
* **Dotb's own reason is carried up**: a non-2xx answer becomes a typed error
  (:class:`VintedAuthError`, :class:`VintedScopeMissingError` or :class:`VintedApiError`
  with Dotb's ``error.message``).
* **Read-only in Phase 1A**: the ten write methods raise
  :class:`VintedWriteDisabledError` before the transport is touched (the "before any socket"
  test proves it with a transport that fails on use).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, NoReturn
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.vinted.base import ORDERS_INCLUDE, DotbPage
from app.services.vinted.errors import (
    VintedApiError,
    VintedAuthError,
    VintedNotConfiguredError,
    VintedScopeMissingError,
    VintedWriteDisabledError,
)
from app.services.vinted.transport import build_http_client

logger = get_logger("vinted.dotb")

#: Status codes worth another attempt (rate limiting plus transient upstream failures).
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

#: Never sleep longer than this, even if Dotb asks for it.
MAX_BACKOFF_SECONDS = 30.0

#: Retries *after* the first attempt on 429/5xx / a dropped connection.
DEFAULT_MAX_RETRIES = 2

#: Base delay for the exponential backoff; tests pass ``0`` so nothing sleeps.
DEFAULT_RETRY_BACKOFF_SECONDS = 1.0

#: How much of an undescribed error body is quoted back in the message.
MAX_BODY_EXCERPT_CHARS = 400


def _dotb_error_message(response: httpx.Response) -> str | None:
    """Dotb's own error text: ``error.message`` (then ``error.type`` / plain fields)."""
    try:
        payload: Any = response.json()
    except ValueError:
        text = response.text.strip()
        return text[:MAX_BODY_EXCERPT_CHARS] or None
    if not isinstance(payload, Mapping):
        return None
    error = payload.get("error")
    if isinstance(error, Mapping):
        message = error.get("message")
        if message:
            return str(message)
        kind = error.get("type")
        if kind:
            return str(kind)
    for key in ("message", "detail"):
        value = payload.get(key)
        if value:
            return str(value)
    return None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        return None


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Drop ``None`` and blank values so Dotb never sees ``?cursor=``."""
    if not params:
        return None
    cleaned = {
        key: value
        for key, value in params.items()
        if value is not None and not (isinstance(value, str) and not value.strip())
    }
    return cleaned or None


def _decode(response: httpx.Response) -> dict[str, Any]:
    if not response.content:
        return {}
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _page(payload: dict[str, Any]) -> DotbPage:
    rows = payload.get("data")
    data = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    cursor = payload.get("next_cursor")
    return DotbPage(
        data=data,
        has_more=bool(payload.get("has_more")),
        next_cursor=str(cursor) if cursor else None,
    )


class DotbVintedClient:
    """Sync HTTP client for the Dotb Public REST API v1 (read-only in Phase 1A)."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    ) -> None:
        self._settings = settings
        self._http = http_client or build_http_client(
            timeout_seconds=float(settings.vinted_request_timeout_seconds)
        )
        self._owns_http = http_client is None
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff = max(0.0, float(retry_backoff_seconds))
        self._calls = 0
        self._by_endpoint: dict[str, int] = {}

    # -- state ----------------------------------------------------------- #
    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def calls(self) -> int:
        """Outbound HTTP requests made through this client (retries included)."""
        return self._calls

    @property
    def calls_by_endpoint(self) -> dict[str, int]:
        """Copy of the per-endpoint call tally."""
        return dict(self._by_endpoint)

    def reset_calls(self) -> None:
        """Zero the call ledger (a sync takes a delta instead, but a test may want this)."""
        self._calls = 0
        self._by_endpoint.clear()

    def close(self) -> None:
        """Release the connection pool when this client owns it."""
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> DotbVintedClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- requests -------------------------------------------------------- #
    def _headers(self) -> dict[str, str]:
        token = self._settings.dotb_api_token.strip()
        if not token:
            raise VintedNotConfiguredError()
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _record(self, path: str) -> None:
        self._calls += 1
        self._by_endpoint[path] = self._by_endpoint.get(path, 0) + 1

    def _backoff(self, attempt: int, path: str, *, retry_after: float | None) -> None:
        base = self._retry_backoff
        delay = min(base * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)
        if retry_after is not None:
            delay = max(delay, min(retry_after, MAX_BACKOFF_SECONDS))
        logger.warning(
            "Dotb %s rate-limited/failed (attempt %s); retrying in %.1fs", path, attempt, delay
        )
        if delay > 0:
            time.sleep(delay)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any | None = None,
    ) -> dict[str, Any]:
        """One metered request, retrying 429/5xx with exponential backoff."""
        # Headers first: a blank token must fail before it is counted or sent.
        headers = self._headers()
        url = f"{self._settings.dotb_base_url}{path}"
        attempts = self._max_retries + 1
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            self._record(path)
            try:
                response = self._http.request(
                    method,
                    url,
                    params=_clean_params(params),
                    json=json_body,
                    headers=headers,
                    timeout=float(self._settings.vinted_request_timeout_seconds),
                )
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                self._backoff(attempt, path, retry_after=None)
                continue

            if response.status_code < 400:
                return _decode(response)

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < attempts:
                self._backoff(attempt, path, retry_after=_retry_after_seconds(response))
                continue

            dotb_message = _dotb_error_message(response)
            details: dict[str, Any] = {
                "endpoint": path,
                "http_status": response.status_code,
                "method": method,
            }
            if dotb_message:
                details["dotb_message"] = dotb_message
            suffix = f" Dotb said: {dotb_message}" if dotb_message else ""
            if response.status_code == 401:
                raise VintedAuthError(
                    f"Dotb refused the API token (HTTP 401).{suffix}", details=details
                )
            if response.status_code == 403:
                raise VintedScopeMissingError(
                    f"Dotb refused {method} {path} (HTTP 403): the token lacks a required "
                    f"scope.{suffix}",
                    details=details,
                )
            raise VintedApiError(
                f"Dotb refused {method} {path} (HTTP {response.status_code}).",
                endpoint=path,
                http_status=response.status_code,
                dotb_message=dotb_message,
                details=details,
            )

        raise VintedApiError(
            f"Could not reach Dotb for {method} {path}: {last_error}",
            endpoint=path,
        )


    # -- reads ----------------------------------------------------------- #
    def list_accounts(self) -> list[dict[str, Any]]:
        """``GET /accounts`` — the Vinted accounts connected to the token."""
        payload = self._request("GET", "/accounts")
        rows = payload.get("data")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def list_orders(
        self,
        *,
        status: str | None = None,
        account_id: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
        sort: str | None = None,
        include: str = ORDERS_INCLUDE,
    ) -> DotbPage:
        """``GET /orders`` — one keyset-paginated page of Dotb's synced orders."""
        payload = self._request(
            "GET",
            "/orders",
            params={
                "status": status,
                "account_id": account_id,
                "from": from_date,
                "to": to_date,
                "limit": limit,
                "cursor": cursor,
                "sort": sort,
                "include": include,
            },
        )
        return _page(payload)

    def get_order(self, order_id: str, *, include: str = ORDERS_INCLUDE) -> dict[str, Any]:
        """``GET /orders/{id}`` — one order with its optional blocks expanded."""
        return self._request(
            "GET",
            f"/orders/{quote(order_id, safe='')}",
            params={"include": include},
        )

    def list_events(
        self,
        *,
        types: str | None = None,
        since: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> DotbPage:
        """``GET /events`` — one page of events, oldest first."""
        payload = self._request(
            "GET",
            "/events",
            params={"type": types, "since": since, "limit": limit, "cursor": cursor},
        )
        return _page(payload)

    # -- writes (all refused in Phase 1A) ------------------------------- #
    def _refuse_write(self, method: str, endpoint: str) -> NoReturn:
        """Refuse a write *before* the transport is touched — the Phase 1A contract."""
        raise VintedWriteDisabledError(
            method,
            details={
                "endpoint": endpoint,
                "write_enabled": bool(self._settings.vinted_write_enabled),
                "direct_publish_enabled": bool(self._settings.vinted_direct_publish_enabled),
                "phase": "1A",
            },
        )

    def create_item(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._refuse_write("create_item", "POST /items")

    def update_item(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._refuse_write("update_item", f"PATCH /items/{item_id}")

    def delete_item(self, item_id: str) -> dict[str, Any]:
        self._refuse_write("delete_item", f"DELETE /items/{item_id}")

    def schedule_publish(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._refuse_write("schedule_publish", f"POST /items/{item_id}/schedule")

    def cancel_scheduled_publish(self, item_id: str) -> dict[str, Any]:
        self._refuse_write("cancel_scheduled_publish", f"DELETE /items/{item_id}/schedule")

    def schedule_bulk_publish(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._refuse_write("schedule_bulk_publish", "POST /items/schedule")

    def pack_order(self, order_id: str) -> dict[str, Any]:
        self._refuse_write("pack_order", f"POST /orders/{order_id}/pack")

    def unpack_order(self, order_id: str) -> dict[str, Any]:
        self._refuse_write("unpack_order", f"POST /orders/{order_id}/unpack")

    def order_shipping_label(self, order_id: str) -> dict[str, Any]:
        self._refuse_write("order_shipping_label", f"POST /orders/{order_id}/shipping-label")

    def set_order_note(self, order_id: str, note: str) -> dict[str, Any]:
        self._refuse_write("set_order_note", f"PATCH /orders/{order_id}/note")


__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_BACKOFF_SECONDS",
    "MAX_BACKOFF_SECONDS",
    "RETRYABLE_STATUS_CODES",
    "DotbVintedClient",
]
