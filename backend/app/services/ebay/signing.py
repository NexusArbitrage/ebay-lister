"""eBay UK/EU request signing — RFC 9421 message signatures for the Sell Finances API.

eBay requires every Sell Finances call from a UK/EU account to carry an Ed25519 signature
minted from the account's Key Management signing key. The headers are:

* ``x-ebay-signature-key`` — the JWE eBay returned when the key was created (and the covered
  component that names the key to the verifier);
* ``x-ebay-enforce-signature: true`` — tells eBay's gateway to enforce verification;
* ``Signature-Input`` / ``Signature`` — the RFC 9421 parameters and signature (``sig1``);
* ``Content-Digest`` (RFC 9530) — only when the request carries a body.

The signature base is deterministic, which is what the tests pin byte-for-byte::

    "x-ebay-signature-key": <jwe>
    "@method": GET
    "@path": /sell/finances/v1/payout
    "@authority": apiz.ebay.com
    "@signature-params": ("x-ebay-signature-key" "@method" "@path" "@authority");created=1700000000

Note ``@path`` never carries the query string and the base has **no trailing newline**; the
``@signature-params`` value omits the ``sig1=`` label that the ``Signature-Input`` header
keeps. :func:`load_private_key` accepts both forms eBay can hand back: raw base64 PKCS#8 DER
(the exact ``privateKey`` from ``createSigningKey``) and PEM (with literal ``\\n`` when pasted
from a ``.env`` file).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

#: RFC 9421 label used by every header this module emits.
SIGNATURE_LABEL: Final = "sig1"

#: Header carrying the JWE eBay minted for the signing key (also a covered component).
SIGNATURE_KEY_HEADER: Final = "x-ebay-signature-key"

#: Tells eBay's gateway to enforce the signature on this request.
ENFORCE_SIGNATURE_HEADER: Final = "x-ebay-enforce-signature"

#: RFC 9530 body digest plus the RFC 9421 signature headers.
CONTENT_DIGEST_HEADER: Final = "Content-Digest"
SIGNATURE_INPUT_HEADER: Final = "Signature-Input"
SIGNATURE_HEADER: Final = "Signature"

#: Covered components for a bodyless request (GET), in ``@signature-params`` order.
GET_COVERED_COMPONENTS: Final[tuple[str, ...]] = (
    "x-ebay-signature-key",
    "@method",
    "@path",
    "@authority",
)

#: Covered components when the request carries a body: the digest is listed first.
BODY_COVERED_COMPONENTS: Final[tuple[str, ...]] = ("content-digest", *GET_COVERED_COMPONENTS)

#: eBay's error-id block for digital-signature failures (``215001`` = missing header, ...).
SIGNATURE_ERROR_ID_RANGE: Final = range(215000, 216000)

#: How a PEM key looks when it was pasted into a ``.env`` file (newlines escaped).
_ESCAPED_NEWLINE = "\\n"


def load_private_key(raw: str) -> Ed25519PrivateKey:
    """Load eBay's Ed25519 signing key from base64 PKCS#8 DER or full PEM.

    ``createSigningKey`` returns ``privateKey`` as a single base64 string of PKCS#8 DER; a key
    pasted as PEM into ``.env`` keeps its newlines as literal ``\\n``. Both load here, and
    anything that is not an Ed25519 key is refused loudly instead of failing at sign time.
    """
    text = (raw or "").strip()
    if not text:
        raise ValueError("The eBay signing private key is blank.")
    if _ESCAPED_NEWLINE in text:
        text = text.replace(_ESCAPED_NEWLINE, "\n")
    if text.startswith("-----BEGIN"):
        try:
            key = serialization.load_pem_private_key(text.encode("ascii"), password=None)
        except (ValueError, TypeError, UnicodeEncodeError) as exc:
            raise ValueError("The eBay signing private key could not be decoded.") from exc
    else:
        compact = "".join(text.split())
        try:
            der = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(
                "The eBay signing private key is neither PEM nor base64 PKCS#8 DER."
            ) from exc
        try:
            key = serialization.load_der_private_key(der, password=None)
        except (ValueError, TypeError) as exc:
            raise ValueError("The eBay signing private key could not be decoded.") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("The eBay signing private key is not an Ed25519 key.")
    return key


def content_digest(body: bytes) -> str:
    """RFC 9530 ``sha-256=:<base64(sha256(body))>:`` for the request body."""
    digest = hashlib.sha256(body).digest()
    return f"sha-256=:{base64.b64encode(digest).decode('ascii')}:"


def covered_components(body: bytes | None = None) -> tuple[str, ...]:
    """The covered-component list: ``content-digest`` joins (first) only with a body."""
    return BODY_COVERED_COMPONENTS if body else GET_COVERED_COMPONENTS


def signature_params(components: Sequence[str], created: int) -> str:
    """``(\"x-ebay-signature-key\" \"@method\" \"@path\" \"@authority\");created=<ts>``.

    No ``sig1=`` label: the ``Signature-Input`` header adds it, the signature base does not.
    """
    listed = " ".join(f'"{name}"' for name in components)
    return f"({listed});created={int(created)}"


def build_signature_base(
    method: str,
    url: str,
    *,
    created: int,
    jwe: str,
    body: bytes | None = None,
) -> str:
    """The exact US-ASCII RFC 9421 signature base for one request (no trailing newline)."""
    parts = urlsplit(url)
    path = parts.path or "/"
    authority = parts.netloc or (parts.hostname or "")
    lines: list[str] = []
    if body:
        lines.append(f'"content-digest": {content_digest(body)}')
    lines.append(f'"{SIGNATURE_KEY_HEADER}": {jwe.strip()}')
    lines.append(f'"@method": {method.strip().upper()}')
    lines.append(f'"@path": {path}')
    lines.append(f'"@authority": {authority}')
    params = signature_params(covered_components(body), created)
    lines.append(f'"@signature-params": {params}')
    return "\n".join(lines)


def sign_request_headers(
    method: str,
    url: str,
    *,
    jwe: str,
    private_key: str | Ed25519PrivateKey,
    body: bytes | None = None,
    created: int | None = None,
) -> dict[str, str]:
    """All headers eBay verifies: key JWE, enforcement flag, digest, inputs and signature."""
    key = (
        private_key
        if isinstance(private_key, Ed25519PrivateKey)
        else load_private_key(private_key)
    )
    moment = int(time.time()) if created is None else int(created)
    base = build_signature_base(method, url, created=moment, jwe=jwe, body=body)
    encoded = base64.b64encode(key.sign(base.encode("ascii"))).decode("ascii")
    params = signature_params(covered_components(body), moment)
    headers = {
        SIGNATURE_INPUT_HEADER: f"{SIGNATURE_LABEL}={params}",
        SIGNATURE_HEADER: f"{SIGNATURE_LABEL}=:{encoded}:",
        SIGNATURE_KEY_HEADER: jwe.strip(),
        ENFORCE_SIGNATURE_HEADER: "true",
    }
    if body:
        headers[CONTENT_DIGEST_HEADER] = content_digest(body)
    return headers


def looks_like_signature_error(
    errors: Sequence[Mapping[str, Any]] = (), *, message: str = ""
) -> bool:
    """``True`` when an eBay 403 body is about the digital signature, not the OAuth scope.

    eBay's signature failures use the ``215000``–``215999`` error-id block (``215001`` is the
    missing ``x-ebay-signature-key`` header). The text check catches responses that arrive
    without a numeric id; a gateway page quoting "signature" is covered via ``message``.
    """
    for error in errors:
        raw_id = error.get("errorId", error.get("code"))
        try:
            error_id: int | None = int(str(raw_id).strip()) if raw_id is not None else None
        except (TypeError, ValueError):
            error_id = None
        if error_id is not None and error_id in SIGNATURE_ERROR_ID_RANGE:
            return True
        text = " ".join(
            str(error.get(field) or "") for field in ("message", "longMessage")
        ).lower()
        if "signature" in text:
            return True
    return "signature" in str(message or "").lower()


class EbayRequestSigner:
    """One configured Ed25519 signing key, reused across requests."""

    def __init__(
        self,
        jwe: str,
        private_key: str | Ed25519PrivateKey,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._jwe = (jwe or "").strip()
        if not self._jwe:
            raise ValueError("The eBay signing JWE is blank.")
        self._key = (
            private_key
            if isinstance(private_key, Ed25519PrivateKey)
            else load_private_key(private_key)
        )
        self._clock = clock

    @property
    def jwe(self) -> str:
        """The configured JWE (sent as ``x-ebay-signature-key``)."""
        return self._jwe

    def headers(self, method: str, url: str, body: bytes | None = None) -> dict[str, str]:
        """Signature headers for one outgoing request, stamped with the current time."""
        return sign_request_headers(
            method,
            url,
            jwe=self._jwe,
            private_key=self._key,
            body=body,
            created=int(self._clock()),
        )


__all__ = [
    "BODY_COVERED_COMPONENTS",
    "CONTENT_DIGEST_HEADER",
    "ENFORCE_SIGNATURE_HEADER",
    "GET_COVERED_COMPONENTS",
    "SIGNATURE_ERROR_ID_RANGE",
    "SIGNATURE_HEADER",
    "SIGNATURE_INPUT_HEADER",
    "SIGNATURE_KEY_HEADER",
    "SIGNATURE_LABEL",
    "EbayRequestSigner",
    "build_signature_base",
    "content_digest",
    "covered_components",
    "load_private_key",
    "looks_like_signature_error",
    "sign_request_headers",
    "signature_params",
]
