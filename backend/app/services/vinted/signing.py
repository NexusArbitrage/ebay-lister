"""Standard Webhooks signing and verification for ``POST /vinted/webhooks/dotb``.

Dotb signs every webhook delivery the
`Standard Webhooks <https://www.standardwebhooks.com>`_ way:

* headers ``webhook-id``, ``webhook-timestamp`` (unix seconds) and ``webhook-signature``
  (``v1,<base64>`` — a delivery may carry several space-separated signatures);
* the signature is HMAC-SHA256 over ``<webhook-id>.<webhook-timestamp>.<raw body>``, keyed
  with the base64-decoded part of the secret after ``whsec_``;
* old timestamps must be rejected (replay protection) and deliveries deduplicated on
  ``webhook-id``.

This module is **pure**: no settings, no network, no database — the receiver
(:mod:`app.api.v1.vinted`) reads the raw body and calls :func:`verify_webhook`, and the tests
build their deliveries with :func:`sign_webhook`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time

from app.services.vinted.errors import VintedWebhookSignatureError

WEBHOOK_ID_HEADER = "webhook-id"
WEBHOOK_TIMESTAMP_HEADER = "webhook-timestamp"
WEBHOOK_SIGNATURE_HEADER = "webhook-signature"

#: Standard Webhooks secrets are printed with this prefix; only the part after it is the key.
SECRET_PREFIX = "whsec_"
#: The one signature scheme Dotb emits.
SIGNATURE_VERSION = "v1"
#: Deliveries older (or newer) than this are refused as replays.
DEFAULT_TOLERANCE_SECONDS = 300


def _secret_key(secret: str) -> bytes:
    """The HMAC key: ``whsec_`` stripped, base64-decoded."""
    raw = secret.strip()
    if raw.startswith(SECRET_PREFIX):
        raw = raw[len(SECRET_PREFIX):]
    raw = raw.strip()
    if not raw:
        raise VintedWebhookSignatureError(
            "The Dotb webhook signing secret is empty.",
            details={"reason": "empty_secret"},
        )
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VintedWebhookSignatureError(
            "The Dotb webhook signing secret is not valid base64.",
            details={"reason": "secret_not_base64"},
        ) from exc
    if not key:
        raise VintedWebhookSignatureError(
            "The Dotb webhook signing secret decoded to an empty key.",
            details={"reason": "empty_secret"},
        )
    return key


def compute_signature(
    secret: str,
    *,
    webhook_id: str,
    timestamp: int | str,
    body: bytes,
) -> str:
    """``v1,<base64>`` for one delivery — the value of the ``webhook-signature`` header."""
    key = _secret_key(secret)
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return f"{SIGNATURE_VERSION},{base64.b64encode(digest).decode('ascii')}"


def sign_webhook(
    secret: str,
    *,
    webhook_id: str,
    timestamp: int | str,
    body: bytes,
) -> dict[str, str]:
    """The three Standard Webhooks headers for one delivery (tests and fixtures)."""
    return {
        WEBHOOK_ID_HEADER: webhook_id,
        WEBHOOK_TIMESTAMP_HEADER: str(timestamp),
        WEBHOOK_SIGNATURE_HEADER: compute_signature(
            secret, webhook_id=webhook_id, timestamp=timestamp, body=body
        ),
    }


def verify_webhook(
    secret: str,
    *,
    webhook_id: str,
    timestamp: str,
    signature: str,
    body: bytes,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now_seconds: float | None = None,
) -> None:
    """Raise :class:`VintedWebhookSignatureError` unless the delivery verifies.

    Checks, in order: the three headers are present, the timestamp is fresh (within
    ``tolerance_seconds`` of now) and at least one ``v1`` signature matches the HMAC of the
    exact raw body. The comparison is constant-time.
    """
    if not webhook_id.strip():
        raise VintedWebhookSignatureError(
            "The webhook delivery has no webhook-id header.",
            details={"reason": "missing_webhook_id"},
        )
    if not timestamp.strip():
        raise VintedWebhookSignatureError(
            "The webhook delivery has no webhook-timestamp header.",
            details={"reason": "missing_timestamp"},
        )
    if not signature.strip():
        raise VintedWebhookSignatureError(
            "The webhook delivery has no webhook-signature header.",
            details={"reason": "missing_signature"},
        )
    try:
        sent_at = int(timestamp.strip())
    except ValueError as exc:
        raise VintedWebhookSignatureError(
            "The webhook-timestamp header is not unix seconds.",
            details={"reason": "bad_timestamp", "timestamp": timestamp},
        ) from exc
    current = time.time() if now_seconds is None else float(now_seconds)
    if abs(current - sent_at) > max(0, int(tolerance_seconds)):
        raise VintedWebhookSignatureError(
            "The webhook delivery is too old (or too far in the future).",
            details={"reason": "stale_timestamp", "timestamp": sent_at, "now": int(current)},
        )

    expected = compute_signature(secret, webhook_id=webhook_id, timestamp=sent_at, body=body)
    expected_digest = base64.b64decode(expected.split(",", 1)[1])
    matched = False
    for candidate in (part.strip() for part in signature.split()):
        if not candidate:
            continue
        version, _, digest = candidate.partition(",")
        if version != SIGNATURE_VERSION or not digest:
            continue
        # A malformed base64 candidate can never match; skip it rather than fail the rest.
        try:
            decoded = base64.b64decode(digest, validate=True)
        except (binascii.Error, ValueError):
            continue
        if hmac.compare_digest(decoded, expected_digest):
            matched = True
            break
    if not matched:
        raise VintedWebhookSignatureError(
            "The webhook delivery signature does not match the configured secret.",
            details={"reason": "signature_mismatch"},
        )


__all__ = [
    "DEFAULT_TOLERANCE_SECONDS",
    "SECRET_PREFIX",
    "SIGNATURE_VERSION",
    "WEBHOOK_ID_HEADER",
    "WEBHOOK_SIGNATURE_HEADER",
    "WEBHOOK_TIMESTAMP_HEADER",
    "compute_signature",
    "sign_webhook",
    "verify_webhook",
]
