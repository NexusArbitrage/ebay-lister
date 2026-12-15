"""Insert the SEO rules row and the active built-in prompt template.

The API does this on startup (:func:`prompt_service.ensure_seeded`), so this script exists
for the headless case — a migrated database that never boots the server, or a deploy where
seeding must happen before the first request. It is idempotent: running it twice, or after
the app already seeded, changes nothing. A newer ``PROMPT_VERSION`` is seeded as the active
row and the previous versions are kept, inactive, for rollback.

    python scripts/seed_prompt.py
"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.core.logging import configure_logging, get_logger  # noqa: E402
from app.db.base import session_scope  # noqa: E402
from app.services import prompt_service  # noqa: E402

logger = get_logger("scripts.seed_prompt")


def main() -> int:
    """Seed the settings row and the default template, then report what is active."""
    settings = get_settings()
    configure_logging(settings.app_log_level)

    with session_scope() as db:
        prompt_service.ensure_seeded(db)
        active = prompt_service.active_template(db)
        if active is None:  # pragma: no cover - ensure_seeded always activates one
            logger.error("No active prompt template after seeding.")
            return 1
        logger.info(
            "Active prompt template: %s %s (provider=%s, model=%s)",
            active.name,
            active.version,
            active.provider,
            active.model or "default",
        )

    logger.info("Database reachable at %s", settings.database_url)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
