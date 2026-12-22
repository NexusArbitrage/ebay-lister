"""Vinted via the Dotb Public REST API v1 (roadmap P2-12) — READ-ONLY in Phase 1A.

Modules:

* :mod:`app.services.vinted.errors` — typed failures (all ``AppError`` subclasses, so the API
  error envelope carries Dotb's own message);
* :mod:`app.services.vinted.transport` — the IPv4-pinned ``httpx`` client factory;
* :mod:`app.services.vinted.base` — the swappable :class:`VintedProvider` protocol (the four
  read methods Phase 1A uses plus the ten write stubs, which all raise);
* :mod:`app.services.vinted.signing` — Standard Webhooks HMAC-SHA256 signing/verification;
* :mod:`app.services.vinted.dotb` — the Dotb HTTP client (metered, retrying on 429/5xx);
* :mod:`app.services.vinted.factory` — the process-wide client singleton;
* :mod:`app.services.vinted.mapper` — **pure** payload → row mapping and the lifecycle rule;
* :mod:`app.services.vinted.sync` — ``sync_vinted``: accounts, orders, items, events, sweep;
* :mod:`app.services.vinted.invoicing` — Phase 1B: VAT resolution, payout apportionment,
  invoice/credit-note issue and the ledger queries (all local, 0 Dotb calls);
* :mod:`app.services.vinted.invoice_pdf` — the reportlab invoice / credit-note document;
* :mod:`app.services.vinted.bank_csv` — Phase 2A: the tolerant bank-statement CSV reader;
* :mod:`app.services.vinted.payouts` — Phase 2A: the cash-basis withdrawal ledger, the match
  proposer and the per-currency balance buckets (0 Dotb calls);
* :mod:`app.services.vinted.vat_summary` — Phase 2A: the cash-basis VAT summary by rate;
* :mod:`app.services.vinted.dispatch` — Phase 2B: the Vinted pick rows derived from the mirror
  (``dispatch_units`` on the ``VINTED`` channel) and the unlinked-item warning lines (0 Dotb
  calls).
"""

from __future__ import annotations

__all__: list[str] = []
