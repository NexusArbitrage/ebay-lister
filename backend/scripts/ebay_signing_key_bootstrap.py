"""One-time Key Management bootstrap: mint the UK/EU Sell Finances signing key.

eBay's Sell Finances API refuses unsigned requests from UK/EU accounts (RFC 9421 digital
signatures). The signing key is created through the Key Management API, which takes an
**Application** access token (``grant_type=client_credentials``), not the user refresh token:

    python scripts/ebay_signing_key_bootstrap.py            # asks for confirmation, then creates
    python scripts/ebay_signing_key_bootstrap.py --create   # non-interactive

It exchanges ``EBAY_CLIENT_ID`` + ``EBAY_CLIENT_SECRET`` for that token (1 call), calls
``POST /developer/key_management/v1/signing_key`` with ``signingKeyCipher=ED25519`` (1 call)
and prints ``EBAY_SIGNING_KEY_ID``, ``EBAY_SIGNING_JWE`` and ``EBAY_SIGNING_PRIVATE_KEY`` for
``.env``. Nothing is written to disk: the owner decides where the secret lives — and eBay
returns ``privateKey`` **only once**, so copy the output somewhere safe.
"""

from __future__ import annotations

import argparse
import base64
import sys
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import Settings, get_settings  # noqa: E402
from app.services.ebay.transport import build_http_client  # noqa: E402

#: Key Management path on the ``apiz`` host (the same host that serves Sell Finances).
SIGNING_KEY_PATH = "/developer/key_management/v1/signing_key"

#: The Application-token scope: Key Management is a client-credentials API.
APPLICATION_SCOPE = "https://api.ebay.com/oauth/api_scope"

#: The only cipher eBay accepts for Sell Finances signatures.
SIGNING_KEY_CIPHER = "ED25519"


def application_access_token(settings: Settings) -> str:
    """Mint a client-credentials Application token (1 eBay call).

    HTTP Basic with ``EBAY_CLIENT_ID:EBAY_CLIENT_SECRET`` against the token endpoint — the
    same credentials the refresh exchange uses, but the Application grant (no user context).
    """
    credentials = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode()
    headers = {
        "Authorization": f"Basic {base64.b64encode(credentials).decode('ascii')}",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    body = {"grant_type": "client_credentials", "scope": APPLICATION_SCOPE}
    with build_http_client(timeout_seconds=settings.ebay_request_timeout_seconds) as http:
        response = http.post(settings.ebay_oauth_token_url, data=body, headers=headers)
    if response.status_code >= 400:
        raise SystemExit(
            f"eBay rejected the client-credentials request (HTTP {response.status_code}):\n"
            f"{response.text[:500]}"
        )
    payload = response.json()
    token = str(payload.get("access_token") or "").strip() if isinstance(payload, dict) else ""
    if not token:
        raise SystemExit("eBay returned no access_token for the client-credentials grant.")
    return token


def create_signing_key(settings: Settings, access_token: str) -> dict[str, Any]:
    """Create the account's ED25519 signing key (1 eBay call)."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    url = f"{settings.ebay_key_management_api_base_url}{SIGNING_KEY_PATH}"
    with build_http_client(timeout_seconds=settings.ebay_request_timeout_seconds) as http:
        response = http.post(url, json={"signingKeyCipher": SIGNING_KEY_CIPHER}, headers=headers)
    if response.status_code >= 400:
        raise SystemExit(
            f"eBay refused to create the signing key (HTTP {response.status_code}):\n"
            f"{response.text[:500]}"
        )
    payload = response.json()
    return dict(payload) if isinstance(payload, dict) else {}


def env_line(name: str, value: str) -> str:
    """One ``.env`` line; PEM newlines become literal ``\\n`` so the value stays on one line."""
    cleaned = value.strip()
    if "\n" in cleaned or "\r" in cleaned:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
    return f"{name}={cleaned}"


def _first(payload: dict[str, Any], *keys: str) -> str:
    """The first non-blank string among ``keys`` (case-insensitive — eBay varies the casing)."""
    lowered = {str(key).lower(): value for key, value in payload.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create the eBay Ed25519 signing key.")
    parser.add_argument(
        "--create",
        action="store_true",
        help="create the key without asking for confirmation",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = get_settings()

    missing = [
        name
        for name, value in (
            ("EBAY_CLIENT_ID", settings.ebay_client_id),
            ("EBAY_CLIENT_SECRET", settings.ebay_client_secret),
        )
        if not str(value).strip()
    ]
    if missing:
        print(f"Missing configuration: {', '.join(missing)}")
        print("Fill them in backend/.env first (Key Management uses an Application token).")
        return 2

    if not args.create:
        print(
            "About to create an ED25519 signing key on "
            f"{settings.ebay_key_management_api_base_url} ({settings.ebay_env})."
        )
        print("eBay shows the private key once and the script cannot recover it later.")
        if input("Type 'yes' to continue: ").strip().lower() != "yes":
            print("Nothing created.")
            return 2

    token = application_access_token(settings)
    payload = create_signing_key(settings, token)
    key_id = _first(payload, "signingKeyId", "keyId", "id")
    jwe = _first(payload, "jwe")
    private_key = _first(payload, "privateKey", "private_key")
    if not jwe or not private_key:
        print("eBay did not return a JWE + privateKey. Raw response:")
        print(payload)
        return 1

    print("\nAdd these to backend/.env (then restart the API):\n")
    if key_id:
        print(env_line("EBAY_SIGNING_KEY_ID", key_id))
    print(env_line("EBAY_SIGNING_JWE", jwe))
    print(env_line("EBAY_SIGNING_PRIVATE_KEY", private_key))
    print(
        "\neBay will NOT show the private key again: copy the lines above somewhere safe.\n"
        "Next: restart the API, then run a Finances sync."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
