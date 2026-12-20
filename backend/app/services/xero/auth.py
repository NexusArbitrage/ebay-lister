"""Xero OAuth 2.0 — connect, store and refresh tokens behind a process-wide lock.

Xero rotates the **refresh token** on every refresh: the old one is revoked the moment a new
pair is issued. Two concurrent requests refreshing with the same stored token would therefore
race and one of them would revoke the other's brand-new token, leaving the connection dead.
Every refresh is consequently serialised by :data:`_REFRESH_LOCK` (a module-level
``threading.Lock``) and re-reads the connection row *inside* the lock, so the second waiter
sees the fresh token and returns it without calling Xero at all.

Tokens live in ``xero_connections`` (one linked organisation). The OAuth ``state`` values are
kept in a short-lived in-memory map (:func:`issue_state` / :func:`consume_state`) — this is a
local, single-process app and the state only has to survive the browser redirect.
"""

from __future__ import annotations

import base64
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.base import session_scope, utcnow
from app.models.xero import XeroConnection
from app.services.ebay.transport import build_http_client
from app.services.xero.errors import (
    XeroAuthError,
    XeroNotConfiguredError,
    XeroNotConnectedError,
)

logger = get_logger("xero.auth")

#: Refresh this many seconds before Xero says the access token expires.
EXPIRY_SAFETY_MARGIN_SECONDS = 60

#: Xero's documented access-token lifetime when ``expires_in`` is absent (30 minutes).
DEFAULT_TOKEN_LIFETIME_SECONDS = 1800

#: How long an OAuth ``state`` value stays valid (10 minutes).
STATE_TTL_SECONDS = 600

#: Serialises refresh-token rotation for the whole process (see the module docstring).
_REFRESH_LOCK = threading.Lock()

#: Guards the pending-state map only.
_STATE_LOCK = threading.Lock()
_PENDING_STATES: dict[str, float] = {}


@dataclass(frozen=True, slots=True)
class XeroTokenSet:
    """One token-endpoint answer: access + refresh token, lifetime and granted scopes."""

    access_token: str
    refresh_token: str
    expires_in: int
    scope: str


def issue_state() -> str:
    """Create and remember a fresh OAuth ``state`` value."""
    state = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _STATE_LOCK:
        for key, expires in list(_PENDING_STATES.items()):
            if expires <= now:
                _PENDING_STATES.pop(key, None)
        _PENDING_STATES[state] = now + STATE_TTL_SECONDS
    return state


def consume_state(state: str | None) -> bool:
    """``True`` when ``state`` was issued by :func:`issue_state` and has not expired."""
    token = (state or "").strip()
    if not token:
        return False
    now = time.monotonic()
    with _STATE_LOCK:
        expires = _PENDING_STATES.pop(token, None)
    return expires is not None and expires > now


def _token_set(payload: Mapping[str, Any], *, previous_refresh: str | None) -> XeroTokenSet:
    access_token = str(payload.get("access_token") or "").strip()
    if not access_token:
        raise XeroAuthError("Xero's token response did not contain an access_token.")
    refresh_token = str(payload.get("refresh_token") or previous_refresh or "").strip()
    if not refresh_token:
        raise XeroAuthError("Xero's token response did not contain a refresh_token.")
    try:
        expires_in = int(payload.get("expires_in") or DEFAULT_TOKEN_LIFETIME_SECONDS)
    except (TypeError, ValueError):
        expires_in = DEFAULT_TOKEN_LIFETIME_SECONDS
    return XeroTokenSet(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=expires_in,
        scope=str(payload.get("scope") or "").strip(),
    )


class XeroAuthManager:
    """Builds the authorize URL, exchanges codes and hands out valid access tokens."""

    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._http = http_client or build_http_client(
            timeout_seconds=float(settings.xero_request_timeout_seconds)
        )

    # --- configuration / authorize ---------------------------------------- #
    def _require_configured(self) -> None:
        if not self._settings.xero_configured:
            raise XeroNotConfiguredError()

    def authorize_url(self, state: str) -> str:
        """The Xero login URL the browser is sent to (granular scopes, ``state`` echoed)."""
        self._require_configured()
        params = {
            "response_type": "code",
            "client_id": self._settings.xero_client_id,
            "redirect_uri": self._settings.xero_redirect_uri,
            "scope": " ".join(self._settings.xero_scope_list),
            "state": state,
        }
        query = urlencode(params, quote_via=quote)
        return f"{self._settings.xero_authorize_url}?{query}"

    # --- token endpoint --------------------------------------------------- #
    def _basic_auth(self) -> str:
        credentials = (
            f"{self._settings.xero_client_id}:{self._settings.xero_client_secret}".encode()
        )
        return f"Basic {base64.b64encode(credentials).decode('ascii')}"

    def _post_token(
        self, data: Mapping[str, str], *, previous_refresh: str | None = None
    ) -> XeroTokenSet:
        self._require_configured()
        url = self._settings.xero_token_url
        headers = {
            "Authorization": self._basic_auth(),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        try:
            response = self._http.post(url, data=dict(data), headers=headers)
        except httpx.HTTPError as exc:
            raise XeroAuthError(
                f"Could not reach Xero's token endpoint: {exc}", details={"url": url}
            ) from exc
        if response.status_code >= 400:
            raise XeroAuthError(
                f"Xero rejected the OAuth token request (HTTP {response.status_code}).",
                details={
                    "url": url,
                    "http_status": response.status_code,
                    "body": response.text[:500],
                    "grant_type": data.get("grant_type"),
                },
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise XeroAuthError(
                "Xero's token endpoint returned a non-JSON body.", details={"url": url}
            ) from exc
        if not isinstance(payload, Mapping):
            raise XeroAuthError(
                "Xero's token endpoint returned an unexpected body.", details={"url": url}
            )
        return _token_set(payload, previous_refresh=previous_refresh)

    def exchange_code(self, code: str) -> XeroTokenSet:
        """Exchange the authorization ``code`` for the first token pair."""
        token = self._post_token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.xero_redirect_uri,
            }
        )
        logger.info("Exchanged a Xero authorization code for tokens (%ss)", token.expires_in)
        return token

    def fetch_tenants(self, access_token: str) -> list[dict[str, Any]]:
        """``GET /connections`` — the organisations this token can reach."""
        url = self._settings.xero_connections_url
        headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
        try:
            response = self._http.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise XeroAuthError(
                f"Could not reach Xero's connections endpoint: {exc}", details={"url": url}
            ) from exc
        if response.status_code >= 400:
            raise XeroAuthError(
                f"Xero refused GET /connections (HTTP {response.status_code}).",
                details={"url": url, "http_status": response.status_code},
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise XeroAuthError("Xero's connections endpoint returned a non-JSON body.") from exc
        if not isinstance(payload, list):
            return []
        return [item for item in payload if isinstance(item, dict)]

    # --- connection row ---------------------------------------------------- #
    @staticmethod
    def connection(db: Session) -> XeroConnection | None:
        """The linked organisation (the newest row), or ``None`` when not connected."""
        return db.scalars(
            select(XeroConnection).order_by(XeroConnection.connected_at.desc())
        ).first()

    def save_connection(
        self, db: Session, token: XeroTokenSet, tenant: Mapping[str, Any]
    ) -> XeroConnection:
        """Upsert the one linked organisation and store the fresh token pair."""
        tenant_id = str(tenant.get("tenantId") or tenant.get("id") or "").strip()
        if not tenant_id:
            raise XeroAuthError("Xero did not return a tenantId for the connected organisation.")
        # One linked organisation at a time: a reconnect to another tenant replaces the old row.
        db.execute(delete(XeroConnection).where(XeroConnection.tenant_id != tenant_id))
        row = db.scalars(
            select(XeroConnection).where(XeroConnection.tenant_id == tenant_id)
        ).first()
        expires_at = utcnow() + timedelta(seconds=token.expires_in)
        if row is None:
            row = XeroConnection(tenant_id=tenant_id, connected_at=utcnow())
            db.add(row)
        row.tenant_name = str(tenant.get("tenantName") or "").strip() or None
        row.tenant_type = str(tenant.get("tenantType") or "").strip() or None
        row.access_token = token.access_token
        row.refresh_token = token.refresh_token
        row.token_expires_at = expires_at
        row.scopes = token.scope or " ".join(self._settings.xero_scope_list)
        row.last_error = None
        row.updated_at = utcnow()
        db.flush()
        logger.info("Linked Xero organisation %s (%s)", row.tenant_name or "?", tenant_id)
        return row

    @staticmethod
    def unlink(db: Session) -> int:
        """Forget the linked organisation (local only — no Xero call is made)."""
        result = db.execute(delete(XeroConnection))
        db.flush()
        return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    def _expires_soon(expires_at: datetime | None) -> bool:
        if expires_at is None:
            return True
        moment = expires_at.replace(tzinfo=UTC) if expires_at.tzinfo is None else expires_at
        return datetime.now(UTC) >= moment - timedelta(seconds=EXPIRY_SAFETY_MARGIN_SECONDS)

    # --- the guarded refresh --------------------------------------------- #
    def _refresh(self) -> tuple[str, str]:
        """Refresh under the process lock; a failure is recorded on the connection row."""
        try:
            with session_scope() as db:
                connection = self.connection(db)
                if connection is None:
                    raise XeroNotConnectedError()
                if not self._expires_soon(connection.token_expires_at):
                    return connection.access_token, connection.tenant_id
                token = self._post_token(
                    {"grant_type": "refresh_token", "refresh_token": connection.refresh_token},
                    previous_refresh=connection.refresh_token,
                )
                connection.access_token = token.access_token
                connection.refresh_token = token.refresh_token
                connection.token_expires_at = utcnow() + timedelta(seconds=token.expires_in)
                if token.scope:
                    connection.scopes = token.scope
                connection.last_refreshed_at = utcnow()
                connection.last_error = None
                connection.updated_at = utcnow()
                logger.info("Refreshed the Xero access token (%ss)", token.expires_in)
                return connection.access_token, connection.tenant_id
        except XeroAuthError as exc:
            try:
                with session_scope() as db:
                    connection = self.connection(db)
                    if connection is not None:
                        connection.last_error = exc.message
                        connection.updated_at = utcnow()
            except Exception:  # noqa: BLE001 - never mask the original auth failure
                logger.warning("Could not record the Xero refresh error", exc_info=True)
            raise

    def credentials(self) -> tuple[str, str]:
        """A valid ``(access_token, tenant_id)`` pair, refreshing under the process lock."""
        with session_scope() as db:
            connection = self.connection(db)
            if connection is None:
                raise XeroNotConnectedError()
            if not self._expires_soon(connection.token_expires_at):
                return connection.access_token, connection.tenant_id
        with _REFRESH_LOCK:
            # Re-read inside the lock: another thread may already have rotated the token.
            return self._refresh()


__all__ = [
    "DEFAULT_TOKEN_LIFETIME_SECONDS",
    "EXPIRY_SAFETY_MARGIN_SECONDS",
    "STATE_TTL_SECONDS",
    "XeroAuthManager",
    "XeroTokenSet",
    "consume_state",
    "issue_state",
]
