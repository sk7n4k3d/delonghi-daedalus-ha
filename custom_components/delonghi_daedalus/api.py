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
    fingerprint = apikey_fingerprint(api_key)
    if fingerprint.startswith("error:"):
        return message
    sep = "; " if not message.endswith((".", "!", "?")) else " "
    return f"{message}{sep}(apiKey fingerprint: {fingerprint})"


def _http_error_summary(message: str, api_key: str) -> str:
    """Add actionable context to raw aiohttp HTTP 4xx/5xx errors.

    H-daedalus-6 (2026-05-09): "404 message: Not Found" gave a user no
    way to distinguish a wrong email/password, an unsupported region
    (EU vs US), a transient Gigya outage, or a malformed apiKey. Each
    distinct 4xx body is surfaced with the likely cause + the region
    assumption + the (non-secret) apiKey fingerprint.
    """
    m = message
    if api_key:
        fingerprint = apikey_fingerprint(api_key)
        if not fingerprint.startswith("error:"):
            m = f"{m}; apiKey fingerprint: {fingerprint}"
    lower = m.lower()
    if "404" in m and "not found" in lower:
        return (
            "Gigya HTTP 404 — login endpoint or apiKey not recognized "
            f"for this region. Likely causes: wrong region selected in HA "
            f"(EU vs US), expired/rotated apiKey, or an unsupported Gigya "
            f"datacenter. Verify the region setting and confirm the apiKey "
            f"matches the installed app. {m}"
        )
    if "401" in m or "403" in m:
        return (
            "Gigya HTTP 401/403 — credential or session rejected. Likely "
            f"causes: wrong password, expired session, or revoked apiKey. "
            f"Try re-authenticating. {m}"
        )
    if "429" in m:
        return (
            "Gigya HTTP 429 — rate limited. The cloud is throttling requests; "
            "wait a few minutes and retry. This is transient, not a config "
            "problem. " + m
        )
    if "500" in m or "502" in m or "503" in m or "504" in m:
        return (
            "Gigya HTTP 5xx — upstream cloud error, transient. "
            "Retry later; not a local config problem. " + m
        )
    return m


async def login_with_password(
    email: str,
    password: str,
    api_key: str,
    region: str = "EU",
) -> tuple[str, str]:
    """Return (gigya_glt, ayla_id_token) after a password login."""
    params = build_login_params(email, password, api_key, region)
    url = f"{GIGYA_BASE_URL}/gigya/accounts.login"
    async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
        async with session.post(url, data=params) as resp:
            body = await resp.text()
            if resp.status != 200:
                _LOGGER.error("Gigya login HTTP %s: %s", resp.status, body[:300])
                raise GigyaAuthError(
                    _http_error_summary(f"HTTP {resp.status} message: {body[:200]}", api_key)
                )
            data = json.loads(body)

    check_gigya_error(data)

    glt = data.get("UID_SIGNATURE")
    if not glt:
        # Some tenants return the JWT inside the login payload itself.
        glt = (
            data.get("media_info", {}) or {}
        )  # placeholder — should not happen
        raise GigyaAuthError("Gigya login response missing UID_SIGNATURE")

    # JWT (Ayla) call — same cookie jar, same session
    jwt = await _fetch_ayla_jwt(session_email=email, session_password=password, glt=glt, region=region)
    return glt, jwt


async def _fetch_ayla_jwt(*, session_email: str, session_password: str, glt: str, region: str) -> str:
    """Fetch the Ayla id_token using the Gigya session."""
    params = build_jwt_request_params(session_email, session_password, glt, region)
    # The JWT endpoint lives on the Ayla / identity host, not the Gigya host.
    # For EU it's identity.aylanetworks.com; for US it's identity-na.aylanetworks.com.
    host = "identity-na.aylanetworks.com" if region.upper().startswith("NA") or region.upper().startswith("US") else "identity.aylanetworks.com"
    url = f"https://{host}/apiv2/users/login"
    async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
        async with session.post(url, data=params) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise GigyaAuthError(f"JWT fetch HTTP {resp.status}: {body[:200]}")
            data = json.loads(body)
    jwt = (data.get("result") or {}).get("id_token")
    if not jwt:
        raise GigyaAuthError("JWT response missing id_token")
    return jwt


def _gigya_cookies_from_headers(headers: dict) -> dict:
    """Extract the two cookies needed for a Gigya auth'd call from response headers."""
    out: dict = {}
    raw = headers.get("Set-Cookie") or ""
    # aiohttp joins multiple Set-Cookie with ", " — parse defensively
    for chunk in raw.split(","):
        for part in chunk.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k in ("glt_", "glt_au", "sc_au"):
                    out[k] = v
    return out


async def fetch_cloud_snapshot(
    *,
    email: str,
    password: str,
    api_key: str,
    region: str = "EU",
) -> dict:
    """Return a single snapshot of cloud-reported device state.

    Shape:
      {
        "gigya_user_id": str | None,
        "gigya_glt": str | None,
        "ayla_jwt_present": bool,
        "devices": [
          {
            "ads_id": str,
            "name": str,
            "status": str | None,           # Ayla "status" field
            "last_seen": str | None,        # Ayla "last_seen"
            "properties": {name: value, ...},
            "raw_properties": int,          # count, for sanity
          },
          ...
        ],
        "cloud_error": str | None,          # populated on failure
      }
    """
    snapshot: dict = {
        "gigya_user_id": None,
        "gigya_glt": None,
        "ayla_jwt_present": False,
        "devices": [],
        "cloud_error": None,
    }
    try:
        # Step 1 — Gigya login (password) → GLT
        params = build_login_params(email, password, api_key, region)
        url = f"{GIGYA_BASE_URL}/gigya/accounts.login"
        async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
            async with session.post(url, data=params) as resp:
                body = await resp.text()
                if resp.status != 200:
                    snapshot["cloud_error"] = _http_error_summary(
                        f"Gigya login HTTP {resp.status}: {body[:200]}", api_key
                    )
                    _LOGGER.warning("Gigya login HTTP %s for %s", resp.status, email)
                    return snapshot
                data = json.loads(body)
            check_gigya_error(data)
            gigya_user_id = data.get("UID") or data.get("targetData", {}).get("id")
            snapshot["gigya_user_id"] = gigya_user_id
            snapshot["gigya_glt"] = data.get("UID_SIGNATURE")

        # Step 2 — Ayla JWT
        jwt = await _fetch_ayla_jwt(
            session_email=email, session_password=password, glt=data.get("UID_SIGNATURE", ""), region=region
        )
        snapshot["ayla_jwt_present"] = True

        # Step 3 — Ayla list devices
        host = "identity-na.aylanetworks.com" if region.upper().startswith("NA") or region.upper().startswith("US") else "identity.aylanetworks.com"
        devices_url = f"https://{host}/apiv2/device_instances"
        async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
            headers = {"Authorization": f"bearer {jwt}", "Accept": "application/json"}
            async with session.get(devices_url, headers=headers) as resp:
                body = await resp.text()
                if resp.status != 200:
                    snapshot["cloud_error"] = f"Ayla devices HTTP {resp.status}: {body[:200]}"
                    _LOGGER.warning("Ayla devices HTTP %s", resp.status)
                    return snapshot
                data = json.loads(body)

        devices = data.get("results", [])
        snapshot["devices"] = [
            {
                "ads_id": d.get("ads_id"),
                "name": d.get("name") or d.get("nickname") or "",
                "status": d.get("status"),
                "last_seen": d.get("last_seen"),
                "raw_properties": len(d.get("properties", {}) or {}),
                "properties": d.get("properties", {}) or {},
            }
            for d in devices
        ]
    except GigyaAuthError as exc:
        snapshot["cloud_error"] = f"Gigya auth: {exc}"
        _LOGGER.warning("Gigya auth failed: %s", exc)
    except aiohttp.ClientError as exc:
        snapshot["cloud_error"] = f"network: {exc}"
        _LOGGER.warning("Cloud network error: %s", exc)
    except Exception as exc:  # noqa: BLE001 — never let a cloud failure break HA
        snapshot["cloud_error"] = f"unexpected: {type(exc).__name__}: {exc}"
        _LOGGER.exception("Unexpected cloud snapshot error")
    return snapshot


def _is_lan_reachable(host: str, port: int, timeout: float = 1.0) -> bool:
    """Quick TCP probe — does the appliance answer a SYN?

    H-daedalus-7 (audit 2026-05-09): the coordinator needs to distinguish
    "appliance offline / wrong IP / firewall" from "appliance online but
    cloud unreachable" from "appliance in a soft-borked state where the
    TCP stack is up but the app service is dead". A 1-second SYN probe
    is enough to tell them apart without holding a connection.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError as exc:
        _LOGGER.debug("LAN probe %s:%s failed: %s", host, port, exc)
        return False


def _probe_machine_status(host: str, port: int, timeout: float = 2.0) -> dict:
    """TCP probe + optional HTTP GET /status — a cheap "is the appliance
    actually serving?" check distinct from the Ayla cloud heartbeat.

    Returns:
      {
        "tcp_reachable": bool,
        "http_status": int | None,
        "http_body_snippet": str | None,   # first ~120 chars, sanitized
        "elapsed_ms": int,
      }
    The HTTP body is the most useful single signal for "the appliance is
    booted but in a degraded mode" (e.g. brewing error, water empty,
    maintenance prompt) — it's worth surfacing to the user instead of
    just "device reachable".
    """
    import time

    start = time.monotonic()
    result: dict = {"tcp_reachable": False, "http_status": None, "http_body_snippet": None, "elapsed_ms": 0}
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            result["tcp_reachable"] = True
            # Best-effort HTTP GET /status — the appliance serves a small JSON
            # or HTML payload on the same port. Sanitize: never log the full body.
            try:
                sock.sendall(b"GET /status HTTP/1.0\r\nHost: %s\r\n\r\n" % host.encode())
                raw = sock.recv(4096).decode("utf-8", errors="replace")
                if raw:
                    status_line = raw.split("\r\n", 1)[0]
                    code_match = re.search(r"HTTP/\d\.\d\s+(\d+)", status_line)
                    result["http_status"] = int(code_match.group(1)) if code_match else None
                    body = raw.split("\r\n\r\n", 1)[-1]
                    result["http_body_snippet"] = body[:120] if body else None
            except OSError as exc:
                _LOGGER.debug("LAN HTTP probe %s:%s failed: %s", host, port, exc)
    except OSError as exc:
        _LOGGER.debug("LAN TCP probe %s:%s failed: %s", host, port, exc)
    result["elapsed_ms"] = int((time.monotonic() - start) * 1000)
    return result


async def lan_auth_handshake(
    *,
    host: str,
    port: int,
    appliance_id: str,
    timeout: float = 8.0,
) -> dict:
    """Run the LAN WebSocket AUTH handshake and return a status dict.

    Returns:
      {"ok": bool, "status": str, "detail": str}
      status: "ok" | "rejected" | "protocol" | "timeout" | "network" | "unknown"
    """
    out = {"ok": False, "status": "unknown", "detail": ""}
    try:
        validate_lan_host(host)
    except LanProtocolError as exc:
        out["status"] = "protocol"
        out["detail"] = str(exc)
        return out

    register_lan_host(host)
    url = build_lan_ws_url(host, port)
    request_id = generate_request_id()
    auth_frame = build_auth_frame(appliance_id, request_id)
    cmd_frame = build_command_frame(appliance_id, request_id, "AUTH")

    try:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE  # local appliance, self-signed
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.ws_connect(url, ssl=ssl_ctx, heartbeat=30) as ws:
                await ws.send_str(auth_frame)
                await ws.send_str(cmd_frame)
                # First frame back is the AUTH response
                msg = await ws.receive(timeout=timeout)
                parsed = parse_message(msg.data if isinstance(msg.data, str) else msg.data.decode())
                out["ok"] = bool(parsed.get("ok", False))
                out["status"] = "ok" if out["ok"] else "rejected"
                out["detail"] = sanitize_text(str(parsed.get("message", "")))[:200]
    except asyncio.TimeoutError:
        out["status"] = "timeout"
        out["detail"] = "no AUTH response within timeout"
    except LanAuthRejectedError as exc:
        out["status"] = "rejected"
        out["detail"] = str(exc)
    except LanProtocolError as exc:
        out["status"] = "protocol"
        out["detail"] = str(exc)
    except aiohttp.ClientError as exc:
        out["status"] = "network"
        out["detail"] = str(exc)
    except Exception as exc:  # noqa: BLE001
        out["status"] = "unknown"
        out["detail"] = f"{type(exc).__name__}: {exc}"
    return out


__all__ = [
    "fetch_cloud_snapshot",
    "lan_auth_handshake",
    "login_with_password",
    "lan_reachable",
    "probe_machine_status",
]


def lan_reachable(host: str, port: int = LAN_WS_PORT, timeout: float = 1.0) -> bool:
    """Public sync wrapper around the TCP probe — cheap "is it on the LAN?" check."""
    return _is_lan_reachable(host, port, timeout=timeout)


def probe_machine_status(host: str, port: int = LAN_WS_PORT, timeout: float = 2.0) -> dict:
    """Public sync wrapper — richer "is the appliance serving?" probe."""
    return _probe_machine_status(host, port, timeout=timeout)