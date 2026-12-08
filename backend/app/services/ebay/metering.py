"""The call meter — every outbound eBay HTTP request passes through here.

PLAN.md makes call efficiency a first-class, *observable* property: a run must spend
``3 × ⌈N/25⌉`` API calls and record that number honestly on ``publish_runs.actual_ebay_calls``.
The meter is what makes that verifiable — and, in tests, it is how "0 network calls" is
proven rather than assumed.

Two counters, on purpose:

* ``api_calls`` — Sell/Taxonomy requests. This is what a publish run is estimated against.
* ``auth_calls`` — OAuth token exchanges. Necessary occasionally, but *not* a publish call,
  so counting them separately keeps ``estimated == actual`` true while still surfacing them.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass
class CallTracker:
    """Mutable per-run (or per-client) tally of outbound requests."""

    api_calls: int = 0
    auth_calls: int = 0
    #: Every HTTP request attempted, retries included (``api_calls + auth_calls``).
    requests: int = 0
    by_endpoint: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def record(self, endpoint: str, *, auth: bool = False) -> None:
        """Count one HTTP request against ``endpoint``."""
        with self._lock:
            self.requests += 1
            if auth:
                self.auth_calls += 1
                key = "oauth2/token"
            else:
                self.api_calls += 1
                key = endpoint
            self.by_endpoint[key] = self.by_endpoint.get(key, 0) + 1

    def reset(self) -> None:
        """Zero every counter (a retry run wants a clean ledger)."""
        with self._lock:
            self.api_calls = 0
            self.auth_calls = 0
            self.requests = 0
            self.by_endpoint.clear()

    def calls_to(self, endpoint: str) -> int:
        with self._lock:
            return self.by_endpoint.get(endpoint, 0)


__all__ = ["CallTracker"]
