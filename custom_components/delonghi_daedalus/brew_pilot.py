"""Readiness and the single verified ECAM47080 Espresso request."""

from __future__ import annotations

import asyncio
import secrets
import string
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .api import DaedalusApiError
from .const import (
    DAEDALUS_PILOT_AGENT,
    DAEDALUS_PILOT_AROMA,
    DAEDALUS_PILOT_COFFEE_QUANTITY,
    DAEDALUS_PILOT_FIRMWARE,
    DAEDALUS_PILOT_MODEL,
    DAEDALUS_PILOT_PROFILE,
    DAEDALUS_PILOT_RECIPE,
    DAEDALUS_PILOT_STATUS_MAX_AGE,
    DAEDALUS_PILOT_TEMPERATURE,
    DAEDALUS_PILOT_WATER_QUANTITY,
    DOMAIN,
)

REQUEST_ID_ALPHABET = string.ascii_lowercase + string.digits


class DaedalusPilotNotReady(HomeAssistantError):
    """The attended pilot is not safe or possible to start."""


class DaedalusPilotRunning(DaedalusPilotNotReady):
    """A previously requested pilot is still awaiting observation."""


def build_pilot_params() -> dict[str, int]:
    """Return the observed, allow-listed Espresso request values."""
    return {
        "Recipe": DAEDALUS_PILOT_RECIPE,
        "Profile": DAEDALUS_PILOT_PROFILE,
        "CoffeeQty": DAEDALUS_PILOT_COFFEE_QUANTITY,
        "WaterQty": DAEDALUS_PILOT_WATER_QUANTITY,
        "Temperature": DAEDALUS_PILOT_TEMPERATURE,
        "Aroma": DAEDALUS_PILOT_AROMA,
    }


def build_pilot_payload(connection_id: int, request_id: str) -> dict[str, Any]:
    """Build the only frame the attended pilot is allowed to send."""
    return {
        "Message": "MakeCoffee",
        "ConnectionId": connection_id,
        "RequestId": request_id,
        "Params": build_pilot_params(),
    }


def normalize_serial(serial_number: str) -> str:
    """Normalize the configured serial for the pinned pilot comparison."""
    return serial_number.strip().upper().replace(" ", "")


def is_pilot_ready_status(raw_status: dict[str, Any] | None, *, now: float | None = None) -> bool:
    """Return True only for a recent Idle state with no active warning."""
    if not isinstance(raw_status, dict):
        return False
    current = float(now) if now is not None else dt_util.utcnow().timestamp()
    try:
        timestamp = float(str(raw_status.get("CurrentTime", "")))
    except (TypeError, ValueError):
        return False
    if timestamp <= 0 or current - timestamp > DAEDALUS_PILOT_STATUS_MAX_AGE:
        return False
    status = str(raw_status.get("Status", "")).strip().casefold()
    error = str(raw_status.get("ErrorCode", "")).strip()
    alarm = str(raw_status.get("AlarmCode", "")).strip()
    accessories = [
        "GroundsIsAvailable",
        "WaterTankIsAvailable",
        "DripTrayIsAvailable",
        "FilterCartridgeIsAvailable",
    ]
    return (
        status == "idle"
        and not error
        and not alarm
        and all(str(raw_status.get(field, "")).strip().casefold() == "true" for field in accessories)
    )


def is_pilot_model_ready(raw_status: dict[str, Any] | None) -> bool:
    """Match only the pinned public model/firmware/agent identifiers."""
    if not isinstance(raw_status, dict):
        return False
    expected = {
        "DeviceName": DAEDALUS_PILOT_MODEL,
        "FirmwareVersion": DAEDALUS_PILOT_FIRMWARE,
        "CloudAgentVersion": DAEDALUS_PILOT_AGENT,
    }
    observed = {key: str(raw_status.get(key, "")).strip() for key in expected}
    return observed == expected


def new_request_id() -> str:
    """Create the short opaque RequestId used by the observed app flow."""
    return "".join(secrets.choice(REQUEST_ID_ALPHABET) for _ in range(8))


def pilot_is_eligible(entry: ConfigEntry, raw_status: dict[str, Any] | None) -> bool:
    """Return whether this configured appliance is the pinned pilot target."""
    if not entry.options.get("daedalus_espresso_pilot", entry.data.get("daedalus_espresso_pilot", False)):
        return False
    configured = normalize_serial(str(entry.data.get("serial_number", "")))
    telemetry_serial = str((raw_status or {}).get("SerialNo", "")).strip().upper()
    return bool(configured) and configured == telemetry_serial and is_pilot_model_ready(raw_status)


async def wait_for_recent_status(client, entry: ConfigEntry, timeout: float = 15.0) -> dict[str, Any]:
    """Wait for one fresh telemetry snapshot before any action frame."""
    deadline = asyncio.get_running_loop().time() + timeout
    latest: dict[str, Any] | None = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            latest = await client.telemetry_status(serial_number=str(entry.data.get("serial_number", "")))
        except DaedalusApiError:
            latest = None
        if isinstance(latest, dict) and str(latest.get("CurrentTime", "")).strip():
            return latest
        await asyncio.sleep(1)
    raise DaedalusPilotNotReady("Fresh machine status could not be read; the pilot was not started.")
