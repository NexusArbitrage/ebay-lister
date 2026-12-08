"""Logging setup.

A single stdout handler with a compact, greppable format. ``configure_logging`` is
idempotent so it can be called from both the app factory and standalone scripts.
"""

from __future__ import annotations

import logging
import sys

LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_HANDLER_MARKER = "_ebay_lister_handler"

#: Third-party loggers we keep at WARNING unless debugging.
_NOISY_LOGGERS = ("uvicorn.access", "sqlalchemy.engine.Engine")


def configure_logging(level: str | None = None, *, force: bool = False) -> None:
    """Configure root logging. Safe to call multiple times."""
    resolved_level = (level or "INFO").upper()

    root = logging.getLogger()
    if force:
        for handler in list(root.handlers):
            root.removeHandler(handler)

    if not any(getattr(handler, _HANDLER_MARKER, False) for handler in root.handlers):
        handler = logging.StreamHandler(stream=sys.stdout)
        handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT))
        setattr(handler, _HANDLER_MARKER, True)
        root.addHandler(handler)

    root.setLevel(resolved_level)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.WARNING, root.level))


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced application logger."""
    return logging.getLogger(name if name.startswith("app") else f"app.{name}")
