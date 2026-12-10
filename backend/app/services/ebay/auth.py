"""OAuth refresh-token → access-token exchange, cached in memory.

eBay's OAuth2 application tokens last two hours. Refreshing on every call would double the
HTTP traffic of a publish run, so the token is cached until 60 seconds before it expires
(:data:`EXPIRY_SAFETY_MARGIN_SECONDS`) — long enough that a slow bulk call can never start
with a token that dies mid-flight.

The exchange is HTTP Basic (client id/secret) plus a form body, and the token endpoint is the
only URL that differs between production and sandbox.
"""

from __future__ import annotations

import base64
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.ebay.errors import EbayAuthError, EbayNotConfiguredError
from app.services.ebay.metering import CallTracker
from app.services.ebay.transport import build_http_client

logger = get_logger("ebay.auth")

#: Treat a token as expired this many seconds early (see module docstring).
EXPIRY_SAFETY_MARGIN_SECONDS = 60

#: Fallback when eBay omits ``expires_in`` (its documented lifetime is 7200s).
DEFAULT_TOKEN_LIFETIME_SECONDS = 7200

#: Scopes sent with the refresh exchange (and requested by ``scripts/ebay_oauth_bootstrap.py``).
#: The bare ``api_scope`` grants the Commerce APIs — without it the category tree and item-aspect
#: lookups come back ``403 insufficient permissions``; the ``sell.*`` scopes cover the publisher.
OAUTH_SCOPES = (
    "https://api.ebay.com/oauth/api_scope",
    "https://api.ebay.com/oauth/api_scope/sell.inventory",
    "https://api.ebay.com/oauth/api_scope/sell.account",
    "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
)

#: The publisher-only subset, used as a fallback for a refresh token that predates ``api_scope``
#: (eBay never widens an existing grant, so the token has to be re-minted to include it).
SELL_SCOPES = OAUTH_SCOPES[1:]


@dataclass(frozen=True, slots=True)
class AccessToken:
    """One cached access token plus the moment it stops being usable."""

    value: str
    expires_at: datetime
    lifetime_seconds: int

    def is_expired(self, now: datetime | None = None) -> bool:
        moment = now or datetime.now(UTC)
        return moment >= self.expires_at - timedelta(seconds=EXPIRY_SAFETY_MARGIN_SECONDS)

    def seconds_remaining(self, now: datetime | None = None) -> int:
        moment = now or datetime.now(UTC)
        return max(int((self.expires_at - moment).total_seconds()), 0)


class EbayAuthManager:
    """Owns the single access token shared by every :class:`EbayClient` call."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        http_client: httpx.Client | None = None,
        tracker: CallTracker | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http = http_client or build_http_client(
            timeout_seconds=self._settings.ebay_request_timeout_seconds
        )
        self._owns_http = http_client is None
        self.tracker = tracker or CallTracker()
        self._token: AccessToken | None = None
        self._lock = threading.Lock()

    # -- state ----------------------------------------------------------- #
    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def cached(self) -> AccessToken | None:
        """The token currently held in memory, expired or not (for ``/auth/status``)."""
        return self._token

    def invalidate(self) -> None:
        """Forget the token so the next call re-exchanges (used after a 401)."""
        with self._lock:
            self._token = None

    # -- token ----------------------------------------------------------- #
    def token(self, *, force: bool = False) -> str:
        """Return a usable access token, refreshing only when needed (or when forced)."""
        if not self._settings.ebay_configured:
            raise EbayNotConfiguredError()

        with self._lock:
            token = self._token
            if not force and token is not None and not token.is_expired():
                return token.value
            fresh = self._exchange()
            self._token = fresh
            return fresh.value

    def _exchange(self) -> AccessToken:
        """POST the refresh token and cache the result.

        The full scope list is requested first. When eBay answers ``invalid_scope`` the refresh
        token predates the Commerce scope (eBay never widens an existing grant), so the narrower
        ``sell.*`` set is requested once instead: publishing keeps working and the warning points
        at the one manual step that unlocks the Taxonomy calls.
        """
        try:
            return self._post_token_request(OAUTH_SCOPES)
        except EbayAuthError as exc:
            if not exc.details.get("invalid_scope"):
                raise
            logger.warning(
                "The eBay refresh token has no Commerce scope (%s): falling back to %s. "
                "Re-run scripts/ebay_oauth_bootstrap.py to enable category/aspect sync.",
                OAUTH_SCOPES[0],
                " ".join(SELL_SCOPES),
            )
            try:
                return self._post_token_request(SELL_SCOPES)
            except EbayAuthError:
                raise exc from None

    def _post_token_request(self, scopes: Sequence[str]) -> AccessToken:
        """One refresh-token exchange for exactly ``scopes`` (1 metered auth call)."""
        credentials = (
            f"{self._settings.ebay_client_id}:{self._settings.ebay_client_secret}".encode()
        )
        headers = {
            "Authorization": f"Basic {base64.b64encode(credentials).decode('ascii')}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        body = {
            "grant_type": "refresh_token",
            "refresh_token": self._settings.ebay_refresh_token,
            # eBay rejects the exchange unless the scope matches the refresh token's grant.
            "scope": " ".join(scopes),
        }

        url = self._settings.ebay_oauth_token_url
        self.tracker.record("oauth2/token", auth=True)
        try:
            response = self._http.post(url, data=body, headers=headers)
        except httpx.HTTPError as exc:
            raise EbayAuthError(
                f"Could not reach eBay's token endpoint: {exc}", details={"url": url}
            ) from exc

        if response.status_code >= 400:
            invalid_scope = "invalid_scope" in response.text
            hint = ""
            if invalid_scope:
                # eBay only grants a subset of the scopes the refresh token was minted with, so a
                # token created before the Commerce scope was added cannot be "upgraded" in place.
                hint = (
                    f" The refresh token was minted without {OAUTH_SCOPES[0]}, and eBay only "
                    "grants what the token was created with: re-run "
                    "scripts/ebay_oauth_bootstrap.py and replace EBAY_REFRESH_TOKEN."
                )
            raise EbayAuthError(
                "eBay rejected the OAuth refresh token "
                f"(HTTP {response.status_code}). Re-run scripts/ebay_oauth_bootstrap.py." + hint,
                details={
                    "url": url,
                    "http_status": response.status_code,
                    "body": response.text[:500],
                    "environment": self._settings.ebay_env,
                    "invalid_scope": invalid_scope,
                    "scopes": list(scopes),
                },
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise EbayAuthError(
                "eBay's token endpoint returned a non-JSON body.", details={"url": url}
            ) from exc

        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            raise EbayAuthError(
                "eBay's token response did not contain an access_token.", details={"url": url}
            )

        lifetime = int(payload.get("expires_in") or DEFAULT_TOKEN_LIFETIME_SECONDS)
        logger.info(
            "Exchanged eBay refresh token for an access token (%ss, %s scope(s), env=%s)",
            lifetime,
            len(scopes),
            self._settings.ebay_env,
        )
        return AccessToken(
            value=access_token,
            expires_at=datetime.now(UTC) + timedelta(seconds=lifetime),
            lifetime_seconds=lifetime,
        )


__all__ = [
    "DEFAULT_TOKEN_LIFETIME_SECONDS",
    "EXPIRY_SAFETY_MARGIN_SECONDS",
    "OAUTH_SCOPES",
    "SELL_SCOPES",
    "AccessToken",
    "EbayAuthManager",
]
