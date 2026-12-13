"""Live (sandbox) probe of one ``bulk_create_offer`` request.

Builds the **exact** payload the publisher would send for a product row — same mapper, same
resolved policies, same marketplace currency — and posts it to eBay, so the fields eBay
validates (``categoryId``, ``price.currency``, ``listingDescription``, ``listingPolicies``,
``merchantLocationKey``) are checked against the real API instead of guessed from a log line.

It cleans up after itself: the offer it creates is deleted again before exiting (``--keep``
leaves it). Costs 1–3 sandbox calls and never writes to the local database.

Usage::

    python scripts/ebay_offer_probe.py --product-id 1
    python scripts/ebay_offer_probe.py --product-id 1 --category-id 182068
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from typing import Any

from app.core.config import Settings
from app.db.base import session_scope
from app.models.product import Product
from app.services.ebay import mapper, offers
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayError

OFFER_PATH = "/sell/inventory/v1/offer"


def build_payload(
    product_id: int, category_id: str | None, currency: str | None, settings: Settings
) -> dict[str, Any]:
    """The offer the publisher would send for ``product_id`` (read-only session)."""
    with session_scope() as db:
        product = db.get(Product, product_id)
        if product is None:
            raise SystemExit(f"product {product_id} does not exist")
        # ``product=`` so the probe reports the postage the item would actually ship under.
        policies = mapper.resolve_policies(db, settings, product=product)
        payload = mapper.build_offer_payload(product, policies, settings=settings)
        print("resolved policies:", json.dumps(asdict(policies)))
    # The session is read-only in practice; the payload is a plain dict, so nothing is written.
    if category_id:
        payload["categoryId"] = category_id
    if currency:
        payload["pricingSummary"]["price"]["currency"] = currency.upper()
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-id", type=int, default=1)
    parser.add_argument("--category-id", default=None, help="override the category id under test")
    parser.add_argument("--currency", default=None, help="override the price currency under test")
    parser.add_argument("--keep", action="store_true", help="keep the created offer")
    args = parser.parse_args()

    settings = Settings()
    print("environment :", settings.ebay_env, "| marketplace:", settings.ebay_marketplace_id)
    print(
        "currency    :", settings.ebay_marketplace_currency, "| locale:", settings.ebay_item_locale
    )

    payload = build_payload(args.product_id, args.category_id, args.currency, settings)
    print("\noffer payload ->", json.dumps(payload, indent=2))

    client = EbayClient(settings)
    offer_id = ""
    try:
        for response in offers.bulk_create_offer(client, [payload]):
            print("\nbulk_create_offer HTTP", response.http_status)
            for result in response.results:
                print("  status:", result.status_code, "| offerId:", result.offer_id)
                for error in result.errors:
                    print("  error:", json.dumps(error))
                if not result.ok:
                    print("  raw:", json.dumps(result.raw))
                offer_id = (result.offer_id or "").strip()
    except EbayError as exc:  # pragma: no cover - only on a credential failure
        print("\nbulk_create_offer failed:", exc.message)
        print("details:", json.dumps(exc.details, default=str))
        return 1

    if offer_id and not args.keep:
        try:
            client.request("DELETE", f"{OFFER_PATH}/{offer_id}")
            print(f"\ndeleted probe offer {offer_id}")
        except EbayError as exc:
            print(f"\ncleanup failed for offer {offer_id}: {exc.message}")
    return 0 if offer_id else 1


if __name__ == "__main__":
    raise SystemExit(main())
