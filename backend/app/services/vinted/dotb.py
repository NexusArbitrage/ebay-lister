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
* **Two write gates, one per blast radius.** ``VINTED_WRITE_ENABLED`` opens the **Dotb
  pending-item** writes — ``POST /items``, ``PATCH /items/{id}``, ``DELETE /items/{id}`` and
  the multipart ``POST /items/{id}/photos`` — because a pending item has no Vinted footprint
  at all. ``VINTED_DIRECT_PUBLISH_ENABLED`` opens anything that acts on Vinted itself:
  ``schedule_publish`` (``POST /items/{id}/schedule``), ``cancel_scheduled_publish``
  (``DELETE /items/{id}/schedule``) and ``schedule_bulk_publish`` (``POST /items/schedule``),
  including a Vinted draft scheduled with ``publish: false``. A closed gate refuses *before*
  the transport is touched, and the four order writes nothing ships yet (``pack_order``,
  ``unpack_order``, ``order_shipping_label``, ``set_order_note``) refuse even when both gates
  are open.
* **Photo uploads are retried on 409** (a photo-slot race: two uploads for one item) — the
  doc says "retry the upload", so that is what this client does.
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
    VintedSubscriptionRequiredError,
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
        files: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """One metered request, retrying 429/5xx with exponential backoff.

        ``files`` / ``data`` turn the request into ``multipart/form-data`` (the photo upload):
        the ``Content-Type`` header is left to ``httpx`` because only it knows the boundary.
        """
        # Headers first: a blank token must fail before it is counted or sent.
        headers = self._headers()
        url = f"{self._settings.dotb_base_url}{path}"
        attempts = self._max_retries + 1
        last_error: Exception | None = None
        timeout = float(
            timeout_seconds
            if timeout_seconds is not None
            else self._settings.vinted_request_timeout_seconds
        )
        body: dict[str, Any] = {}
        if json_body is not None:
            body["json"] = json_body
        if files is not None:
            body["files"] = files
        if data is not None:
            body["data"] = data

        for attempt in range(1, attempts + 1):
            self._record(path)
            try:
                response = self._http.request(
                    method,
                    url,
                    params=_clean_params(params),
                    headers=headers,
                    timeout=timeout,
                    **body,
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
            if response.status_code == 402:
                # Not a gateway fault: the Dotb plan does not include the Public API.
                raise VintedSubscriptionRequiredError(
                    f"Dotb refused {method} {path} (HTTP 402): the account has no Boutique AI "
                    f"or Warehouse subscription.{suffix}",
                    details=details,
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

    # -- reads (Stage 2A: Dotb items and their taxonomy) ------------------ #
    def get_item(self, item_id: str) -> dict[str, Any]:
        """``GET /items/{id}`` — one Dotb item (pending or imported)."""
        return self._request("GET", f"/items/{quote(item_id, safe='')}")

    def list_items(
        self,
        *,
        status: str | None = None,
        account_id: str | None = None,
        limit: int = 25,
        cursor: str | None = None,
    ) -> DotbPage:
        """``GET /items`` — one page of Dotb items.

        This is Dotb's stock, **not** the Vinted wardrobe: an item here exists only because
        Dotb saved it. The wardrobe is ``GET /accounts/{id}/live-items`` (Stage 2B).
        """
        payload = self._request(
            "GET",
            "/items",
            params={
                "status": status,
                "account_id": account_id,
                "limit": limit,
                "cursor": cursor,
            },
        )
        return _page(payload)

    def _data_rows(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """The ``data`` array of a list-shaped read (``/catalogs``, ``/brands``, ``/colors``)."""
        payload = self._request("GET", path, params=params)
        rows = payload.get("data")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def list_catalogs(
        self, *, country: str | None = None, depth: int | None = None
    ) -> list[dict[str, Any]]:
        """``GET /catalogs`` — the Vinted catalog tree (``id``, ``title``, ``parent_id``…)."""
        return self._data_rows("/catalogs", {"country": country, "depth": depth})

    def get_catalog_options(
        self, catalog_id: int, *, country: str | None = None
    ) -> dict[str, Any]:
        """``GET /catalogs/{catalog_id}/options`` — the listing form's whole vocabulary."""
        return self._request(
            "GET", f"/catalogs/{int(catalog_id)}/options", params={"country": country}
        )

    def search_brands(self, q: str, *, limit: int = 25) -> list[dict[str, Any]]:
        """``GET /brands?q=`` — brand search (``q`` is required, so a blank one is not sent)."""
        query = q.strip()
        if not query:
            return []
        return self._data_rows("/brands", {"q": query, "limit": limit})

    def list_colors(self, *, country: str | None = None) -> list[dict[str, Any]]:
        """``GET /colors`` — every Vinted color (``id``, ``title``, ``hex``, ``code``)."""
        return self._data_rows("/colors", {"country": country})

    # -- the write gates ------------------------------------------------- #
    def _refuse_write(
        self, method: str, endpoint: str, *, gate: str = "write", details: dict[str, Any]
    ) -> NoReturn:
        """Refuse a write *before* the transport is touched."""
        raise VintedWriteDisabledError(
            method,
            details={"gate": gate, **details},
        )

    def _require_write(self, gate: str, method: str, endpoint: str) -> None:
        """Allow a write only when its gate is open.

        ``gate`` is ``"write"`` — ``VINTED_WRITE_ENABLED``: Dotb pending items, which have no
        Vinted footprint at all (no extension, no channel, no connectivity check) — or
        ``"publish"`` — ``VINTED_DIRECT_PUBLISH_ENABLED`` too: anything that acts on Vinted
        itself. A closed gate refuses before a socket is opened.
        """
        write_enabled = bool(self._settings.vinted_write_enabled)
        direct_enabled = bool(self._settings.vinted_direct_publish_enabled)
        gate_open = write_enabled if gate == "write" else (write_enabled and direct_enabled)
        if gate_open:
            return
        self._refuse_write(
            method,
            endpoint,
            gate=gate,
            details={
                "endpoint": endpoint,
                "write_enabled": write_enabled,
                "direct_publish_enabled": direct_enabled,
            },
        )

    # -- writes: Dotb pending items (VINTED_WRITE_ENABLED) -------------- #
    def create_item(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items`` — create a **pending** Dotb item (no Vinted footprint)."""
        self._require_write("write", "create_item", "POST /items")
        return self._request("POST", "/items", json_body=dict(payload))

    def update_item(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``PATCH /items/{id}`` — merge into a pending item (404 once imported to Vinted)."""
        self._require_write("write", "update_item", f"PATCH /items/{item_id}")
        return self._request(
            "PATCH", f"/items/{quote(item_id, safe='')}", json_body=dict(payload)
        )

    def delete_item(self, item_id: str) -> dict[str, Any]:
        """``DELETE /items/{id}`` — delete a pending item and its photos (404 once imported)."""
        self._require_write("write", "delete_item", f"DELETE /items/{item_id}")
        return self._request("DELETE", f"/items/{quote(item_id, safe='')}")

    def upload_item_photo(
        self,
        item_id: str,
        *,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        """``POST /items/{id}/photos`` — append one photo (multipart field ``file``).

        Dotb answers 201 with the updated item, and **409** when two uploads race for the same
        photo slot; the documented answer is "retry the upload", so a 409 is retried here (the
        upload appends, it never replaces) before the failure is surfaced.
        """
        endpoint = f"/items/{quote(item_id, safe='')}/photos"
        self._require_write("write", "upload_item_photo", f"POST /items/{item_id}/photos")
        attempts = self._max_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                return self._request(
                    "POST",
                    endpoint,
                    files={"file": (filename, content, content_type)},
                    timeout_seconds=float(self._settings.vinted_upload_timeout_seconds),
                )
            except VintedApiError as exc:
                if exc.http_status != 409 or attempt >= attempts:
                    raise
                logger.warning(
                    "Dotb photo slot conflict for item %s (attempt %s); retrying",
                    item_id,
                    attempt,
                )
                if self._retry_backoff > 0:
                    time.sleep(min(self._retry_backoff, MAX_BACKOFF_SECONDS))
        raise VintedApiError(
            f"Could not upload a photo to Dotb item {item_id} after {attempts} attempt(s).",
            endpoint=endpoint,
        )

    # -- writes that act on Vinted (VINTED_DIRECT_PUBLISH_ENABLED too) ----- #
    def schedule_publish(self, item_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items/{id}/schedule`` — queue one item's publish (or a Vinted draft).

        ``payload`` is ``{"scheduled_at": "<ISO 8601 with offset>", "publish": bool}`` — the
        moment is ours to choose (Dotb does no pacing), and ``publish: false`` only creates the
        Vinted draft. Both outcomes are visible on Vinted, hence the ``publish`` gate.
        """
        self._require_write("publish", "schedule_publish", f"POST /items/{item_id}/schedule")
        return self._request(
            "POST",
            f"/items/{quote(item_id, safe='')}/schedule",
            json_body=dict(payload),
        )

    def cancel_scheduled_publish(self, item_id: str) -> dict[str, Any]:
        """``DELETE /items/{id}/schedule`` — take a queued publish (or draft) back off the queue."""
        self._require_write(
            "publish", "cancel_scheduled_publish", f"DELETE /items/{item_id}/schedule"
        )
        return self._request("DELETE", f"/items/{quote(item_id, safe='')}/schedule")

    def schedule_bulk_publish(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /items/schedule`` — one call for many items, each with its own ``scheduled_at``.

        Dotb does **no** spacing of its own here, so the ``scheduled_at`` values come from
        :func:`app.services.vinted.pacing.plan_publish_slots`. One call, whatever the batch size.
        """
        self._require_write("publish", "schedule_bulk_publish", "POST /items/schedule")
        return self._request("POST", "/items/schedule", json_body=dict(payload))

    # -- writes that still refuse even with both gates open (order actions) -- #
    def pack_order(self, order_id: str) -> dict[str, Any]:
        self._refuse_unimplemented("pack_order", f"POST /orders/{order_id}/pack")

    def unpack_order(self, order_id: str) -> dict[str, Any]:
        self._refuse_unimplemented("unpack_order", f"POST /orders/{order_id}/unpack")

    def order_shipping_label(self, order_id: str) -> dict[str, Any]:
        self._refuse_unimplemented(
            "order_shipping_label", f"POST /orders/{order_id}/shipping-label"
        )

    def set_order_note(self, order_id: str, note: str) -> dict[str, Any]:
        self._refuse_unimplemented("set_order_note", f"PATCH /orders/{order_id}/note")

    def _refuse_unimplemented(self, method: str, endpoint: str) -> NoReturn:
        """Refuse an order write nothing ships yet — even with both gates open."""
        self._refuse_write(
            method,
            endpoint,
            gate="unimplemented",
            details={
                "endpoint": endpoint,
                "write_enabled": bool(self._settings.vinted_write_enabled),
                "direct_publish_enabled": bool(self._settings.vinted_direct_publish_enabled),
                "phase": "orders",
            },
        )


__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_BACKOFF_SECONDS",
    "MAX_BACKOFF_SECONDS",
    "RETRYABLE_STATUS_CODES",
    "DotbVintedClient",
]
