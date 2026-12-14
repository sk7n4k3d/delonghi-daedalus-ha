"""Constants for the De'Longhi Daedalus integration.

All values here are extracted verbatim from the public APK manifest / code
of `com.delonghigroup.daedalus` — API keys are public-by-design (Gigya /
AWS IoT custom authorizer names), equivalent to OAuth client IDs.
"""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "delonghi_daedalus"

# --- API endpoints (from daedalus-release.js) ---

API_BASE = "https://bff991f4e6.execute-api.eu-central-1.amazonaws.com/DEV"
JWT_ENDPOINT = f"{API_BASE}/authentication/generateJWT"
GATEWAY_INFO_ENDPOINT = f"{API_BASE}/connect/gatewayInfo"
CLOUD_STATUS_ENDPOINT = f"{API_BASE}/app/v1.0/status"
CLOUD_STATUS_HISTORY_ENDPOINT = f"{API_BASE}/app/v1.0/status-history"

# --- AWS IoT Core (from AWSConstants.java) ---

IOT_DATA_ENDPOINT = "a2h5f7b3x2m9pl-ats.iot.eu-central-1.amazonaws.com"
IOT_PORT = 443
IOT_CLIENT_ID_PREFIX = "HUAWEI_"
IOT_IOTDATA_PATH = "/mqtt"

# --- Gigya (from AndroidManifest.xml) ---

GIGYA_SITE_ID = "deLonghiGroupEU"
GIGYA_CONSENT_ID = "844373381250-069e2973-7f34-4540-90a5-3370e0a5c8f2"

# --- App identity ---

APP_ID = "com.delonghigroup.daedalus"
APP_VERSION = "1.1.30"
APP_USER_AGENT = "MCLAndroid/1.1.30 (Linux;Android 14)"
MACHINE_CLOUD_API = "4.1.2"
MACHINE_CLOUD_API_LAN = "4.1.2"

# --- WebSocket / MQTT keepalive ---
# The machine tolerates the idle gap, but closing the socket and waiting for
# coordinator reload drops the local connection with it. Keep the underlying
# TCP socket alive too so a half-idle connection survives NAT/router timeouts.

WSS_PING_INTERVAL = 30.0  # client-initiated PINGs (was 150s, caused disconnects)
WSS_PING_TIMEOUT = 30.0  # PONG must arrive within this window
IOT_KEEPALIVE = 120  # MQTT-level keepalive seconds

# --- MQTT topics (from AppMqttManager.java) ---

TOPIC_STATUS = "app/v1.0/status"
TOPIC_MACHINE_STATUS_REPORT = "app/v1.0/machineStatusReport"
TOPIC_MACHINE_CONTROL = "app/v1.0/machineControl"
TOPIC_MACHINE_CONTROL_RESPONSE = "app/v1.0/machineControlResponse"
TOPIC_MACHINE_LOG_REPORT = "app/v1.0/machineLogReport"

# --- Telemetry fields (from machineStatus.json) ---

STATUS_FIELDS = [
    "Status",
    "ErrorCode",
    "AlarmCode",
    "BeanCookingLevel",
    "BeanIncineratorReminder",
    "CalcCleanReminder",
    "DripTrayIndicator",
    "DripTrayIsAvailable",
    "FilterCartridgeIndicator",
    "FilterCartridgeIsAvailable",
    "WaterTankIndicator",
    "WaterTankIsAvailable",
    "GroundsIndicator",
    "GroundsIsAvailable",
    "MilkSystemCleanIndicator",
    "MilkSystemCleanIsAvailable",
    "MilkFatPercentage",
    "WaterHardness",
    "WaterHardnessSetting",
    "FirmwareVersion",
    "DeviceName",
    "CloudAgentVersion",
]

# --- Config entry keys ---

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_REGION = "region"
CONF_SERIAL_NUMBER = "serial_number"
CONF_MACHINE_NAME = "machine_name"
CONF_JWT = "jwt"
CONF_SESSION_TOKEN = "session_token"
CONF_CLIENT_CERT_PEM = "client_cert_pem"
CONF_CLIENT_KEY_PEM = "client_key_pem"
CONF_CA_CERT_PEM = "ca_cert_pem"
CONF_ENABLE_SENSORS = "enable_sensors"
CONF_ENABLE_DIAGNOSTICS = "enable_diagnostics"

# Regions from AndroidManifest.xml
REGIONS = {
    "eu": {"name": "Europe", "url": "https://deelonghi-mobile-eu01.apigee.net/de'longhi"},
    "us": {"name": "North America", "url": "https://de'longhi-mobile-na01.apigee.net"},
}

DEFAULT_REGION = "eu"

# Platforms
PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BUTTON, Platform.SELECT, Platform.WATER_HEATER, Platform.CLIMATE]

# --- Daedalus espresso pilot (opt-in, disabled by default) ---

CONF_DAEDALUS_ESPRESSO_PILOT = "daedalus_espresso_pilot"
# The observed EU appliance only supports this pinned combination.
DAEDALUS_PILOT_MODEL = "ECAM47080"
DAEDALUS_PILOT_FIRMWARE = "1.1.25"
DAEDALUS_PILOT_AGENT = "1.0.9"
DAEDALUS_PILOT_PROFILE = 1
DAEDALUS_PILOT_RECIPE = 1
DAEDALUS_PILOT_COFFEE_QUANTITY = 8
DAEDALUS_PILOT_WATER_QUANTITY = 160
DAEDALUS_PILOT_TEMPERATURE = 2
DAEDALUS_PILOT_AROMA = 5
DAEDALUS_PILOT_STATUS_MAX_AGE = 6 * 3600
