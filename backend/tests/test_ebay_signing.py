"""RFC 9421 (Ed25519) request signing for the UK/EU Sell Finances API.

The signature base is pinned byte-for-byte (it is what eBay rebuilds to verify), and every
header set is checked by verifying the Ed25519 signature against the test key's public half —
not by trusting the signer's own view of what it produced.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from app.services.ebay import signing
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ebay_factory import make_settings, make_signing_key, signature_created, verify_signature

URL = "https://apiz.ebay.com/sell/finances/v1/payout"
QUERY_URL = f"{URL}?limit=100&offset=0"
CREATED = 1_700_000_000


def test_the_signature_base_is_byte_for_byte_rfc_9421() -> None:
    base = signing.build_signature_base(
        "get",
        QUERY_URL,
        created=CREATED,
        jwe="header.payload.signature",
    )

    assert base == (
        '"x-ebay-signature-key": header.payload.signature\n'
        '"@method": GET\n'
        '"@path": /sell/finances/v1/payout\n'
        '"@authority": apiz.ebay.com\n'
        '"@signature-params": ("x-ebay-signature-key" "@method" "@path" "@authority");'
        "created=1700000000"
    )
    # No trailing newline and no query string in @path — both would break verification.
    assert not base.endswith("\n")
    assert "limit=100" not in base
    assert "sig1=" not in base


def test_a_body_adds_content_digest_first_and_as_a_covered_component() -> None:
    key = make_signing_key()
    body = b'{"signingKeyCipher": "ED25519"}'

    headers = signing.sign_request_headers(
        "POST", URL, jwe=key.jwe, private_key=key.private_key, body=body, created=CREATED
    )

    assert headers["Content-Digest"].startswith("sha-256=:")
    assert headers["Content-Digest"] == signing.content_digest(body)
    assert headers["Signature-Input"].startswith(
        'sig1=("content-digest" "x-ebay-signature-key" "@method" "@path" "@authority");'
    )
    base = signing.build_signature_base(
        "POST", URL, created=CREATED, jwe=key.jwe, body=body
    )
    assert base.splitlines()[0] == f'"content-digest": {signing.content_digest(body)}'
    verify_signature(key, "POST", URL, headers, body=body)


def test_signed_headers_carry_the_key_enforcement_flag_and_a_verifiable_signature() -> None:
    key = make_signing_key()

    headers = signing.sign_request_headers(
        "GET", QUERY_URL, jwe=key.jwe, private_key=key.private_key_b64, created=CREATED
    )

    assert headers["x-ebay-signature-key"] == key.jwe
    assert headers["x-ebay-enforce-signature"] == "true"
    assert headers["Signature"].startswith("sig1=:") and headers["Signature"].endswith(":")
    assert headers["Signature-Input"] == (
        'sig1=("x-ebay-signature-key" "@method" "@path" "@authority");created=1700000000'
    )
    assert "Content-Digest" not in headers
    verify_signature(key, "GET", QUERY_URL, headers)


def test_the_signer_stamps_created_from_its_injected_clock() -> None:
    key = make_signing_key()
    signer = signing.EbayRequestSigner(
        key.jwe, key.private_key_b64, clock=lambda: 1_700_000_123.9
    )

    headers = signer.headers("GET", URL)

    assert signer.jwe == key.jwe
    assert signature_created(headers) == 1_700_000_123
    verify_signature(key, "GET", URL, headers)


def test_the_signer_refuses_a_blank_jwe() -> None:
    key = make_signing_key()

    with pytest.raises(ValueError, match="JWE is blank"):
        signing.EbayRequestSigner("   ", key.private_key)


def test_load_private_key_accepts_der_base64_pem_and_escaped_pem() -> None:
    key = make_signing_key()
    pem = key.private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    escaped = pem.replace("\n", "\\n")

    for raw in (key.private_key_b64, pem, escaped):
        loaded = signing.load_private_key(raw)
        assert loaded.public_key().public_bytes_raw() == key.public_key.public_bytes_raw()


def test_load_private_key_rejects_blank_garbage_and_non_ed25519_keys() -> None:
    with pytest.raises(ValueError, match="blank"):
        signing.load_private_key("   ")
    with pytest.raises(ValueError, match="neither PEM nor base64"):
        signing.load_private_key("not a key")
    with pytest.raises(ValueError, match="could not be decoded"):
        signing.load_private_key("-----BEGIN PRIVATE KEY-----\ngarbage\n-----END PRIVATE KEY-----")

    other = ec.generate_private_key(ec.SECP256R1())
    other_der = other.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    with pytest.raises(ValueError, match="not an Ed25519"):
        signing.load_private_key(base64.b64encode(other_der).decode("ascii"))
    other_pem = other.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    with pytest.raises(ValueError, match="not an Ed25519"):
        signing.load_private_key(other_pem)


def test_signature_error_detection_distinguishes_scope_from_signature() -> None:
    assert signing.looks_like_signature_error([{"errorId": 215001, "message": "Missing header"}])
    assert signing.looks_like_signature_error([{"errorId": 215022}])
    assert signing.looks_like_signature_error([{"message": "Invalid digital signature"}])
    assert signing.looks_like_signature_error([], message="HTTP 403 signature required")
    assert not signing.looks_like_signature_error(
        [{"errorId": 1100, "message": "Insufficient permissions to fulfill the request."}],
        message="eBay GET sell/finances/v1/payout failed with HTTP 403: 1100: Insufficient",
    )
    assert not signing.looks_like_signature_error()


def test_signing_configuration_and_key_management_hosts() -> None:
    key = make_signing_key()

    sandbox = make_settings(ebay_env="sandbox")
    assert sandbox.ebay_key_management_api_base_url == "https://apiz.sandbox.ebay.com"
    assert sandbox.ebay_signing_configured is False
    assert make_settings(ebay_env="production").ebay_key_management_api_base_url == (
        "https://apiz.ebay.com"
    )
    assert make_settings(ebay_signing_jwe=key.jwe).ebay_signing_configured is False
    assert make_settings(ebay_signing_private_key=key.private_key_b64).ebay_signing_configured is (
        False
    )
    assert key.settings().ebay_signing_configured is True


def _bootstrap_module():
    """Import ``scripts/ebay_signing_key_bootstrap.py`` with the backend on ``sys.path``."""
    backend_root = str(Path(__file__).resolve().parents[1])
    if backend_root not in sys.path:
        sys.path.insert(0, backend_root)
    from scripts import ebay_signing_key_bootstrap

    return ebay_signing_key_bootstrap


def test_bootstrap_mints_a_client_credentials_token_and_creates_the_ed25519_key(
    monkeypatch,
) -> None:
    bootstrap = _bootstrap_module()
    key = make_signing_key()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/identity/v1/oauth2/token"):
            return httpx.Response(200, json={"access_token": "app-token", "expires_in": 7200})
        return httpx.Response(
            201,
            json={
                "signingKeyId": "KEY-123",
                "jwe": key.jwe,
                "privateKey": key.private_key_b64,
            },
        )

    monkeypatch.setattr(
        bootstrap,
        "build_http_client",
        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    settings = make_settings()

    token = bootstrap.application_access_token(settings)
    payload = bootstrap.create_signing_key(settings, token)

    assert token == "app-token"
    token_request, key_request = requests
    assert bootstrap.APPLICATION_SCOPE == "https://api.ebay.com/oauth/api_scope"
    assert token_request.url.host == "api.sandbox.ebay.com"
    assert token_request.url.path.endswith("/identity/v1/oauth2/token")
    assert token_request.headers["authorization"].startswith("Basic ")
    credentials = base64.b64decode(
        token_request.headers["authorization"].removeprefix("Basic ")
    ).decode("ascii")
    assert credentials == f"{settings.ebay_client_id}:{settings.ebay_client_secret}"
    form = parse_qs(token_request.content.decode())
    assert form["grant_type"] == ["client_credentials"]
    assert form["scope"] == [bootstrap.APPLICATION_SCOPE]

    assert key_request.url.host == "apiz.sandbox.ebay.com"
    assert key_request.url.path == "/developer/key_management/v1/signing_key"
    assert key_request.headers["authorization"] == "Bearer app-token"
    assert json.loads(key_request.content) == {"signingKeyCipher": "ED25519"}
    assert payload["jwe"] == key.jwe
    assert payload["signingKeyId"] == "KEY-123"


def test_bootstrap_main_prints_escaped_env_lines(monkeypatch, capsys) -> None:
    bootstrap = _bootstrap_module()
    key = make_signing_key()
    pem = key.private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/identity/v1/oauth2/token"):
            return httpx.Response(200, json={"access_token": "app-token"})
        return httpx.Response(
            201,
            json={"signingKeyId": "KEY-123", "jwe": key.jwe, "privateKey": pem},
        )

    monkeypatch.setattr(
        bootstrap,
        "build_http_client",
        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(bootstrap, "get_settings", lambda: make_settings())

    assert bootstrap.main(["--create"]) == 0

    out = capsys.readouterr().out
    assert "EBAY_SIGNING_KEY_ID=KEY-123" in out
    assert f"EBAY_SIGNING_JWE={key.jwe}" in out
    key_line = next(
        line for line in out.splitlines() if line.startswith("EBAY_SIGNING_PRIVATE_KEY=")
    )
    # PEM pasted into .env must stay on one line: newlines become literal ``\n``.
    assert "\\n" in key_line
    assert key_line.count("\\n") == pem.strip().count("\n")
    assert key_line.endswith("-----END PRIVATE KEY-----")
    assert "NOT show the private key again" in out


def test_bootstrap_requires_only_the_client_credentials(monkeypatch, capsys) -> None:
    bootstrap = _bootstrap_module()
    monkeypatch.setattr(
        bootstrap, "get_settings", lambda: make_settings(ebay_client_secret="")
    )

    assert bootstrap.main(["--create"]) == 2
    assert "Missing configuration: EBAY_CLIENT_SECRET" in capsys.readouterr().out


def test_bootstrap_confirmation_declines_without_creating_a_key(monkeypatch, capsys) -> None:
    bootstrap = _bootstrap_module()
    monkeypatch.setattr(bootstrap, "get_settings", lambda: make_settings())
    monkeypatch.setattr("builtins.input", lambda prompt="": "no")

    assert bootstrap.main([]) == 2
    out = capsys.readouterr().out
    assert "Nothing created." in out
    assert f"{make_settings().ebay_key_management_api_base_url}" in out
