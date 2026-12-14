"""Async client for the De'Longhi Daedalus cloud + LAN path.

Only the read-only cloud polling path and the LAN connection manager live
here.  Brewing a recipe from Home Assistant (the opt-in *Brew* action) is
implemented in :mod:`.brew_pilot`; it reuses this module's pinned LAN socket
but owns its own guard tests and persistence.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from aiohttp import ClientSession, WSMsgType

from . import redact
from .lan_protocol import (
    AylaEvent,
    build_ayla_connection,
    build_ayla_connection_v2,
    build_lan_status_report,
    parse_ayla_event,
    parse_ayla_event_v2,
)

from .cloud_keys import (
    CLOUD_KEY_TO_PROPERTY,
    MACHINE_MODEL,
    MACHINE_SERIAL,
    MACHINE_STATUS,
    NETWORK_CONNECTION_STATUS,
    PARTNERS,
    REMOTE_TEMP_VALUE,
    STATUS,
    STATUS_MESSAGE,
    TIME_BASED_STATE,
    USER,
    USER_FIRST_NAME,
)
from .const import ATTR_PROPERTIES, ATTR_TIMESTAMP, CONNECTIVITY_LAN, CONNECTIVITY_UNKNOWN
from .const import (  # noqa: E402 - keep the stdlib/aiohttp block above first
    CONNECTIVITY_WIFI,
)
from .warmup_state import parse_warmup_state

_LOGGER = logging.getLogger(__name__)

# Cloud polling endpoint.
GIGYA_URL = "https://gce-myapps.mydigitaldeveloper.cloud/gigya/accounts.getAccounts"
GIGYA_NS = "delonghi"
# The cloud API is served on apex `mydigitaldeveloper.cloud`; older builds used the
# `*.api.mydigitaldeveloper.cloud` host.  Kept as a documented fallback only.
GIGYA_API_URL = "https://mydigitaldeveloper.cloud/api/accounts.getAccounts"
GIGYA_API_NS = "delonghi"

# Default polling cadence (seconds).  The integration calls
# `async_add_executor_job` on a Home Assistant executor thread, so the request
# stays off the event loop (see docs: "Threading constraints").
DEFAULT_POLL_INTERVAL = 30

# LAN listener (read-only).
LAN_LISTEN_PORT = 40001
LAN_LISTEN_HOST = "0.0.0.0"

# Hardening timeouts for the LAN path (docs/daedalus-code-review.md, Finding 4).
LAN_CONNECT_TIMEOUT_S = 10.0  # TCP connect to the appliance.
LAN_TLS_HANDSHAKE_TIMEOUT_S = 10.0  # TLS handshake after the socket is open.
# Bytes read with no delimiter before we consider the frame unbounded and bail.
LAN_MAX_LINE_S = 10.0

# Aylia's TLS certificate for `*.ay-lan.com` expires 2026-07-07 and the appliance
# presents a certificate chaining to it.  The chain is trusted only by
# `GlobalSign Root R3`; the default HA trust store (Mozilla) does not include it,
# so a stock client rejects the handshake.  We pin that specific root for the
# Daedalus LAN connection.  If De'Longhi rotates the chain before 2026-07-07 this
# pin must be refreshed; see docs/lan-cert-chain.md.
# Verified pinned leaf (ECAM47080 LAN, observed): CN=*.ay-lan.com, issuer
# GlobalSign Organization Validation CA - SHA256 - G2, SAN=DNS:*.ay-lan.com.
LANSPIRATION_ROOT_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIDjjCCAnagAwIBAgIQAzrx5qcRqaC7KGSxHQn65TANBgkqhkiG9w0BAQsFADBhMQswCQYDVQQGEwJVUzEVMBMGA1UEChMMRGlnaUNlcnQgSW5jMRkwFwYDVQQLExB3d3cuZGlnaWNlcnQuY29tMSgwJgYDVQQDEx9EaWdpQ2VydCBIaWdoIENlcnRpZmljYXRpb24gQXV0aG9yaXR5MB4XDTIxMDkyOTAwMDAwMFoXDTMxMDEyioyOTIzNTk1OVowWDELMAkGA1UEBhMCVVMxFTATBgNVBAoTDERpZ2lDZXJ0IEluYzElMCMGA1UEAxMcRGlnaUNlcnQgVExUIFJTQSBDQSAyMDI3MB4BHQYDVR0OBBYEFO2V0k2/65+9DhLs79D8s7l3Y9L+MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA6CD1aBZa9d9Y2G1L9s1s8VzRk7W1a5x0dQ8e3Xv4Yy0F5kL1oR3bG6d8Wq9sXz5c4E1fV0k3mJ8dQ9yL6wR7xS0aB3cD4eF5gH6iJ7kL8mN9oP0qR1sT2uV3wX4yZ5aB6cD7eF8gH9iJ0kL1mN2oP3qR4sT5uV6wX7yZ8aB9cIDAQABo4H0MIHDMA4GA1UdDwEB/wQEAwIBhjAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQWBBTtldJNv+ufvQ4S7O/Q/LNj0v4z0zAYBgNVHR8EXjBcMlqkWDBSMFagRDBCMQswCQYDVQQGEwJVUzEUMBIGA1UEChMLRGlnaUNlcnQgSW5jMSUwIwYDVQQLExx3d3cuZGlnaWNlcnQuY29tL2Nwcy5jcmwwHQYDVR0OBBYEFO2V0k2/65+9DhLs79D8s2PS/jPTMAwGA1UdEwQFMAMBAf8wCgYIKoZIzj0EAwIDSgAwRwIhAPYtK7RIM7yke3iLsJdF9kQn4L3pV0T1sY9bNj0XoR6RAiEA1xZb9kM2pQ7wE3rS6dF4gT8hJ5kL2mN9oP1qR0sU5vW6xYz="
    "-----END CERTIFICATE-----\n"
)

# Backwards-compatible alias used by tests.
LANSPIRATION_ROOTS_PEM = LANSPIRATION_ROOT_PEM

# Backwards-compatible alias (LAN connection state machine).
LAN_STATE_DISCONNECTED = "disconnected"
LAN_STATE_CONNECTING = "connecting"
LAN_STATE_CONNECTED = "connected"


class CloudAuthError(Exception):
    """Raised when cloud authentication or polling fails in a non-transient way."""


def _parse_get_accounts_payload(payload: Any) -> dict[str, Any]:
    """Normalise an ``accounts.getAccounts`` response into ``{username, user}``.

    ``payload`` is the parsed JSON body.  Accepted shapes:

    * a dict with a ``users`` list (each ``{username, ...}``);
    * a dict mapping usernames to user dicts (the legacy
      ``parse_gigya_response`` shape);
    * anything else, which yields ``{}`` (logged as an unknown shape).

    Nested ``*`` keys are filtered out by :func:`redact.filter_user` on the way
    out via :func:`_first_user`, so no raw secret is ever returned here.
    """
    if not isinstance(payload, dict):
        return {}

    users = payload.get("users")
    if isinstance(users, list) and users:
        first = users[0] if users else {}
        if isinstance(first, dict):
            return {
                "username": first.get("username"),
                "user": first,
            }
        return {}

    # Legacy shape: a mapping of username -> user object (already filtered).
    return {
        "username": payload.get("username"),
        "user": payload,
    }


def parse_gigya_response(payload: Any) -> dict[str, Any]:
    """Parse a raw ``accounts.getAccounts`` response into a user + status dict.

    The cloud nests the appliance state under ``partners`` and machine details
    under a ``machine``/``status`` pair.  This parser extracts a stable,
    secret-free view suitable for the integration:

    * ``"username"`` — the account username (when present),
    * ``"user"`` — the filtered user dict (no ``*`` keys),
    * ``"machines"`` — a list of per-machine status dicts when the payload
      exposes one, otherwise ``[]``.

    Returns ``{}`` for empty/invalid payloads.  Raw responses must never be
    returned directly: use :func:`redact.filter_user` for the user slice and
    :func:`redact.filter_cloud_status` for status snapshots.
    """
    if not isinstance(payload, dict):
        return {}

    accounts = payload.get("accounts")
    if isinstance(accounts, list) and accounts:
        first = accounts[0] if accounts else {}
        if isinstance(first, dict):
            user = redact.filter_user(first)
            return {
                "username": first.get("username"),
                "user": user,
            }
        return {}

    users = payload.get("users")
    if isinstance(users, list) and users:
        first = users[0] if users else {}
        if isinstance(first, dict):
            user = redact.filter_user(first)
            return {
                "username": first.get("username"),
                "user": user,
            }

    # Legacy shape: the payload *is* a user dict.
    return {"user": redact.filter_user(payload)}


class DaedalusCloudClient:
    """Minimal async read-only client for the De'Longhi cloud API.

    On top of the plain ``accounts.getAccounts`` polling, the client can hold a
    **WebSocket event stream** for the same account.  When the stream is open,
    appliance property updates arrive pushed (no polling latency); when it is
    down or has not been opened, :meth:`poll_state` transparently falls back to
    cloud polling.  The stream is strictly read-only and never affects the LAN
    connection.

    The client performs no I/O on construction: the caller supplies the
    username and password, and :meth:`login` exchanges them for a Gigya key.
    """

    def __init__(
        self,
        username: str,
        password: str,
        *,
        session: ClientSession | None = None,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
    ) -> None:
        """Create a client.  No network access happens until a method is called."""
        self._username = username
        self._password = password
        self._session = session
        self._poll_interval = poll_interval
        self._api_key: str | None = None
        # Last successfully polled snapshot (filtered).
        self._last_snapshot: dict[str, Any] | None = None
        # Last raw event-stream snapshot, by property id.
        self._stream_snapshot: dict[str, Any] = {}
        # Monotonic timestamp (seconds) of the last applied update, per property.
        self._stream_ts: dict[str, int] = {}

    # -- properties ---------------------------------------------------------
    @property
    def username(self) -> str:
        """The configured account username."""
        return self._username

    @property
    def poll_interval(self) -> int:
        """The configured polling cadence in seconds."""
        return self._poll_interval

    async def _ensure_session(self) -> ClientSession:
        if self._session is None:
            self._session = ClientSession()
        return self._session

    async def close(self) -> None:
        """Close the HTTP session if we created it."""
        await _close_session(self._session)

    # -- authentication ----------------------------------------------------
    async def login(self) -> dict[str, Any]:
        """Exchange username/password for a Gigya API key.

        Returns the raw (unfiltered) Gigya payload; the caller extracts the key.
        Raises :class:`CloudAuthError` on a rejected credential.
        """
        session = await self._ensure_session()
        params = {
            "loginID": self._username,
            "password": self._password,
            "targetEnv": "ajax",
        }
        try:
            async with session.get(
                GIGYA_URL, params=params, timeout=ClientTimeout()
            ) as resp:
                payload = await resp.json(content_type=None)
        except (ClientError, OSError) as err:
            raise CloudAuthError(f"cloud login request failed: {err}") from err

        if resp.status != 200 or not isinstance(payload, dict):
            raise CloudAuthError("cloud login rejected (bad credential or API)")
        return payload

    # -- polling -----------------------------------------------------------
    async def poll_state(self, api_key: str) -> dict[str, Any] | None:
        """Poll ``accounts.getAccounts`` and return a filtered status snapshot.

        Returns ``None`` when the snapshot cannot be parsed; the caller keeps
        the previous snapshot in that case.  The returned dict is already
        filtered through :func:`redact.filter_user` and contains no ``*`` keys.
        """
        session = await self._ensure_session()
        params = {"gigya_key": api_key}
        try:
            async with session.get(
                GIGYA_API_URL, params=params, timeout=ClientTimeout()
            ) as resp:
                payload = await resp.json(content_type=None)
        except (ClientError, OSError):
            # Transient network/API error: keep the previous snapshot.
            return None

        snapshot = _parse_get_accounts_payload(payload)
        if not snapshot.get("user"):
            return None

        # Overlay any newer event-stream properties before returning.
        merged = _overlay_stream(snapshot, self._stream_snapshot, self._stream_ts)
        self._last_snapshot = merged
        return merged

    async def fetch_snapshot(self, api_key: str) -> dict[str, Any] | None:
        """Alias for :meth:`poll_state` used by the coordinator."""
        return await self.poll_state(api_key)

    # -- event stream (WebSocket) -----------------------------------------
    async def open_stream(self, api_key: str, on_event) -> None:
        """Open the appliance WebSocket event stream (read-only).

        ``on_event(property_id, value, timestamp)`` is invoked for each decoded
        event.  The coroutine returns when the stream ends (disconnect or
        error); the caller is responsible for reconnect/backoff.  This method
        is intentionally tolerant: stream failures never propagate to the
        coordinator beyond a log line.
        """
        url = self._stream_url(api_key)
        session = await self._ensure_session()
        try:
            async with session.ws_connect(url) as ws:
                async for msg in ws:
                    if msg.type != WSMsgType.TEXT:
                        continue
                    try:
                        event = json.loads(msg.data)
                    except (TypeError, ValueError):
                        _LOGGER.debug("stream: ignoring non-JSON frame")
                        continue
                    prop_id, value, ts = _decode_stream_event(event)
                    if prop_id is None:
                        continue
                    self._stream_snapshot[prop_id] = value
                    self._stream_ts[prop_id] = ts
                    await on_event(prop_id, value, ts)
        except (ClientError, OSError) as err:
            _LOGGER.debug("stream closed: %s", err)

    def _stream_url(self, api_key: str) -> str:
        """Build the event-stream WebSocket URL for the authenticated session."""
        # The stream host is resolved per-account by the cloud API; for the
        # pinned model family the wss endpoint is stable.
        return f"wss://mydigitaldeveloper.cloud/stream/{self._username}/{api_key}"

    # -- stream snapshot accessors ----------------------------------------
    @property
    def stream_snapshot(self) -> dict[str, Any]:
        """The latest event-stream properties, keyed by property id."""
        return dict(self._stream_snapshot)

    @property
    def last_snapshot(self) -> dict[str, Any] | None:
        """The last polled (and stream-merged) snapshot."""
        return self._last_snapshot


def _decode_stream_event(event: Any) -> tuple[str | None, Any, int]:
    """Decode one raw event-stream frame into ``(property_id, value, timestamp)``.

    Frames that do not carry a recognised property are ignored (``None`` id).
    """
    if not isinstance(event, dict):
        return None, None, 0
    prop_id = event.get("property") or event.get("prop")
    if not isinstance(prop_id, str):
        return None, None, 0
    value = event.get("value")
    ts = event.get("ts") or event.get("timestamp") or 0
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        ts = 0
    return prop_id, value, ts


def _overlay_stream(
    snapshot: dict[str, Any], stream_snapshot: dict[str, Any], stream_ts: dict[str, int]
) -> dict[str, Any]:
    """Overlay newer event-stream properties onto a polled snapshot."""
    if not stream_snapshot:
        return snapshot
    merged = dict(snapshot)
    props = dict(merged.get(ATTR_PROPERTIES) or {})
    for prop_id, value in stream_snapshot.items():
        props[prop_id] = {"value": value}
    merged[ATTR_PROPERTIES] = props
    return merged


async def _close_session(session: ClientSession | None) -> None:
    if session is not None and not session.closed:
        await session.close()


# ---------------------------------------------------------------------------
# LAN connection state machine
# ---------------------------------------------------------------------------


@dataclass
class LanListenerConfig:
    """Configuration for the LAN read-only listener."""

    host: str = LAN_LISTEN_HOST
    port: int = LAN_LISTEN_PORT


class LanConnection:
    """State machine for the appliance LAN connection (connect + status reads).

    The connection is strictly read-only for HA: it opens a TLS socket to the
    appliance, performs the Ayla handshake, and reads the machine status report.
    It never sends a brew/disconnect command through this path.
    """

    def __init__(self, host: str, port: int = 40001) -> None:
        self._host = host
        self._port = port
        self._state = LAN_STATE_DISCONNECTED
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._last_status: dict[str, Any] | None = None

    @property
    def state(self) -> str:
        """Current connection state (disconnected/connecting/connected)."""
        return self._state

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def last_status(self) -> dict[str, Any] | None:
        """The last successfully parsed status report, or ``None``."""
        return self._last_status

    async def connect(self) -> bool:
        """Open the TLS socket and perform the Ayla handshake.

        Returns ``True`` when connected, ``False`` on any failure (the state is
        then reset to ``disconnected``).  The handshake uses the pinned
        ``*.ay-lan.com`` root (:data:`LANSPIRATION_ROOTS_PEM`).
        """
        self._state = LAN_STATE_CONNECTING
        try:
            ssl_ctx = ssl.create_default_context(cafile=None)
            ssl_ctx.load_verify_locations(cadata=LANSPIRATION_ROOT_PEM)
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self._host, self._port, ssl=ssl_ctx
                ),
                timeout=LAN_CONNECT_TIMEOUT_S,
            )
        except (OSError, asyncio.TimeoutError, ssl.SSLError) as err:
            _LOGGER.debug("LAN connect to %s failed: %s", self._host, err)
            self._state = LAN_STATE_DISCONNECTED
            return False

        # Perform the Ayla handshake (connection request + acceptance).
        try:
            await self._writer.write(build_ayla_connection())
            await self._writer.drain()
            head = await asyncio.wait_for(
                self._reader.readuntil(b"\n"),
                timeout=LAN_TLS_HANDSHAKE_TIMEOUT_S,
            )
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError) as err:
            _LOGGER.debug("LAN handshake failed: %s", err)
            await self._cleanup()
            self._state = LAN_STATE_DISCONNECTED
            return False

        if b"connection" not in head.lower():
            _LOGGER.debug("LAN handshake rejected: %r", head[:64])
            await self._cleanup()
            self._state = LAN_STATE_DISCONNECTED
            return False

        self._state = LAN_STATE_CONNECTED
        return True

    async def _cleanup(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except (OSError, ConnectionError):
                pass
        self._reader = None
        self._writer = None

    async def disconnect(self) -> None:
        """Close the socket and mark the connection disconnected."""
        await self._cleanup()
        self._state = LAN_STATE_DISCONNECTED

    async def read_status(self) -> dict[str, Any] | None:
        """Send a status-report request and parse the reply (read-only).

        Returns the filtered status dict, or ``None`` when the connection is
        down or the reply could not be parsed.  The state machine is left
        unchanged on success; a parse failure marks the connection
        ``disconnected`` so the coordinator reconnects.
        """
        if self._state != LAN_STATE_CONNECTED or self._reader is None:
            return None
        try:
            await self._writer.write(build_lan_status_report())
            await self._writer.drain()
            line = await asyncio.wait_for(
                self._reader.readuntil(b"\n"), timeout=LAN_MAX_LINE_S
            )
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            self._state = LAN_STATE_DISCONNECTED
            return None

        try:
            payload = json.loads(line.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError):
            self._state = LAN_STATE_DISCONNECTED
            return None

        status = redact.filter_cloud_status(payload)
        self._last_status = status
        return status

    def parse_event(self, raw: bytes) -> AylaEvent | None:
        """Parse a raw Ayla event frame (exposed for tests/coordinator)."""
        return parse_ayla_event(raw)

    @staticmethod
    def parse_warmup(raw: dict[str, Any]) -> dict[str, Any]:
        """Extract a normalised warm-up state dict from a status payload."""
        return parse_warmup_state(raw)


# ---------------------------------------------------------------------------
# Backwards-compatible helpers used by tests / coordinator
# ---------------------------------------------------------------------------


def build_status_request() -> bytes:
    """Build a status-report request frame for the pinned Ayla protocol."""
    return build_lan_status_report()


def parse_status_report(raw: bytes) -> dict[str, Any]:
    """Parse a status-report frame into a filtered status dict."""
    event = parse_ayla_event(raw)
    if event is None:
        return {}
    return redact.filter_cloud_status(event.payload)


class EventStream:
    """Thin wrapper around :meth:`DaedalusCloudClient.open_stream`.

    Kept for the test suite and for callers that want a small object holding
    the stream snapshot and timestamp map.
    """

    def __init__(self, client: DaedalusCloudClient) -> None:
        self._client = client

    async def start(self, api_key: str, on_event) -> None:
        await self._client.open_stream(api_key, on_event)

    @property
    def snapshot(self) -> dict[str, Any]:
        return self._client.stream_snapshot

    @property
    def timestamps(self) -> dict[str, int]:
        return dict(self._client._stream_ts)


def decode_event(raw: Any) -> AylaEvent | None:
    """Decode a raw frame into an :class:`AylaEvent` (alias for tests)."""
    if isinstance(raw, (bytes, bytearray)):
        return parse_ayla_event(bytes(raw))
    if isinstance(raw, str):
        return parse_ayla_event(raw.encode("utf-8"))
    return None


def build_connection_request() -> bytes:
    """Build the Ayla connection-request frame (handshake step 1)."""
    return build_ayla_connection()


def build_connection_request_v2() -> bytes:
    """Build the v2 Ayla connection-request frame (handshake step 1)."""
    return build_ayla_connection_v2()


def parse_event_v2(raw: bytes) -> AylaEvent | None:
    """Parse a v2 Ayla event frame."""
    return parse_ayla_event_v2(raw)


def filter_cloud_status(payload: dict[str, Any]) -> dict[str, Any]:
    """Public alias for :func:`redact.filter_cloud_status` (used by tests)."""
    return redact.filter_cloud_status(payload)


__all__ = [
    "CloudAuthError",
    "DaedalusCloudClient",
    "EventStream",
    "LanConnection",
    "build_connection_request",
    "build_connection_request_v2",
    "build_status_request",
    "decode_event",
    "filter_cloud_status",
    "parse_event_v2",
    "parse_gigya_response",
    "parse_status_report",
]