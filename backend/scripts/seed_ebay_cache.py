"""Warm the local eBay caches without running the API.

Two ways in, both idempotent:

    python scripts/seed_ebay_cache.py --policies     # 3 calls
    python scripts/seed_ebay_cache.py --categories   # 1–2 calls
    python scripts/seed_ebay_cache.py --aspects --category-ids 9355,11450
    python scripts/seed_ebay_cache.py --all --category-ids 9355

The same services the HTTP routes call are used here, so a cache warmed by this script is
indistinguishable from one warmed by ``POST /api/v1/ebay/sync/*``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.core.logging import configure_logging, get_logger  # noqa: E402
from app.db.base import session_scope  # noqa: E402
from app.services.ebay import account, taxonomy  # noqa: E402
from app.services.ebay.client import EbayClient  # noqa: E402

logger = get_logger("scripts.seed_ebay_cache")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Populate ebay_policies / ebay_categories / ebay_category_aspects.",
    )
    parser.add_argument("--all", action="store_true", help="policies + categories")
    parser.add_argument("--policies", action="store_true", help="sync business policies (3 calls)")
    parser.add_argument("--categories", action="store_true", help="sync the category tree")
    parser.add_argument("--aspects", action="store_true", help="sync aspects for --category-ids")
    parser.add_argument(
        "--category-ids",
        default="",
        help=(
            f"Comma-separated category ids for --aspects (max {taxonomy.MAX_ASPECT_CATEGORIES})."
        ),
    )
    parser.add_argument("--tree-id", default=None, help="Override EBAY_CATEGORY_TREE_ID")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan, call nothing")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the requested syncs and report what landed in the cache."""
    args = _parse_args(argv)
    settings = get_settings()
    configure_logging(settings.app_log_level)

    category_ids = [part.strip() for part in args.category_ids.split(",") if part.strip()]
    do_policies = args.policies or args.all
    do_categories = args.categories or args.all
    do_aspects = args.aspects

    if not (do_policies or do_categories or do_aspects):
        logger.error("Nothing selected. Use --policies, --categories, --aspects or --all.")
        return 2
    if do_aspects and not category_ids:
        logger.error("--aspects needs --category-ids.")
        return 2
    if not settings.ebay_configured:
        logger.error(
            "eBay credentials are incomplete: set EBAY_CLIENT_ID, EBAY_CLIENT_SECRET and "
            "EBAY_REFRESH_TOKEN (scripts/ebay_oauth_bootstrap.py mints the last one)."
        )
        return 2

    if args.dry_run:
        logger.info(
            "Would sync policies=%s categories=%s aspects=%s (marketplace=%s, tree=%s)",
            do_policies,
            do_categories,
            category_ids if do_aspects else False,
            settings.ebay_marketplace_id,
            args.tree_id or settings.ebay_category_tree_id,
        )
        return 0

    client = EbayClient(settings)
    try:
        with session_scope() as db:
            if do_policies:
                result = account.sync_policies(db, client, settings=settings)
                logger.info(
                    "Policies cached: %s (defaults %s)",
                    result.counts,
                    result.defaults_applied or "unchanged",
                )
            if do_categories:
                categories = taxonomy.sync_categories(
                    db, client, tree_id=args.tree_id, settings=settings
                )
                logger.info(
                    "Categories cached: %s rows from tree %s",
                    categories.categories,
                    categories.tree_id,
                )
            if do_aspects:
                aspects = taxonomy.sync_category_aspects(
                    db, client, category_ids, tree_id=args.tree_id, settings=settings
                )
                logger.info("Aspects cached: %s (%s)", aspects.per_category, aspects.aspects)
    finally:
        client.close()

    logger.info("eBay calls spent: %s", client.tracker.api_calls + client.tracker.auth_calls)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
