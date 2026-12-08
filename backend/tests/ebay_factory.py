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

import httpx
from app.core.config import Settings
from app.services.ebay.client import EbayClient
from app.services.storage.fake import LocalFakeStorage

#: The token the fake hands out; asserted on the ``Authorization`` header.
ACCESS_TOKEN = "fake-access-token"

#: Path suffixes the fake understands.
TOKEN_PATH = "/identity/v1/oauth2/token"
INVENTORY_PATH = "/sell/inventory/v1/bulk_create_or_replace_inventory_item"
OFFER_PATH = "/sell/inventory/v1/bulk_create_offer"
PUBLISH_PATH = "/sell/inventory/v1/bulk_publish_offer"
FULFILLMENT_PATH = "/sell/account/v1/fulfillment_policy"
PAYMENT_PATH = "/sell/account/v1/payment_policy"
RETURN_PATH = "/sell/account/v1/return_policy"
TREE_ID_PATH = "/commerce/taxonomy/v1/get_default_category_tree_id"
TREE_PATH = "/commerce/taxonomy/v1/category_tree/"
ASPECTS_PATH = "/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category"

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

#: The error body eBay puts *inside* ``responses[]`` for a rejected item.
ITEM_ERROR: dict[str, Any] = {
    "errorId": 25002,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Invalid condition.",
    "longMessage": "The item condition is not valid for this category.",
}


@dataclass
class FakeEbay:
    """Transport handler plus the knobs each test needs."""

    #: SKUs rejected at the inventory stage (400 inside ``responses[]``).
    rejected_inventory_skus: set[str] = field(default_factory=set)
    #: SKUs rejected at the offer stage.
    rejected_offer_skus: set[str] = field(default_factory=set)
    #: Offer ids rejected at the publish stage.
    rejected_publish_offer_ids: set[str] = field(default_factory=set)
    #: Queue of status codes returned *before* the success path (rate-limit tests).
    status_sequence: list[int] = field(default_factory=list)
    #: When set, the token endpoint answers with this status code.
    token_failure_status: int | None = None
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

    # -- transport ------------------------------------------------------- #
    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        if path.endswith(TOKEN_PATH):
            if self.token_failure_status is not None:
                return httpx.Response(
                    self.token_failure_status,
                    json={"error": "invalid_grant", "error_description": "refresh token expired"},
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
        if path.endswith(INVENTORY_PATH):
            return self._inventory(body)
        if path.endswith(OFFER_PATH):
            return self._offers(body)
        if path.endswith(PUBLISH_PATH):
            return self._publish(body)
        if path.endswith(FULFILLMENT_PATH):
            return httpx.Response(200, json=FULFILLMENT_POLICIES)
        if path.endswith(PAYMENT_PATH):
            return httpx.Response(200, json=PAYMENT_POLICIES)
        if path.endswith(RETURN_PATH):
            return httpx.Response(200, json=RETURN_POLICIES)
        if path.endswith(TREE_ID_PATH):
            return httpx.Response(200, json={"categoryTreeId": "0"})
        if path.endswith(ASPECTS_PATH):
            return httpx.Response(200, json=ITEM_ASPECTS)
        if TREE_PATH in path:
            return httpx.Response(200, json=CATEGORY_TREE)

        return httpx.Response(
            404, json={"errors": [{"errorId": 404, "message": f"unhandled {path}"}]}
        )

    # -- endpoint implementations ---------------------------------------- #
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
            if sku in self.rejected_offer_skus:
                responses.append({"statusCode": 400, "sku": sku, "errors": [ITEM_ERROR]})
            else:
                responses.append({"statusCode": 200, "sku": sku, "offerId": f"OFFER-{sku}"})
        return httpx.Response(200, json={"responses": responses})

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
        "ebay_fulfillment_policy_id": "ENV-FULFILLMENT",
        "ebay_payment_policy_id": "ENV-PAYMENT",
        "ebay_return_policy_id": "ENV-RETURN",
        "ebay_bulk_chunk_size": 25,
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
    "CATEGORY_TREE",
    "FULFILLMENT_POLICIES",
    "FULFILLMENT_PATH",
    "FakeEbay",
    "INVENTORY_PATH",
    "ITEM_ASPECTS",
    "ITEM_ERROR",
    "OFFER_PATH",
    "PAYMENT_POLICIES",
    "PAYMENT_PATH",
    "PUBLISH_PATH",
    "RETURN_POLICIES",
    "RETURN_PATH",
    "TOKEN_PATH",
    "TREE_ID_PATH",
    "TREE_PATH",
    "make_client",
    "make_settings",
    "make_storage",
]
