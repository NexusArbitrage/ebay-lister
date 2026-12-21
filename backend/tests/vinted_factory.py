"""A fake Dotb Public REST API v1 + payload builders for the offline test suite.

``httpx.MockTransport(fake.handler)`` answers every request the real
:class:`~app.services.vinted.dotb.DotbVintedClient` makes, so the tests exercise the genuine
request/error/retry code without a socket:

* ``GET /accounts``, ``GET /orders`` (keyset paginated), ``GET /orders/{id}`` and
  ``GET /events`` — the four read routes Phase 1A uses;
* every other method/path answers ``404`` (a write must never even reach the transport —
  that is proven with a transport that fails on use).

Every request is recorded (method, path, query, headers), and failures can be injected per
``(method, path-prefix)``.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from app.core.config import Settings
from app.db.base import session_scope
from app.db.enums import ProductStatus, SkuStatus
from app.models.product import Product
from app.models.sku import Sku
from app.services.vinted.dotb import DotbVintedClient
from app.services.vinted.signing import sign_webhook

API_PREFIX = "/api/public/v1"
DOTB_HOST = "dotb.test"
TEST_TOKEN = "test-dotb-token"

#: A Standard Webhooks secret: ``whsec_`` + base64 of 32 bytes.
WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"dotb-test-webhook-signing-key!").decode()

ACCOUNT_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ACCOUNT_ID = "11111111-1111-1111-1111-222222222222"
ORDER_ID = "22222222-2222-2222-2222-222222222222"
ORDER_ID_2 = "22222222-2222-2222-2222-333333333333"
ORDER_ITEM_ID = "33333333-3333-3333-3333-333333333333"
ORDER_ITEM_ID_2 = "33333333-3333-3333-3333-444444444444"
EVENT_ID = "44444444-4444-4444-4444-555555555555"
EVENT_ID_2 = "44444444-4444-4444-4444-666666666666"


def make_vinted_settings(**overrides: Any) -> Settings:
    """Settings with a Dotb token + webhook secret and the fake's base URL."""
    values: dict[str, Any] = {
        "dotb_api_token": TEST_TOKEN,
        "dotb_api_base_url": f"https://{DOTB_HOST}{API_PREFIX}",
        "dotb_webhook_secret": WEBHOOK_SECRET,
        "dotb_api_scopes": "accounts_read orders_read items_read",
        "vinted_write_enabled": False,
        "vinted_direct_publish_enabled": False,
        "vinted_request_timeout_seconds": 5,
        "vinted_sync_lookback_days": 60,
        "vinted_sync_overlap_days": 2,
        "vinted_clear_hold_days": 14,
        "vinted_max_order_refreshes": 50,
        "vinted_background_sync_minutes": 0,
    }
    values.update(overrides)
    return Settings(**values)


# --------------------------------------------------------------------------- #
# Payload builders (the shapes Dotb documents)
# --------------------------------------------------------------------------- #
def account_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": ACCOUNT_ID,
        "vinted_id": 123456789,
        "login": "seller-fr",
        "country": "FR",
        "channel": "bridge",
        "desktop": {"connected": False, "last_seen_at": None},
        "bridge": {
            "connected": True,
            "last_seen_at": "2026-12-20T10:00:00Z",
            "automations": [],
        },
    }
    payload.update(overrides)
    return payload


def order_item_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": ORDER_ITEM_ID,
        "vinted_item_id": "999000111",
        "vinted_id": 987654321,
        "title": "Vintage denim jacket",
        "catalog_id": 1234,
        "sku": "SKU-0001",
        "location": "A1",
        "thumbnail_url": "https://cdn.example.test/thumb.jpg",
        "supplier_link": None,
        "original_price": "45.00",
        "selling_price": "35.00",
        "purchase_price": "12.00",
    }
    payload.update(overrides)
    return payload


def order_payload(
    *,
    order_id: str = ORDER_ID,
    normalized_status: str = "shipped",
    status: str = "Shipped",
    order_date: str = "2026-12-10T09:30:00Z",
    status_updated_at: str = "2026-12-12T09:30:00Z",
    items: list[dict[str, Any]] | None = None,
    flow_events: list[dict[str, Any]] | None = None,
    buyer: dict[str, Any] | None = None,
    account: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": order_id,
        "title": "Vintage denim jacket",
        "status": status,
        "normalized_status": normalized_status,
        "status_updated_at": status_updated_at,
        "order_date": order_date,
        "shipping_deadline_date": "2026-12-15T09:30:00Z",
        "ready_for_pickup_at": None,
        "currency": "EUR",
        "original_price": "45.00",
        "subtotal": "35.00",
        "subtotal_vat": "5.83",
        "shipping": "4.99",
        "shipping_vat": "0.83",
        "service_fee": "2.15",
        "vat_rate": "20",
        "payout": "22.53",
        "gross_profit": "10.53",
        "total_cost": "12.00",
        "item_count": 1,
        "invoice_id": "DOTB-INV-1",
        "note": None,
        "carrier_name": "Mondial Relay",
        "tracking_code": "MR123456",
        "tracking_url": "https://track.test/MR123456",
        "transaction_user_status": "shipped",
        "vinted_order_uuid": None,
        "vinted_transaction_id": 555000111,
        "vinted_conversation_uuid": None,
        "vinted_conversation_id": 777,
        "customer_id": "cust-1",
        "shipping_address": {
            "name": "Camille Martin",
            "line1": "12 rue de la Paix",
            "line2": None,
            "city": "Paris",
            "postal_code": "75001",
            "country_code": "FR",
        },
        "shipping_label_url": None,
        "account": account
        or {
            "id": ACCOUNT_ID,
            "login": "seller-fr",
            "vinted_id": 123456789,
            "country_code": "FR",
            "has_company": False,
        },
        "buyer": buyer
        if buyer is not None
        else {
            "login": "camille",
            "name": "Camille Martin",
            "email": "camille@example.test",
            "vinted_id": 42,
            "country_code": "FR",
        },
        "items": [order_item_payload()] if items is None else items,
    }
    if flow_events is not None:
        payload["flow_events"] = flow_events
    payload.update(overrides)
    return payload


def event_payload(
    *,
    event_id: str = EVENT_ID,
    event_type: str = "order.status_changed",
    created_at: str = "2026-12-20T09:00:00Z",
    order_id: str | None = ORDER_ID,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": event_type,
        "created_at": created_at,
        "api_version": "v1",
        "data": data if data is not None else ({"order_id": order_id} if order_id else {}),
    }


def webhook_headers(
    body: bytes,
    *,
    event_id: str = EVENT_ID,
    timestamp: int | None = None,
    secret: str = WEBHOOK_SECRET,
) -> dict[str, str]:
    """Signed Standard Webhooks headers for one delivery body."""
    import time

    return sign_webhook(
        secret,
        webhook_id=event_id,
        timestamp=int(time.time()) if timestamp is None else int(timestamp),
        body=body,
    )


@dataclass
class RecordedRequest:
    """One request the fake received."""

    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def query_one(self, name: str) -> str | None:
        values = self.query.get(name)
        return values[0] if values else None


@dataclass
class FakeDotb:
    """An in-memory Dotb Public API v1: accounts, orders, order details and events."""

    accounts: list[dict[str, Any]] = field(default_factory=lambda: [account_payload()])
    #: ``GET /orders`` rows (the lean list payloads, items included via ``include``).
    orders: list[dict[str, Any]] = field(default_factory=list)
    #: ``GET /orders/{id}`` payloads (with ``flow_events``); falls back to ``orders``.
    order_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    #: ``(method, path-prefix) -> (http_status, body)`` — inject a failure for one endpoint.
    failures: dict[tuple[str, str], tuple[int, dict[str, Any]]] = field(default_factory=dict)
    #: Largest page the fake will return regardless of the requested ``limit``.
    max_page_size: int = 2
    requests: list[RecordedRequest] = field(default_factory=list)

    # --- helpers ---------------------------------------------------------- #
    def paths(self, method: str | None = None) -> list[str]:
        return [r.path for r in self.requests if method is None or r.method == method]

    def calls(self, method: str | None = None) -> int:
        return len(self.paths(method))

    def find(self, method: str, path: str) -> list[RecordedRequest]:
        return [r for r in self.requests if r.method == method and r.path == path]

    def fail(
        self, method: str, path_prefix: str, *, status: int = 500, message: str = "boom"
    ) -> None:
        self.failures[(method, path_prefix)] = (status, {"error": {"message": message}})

    def failure_for(self, method: str, path: str) -> httpx.Response | None:
        for (wanted_method, prefix), (status, body) in self.failures.items():
            if method == wanted_method and (path == prefix or path.startswith(prefix)):
                return httpx.Response(status, json=body)
        return None

    # --- the httpx.MockTransport handler ---------------------------------- #
    def handler(self, request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        recorded = RecordedRequest(
            method=request.method,
            path=parsed.path,
            query=parse_qs(parsed.query),
            headers={key.lower(): value for key, value in request.headers.items()},
        )
        self.requests.append(recorded)
        if parsed.hostname != DOTB_HOST or not parsed.path.startswith(API_PREFIX):
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        authorization = recorded.header("authorization") or ""
        if authorization != f"Bearer {TEST_TOKEN}":
            return httpx.Response(401, json={"error": {"message": "Unauthenticated"}})
        failure = self.failure_for(request.method, parsed.path)
        if failure is not None:
            return failure
        path = parsed.path[len(API_PREFIX):]
        if request.method != "GET":
            return httpx.Response(404, json={"error": {"message": f"No fake {request.method}"}})
        if path == "/accounts":
            return httpx.Response(200, json={"data": self.accounts})
        if path == "/orders":
            return self._orders_page(recorded)
        if path.startswith("/orders/"):
            return self._order_detail(path[len("/orders/"):])
        if path == "/events":
            return self._events_page(recorded)
        return httpx.Response(404, json={"error": {"message": f"No fake GET {path}"}})


    def _orders_page(self, recorded: RecordedRequest) -> httpx.Response:
        limit = min(int(recorded.query_one("limit") or 25), self.max_page_size)
        start = int(recorded.query_one("cursor") or 0)
        page = self.orders[start : start + limit]
        has_more = start + limit < len(self.orders)
        return httpx.Response(
            200,
            json={
                "data": page,
                "has_more": has_more,
                "next_cursor": str(start + limit) if has_more else None,
            },
        )

    def _order_detail(self, order_id: str) -> httpx.Response:
        detail = self.order_details.get(order_id)
        if detail is None:
            detail = next((o for o in self.orders if o.get("id") == order_id), None)
        if detail is None:
            return httpx.Response(404, json={"error": {"message": "Order not found"}})
        return httpx.Response(200, json=detail)

    def _events_page(self, recorded: RecordedRequest) -> httpx.Response:
        limit = min(int(recorded.query_one("limit") or 25), self.max_page_size)
        start = int(recorded.query_one("cursor") or 0)
        page = self.events[start : start + limit]
        has_more = start + limit < len(self.events)
        return httpx.Response(
            200,
            json={
                "data": page,
                "has_more": has_more,
                "next_cursor": str(start + limit) if has_more else None,
            },
        )


# --------------------------------------------------------------------------- #
# Wiring helpers
# --------------------------------------------------------------------------- #
def make_vinted_client(
    fake: FakeDotb,
    settings: Settings | None = None,
    *,
    max_retries: int = 0,
) -> DotbVintedClient:
    """A real :class:`DotbVintedClient` wired to the fake transport (no socket is opened)."""
    resolved = settings or make_vinted_settings()
    http_client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return DotbVintedClient(
        resolved,
        http_client=http_client,
        max_retries=max_retries,
        retry_backoff_seconds=0.0,
    )


def make_exploding_client(settings: Settings | None = None) -> DotbVintedClient:
    """A client whose transport raises if *anything* is sent (the write-stub guard)."""

    def _explode(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"transport touched: {request.method} {request.url}")

    resolved = settings or make_vinted_settings()
    http_client = httpx.Client(transport=httpx.MockTransport(_explode))
    return DotbVintedClient(resolved, http_client=http_client, max_retries=0)


def seed_product(
    sku_code: str = "SKU-0001",
    *,
    sequence: int = 1,
    title: str = "Seeded product",
    cost_cents: int = 1_200,
) -> int:
    """Insert a SKU + product so a Vinted item can link to it by ``sku`` (0 calls)."""
    with session_scope() as db:
        sku = Sku(
            code=sku_code,
            prefix="SKU",
            sequence_number=sequence,
            status=SkuStatus.ASSIGNED,
        )
        db.add(sku)
        db.flush()
        product = Product(
            sku_id=sku.id,
            sku_code=sku_code,
            status=ProductStatus.PUBLISHED,
            title=title,
            description="A seeded product for the Vinted tests.",
            category_id="15687",
            price_cents=3_500,
            quantity=1,
            cost_cents=cost_cents,
        )
        db.add(product)
        db.flush()
        return int(product.id)


__all__ = [
    "ACCOUNT_ID",
    "API_PREFIX",
    "DOTB_HOST",
    "EVENT_ID",
    "EVENT_ID_2",
    "ORDER_ID",
    "ORDER_ID_2",
    "ORDER_ITEM_ID",
    "ORDER_ITEM_ID_2",
    "OTHER_ACCOUNT_ID",
    "TEST_TOKEN",
    "WEBHOOK_SECRET",
    "FakeDotb",
    "RecordedRequest",
    "account_payload",
    "event_payload",
    "make_exploding_client",
    "make_vinted_client",
    "make_vinted_settings",
    "order_item_payload",
    "order_payload",
    "seed_product",
    "webhook_headers",
]
