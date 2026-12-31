# Adapted from Home Assistant Core 2026.12.4 for Whirlpool Native 1.1.0.
"""Whirlpool Native diagnostics. Export a small allowlist only."""

from typing import Any

from homeassistant.const import CONF_REGION
from homeassistant.core import HomeAssistant

from whirlpool.httpapi.appliancesmanager import KEEPALIVE_INTERVAL_SECONDS

from . import WhirlpoolConfigEntry
from .ac import CONTROL_KEYS, STALE_SECONDS, AirconState
from .const import CONF_BRAND


def _ac_info(state: AirconState) -> dict[str, Any]:
    raw = state.appliance.get_raw_data()
    attrs = raw.get("attributes") if isinstance(raw, dict) else None
    attrs = attrs if isinstance(attrs, dict) else {}
    return {
        "model_number": state.appliance.appliance_info.model_number,
        "online_reported": state.online,
        "connected": state.connected,
        "stale": state.stale,
        "last_communication_utc": (
            state.last_communication.isoformat() if state.last_communication else None
        ),
        "failed_commands_since_setup": state.failed_commands,
        "capabilities": {
            "source": state.profile_source,
            "download_status": state.profile_status,
            "modes": sorted(mode.name for mode in state.modes)
            if state.modes is not None
            else None,
            "fan_speeds": sorted(speed.name for speed in state.fan_speeds)
            if state.fan_speeds is not None
            else None,
            "swing_supported": state.swing_supported,
            "turbo_disables_eco": state.profile.turbo_disables_eco,
            "eco_disables_turbo": state.profile.eco_disables_turbo,
            "eco_disabled_modes": sorted(state.profile.eco_disabled_modes),
        },
        "target_humidity": state.humidity_diagnostics,
        "humidity_range_and_step": state.humidity_range,
        "controls": {
            name: "available"
            if name in state.controls
            else "unknown"
            if state.feature_available(name)
            else "invalid_or_read_only"
            if key in attrs
            else "missing"
            for name, key in CONTROL_KEYS.items()
        },
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: WhirlpoolConfigEntry
) -> dict[str, Any]:
    """Omit account details, device identifiers, names, credentials and raw payloads."""
    runtime = config_entry.runtime_data
    manager = runtime.manager
    return {
        "region": config_entry.data.get(CONF_REGION, "EU"),
        "brand": config_entry.data.get(CONF_BRAND, "Whirlpool"),
        "discovery": manager.discovery_diagnostics,
        "connection": getattr(manager, "connection_diagnostics", None),
        "keepalive_seconds": KEEPALIVE_INTERVAL_SECONDS,
        "stale_after_seconds": STALE_SECONDS,
        "aircons": [_ac_info(state) for state in runtime.aircons],
        "other_appliances": {
            group: [
                {
                    "model_number": item.appliance_info.model_number,
                    "category": item.appliance_info.category,
                }
                for item in getattr(manager, group)
            ]
            for group in (
                "washers",
                "dryers",
                "ovens",
                "microwaves",
                "refrigerators",
                "unsupported_appliances",
            )
        },
    }
