"""Direct Xero integration (roadmap P2-9) — dormant by default, manual only.

Modules:

* :mod:`app.services.xero.errors` — typed failures (all ``AppError`` subclasses, so the API
  error envelope carries Xero's own message);
* :mod:`app.services.xero.payload` — **pure** document building: payout invoice/bill lines
  from the LMB40-LMB49 mapping, the LinkMyBooks split-month ``LMB46`` rollover pair, the
  reconciled CSV attachment name and the deterministic ``Idempotency-Key``;
* :mod:`app.services.xero.auth` — the OAuth token store with a process-wide lock around the
  rotating refresh token;
* :mod:`app.services.xero.client` — the thin HTTP client (``Xero-tenant-id``, attachments,
  idempotency header). It never calls ``GET /Journals``.
"""

from __future__ import annotations

__all__: list[str] = []
