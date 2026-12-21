"""Standard Webhooks signing/verification for ``POST /vinted/webhooks/dotb`` (pure functions)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from app.services.vinted.errors import VintedWebhookSignatureError
from app.services.vinted.signing import (
    DEFAULT_TOLERANCE_SECONDS,
    compute_signature,
    sign_webhook,
    verify_webhook,
)

from vinted_factory import WEBHOOK_SECRET, event_payload

SECRET = WEBHOOK_SECRET
PLAIN_SECRET = base64.b64encode(b"another-32-byte-signing-secret!!").decode()
BODY = json.dumps(event_payload()).encode()


def test_a_signed_delivery_verifies() -> None:
    headers = sign_webhook(SECRET, webhook_id="msg-1", timestamp=1_800_000_000, body=BODY)

    verify_webhook(
        SECRET,
        webhook_id=headers["webhook-id"],
        timestamp=headers["webhook-timestamp"],
        signature=headers["webhook-signature"],
        body=BODY,
        now_seconds=1_800_000_000,
    )


def test_the_whsec_prefix_is_optional_on_the_secret() -> None:
    timestamp = int(time.time())
    signature = compute_signature(PLAIN_SECRET, webhook_id="msg-2", timestamp=timestamp, body=BODY)

    verify_webhook(
        f"whsec_{PLAIN_SECRET}",
        webhook_id="msg-2",
        timestamp=str(timestamp),
        signature=signature,
        body=BODY,
    )


def test_the_signature_is_hmac_sha256_over_id_timestamp_and_body() -> None:
    signature = compute_signature(SECRET, webhook_id="msg-3", timestamp=1_700_000_000, body=BODY)

    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    expected = hmac.new(key, b"msg-3.1700000000." + BODY, hashlib.sha256).digest()
    assert signature == f"v1,{base64.b64encode(expected).decode()}"


def test_a_stale_timestamp_is_rejected() -> None:
    old = int(time.time()) - DEFAULT_TOLERANCE_SECONDS - 60
    headers = sign_webhook(SECRET, webhook_id="msg-4", timestamp=old, body=BODY)

    with pytest.raises(VintedWebhookSignatureError) as excinfo:
        verify_webhook(
            SECRET,
            webhook_id=headers["webhook-id"],
            timestamp=headers["webhook-timestamp"],
            signature=headers["webhook-signature"],
            body=BODY,
        )

    assert excinfo.value.status_code == 401
    assert excinfo.value.details["reason"] == "stale_timestamp"


def test_a_tampered_body_is_rejected() -> None:
    timestamp = int(time.time())
    headers = sign_webhook(SECRET, webhook_id="msg-5", timestamp=timestamp, body=BODY)
    tampered = BODY.replace(b"order.status_changed", b"order.claim_opened")

    with pytest.raises(VintedWebhookSignatureError) as excinfo:
        verify_webhook(
            SECRET,
            webhook_id=headers["webhook-id"],
            timestamp=headers["webhook-timestamp"],
            signature=headers["webhook-signature"],
            body=tampered,
        )

    assert excinfo.value.details["reason"] == "signature_mismatch"


def test_a_wrong_secret_is_rejected() -> None:
    timestamp = int(time.time())
    headers = sign_webhook(
        f"whsec_{PLAIN_SECRET}", webhook_id="msg-6", timestamp=timestamp, body=BODY
    )

    with pytest.raises(VintedWebhookSignatureError):
        verify_webhook(
            SECRET,
            webhook_id=headers["webhook-id"],
            timestamp=headers["webhook-timestamp"],
            signature=headers["webhook-signature"],
            body=BODY,
        )


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("webhook_id", "missing_webhook_id"),
        ("timestamp", "missing_timestamp"),
        ("signature", "missing_signature"),
    ],
)
def test_missing_headers_are_rejected(missing: str, reason: str) -> None:
    timestamp = int(time.time())
    headers = sign_webhook(SECRET, webhook_id="msg-7", timestamp=timestamp, body=BODY)
    values = {
        "webhook_id": headers["webhook-id"],
        "timestamp": headers["webhook-timestamp"],
        "signature": headers["webhook-signature"],
    }
    values[missing] = ""

    with pytest.raises(VintedWebhookSignatureError) as excinfo:
        verify_webhook(SECRET, body=BODY, **values)

    assert excinfo.value.details["reason"] == reason


def test_a_non_numeric_timestamp_is_rejected() -> None:
    headers = sign_webhook(SECRET, webhook_id="msg-8", timestamp="soon", body=BODY)

    with pytest.raises(VintedWebhookSignatureError) as excinfo:
        verify_webhook(
            SECRET,
            webhook_id=headers["webhook-id"],
            timestamp=headers["webhook-timestamp"],
            signature=headers["webhook-signature"],
            body=BODY,
        )

    assert excinfo.value.details["reason"] == "bad_timestamp"


def test_one_valid_signature_among_several_is_enough() -> None:
    timestamp = int(time.time())
    headers = sign_webhook(SECRET, webhook_id="msg-9", timestamp=timestamp, body=BODY)
    combined = f"v1,bogus== {headers['webhook-signature']} v2,ignored"

    verify_webhook(
        SECRET,
        webhook_id=headers["webhook-id"],
        timestamp=headers["webhook-timestamp"],
        signature=combined,
        body=BODY,
    )


def test_a_secret_that_is_not_base64_is_rejected() -> None:
    with pytest.raises(VintedWebhookSignatureError) as excinfo:
        compute_signature("whsec_not base64!!", webhook_id="msg-10", timestamp=1, body=BODY)

    assert excinfo.value.details["reason"] == "secret_not_base64"
