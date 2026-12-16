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

#: The bare scope that grants the Commerce APIs — without it the category tree and item-aspect
#: lookups come back ``403 insufficient permissions``.
COMMERCE_SCOPE = "https://api.ebay.com/oauth/api_scope"

#: Promoted Listings (Sell Marketing API). A refresh token minted before P6 does not carry it
#: (eBay never widens an existing grant), so the manager falls back to the narrower tiers below
#: and publishing keeps working while ad management reports the re-auth it needs.
MARKETING_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.marketing"

#: Sell Finances (payouts, fee breakdown). Minted after P9: a refresh token created before it
#: gets a 409 ``FINANCES_SCOPE_MISSING`` from every ``/finances`` call instead of a bare 403.
FINANCES_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.finances"

#: The publisher-only scopes (Inventory, Account, Fulfillment).
SELL_SCOPES = (
    "https://api.ebay.com/oauth/api_scope/sell.inventory",
    "https://api.ebay.com/oauth/api_scope/sell.account",
    "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
)

#: Commerce + publisher scopes, the set every pre-P6 refresh token was minted with.
CORE_SCOPES = (COMMERCE_SCOPE, *SELL_SCOPES)

#: Commerce + publisher + Promoted Listings: the widest pre-P9 grant. It is its own tier so a
#: token that has ``sell.marketing`` but not ``sell.finances`` never falls back *past* Marketing
#: (which would silently drop Promoted Listings to make the Finances exchange succeed).
MARKETING_SCOPES = (*CORE_SCOPES, MARKETING_SCOPE)

#: Scopes sent with the refresh exchange (and requested by ``scripts/ebay_oauth_bootstrap.py``).
#: This is the widest tier: Commerce Taxonomy + publisher + Promoted Listings + Finances.
OAUTH_SCOPES = (*MARKETING_SCOPES, FINANCES_SCOPE)

#: Ordered fallback tiers for the refresh exchange. eBay only grants a subset of the scopes the
#: refresh token was minted with, and a token minted before a scope was added cannot be
#: "upgraded" in place — so the tiers are tried widest first: everything, then the pre-P9 grant
#: (with Marketing), then the pre-P6 core set, then the publisher-only set (a token minted
#: before Commerce Taxonomy existed).
SCOPE_TIERS: tuple[tuple[str, ...], ...] = (
    OAUTH_SCOPES,
    MARKETING_SCOPES,
    CORE_SCOPES,
    SELL_SCOPES,
)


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
        #: The scope tier the last successful exchange used — tells the UI whether the refresh
        #: token carries ``sell.marketing`` without spending a call (``None`` = not tried yet).
        self._granted_scopes: tuple[str, ...] | None = None
        self._lock = threading.Lock()

    # -- state ----------------------------------------------------------- #
    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def cached(self) -> AccessToken | None:
        """The token currently held in memory, expired or not (for ``/auth/status``)."""
        return self._token

    @property
    def granted_scopes(self) -> tuple[str, ...] | None:
        """The scope set the last exchange asked for successfully, or ``None`` before one."""
        return self._granted_scopes

    @property
    def has_marketing_scope(self) -> bool | None:
        """``True``/``False`` once a token exchange has run, ``None`` before the first one.

        Reading this never triggers an exchange: ``/auth/status`` must stay a 0-call poll.
        """
        if self._granted_scopes is None:
            return None
        return MARKETING_SCOPE in self._granted_scopes

    @property
    def has_finances_scope(self) -> bool | None:
        """``True``/``False`` once a token exchange has run, ``None`` before the first one.

        Reading this never triggers an exchange: ``/auth/status`` must stay a 0-call poll.
        """
        if self._granted_scopes is None:
            return None
        return FINANCES_SCOPE in self._granted_scopes

    def invalidate(self) -> None:
        """Forget the token so the next call re-exchanges (used after a 401).

        The granted scope set is kept: it is a property of the refresh token, not of the
        access token that just expired.
        """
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

        The widest scope tier is requested first. When eBay answers ``invalid_scope`` the refresh
        token predates one of the scopes (eBay never widens an existing grant), so the narrower
        tiers are tried in order: pre-P6 core scopes first, then the publisher-only set. The tier
        that worked is remembered on :attr:`granted_scopes`, so the UI can say which feature
        needs a re-minted token instead of leaving the owner with a bare ``403``.
        """
        first_error: EbayAuthError | None = None
        for index, scopes in enumerate(SCOPE_TIERS):
            try:
                token = self._post_token_request(scopes)
            except EbayAuthError as exc:
                if not exc.details.get("invalid_scope"):
                    raise
                if first_error is None:
                    first_error = exc
                if index == len(SCOPE_TIERS) - 1:
                    raise first_error from None
                logger.warning(
                    "The eBay refresh token rejected the scope tier %s: falling back to the "
                    "next narrower set (%s). Re-run scripts/ebay_oauth_bootstrap.py to widen it.",
                    " ".join(scopes),
                    " ".join(SCOPE_TIERS[index + 1]),
                )
                continue
            self._granted_scopes = tuple(scopes)
            return token
        raise first_error or EbayAuthError("eBay rejected every OAuth scope tier.")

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
                # token created before a scope was added cannot be "upgraded" in place.
                hint = (
                    f" The refresh token was minted without {COMMERCE_SCOPE}, and eBay only "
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
    "COMMERCE_SCOPE",
    "CORE_SCOPES",
    "DEFAULT_TOKEN_LIFETIME_SECONDS",
    "EXPIRY_SAFETY_MARGIN_SECONDS",
    "FINANCES_SCOPE",
    "MARKETING_SCOPE",
    "MARKETING_SCOPES",
    "OAUTH_SCOPES",
    "SCOPE_TIERS",
    "SELL_SCOPES",
    "AccessToken",
    "EbayAuthManager",
]
