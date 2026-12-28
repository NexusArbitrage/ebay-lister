"""A fake Dotb Public REST API v1 + payload builders for the offline test suite.

``httpx.MockTransport(fake.handler)`` answers every request the real
:class:`~app.services.vinted.dotb.DotbVintedClient` makes, so the tests exercise the genuine
request/error/retry code without a socket:

* ``GET /accounts``, ``GET /orders`` (keyset paginated), ``GET /orders/{id}`` and
  ``GET /events`` — the four mirror reads the sync makes;
* ``GET /catalogs``, ``GET /catalogs/{id}/options``, ``GET /brands`` and ``GET /colors`` — the
  taxonomy reads Stage 2A caches for an hour;
* ``POST /items``, ``PATCH /items/{id}``, ``DELETE /items/{id}`` and
  ``POST /items/{id}/photos`` — the **pending-item** writes Stage 2A makes (the item comes
  back with ``vinted_id: null``: nothing is ever scheduled or published here);
* ``POST /items/{id}/schedule``, ``DELETE /items/{id}/schedule`` and ``POST /items/schedule`` —
  the Stage 2B publish schedule (one job per item, kept in :attr:`FakeDotb.schedules`);
* every other method/path answers ``404`` (a write must never even reach the transport —
  that is proven with a transport that fails on use).

Every request is recorded (method, path, query, headers, body), and failures can be injected
per ``(method, path-prefix)``.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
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

#: The first Dotb pending item id the fake hands out (``FakeDotb.new_item_id``). The real ids
#: are uuids, so the fake's look like them too — nothing parses them, they are only compared.
ITEM_ID = "55555555-5555-5555-5555-000000000001"
ITEM_ID_2 = "55555555-5555-5555-5555-000000000002"

CATALOG_ID = 1234
CATALOG_OPTIONS_ID = 5678
BRAND_ID = 4321
COLOR_ID = 11

#: The ``POST``/``PATCH /items`` body fields the fake echoes back onto the stored item. They
#: are exactly the ones Dotb documents (never the account id, which is ``account_id`` there).
_ITEM_ECHO_FIELDS = (
    "brand",
    "brand_id",
    "catalog_id",
    "color_ids",
    "currency",
    "description",
    "disposal_conditions",
    "is_unisex",
    "isbn",
    "item_attributes",
    "location",
    "model",
    "package_size_id",
    "parcel",
    "price",
    "purchase_price",
    "size_id",
    "sku",
    "status_id",
    "title",
    "video_game_rating_id",
)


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

def item_payload(**overrides: Any) -> dict[str, Any]:
    """One Dotb item — **pending** by default (``vinted_id: None``), as Stage 2A leaves it."""
    payload: dict[str, Any] = {
        "id": ITEM_ID,
        "account_id": ACCOUNT_ID,
        "source": "dotb",
        "status": "pending",
        "vinted_id": None,
        "vinted_status": None,
        "title": "Vintage denim jacket",
        "description": "A fake pending item for the Stage 2A bridge tests.",
        "price": "35.00",
        "currency": "GBP",
        "catalog_id": CATALOG_ID,
        "brand_id": BRAND_ID,
        "brand": "Levi's",
        "color_ids": [COLOR_ID],
        "status_id": 6,
        "size_id": 3,
        "package_size_id": 1,
        "sku": "SKU-0001",
        "location": "A1",
        "purchase_price": "12.00",
        "photos": [],
        "created_at": "2026-12-28T10:00:00Z",
        "updated_at": "2026-12-28T10:00:00Z",
    }
    payload.update(overrides)
    return payload


def _schedule_body_error(body: dict[str, Any]) -> str | None:
    """Dotb's documented rule for ``scheduled_at``: ISO 8601 **with an offset** (else a 422)."""
    raw = body.get("scheduled_at")
    if not isinstance(raw, str) or not raw.strip():
        return "scheduled_at is required"
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return f"scheduled_at {raw!r} is not an ISO 8601 moment"
    if moment.tzinfo is None or moment.utcoffset() is None:
        return "scheduled_at needs a timezone offset"
    return None


def schedule_payload(
    *,
    item_id: str = ITEM_ID,
    scheduled_at: str = "2026-12-28T09:30:00+00:00",
    publish: bool = True,
) -> dict[str, Any]:
    """One ``POST /items/{id}/schedule`` body, as ``listing_mapper`` builds it."""
    return {"item_id": item_id, "scheduled_at": scheduled_at, "publish": publish}


def catalog_payload(**overrides: Any) -> dict[str, Any]:
    """One node of ``GET /catalogs`` (a root, with one child)."""
    payload: dict[str, Any] = {
        "id": CATALOG_ID,
        "title": "Women",
        "parent_id": None,
        "is_root": True,
        "children": [{"id": CATALOG_OPTIONS_ID, "title": "Tops", "parent_id": CATALOG_ID}],
    }
    payload.update(overrides)
    return payload


def catalog_options_payload(**overrides: Any) -> dict[str, Any]:
    """``GET /catalogs/{id}/options`` — conditions, sizes, package sizes and attributes."""
    payload: dict[str, Any] = {
        "conditions": [{"id": 6, "title": "Very good"}],
        "sizes": [{"id": 3, "title": "M"}],
        "package_sizes": [
            {"id": 2, "title": "Medium", "standard": False},
            {"id": 1, "title": "Small", "standard": True},
        ],
        "item_attributes": [
            {
                "code": "skirt_length",
                "title": "Skirt length",
                "options": [{"id": 392, "title": "Midi"}],
            }
        ],
        "parcel_measurements": {"limits": {"max_side_cm": 100, "max_sides_sum_cm": 250}},
    }
    payload.update(overrides)
    return payload


def brand_payload(**overrides: Any) -> dict[str, Any]:
    """One row of ``GET /brands?q=``."""
    payload: dict[str, Any] = {"id": BRAND_ID, "title": "Levi's"}
    payload.update(overrides)
    return payload


def color_payload(**overrides: Any) -> dict[str, Any]:
    """One row of ``GET /colors``."""
    payload: dict[str, Any] = {
        "id": COLOR_ID,
        "title": "Black",
        "hex": "#000000",
        "code": "black",
    }
    payload.update(overrides)
    return payload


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
    body: bytes = b""

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def query_one(self, name: str) -> str | None:
        values = self.query.get(name)
        return values[0] if values else None

    def json_body(self) -> dict[str, Any]:
        """The request body as a JSON object (``{}`` when it is not JSON)."""
        if not self.body:
            return {}
        try:
            parsed = json.loads(self.body)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def body_text(self) -> str:
        """The raw body decoded as text (multipart uploads are asserted on this)."""
        return self.body.decode("utf-8", errors="replace")


@dataclass
class FakeDotb:
    """An in-memory Dotb Public API v1: accounts, orders, items and their taxonomy."""

    accounts: list[dict[str, Any]] = field(default_factory=lambda: [account_payload()])
    #: ``GET /orders`` rows (the lean list payloads, items included via ``include``).
    orders: list[dict[str, Any]] = field(default_factory=list)
    #: ``GET /orders/{id}`` payloads (with ``flow_events``); falls back to ``orders``.
    order_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    #: The Dotb **pending items** (``POST /items`` …), keyed by their id.
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The Stage 2B publish schedules, keyed by item id (``POST /items/{id}/schedule`` …).
    schedules: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: How many schedules the fake has handed out (the counter behind :meth:`new_schedule_id`).
    schedules_created: int = 0
    #: ``GET /catalogs`` rows, ``GET /catalogs/{id}/options`` payloads by catalog id.
    catalogs: list[dict[str, Any]] = field(default_factory=lambda: [catalog_payload()])
    catalog_options: dict[int, dict[str, Any]] = field(
        default_factory=lambda: {CATALOG_ID: catalog_options_payload()}
    )
    brands: list[dict[str, Any]] = field(default_factory=lambda: [brand_payload()])
    colors: list[dict[str, Any]] = field(default_factory=lambda: [color_payload()])
    #: How many leading ``POST /items/{id}/photos`` calls answer 409 (the photo-slot race).
    photo_conflicts: int = 0
    #: ``(method, path-prefix) -> (http_status, body)`` — inject a failure for one endpoint.
    failures: dict[tuple[str, str], tuple[int, dict[str, Any]]] = field(default_factory=dict)
    #: Largest page the fake will return regardless of the requested ``limit``.
    max_page_size: int = 2
    requests: list[RecordedRequest] = field(default_factory=list)
    #: How many items the fake has created (the counter behind :meth:`new_item_id`).
    items_created: int = 0
    #: Answer a schedule **without** a ``schedule_id`` (the "Dotb stayed quiet" warning path).
    omit_schedule_id: bool = False

    # --- helpers ---------------------------------------------------------- #
    def paths(self, method: str | None = None) -> list[str]:
        return [r.path for r in self.requests if method is None or r.method == method]

    def calls(self, method: str | None = None) -> int:
        return len(self.paths(method))

    def find(self, method: str, path: str) -> list[RecordedRequest]:
        return [r for r in self.requests if r.method == method and r.path == path]

    def new_item_id(self) -> str:
        """The next Dotb item id (deterministic, uuid-shaped)."""
        self.items_created += 1
        return f"55555555-5555-5555-5555-{self.items_created:012d}"

    def new_schedule_id(self) -> str:
        """The next schedule id (the fake's look like Dotb's: ``sched-0001``)."""
        self.schedules_created += 1
        return f"sched-{self.schedules_created:04d}"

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
            body=request.content,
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
        if request.method == "GET":
            return self._read(path, recorded)
        return self._write(request.method, path, recorded)

    # --- reads ------------------------------------------------------------ #
    def _read(self, path: str, recorded: RecordedRequest) -> httpx.Response:
        if path == "/accounts":
            return httpx.Response(200, json={"data": self.accounts})
        if path == "/orders":
            return self._orders_page(recorded)
        if path.startswith("/orders/"):
            return self._order_detail(path[len("/orders/"):])
        if path == "/events":
            return self._events_page(recorded)
        if path == "/items":
            return httpx.Response(200, json={"data": list(self.items.values())})
        if path.startswith("/items/"):
            item = self.items.get(path[len("/items/"):])
            if item is None:
                return httpx.Response(404, json={"error": {"message": "Item not found"}})
            return httpx.Response(200, json=item)
        if path == "/catalogs":
            return httpx.Response(200, json={"data": self.catalogs})
        if path.startswith("/catalogs/") and path.endswith("/options"):
            catalog_id = int(path[len("/catalogs/"):-len("/options")])
            options = self.catalog_options.get(catalog_id)
            if options is None:
                return httpx.Response(404, json={"error": {"message": "Catalog not found"}})
            return httpx.Response(200, json=options)
        if path == "/brands":
            query = (recorded.query_one("q") or "").lower()
            limit = int(recorded.query_one("limit") or 25)
            rows = [row for row in self.brands if query in str(row.get("title", "")).lower()]
            return httpx.Response(200, json={"data": rows[:limit]})
        if path == "/colors":
            return httpx.Response(200, json={"data": self.colors})
        return httpx.Response(404, json={"error": {"message": f"No fake GET {path}"}})

    # --- writes: Dotb pending items (Stage 2A) and the publish schedule (Stage 2B) --- #
    def _write(self, method: str, path: str, recorded: RecordedRequest) -> httpx.Response:
        if method == "POST" and path == "/items":
            body = recorded.json_body()
            item_id = self.new_item_id()
            item = item_payload(id=item_id)
            item["account_id"] = body.get("vinted_account_id") or ACCOUNT_ID
            self._echo(item, body)
            self.items[item_id] = item
            return httpx.Response(201, json=item)
        if method == "POST" and path == "/items/schedule":
            return self._schedule_bulk(recorded)
        if not path.startswith("/items/"):
            return httpx.Response(404, json={"error": {"message": f"No fake {method} {path}"}})
        tail = path[len("/items/"):]
        if method == "POST" and tail.endswith("/photos"):
            return self._upload_photo(tail[:-len("/photos")], recorded)
        if tail.endswith("/schedule"):
            return self._schedule_one(method, tail[:-len("/schedule")], recorded)
        item = self.items.get(tail)
        if item is None:
            return httpx.Response(404, json={"error": {"message": "Item not found"}})
        if method == "PATCH":
            self._echo(item, recorded.json_body())
            item["updated_at"] = "2026-12-28T11:00:00Z"
            return httpx.Response(200, json=item)
        if method == "DELETE":
            self.items.pop(tail, None)
            return httpx.Response(200, json={"id": tail, "deleted": True})
        return httpx.Response(404, json={"error": {"message": f"No fake {method} {path}"}})

    def _upload_photo(self, item_id: str, recorded: RecordedRequest) -> httpx.Response:
        item = self.items.get(item_id)
        if item is None:
            return httpx.Response(404, json={"error": {"message": "Item not found"}})
        if self.photo_conflicts > 0:
            self.photo_conflicts -= 1
            return httpx.Response(409, json={"error": {"message": "Photo slot conflict"}})
        match = re.search(r'filename="([^"]*)"', recorded.body_text())
        photos = item.setdefault("photos", [])
        photos.append(
            {
                "id": f"photo-{len(photos) + 1}",
                "filename": match.group(1) if match else None,
                "position": len(photos) + 1,
                "url": f"https://cdn.example.test/items/{item_id}/photo-{len(photos) + 1}.jpg",
            }
        )
        return httpx.Response(201, json=item)

    # --- the Stage 2B publish schedule ------------------------------------ #
    def _schedule_one(
        self, method: str, item_id: str, recorded: RecordedRequest
    ) -> httpx.Response:
        """``POST /items/{id}/schedule`` (queue) and ``DELETE /items/{id}/schedule`` (cancel)."""
        if item_id not in self.items:
            return httpx.Response(404, json={"error": {"message": "Item not found"}})
        if method == "DELETE":
            job = self.schedules.pop(item_id, None)
            if job is None:
                return httpx.Response(
                    404, json={"error": {"message": "No schedule for this item"}}
                )
            answer = {"id": job["id"], "item_id": item_id, "cancelled": True}
            return httpx.Response(200, json=answer)
        if method != "POST":
            return httpx.Response(
                404, json={"error": {"message": f"No fake {method} /items/{item_id}/schedule"}}
            )
        body = recorded.json_body()
        invalid = _schedule_body_error(body)
        if invalid:
            return httpx.Response(422, json={"error": {"message": invalid}})
        job = self._store_schedule(item_id, body)
        return httpx.Response(201, json=self._schedule_answer(job))

    def _schedule_bulk(self, recorded: RecordedRequest) -> httpx.Response:
        """``POST /items/schedule`` — one job per entry, one answer row per entry."""
        rows = recorded.json_body().get("items")
        if not isinstance(rows, list) or not rows:
            return httpx.Response(422, json={"error": {"message": "items must not be empty"}})
        answers: list[dict[str, Any]] = []
        for entry in rows:
            body = entry if isinstance(entry, dict) else {}
            item_id = str(body.get("item_id") or "")
            invalid = _schedule_body_error(body)
            if invalid or item_id not in self.items:
                answers.append(
                    {"item_id": item_id, "error": {"message": invalid or "Item not found"}}
                )
                continue
            answers.append(self._schedule_answer(self._store_schedule(item_id, body)))
        return httpx.Response(201, json={"data": answers})

    def _store_schedule(self, item_id: str, body: dict[str, Any]) -> dict[str, Any]:
        publish = bool(body.get("publish", True))
        job: dict[str, Any] = {
            "id": self.new_schedule_id(),
            "item_id": item_id,
            "scheduled_at": body.get("scheduled_at"),
            "publish": publish,
            "status": "scheduled" if publish else "draft",
        }
        self.schedules[item_id] = job
        return job

    def _schedule_answer(self, job: dict[str, Any]) -> dict[str, Any]:
        """Dotb's answer for one schedule — no id when ``omit_schedule_id`` is set."""
        answer: dict[str, Any] = {
            "item_id": job["item_id"],
            "scheduled_at": job["scheduled_at"],
            "publish": job["publish"],
            "status": job["status"],
        }
        if not self.omit_schedule_id:
            answer["schedule_id"] = job["id"]
        return answer

    @staticmethod
    def _echo(item: dict[str, Any], body: dict[str, Any]) -> None:
        """Copy the ``POST/PATCH /items`` fields onto the stored item (only the documented ones)."""
        for key in _ITEM_ECHO_FIELDS:
            if key in body:
                item[key] = body[key]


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
    "BRAND_ID",
    "CATALOG_ID",
    "CATALOG_OPTIONS_ID",
    "COLOR_ID",
    "DOTB_HOST",
    "EVENT_ID",
    "EVENT_ID_2",
    "ITEM_ID",
    "ITEM_ID_2",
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
    "brand_payload",
    "catalog_options_payload",
    "catalog_payload",
    "color_payload",
    "event_payload",
    "item_payload",
    "make_exploding_client",
    "make_vinted_client",
    "make_vinted_settings",
    "order_item_payload",
    "order_payload",
    "seed_product",
    "webhook_headers",
]
