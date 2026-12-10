"""One-time OAuth bootstrap: consent URL in, ``EBAY_REFRESH_TOKEN`` out.

eBay's refresh tokens are minted from an *authorization code*, which can only be obtained by a
human clicking "agree" in a browser. This script is that one manual step:

    python scripts/ebay_oauth_bootstrap.py            # prints the URL, asks for the code
    python scripts/ebay_oauth_bootstrap.py --url-only # just print the consent URL
    python scripts/ebay_oauth_bootstrap.py --code v^1.1#...  # non-interactive

The pasted code is exchanged immediately (1 eBay call) and the refresh token is printed for
``.env``. It is intentionally *not* written to a file: the owner decides where the secret
lives. ``EBAY_REDIRECT_URI`` must be the **RuName** from the developer console, not the raw URL.
"""

from __future__ import annotations

import argparse
import base64
import sys
from pathlib import Path
from urllib.parse import urlencode

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import Settings, get_settings  # noqa: E402
from app.services.ebay.auth import OAUTH_SCOPES  # noqa: E402
from app.services.ebay.transport import build_http_client  # noqa: E402

#: Scopes the publisher actually needs: the bare ``api_scope`` (Commerce Taxonomy: category tree +
#: item aspects) plus inventory, account and fulfillment. Single source of truth lives in
#: ``app/services/ebay/auth.py`` so the consent screen and the refresh exchange never diverge.
SCOPES = OAUTH_SCOPES

#: Consent host per environment (the token exchange itself always uses the API host).
CONSENT_HOSTS = {
    "production": "https://auth.ebay.com",
    "sandbox": "https://auth.sandbox.ebay.com",
}


def build_consent_url(settings: Settings) -> str:
    """The URL the owner opens in a browser to grant access."""
    host = CONSENT_HOSTS.get(settings.ebay_env, CONSENT_HOSTS["sandbox"])
    query = urlencode(
        {
            "client_id": settings.ebay_client_id,
            "response_type": "code",
            "redirect_uri": settings.ebay_redirect_uri,
            "scope": " ".join(SCOPES),
        }
    )
    return f"{host}/oauth2/authorize?{query}"


def exchange_code(settings: Settings, code: str) -> dict[str, object]:
    """Swap an authorization code for a refresh token (1 eBay call)."""
    credentials = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode()
    headers = {
        "Authorization": f"Basic {base64.b64encode(credentials).decode('ascii')}",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.ebay_redirect_uri,
    }
    # Same IPv4-pinned transport as the API client: this script hits the same eBay hosts.
    with build_http_client(timeout_seconds=settings.ebay_request_timeout_seconds) as http:
        response = http.post(
            settings.ebay_oauth_token_url,
            data=body,
            headers=headers,
        )
    if response.status_code >= 400:
        raise SystemExit(
            f"eBay rejected the authorization code (HTTP {response.status_code}):\n"
            f"{response.text[:500]}"
        )
    return dict(response.json())


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mint an eBay refresh token.")
    parser.add_argument("--url-only", action="store_true", help="print the consent URL and exit")
    parser.add_argument("--code", default=None, help="authorization code (skips the prompt)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = get_settings()

    missing = [
        name
        for name, value in (
            ("EBAY_CLIENT_ID", settings.ebay_client_id),
            ("EBAY_CLIENT_SECRET", settings.ebay_client_secret),
            ("EBAY_REDIRECT_URI", settings.ebay_redirect_uri),
        )
        if not str(value).strip()
    ]
    if missing:
        print(f"Missing configuration: {', '.join(missing)}")
        print("Fill them in backend/.env first (EBAY_REDIRECT_URI is the RuName).")
        return 2

    url = build_consent_url(settings)
    print(f"1. Open this URL, sign in to eBay ({settings.ebay_env}) and accept:\n\n{url}\n")
    if args.url_only:
        return 0

    code = args.code or input("2. Paste the authorization code: ").strip()
    if not code:
        print("No code supplied; nothing exchanged.")
        return 2

    payload = exchange_code(settings, code)
    refresh_token = str(payload.get("refresh_token") or "").strip()
    if not refresh_token:
        print("eBay did not return a refresh_token. Check the scopes on the consent screen.")
        print(payload)
        return 1

    expires_in_days = int(payload.get("refresh_token_expires_in") or 0) // 86_400
    print("\n3. Add these to backend/.env (then restart the API):\n")
    print(f"EBAY_REFRESH_TOKEN={refresh_token}")
    print(f"# valid for ~{expires_in_days} days")
    print("\nNext: python scripts/seed_ebay_cache.py --all")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
