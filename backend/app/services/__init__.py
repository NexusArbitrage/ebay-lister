"""Domain services.

Step 2 ships the SKU/label module: :mod:`app.services.sku_service` (number allocation,
batches, voiding), :mod:`app.services.qr_service` (encode/decode) and
:mod:`app.services.label_service` (printable PDF sheets).
"""

from __future__ import annotations

__all__ = ["label_service", "qr_service", "sku_service"]
