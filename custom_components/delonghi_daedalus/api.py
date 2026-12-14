"""Async client for the De'Longhi Daedalus cloud + LAN path.

Only implements what we need for initial Home Assistant integration:
    - Gigya login + JWT retrieval (cloud, one-shot at setup / on refresh)
    - LAN WebSocket AUTH handshake (recurring, per-coordinator-cycle)

Brewing commands are intentionally out of scope until we capture the exact
`Message` names from runtime (MITM or Dart AOT reverse).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
import ssl
from contextlib import suppress
from typing import Any

import aiohttp

from .const import GIGYA_API_KEY_PROD, GIGYA_BASE_URL, LAN_WS_PORT
from .gigya_auth import (
    GigyaAuthError,
    apikey_fingerprint,
    build_jwt_app_request,
    build_jwt_request_params,
    build_login_params,
    build_login_params_legacy,
    build_login_query,
    check_gigya_error,
    is_credential_error,
    is_session_error,
    is_transient_error,
    parse_jwt_response,
    parse_login_response,
)
from .lan_protocol import (
    LanAuthRejectedError,
    LanProtocolError,
    build_auth_frame,
    build_command_frame,
    build_lan_ws_url,
    generate_request_id,
    parse_auth_response,
    parse_message,
    validate_lan_host,
)
from .redact import get_logger, register_lan_host, sanitize_text

_LOGGER = get_logger(__name__)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)


def _augment_400093(message: str, api_key: str) -> str:
    """Append apiKey fingerprint when Gigya reports 400093 Invalid ApiKey.

    H-daedalus-4 (audit 2026-05-08): the live ticket on Issue #18 had no
    way to disambiguate "config corrupted at the install side" from
    "Gigya transient blip" — the only log line was the bare error message.
    The fingerprint is non-secret (apiKey is a public OAuth-client-id
    extracted from the APK manifest) but tells us at a glance whether
    the user's install ships a truncated key vs. the canonical 24/66/66.
    """
    if "400093" not in message:
        return message
    return f"{message} ({apikey_fingerprint(api_key)})"


class DaedalusError(RuntimeError):
    """Base error for the Daedalus client."""


class DaedalusAuthError(DaedalusError):
    """Credentials explicitly refused by Gigya or the machine."""

    def __init__(self, message: str, *, login_error_code: int | None = None) -> None:
        super().__init__(message)
        self.login_error_code = login_error_code


class DaedalusConnectionError(DaedalusError):
    """Request or service failure against Gigya or the LAN WebSocket."""


class DaedalusLanIdentityError(DaedalusConnectionError):
    """The LAN machine identity could not be confirmed."""


class DaedalusLanSerialMismatchError(DaedalusLanIdentityError):
    """The pinned endpoint reported a different machine serial number."""


def normalize_fingerprint(fingerprint: str | None) -> str:
    """Validate and normalize a SHA-256 certificate fingerprint."""
    normalized = fingerprint.strip().replace(":", "").lower() if isinstance(fingerprint, str) else ""
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        raise DaedalusLanIdentityError(
            "LAN certificate is unverified. Open Reconfigure to verify the machine certificate."
        )
    return normalized


def _no_redirects_trace() -> aiohttp.TraceConfig:
    async def reject_redirect(_session, _context, params) -> None:
        params.response.close()
        raise aiohttp.ClientConnectionError("Unexpected redirect from De'Longhi endpoint")

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    return trace


def _configure_lan_keepalive(ws: aiohttp.ClientWebSocketResponse) -> None:
    """Enable TCP keepalive through the upgraded WebSocket's transport."""
    sock = ws.get_extra_info("socket")
    if sock is None:
        raise OSError("LAN WebSocket has no transport socket")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    idle = getattr(socket, "TCP_KEEPIDLE", getattr(socket, "TCP_KEEPALIVE", None))
    for setting, value in (
        (idle, 20),
        (getattr(socket, "TCP_KEEPINTVL", None), 10),
        (getattr(socket, "TCP_KEEPCNT", None), 3),
    ):
        if setting is not None:
            with suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, setting, value)


class DaedalusApi:
    """Thin, stateless-ish async client.

    One instance owns an aiohttp ClientSession for the Gigya REST calls.
    LAN WebSocket sessions are created per-connect (they're long-lived
    and handled by the coordinator).
    """

    def __init__(
        self,
        *,
        gigya_base_url: str = GIGYA_BASE_URL,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._gigya_base_url = gigya_base_url.rstrip("/")
        self._session = session
        self._lan_session: aiohttp.ClientSession | None = None
        self._owns_session = session is None

    async def close(self) -> None:
        if self._lan_session is not None:
            await self._lan_session.close()
            self._lan_session = None
        if self._session is not None and self._owns_session:
            await self._session.close()
            self._session = None

    async def login_and_get_jwt(
        self,
        *,
        email: str,
        password: str,
        api_key: str = GIGYA_API_KEY_PROD,
    ) -> tuple[str, str, str]:
        """Perform Gigya login + getJWT in sequence.

        `api_key` must match the Gigya Pool the account was created under
        (EU / EU_US / CH — see const.GIGYA_API_KEYS). Using the wrong key
        yields errorCode 400093 ("Invalid parameter value: apiKey").
        Returns (sessionToken, sessionSecret, jwt). The sessionToken (plus
        its secret) is what we'll pass to getJWT later to rotate the JWT
        without asking the user again.
        """
        session_token, session_secret = await self._gigya_login(email, password, api_key)
        try:
            jwt = await self._gigya_get_jwt(session_token, api_key, session_secret=session_secret)
        except DaedalusAuthError as exc:
            # The login succeeded, but Gigya rejected its new session.
            raise DaedalusConnectionError(str(exc)) from None
        return session_token, session_secret, jwt

    async def refresh_jwt(
        self,
        *,
        session_token: str,
        api_key: str = GIGYA_API_KEY_PROD,
        session_secret: str | None = None,
    ) -> str:
        """Get a fresh JWT from an existing session token.

        With a sessionSecret (entries created after #18) the app-aligned
        Bearer+secret call is used; without one (older entries) the legacy
        oauth_token body still works.
        """
        return await self._gigya_get_jwt(session_token, api_key, session_secret=session_secret)

    async def _gigya_login(self, email: str, password: str, api_key: str) -> tuple[str, str]:
        # App-aligned attempt first (issue #18): some EU screen-sets reject
        # the old hand-built body outright. A credential refusal short-circuits
        # — retrying the same password in another format would only burn
        # Gigya rate-limit budget and risk a lockout.
        try:
            payload = await self._post_gigya(
                "/accounts.login",
                build_login_params(loginID=email, password=password, api_key=api_key),
                query=build_login_query(api_key=api_key),
            )
            return parse_login_response(payload)
        except GigyaAuthError as exc:
            message = _augment_400093(sanitize_text(exc), api_key)
            if is_transient_error(exc):
                raise DaedalusConnectionError(message) from None
            if is_credential_error(exc):
                raise DaedalusAuthError(message, login_error_code=exc.error_code) from None
            _LOGGER.debug("Daedalus: app-aligned login rejected (%s), retrying legacy format", message)
        try: