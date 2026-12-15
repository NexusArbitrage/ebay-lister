"""An offline eBay: one ``httpx.MockTransport`` that speaks the endpoints a run touches.

Every Step 6 test talks to this instead of ``api.sandbox.ebay.com``, so the suite makes **zero**
network calls while still exercising the real request building, retry logic, metering, bulk
response parsing and SQLite writes.

The transport also *records* every request, which is how the tests prove the call-efficiency
claim (``3 × ⌈N/25⌉`` bulk calls, one token exchange, no duplicate R2 uploads) instead of
trusting the code under test to report its own honesty.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

import httpx
from app.core.config import Settings
from app.services.ebay.client import EbayClient
from app.services.storage.fake import LocalFakeStorage

#: The token the fake hands out; asserted on the ``Authorization`` header.
ACCESS_TOKEN = "fake-access-token"

#: The bare scope the Commerce Taxonomy endpoints need (and the one older tokens lack).
COMMERCE_SCOPE = "https://api.ebay.com/oauth/api_scope"


def _scopes(request: httpx.Request) -> list[str]:
    """The ``scope`` list a token request asked for."""
    return parse_qs(request.content.decode() or "").get("scope", [""])[0].split()


def _as_int(value: object, *, default: int) -> int:
    """A query-string number, falling back to ``default`` when absent or unparseable."""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default



#: Path suffixes the fake understands.
TOKEN_PATH = "/identity/v1/oauth2/token"
INVENTORY_PATH = "/sell/inventory/v1/bulk_create_or_replace_inventory_item"
OFFER_PATH = "/sell/inventory/v1/bulk_create_offer"
PUBLISH_PATH = "/sell/inventory/v1/bulk_publish_offer"
OFFERS_PATH = "/sell/inventory/v1/offer"
FULFILLMENT_PATH = "/sell/account/v1/fulfillment_policy"
PAYMENT_PATH = "/sell/account/v1/payment_policy"
RETURN_PATH = "/sell/account/v1/return_policy"
TREE_ID_PATH = "/commerce/taxonomy/v1/get_default_category_tree_id"
TREE_PATH = "/commerce/taxonomy/v1/category_tree/"
ASPECTS_PATH = "/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category"
ASPECTS_SUFFIX = "/get_item_aspects_for_category"
#: Taxonomy ``getCategorySuggestions`` (Session B category grounding).
SUGGESTIONS_SUFFIX = "/get_category_suggestions"
LOCATION_PATH = "/sell/inventory/v1/location"
#: Sell Metadata item-condition policies (the Condition dropdown's source of truth).
CONDITIONS_SUFFIX = "/get_item_condition_policies"

#: Inventory-management paths (the Inventory tab): the item collection, the single item, the
#: one-call price/quantity update, offer withdrawal and the orders feed.
INVENTORY_ITEM_PATH = "/sell/inventory/v1/inventory_item"
BULK_PRICE_QUANTITY_PATH = "/sell/inventory/v1/bulk_update_price_quantity"
WITHDRAW_SUFFIX = "/withdraw"
ORDERS_PATH = "/sell/fulfillment/v1/order"

#: Browse's item-summary search — the one call an on-demand comps snapshot spends (P5).
BROWSE_SEARCH_PATH = "/buy/browse/v1/item_summary/search"


FULFILLMENT_POLICIES: dict[str, Any] = {
    "fulfillmentPolicies": [
        {"fulfillmentPolicyId": "60001", "name": "Standard Shipping"},
        {"fulfillmentPolicyId": "60002", "name": "Expedited Shipping"},
    ]
}
PAYMENT_POLICIES: dict[str, Any] = {
    "paymentPolicies": [{"paymentPolicyId": "70001", "name": "Managed payments"}]
}
RETURN_POLICIES: dict[str, Any] = {
    "returnPolicies": [
        {"returnPolicyId": "80001", "name": "30 day returns", "description": "Free returns"}
    ]
}

CATEGORY_TREE: dict[str, Any] = {
    "categoryTreeId": "0",
    "categoryTreeVersion": "134",
    "rootCategoryNode": {
        "category": {"categoryId": "0", "categoryName": "Root"},
        "childCategoryTreeNodes": [
            {
                "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
                "childCategoryTreeNodes": [
                    {"category": {"categoryId": "15687", "categoryName": "Men's T-Shirts"}},
                    {"category": {"categoryId": "15690", "categoryName": "Men's Jeans"}},
                ],
            },
            {"category": {"categoryId": "9355", "categoryName": "Cell Phones"}},
        ],
    },
}

#: ``getCategorySuggestions`` rows matching :data:`CATEGORY_TREE`: one leaf (15687, highest
#: relevancy), one parent (11450, shown disabled by the UI) and a second leaf (15690). The
#: shape copies eBay's own ``categorySuggestions[]`` entries.
CATEGORY_SUGGESTIONS: list[dict[str, Any]] = [
    {
        "category": {"categoryId": "15687", "categoryName": "Men's T-Shirts"},
        "categoryTreeNodeAncestors": [
            {
                "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
                "categoryTreeNodeLevel": 2,
            }
        ],
        "categoryTreeNodeLevel": 3,
        "relevancy": "1.0",
    },
    {
        "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
        "categoryTreeNodeAncestors": [],
        "categoryTreeNodeLevel": 2,
        "relevancy": "0.6",
    },
    {
        "category": {"categoryId": "15690", "categoryName": "Men's Jeans"},
        "categoryTreeNodeAncestors": [
            {
                "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
                "categoryTreeNodeLevel": 2,
            }
        ],
        "categoryTreeNodeLevel": 3,
        "relevancy": "0.5",
    },
]

ITEM_ASPECTS: dict[str, Any] = {
    "aspects": [
        {
            "localizedAspectName": "Brand",
            "aspectConstraint": {
                "aspectRequired": True,
                "aspectMode": "SELECTION_ONLY",
                "aspectDataType": "STRING",
                "itemToAspectCardinality": "SINGLE",
            },
            "aspectValues": [{"localizedValue": "Nike"}, {"localizedValue": "Adidas"}],
        },
        {
            "localizedAspectName": "Size",
            "aspectConstraint": {
                "aspectRequired": False,
                "aspectMode": "FREE_TEXT",
                "itemToAspectCardinality": "MULTI",
            },
            "aspectValues": [],
        },
    ]
}

#: Sell Metadata's answer for a leaf category that publishes only New / Used / For parts —
#: the shape that makes ``USED_GOOD`` invalid (eBay's ``25002``) and ``3000`` the only used
#: grade. ``conditionDescription`` is eBay's own display text, which the dropdown shows.
ITEM_CONDITIONS: dict[str, Any] = {
    "itemConditionPolicies": [
        {
            "categoryId": "15687",
            "categoryTreeId": "0",
            "itemConditions": [
                {"conditionId": 1000, "conditionDescription": "New"},
                {"conditionId": 3000, "conditionDescription": "Used"},
                {"conditionId": 7000, "conditionDescription": "For parts or not working"},
            ],
        }
    ]
}

#: The error body eBay puts *inside* ``responses[]`` for a rejected item.
ITEM_ERROR: dict[str, Any] = {
    "errorId": 25002,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Invalid condition.",
    "longMessage": "The item condition is not valid for this category.",
}

#: The error eBay returned for a GB offer priced in USD (captured verbatim from sandbox).
#: ``bulk_create_offer`` answers ``400`` **with the per-item envelope**, which is exactly why a
#: top-level-``errors[]``-only reader lost the reason and logged a bare "failed with HTTP 400".
OFFER_CURRENCY_ERROR: dict[str, Any] = {
    "errorId": 25016,
    "domain": "API_INVENTORY",
    "subdomain": "Selling",
    "category": "REQUEST",
    "message": "The Invalid currency for channel value is invalid.",
    "inputRefIds": ["currency"],
    "parameters": [{"name": "paramPath", "value": "USD"}],
}

#: eBay's answer when the SKU already has an offer — the error a naive retry trips over.
#: Note it is the same ``25002`` id as :data:`ITEM_ERROR`; only the message distinguishes them.
OFFER_EXISTS_ERROR: dict[str, Any] = {
    "errorId": 25002,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Offer entity already exists.",
    "longMessage": "A user error has occurred. Offer entity already exists.",
}

#: Captured from real eBay: ``GET /sell/inventory/v1/offer`` cannot be walked account-wide, it
#: needs a ``sku``. This is the ``400`` that used to abort a whole inventory sync.
MISSING_SKU_ERROR: dict[str, Any] = {
    "errorId": 25707,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Missing or invalid sku.",
    "longMessage": "A sku is required to search for offers.",
}

#: eBay's ``404`` for a SKU that has an inventory item but no offer yet — a state, not a failure.
OFFER_NOT_FOUND_ERROR: dict[str, Any] = {
    "errorId": 25710,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Offer not found.",
}


@dataclass
class FakeEbay:
    """Transport handler plus the knobs each test needs."""

    #: SKUs rejected at the inventory stage (400 inside ``responses[]``).
    rejected_inventory_skus: set[str] = field(default_factory=set)
    #: SKUs rejected at the offer stage.
    rejected_offer_skus: set[str] = field(default_factory=set)
    #: SKUs for which eBay refuses to create an offer because one already exists (``25002``).
    duplicate_offer_skus: set[str] = field(default_factory=set)
    #: Offers eBay already holds, keyed by SKU — what ``GET /sell/inventory/v1/offer`` returns.
    existing_offers: dict[str, str] = field(default_factory=dict)
    #: Extra rows the offer lookup returns as-is (a second marketplace's offer, say).
    extra_offer_rows: list[dict[str, Any]] = field(default_factory=list)
    #: Bodies of every ``PUT /sell/inventory/v1/offer/{offerId}`` this fake received.
    updated_offers: list[dict[str, Any]] = field(default_factory=list)
    #: Offer ids rejected at the publish stage.
    rejected_publish_offer_ids: set[str] = field(default_factory=set)
    #: Queue of status codes returned *before* the success path (rate-limit tests).
    status_sequence: list[int] = field(default_factory=list)
    #: When set, the token endpoint answers with this status code.
    token_failure_status: int | None = None
    #: Error code reported by the token endpoint (``invalid_grant`` / ``invalid_scope``).
    token_failure_error: str = "invalid_grant"
    #: When True, a token request asking for the bare Commerce scope is refused with
    #: ``invalid_scope`` — a refresh token minted before that scope existed.
    token_rejects_commerce_scope: bool = False
    #: When set, every Commerce Taxonomy path answers with this status code (default: normal).
    taxonomy_failure_status: int | None = None
    #: When set, ``getCategorySuggestions`` only answers with this status code.
    suggestion_failure_status: int | None = None
    #: Default ``categorySuggestions[]`` rows served for any query.
    category_suggestions: list[dict[str, Any]] = field(
        default_factory=lambda: [dict(row) for row in CATEGORY_SUGGESTIONS]
    )
    #: Per-query overrides (keyed by the normalised, lower-cased ``q``).
    suggestions_by_query: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: When set, Sell Metadata's ``get_item_condition_policies`` answers with this status code.
    metadata_failure_status: int | None = None
    #: The condition policy body ``get_item_condition_policies`` serves.
    item_conditions: dict[str, Any] = field(default_factory=lambda: dict(ITEM_CONDITIONS))
    #: When set, the *whole* ``bulk_create_offer`` call fails with this status code (no
    #: per-item results) — the shape eBay uses for a payload it rejects outright.
    offer_failure_status: int | None = None
    #: ``errors[]`` returned with ``offer_failure_status`` (the batch error by default).
    offer_failure_errors: list[dict[str, Any]] | None = None
    #: Plain-text body for ``offer_failure_status`` (an error eBay did not describe as JSON).
    offer_failure_text: str | None = None
    #: Inventory locations that already exist on the account.
    existing_locations: set[str] = field(default_factory=lambda: {"default-location"})
    #: Bodies of every ``POST /sell/inventory/v1/location/{key}`` this fake received.
    created_locations: list[dict[str, Any]] = field(default_factory=list)

    # --- Inventory tab -------------------------------------------------- #
    #: Rows ``GET /sell/inventory/v1/inventory_item`` serves (paginated by the query string).
    inventory_items: list[dict[str, Any]] = field(default_factory=list)
    #: Every offer eBay holds. ``GET /sell/inventory/v1/offer`` is only readable per SKU, so a
    #: lookup filters these by their own ``sku`` field.
    all_offers: list[dict[str, Any]] = field(default_factory=list)
    #: SKUs whose offer lookup eBay rejects (``400`` / ``25707``) — a malformed local SKU.
    rejected_offer_lookup_skus: set[str] = field(default_factory=set)
    #: Rows ``GET /sell/fulfillment/v1/order`` serves.
    orders: list[dict[str, Any]] = field(default_factory=list)
    #: When set, the orders feed answers this status (a missing scope is ``403``).
    orders_failure_status: int | None = None
    #: Bodies of every ``PUT /sell/inventory/v1/inventory_item/{sku}``.
    written_inventory_items: list[dict[str, Any]] = field(default_factory=list)
    #: Bodies of every ``bulk_update_price_quantity`` call.
    price_quantity_requests: list[dict[str, Any]] = field(default_factory=list)
    #: Offer ids whose ``withdraw`` this fake accepted.
    withdrawn_offers: list[str] = field(default_factory=list)
    #: SKUs the fake refuses in ``bulk_update_price_quantity``.
    rejected_price_quantity_skus: set[str] = field(default_factory=set)
    #: When set, ``withdraw`` answers with this status.
    withdraw_failure_status: int | None = None

    # --- Comps (Browse item summary search, P5) ------------------------- #
    #: ``itemSummaries[]`` rows the Browse search returns.
    comp_items: list[dict[str, Any]] = field(default_factory=list)
    #: When set, the Browse search answers with this status (403 = no Browse approval).
    comps_failure_status: int | None = None

    requests: list[httpx.Request] = field(default_factory=list)


    # -- assertions ------------------------------------------------------ #
    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def count(self, suffix: str) -> int:
        """How many requests hit a path ending in ``suffix``."""
        return sum(1 for path in self.paths if path.endswith(suffix))

    def bulk_call_count(self) -> int:
        """Bulk stage calls only (token exchanges excluded) — the ledger's own metric."""
        return self.count(INVENTORY_PATH) + self.count(OFFER_PATH) + self.count(PUBLISH_PATH)

    def bodies_for(self, suffix: str) -> list[dict[str, Any]]:
        """Decoded JSON bodies of every request to ``suffix``."""
        bodies = []
        for request in self.requests:
            if request.url.path.endswith(suffix):
                bodies.append(json.loads(request.content or b"{}"))
        return bodies

    @property
    def token_request_scopes(self) -> list[list[str]]:
        """The scope list of every token exchange, in order."""
        return [
            _scopes(request) for request in self.requests if request.url.path.endswith(TOKEN_PATH)
        ]

    @property
    def offer_lookups(self) -> list[dict[str, str]]:
        """Query parameters of every ``GET /sell/inventory/v1/offer`` this fake received."""
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith(OFFERS_PATH)
        ]

    @property
    def condition_lookups(self) -> list[dict[str, str]]:
        """Query parameters of every Sell Metadata condition-policy request."""
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith(CONDITIONS_SUFFIX)
        ]

    @property
    def suggestion_lookups(self) -> list[dict[str, str]]:
        """Query parameters of every ``getCategorySuggestions`` request."""
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith(SUGGESTIONS_SUFFIX)
        ]

    # -- transport ------------------------------------------------------- #
    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        if path.endswith(TOKEN_PATH):
            if self.token_failure_status is not None:
                return httpx.Response(
                    self.token_failure_status,
                    json={"error": self.token_failure_error, "error_description": "rejected"},
                )
            if self.token_rejects_commerce_scope and COMMERCE_SCOPE in _scopes(request):
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_scope",
                        "error_description": "exceeds the scope granted to the client",
                    },
                )
            return httpx.Response(200, json={"access_token": ACCESS_TOKEN, "expires_in": 7200})

        if self.status_sequence:
            queued = self.status_sequence.pop(0)
            if queued >= 400:
                return httpx.Response(
                    queued,
                    json={"errors": [{"errorId": 1001, "message": "Try again later."}]},
                    headers={"Retry-After": "0"},
                )

        body = json.loads(request.content or b"{}")
        if path.endswith(BROWSE_SEARCH_PATH):
            return self._browse()
        if path.endswith(ORDERS_PATH):
            return self._orders(request)
        if path.endswith(BULK_PRICE_QUANTITY_PATH):
            return self._bulk_price_quantity(body)
        # Withdrawal is checked before the generic ``offer/{id}`` update: both live under
        # ``/sell/inventory/v1/offer/``, and only the suffix tells them apart.
        if path.endswith(WITHDRAW_SUFFIX):
            return self._withdraw(path)
        if INVENTORY_ITEM_PATH in path:
            return self._inventory_item(request, body)
        if "/commerce/taxonomy/" in path:
            invalid = self._taxonomy_request_error(request)
            if invalid is not None:
                return invalid
        if self.taxonomy_failure_status is not None and "/commerce/taxonomy/" in path:

            return httpx.Response(
                self.taxonomy_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        if path.endswith(SUGGESTIONS_SUFFIX):
            return self._category_suggestions(request)
        if path.endswith(CONDITIONS_SUFFIX):
            return self._item_conditions()
        if path.endswith(INVENTORY_PATH):
            return self._inventory(body)
        if path.endswith(OFFER_PATH):
            if self.offer_failure_status is not None:
                return self._offer_failure(body)
            return self._offers(body)
        if path.endswith(PUBLISH_PATH):
            return self._publish(body)
        if path.endswith(OFFERS_PATH):
            return self._offer_lookup(request)
        if f"{OFFERS_PATH}/" in path:
            return self._offer_update(path, body)
        if path.endswith(LOCATION_PATH):
            return httpx.Response(200, json={"locations": self._location_rows()})
        if f"{LOCATION_PATH}/" in path:
            key = path.rsplit("/", 1)[-1]
            self.created_locations.append(body)
            self.existing_locations.add(key)
            return httpx.Response(204)
        if path.endswith(FULFILLMENT_PATH):
            return httpx.Response(200, json=FULFILLMENT_POLICIES)
        if path.endswith(PAYMENT_PATH):
            return httpx.Response(200, json=PAYMENT_POLICIES)
        if path.endswith(RETURN_PATH):
            return httpx.Response(200, json=RETURN_POLICIES)
        if path.endswith(TREE_ID_PATH):
            return httpx.Response(200, json={"categoryTreeId": "0"})
        if path.endswith(ASPECTS_SUFFIX):
            return httpx.Response(200, json=ITEM_ASPECTS)
        if TREE_PATH in path:
            return httpx.Response(200, json=CATEGORY_TREE)

        return httpx.Response(
            404, json={"errors": [{"errorId": 404, "message": f"unhandled {path}"}]}
        )

    # -- endpoint implementations ---------------------------------------- #
    def _taxonomy_request_error(self, request: httpx.Request) -> httpx.Response | None:
        """Reject anything eBay would reject with ``400 2004: Invalid request``.

        Every Commerce Taxonomy route the app uses is a ``GET`` with query parameters:
        ``get_default_category_tree_id`` and ``category_tree/{id}`` take ``marketplace_id``,
        ``get_item_aspects_for_category`` takes ``category_id`` and ``getCategorySuggestions``
        takes ``q``. Sending a wrong verb (or a JSON body) must fail tests immediately instead
        of silently answering 200 like the live API's 400 would.
        """
        path = request.url.path
        required: tuple[str, ...] = ()
        if path.endswith(ASPECTS_SUFFIX):
            required = ("category_id",)
        elif path.endswith(SUGGESTIONS_SUFFIX):
            required = ("q",)
        elif path.endswith(TREE_ID_PATH) or TREE_PATH in path:
            required = ("marketplace_id",)
        missing = [
            key for key in required if not str(request.url.params.get(key) or "").strip()
        ]
        if request.method != "GET" or missing or request.content:
            return httpx.Response(
                400, json={"errors": [{"errorId": 2004, "message": "Invalid request"}]}
            )
        return None

    def _item_conditions(self) -> httpx.Response:
        """``get_item_condition_policies`` — the grades one leaf category accepts."""
        if self.metadata_failure_status is not None:
            return httpx.Response(
                self.metadata_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        return httpx.Response(200, json=self.item_conditions)

    def _category_suggestions(self, request: httpx.Request) -> httpx.Response:
        """``getCategorySuggestions`` — per-query rows, with a failure knob for degradation."""
        if self.suggestion_failure_status is not None:
            return httpx.Response(
                self.suggestion_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        query = " ".join(str(request.url.params.get("q") or "").split()).lower()
        rows = self.suggestions_by_query.get(query, self.category_suggestions)
        return httpx.Response(200, json={"categorySuggestions": rows})

    def _inventory(self, body: dict[str, Any]) -> httpx.Response:
        responses = []
        for item in body.get("requests", []):
            sku = str(item.get("sku") or "")
            if sku in self.rejected_inventory_skus:
                responses.append({"statusCode": 400, "sku": sku, "errors": [ITEM_ERROR]})
            else:
                responses.append({"statusCode": 200, "sku": sku})
        return httpx.Response(200, json={"responses": responses})

    def _offers(self, body: dict[str, Any]) -> httpx.Response:
        responses = []
        for offer in body.get("requests", []):
            sku = str(offer.get("sku") or "")
            if sku in self.duplicate_offer_skus:
                # The SKU already has an offer: eBay refuses the create instead of replacing it.
                responses.append({"statusCode": 400, "sku": sku, "errors": [OFFER_EXISTS_ERROR]})
            elif sku in self.rejected_offer_skus:
                responses.append({"statusCode": 400, "sku": sku, "errors": [ITEM_ERROR]})
            else:
                responses.append({"statusCode": 200, "sku": sku, "offerId": f"OFFER-{sku}"})
        return httpx.Response(200, json={"responses": responses})

    def _offer_lookup(self, request: httpx.Request) -> httpx.Response:
        """``GET /sell/inventory/v1/offer`` — one SKU's offers; ``sku`` is **not** optional.

        Real eBay cannot page this collection: without a ``sku`` it answers ``400`` /
        ``25707``, which is exactly how a whole sync run used to die.
        """
        sku = str(request.url.params.get("sku") or "").strip()
        if not sku or sku in self.rejected_offer_lookup_skus:
            return httpx.Response(400, json={"errors": [MISSING_SKU_ERROR]})
        rows = self._offers_for_sku(sku, request)
        if not rows:
            # An inventory item with no offer created yet: eBay answers 404, not an empty list.
            return httpx.Response(404, json={"errors": [OFFER_NOT_FOUND_ERROR]})
        return httpx.Response(200, json={"offers": rows, "total": len(rows)})

    def _offers_for_sku(self, sku: str, request: httpx.Request) -> list[dict[str, Any]]:
        """The offers this fake holds for ``sku`` — the pool plus a pre-existing offer."""
        marketplace_id = str(
            request.url.params.get("marketplace_id")
            or request.headers.get("x-ebay-c-marketplace-id")
            or ""
        )
        rows = [dict(row) for row in self.all_offers if str(row.get("sku") or "") == sku]
        offer_id = self.existing_offers.get(sku)
        if offer_id:
            rows.append(
                {
                    "offerId": offer_id,
                    "sku": sku,
                    "marketplaceId": marketplace_id,
                    "status": "UNPUBLISHED",
                }
            )
        rows.extend(dict(row) for row in self.extra_offer_rows)
        return rows


    def _offer_update(self, path: str, body: dict[str, Any]) -> httpx.Response:
        """``PUT /sell/inventory/v1/offer/{offerId}`` — eBay answers ``204`` with no body."""
        offer_id = path.rsplit("/", 1)[-1]
        self.updated_offers.append({"offerId": offer_id, **body})
        return httpx.Response(204)

    # -- inventory management -------------------------------------------- #
    def _page(
        self, rows: list[dict[str, Any]], request: httpx.Request, key: str
    ) -> httpx.Response:
        """Serve one ``limit``/``offset`` window, exactly as eBay's collections do."""
        limit = max(1, _as_int(request.url.params.get("limit"), default=100))
        offset = max(0, _as_int(request.url.params.get("offset"), default=0))
        window = rows[offset : offset + limit]
        return httpx.Response(
            200, json={key: window, "total": len(rows), "size": len(window), "offset": offset}
        )

    def _inventory_item(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        """The item collection (``GET``), one item (``GET``) and a replace (``PUT``)."""
        sku = request.url.path[len(INVENTORY_ITEM_PATH) :].strip("/")
        if request.method == "PUT":
            self.written_inventory_items.append({"sku": sku, **body})
            return httpx.Response(204)
        if not sku:
            return self._page(self.inventory_items, request, "inventoryItems")
        for item in self.inventory_items:
            if str(item.get("sku") or "") == sku:
                return httpx.Response(200, json=item)
        return httpx.Response(
            404, json={"errors": [{"errorId": 25710, "message": "Item not found."}]}
        )

    def _bulk_price_quantity(self, body: dict[str, Any]) -> httpx.Response:
        """``POST /bulk_update_price_quantity`` — the one call an inline edit spends."""
        self.price_quantity_requests.append(body)
        responses = []
        for entry in body.get("requests", []):
            sku = str(entry.get("sku") or "")
            if sku in self.rejected_price_quantity_skus:
                responses.append({"statusCode": 400, "sku": sku, "errors": [ITEM_ERROR]})
            else:
                responses.append({"statusCode": 200, "sku": sku})
        return httpx.Response(200, json={"responses": responses})

    def _withdraw(self, path: str) -> httpx.Response:
        """``POST /offer/{offerId}/withdraw`` — ends the offer and answers its ``listingId``."""
        if self.withdraw_failure_status is not None:
            return httpx.Response(
                self.withdraw_failure_status,
                json={"errors": [{"errorId": 25709, "message": "Cannot withdraw offer."}]},
            )
        offer_id = path.split("/")[-2]
        self.withdrawn_offers.append(offer_id)
        return httpx.Response(200, json={"listingId": f"LISTING-{offer_id}"})

    def _browse(self) -> httpx.Response:
        """``GET /buy/browse/v1/item_summary/search`` — live asking prices only (P5)."""
        if self.comps_failure_status is not None:
            return httpx.Response(
                self.comps_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        return httpx.Response(
            200,
            json={"itemSummaries": self.comp_items, "total": len(self.comp_items)},
        )

    def _orders(self, request: httpx.Request) -> httpx.Response:
        """``GET /sell/fulfillment/v1/order`` — the sales window (403 when scope is missing)."""
        if self.orders_failure_status is not None:
            return httpx.Response(
                self.orders_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        return self._page(self.orders, request, "orders")


    def _offer_failure(self, body: dict[str, Any]) -> httpx.Response:
        """A rejected batch: HTTP 4xx **with** eBay's per-item ``responses[]`` envelope."""
        status = int(self.offer_failure_status or 400)
        if self.offer_failure_text is not None:
            return httpx.Response(status, text=self.offer_failure_text)
        errors = self.offer_failure_errors or [OFFER_CURRENCY_ERROR]
        return httpx.Response(
            status,
            json={
                "responses": [
                    {
                        "statusCode": status,
                        "sku": str(offer.get("sku") or ""),
                        "marketplaceId": offer.get("marketplaceId"),
                        "format": offer.get("format"),
                        "warnings": [],
                        "errors": errors,
                    }
                    for offer in body.get("requests", [])
                ]
            },
        )

    def _location_rows(self) -> list[dict[str, Any]]:
        return [
            {"merchantLocationKey": key, "name": key, "merchantLocationStatus": "ENABLED"}
            for key in sorted(self.existing_locations)
        ]

    def _publish(self, body: dict[str, Any]) -> httpx.Response:
        responses = []
        for entry in body.get("requests", []):
            offer_id = str(entry.get("offerId") or "")
            if offer_id in self.rejected_publish_offer_ids:
                responses.append({"statusCode": 400, "offerId": offer_id, "errors": [ITEM_ERROR]})
            else:
                responses.append(
                    {"statusCode": 200, "offerId": offer_id, "listingId": f"LISTING-{offer_id}"}
                )
        return httpx.Response(200, json={"responses": responses})


def comp_row(
    title: str,
    price: str,
    *,
    condition: str = "Used",
    currency: str = "GBP",
    url: str = "https://www.ebay.co.uk/itm/1",
    country: str = "GB",
) -> dict[str, Any]:
    """One Browse ``itemSummaries[]`` row, shaped like eBay's own answer (P5 comps)."""
    return {
        "itemId": "v1|1|0",
        "title": title,
        "price": {"value": price, "currency": currency},
        "condition": condition,
        "itemWebUrl": url,
        "image": {"imageUrl": "https://i.ebayimg.com/images/g/1/s-l225.jpg"},
        "itemLocation": {"country": country},
    }


def make_client(fake: FakeEbay, settings: Settings) -> EbayClient:
    """An ``EbayClient`` wired to the fake transport (still the real client code)."""
    http_client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return EbayClient(settings, http_client=http_client)


def make_settings(**overrides: Any) -> Settings:
    """Settings with eBay credentials and resolved policies, and no retry sleeps."""
    values: dict[str, Any] = {
        "ebay_env": "sandbox",
        "ebay_client_id": "test-client-id",
        "ebay_client_secret": "test-client-secret",
        "ebay_refresh_token": "test-refresh-token",
        "ebay_marketplace_id": "EBAY_US",
        "ebay_category_tree_id": "0",
        "ebay_merchant_location_key": "default-location",
        "ebay_merchant_location_name": "Test warehouse",
        "ebay_merchant_location_city": "New York",
        "ebay_merchant_location_postal_code": "10001",
        "ebay_fulfillment_policy_id": "ENV-FULFILLMENT",
        "ebay_payment_policy_id": "ENV-PAYMENT",
        "ebay_return_policy_id": "ENV-RETURN",
        "ebay_bulk_chunk_size": 25,
        "ebay_sync_page_size": 100,
        "ebay_sync_max_pages": 20,
        "ebay_sales_lookback_days": 60,
        "ebay_max_retries": 1,
        "ebay_retry_backoff_seconds": 0.0,
        "ebay_max_images_per_listing": 12,
        "r2_key_prefix": "ebay/",
    }
    values.update(overrides)
    return Settings(**values)


def make_storage() -> LocalFakeStorage:
    """A fresh fake image host (per test, so ``upload_count`` starts at zero)."""
    return LocalFakeStorage()


__all__ = [
    "ACCESS_TOKEN",
    "ASPECTS_PATH",
    "ASPECTS_SUFFIX",
    "BROWSE_SEARCH_PATH",
    "BULK_PRICE_QUANTITY_PATH",
    "CATEGORY_SUGGESTIONS",
    "CATEGORY_TREE",
    "COMMERCE_SCOPE",
    "CONDITIONS_SUFFIX",
    "FULFILLMENT_POLICIES",
    "FULFILLMENT_PATH",
    "FakeEbay",
    "INVENTORY_ITEM_PATH",
    "INVENTORY_PATH",
    "ITEM_ASPECTS",
    "ITEM_CONDITIONS",
    "ITEM_ERROR",
    "LOCATION_PATH",
    "MISSING_SKU_ERROR",
    "OFFER_CURRENCY_ERROR",
    "OFFER_EXISTS_ERROR",
    "OFFER_NOT_FOUND_ERROR",
    "OFFER_PATH",
    "OFFERS_PATH",
    "ORDERS_PATH",
    "PAYMENT_POLICIES",
    "PAYMENT_PATH",
    "PUBLISH_PATH",
    "RETURN_POLICIES",
    "RETURN_PATH",
    "SUGGESTIONS_SUFFIX",
    "TOKEN_PATH",
    "TREE_ID_PATH",
    "TREE_PATH",
    "WITHDRAW_SUFFIX",
    "comp_row",
    "make_client",
    "make_settings",
    "make_storage",
]

