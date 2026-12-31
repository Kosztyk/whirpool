"""Read the AC options supported by the model without sending appliance commands."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from aiohttp import ClientError, ClientSession

from whirlpool.aircon import FanSpeed, Mode
from whirlpool.auth import Auth
from whirlpool.backendselector import URLS, BackendSelector
from whirlpool.httpapi.aircon import (
    FANSPEED_MAP,
    MODES_MAP,
    SETTING_DISPLAY_BRIGHTNESS,
    SETTING_ECO_MODE,
    SETTING_FAN_SPEED,
    SETTING_HORZ_LOUVER_SWING,
    SETTING_HUMIDITY,
    SETTING_MODE,
    SETTING_QUIET_MODE,
    SETTING_TURBO_MODE,
    Aircon,
)

_TIMEOUT = 5
_AIRCONNECT = "DDM_AIRCONDITIONER_AIRCONNECT_EMEA_V1"
SPIW312_MODEL = "SPIW312A2WF"
_MODES = {
    Mode.Cool: "AcModeCooling",
    Mode.Heat: "AcModeHeating",
    Mode.Fan: "AcModeAir",
    Mode.SixthSense: "AcModeSixthSenseAuto",
}
_SPEEDS = {
    FanSpeed.Off: "Off",
    FanSpeed.Auto: "Automatic",
    FanSpeed.Low: "Low",
    FanSpeed.Medium: "Medium",
    FanSpeed.High: "High",
}
_CONTROLS = {
    "turbo": ("TurboMode", SETTING_TURBO_MODE),
    "eco": ("EcoMode", SETTING_ECO_MODE),
    "quiet": ("QuietMode", SETTING_QUIET_MODE),
    "display": ("Brightness", SETTING_DISPLAY_BRIGHTNESS),
    "swing": ("Swing", SETTING_HORZ_LOUVER_SWING),
}
_OTHER = {"eco": "turbo", "turbo": "eco"}


@dataclass(frozen=True, slots=True)
class AirconProfile:
    """Static capabilities. None denotes missing evidence, distinct from an empty set."""

    modes: frozenset[Mode] | None = None
    fan_speeds: frozenset[FanSpeed] | None = None
    controls: frozenset[str] | None = None
    turbo_disables_eco: bool = False
    eco_disables_turbo: bool = False
    eco_disabled_modes: frozenset[str] = frozenset()
    humidity_visible: bool | None = None
    humidity_read_only: bool = False
    described_controls: frozenset[str] | None = None
    explicit_enables: frozenset[str] = frozenset()
    eco_rules_known: bool = False

    def supports(self, key: str) -> bool | None:
        """Incomplete profiles leave unmentioned controls to live discovery."""
        if self.controls is None or (
            self.described_controls is not None and key not in self.described_controls
        ):
            return None
        return key in self.controls

    def with_fallback(self, fallback: AirconProfile) -> AirconProfile:
        """Fill only absent data from an exact model match."""
        controls = {}
        for key in _CONTROLS:
            supported = self.supports(key)
            if supported is None:
                supported = fallback.supports(key)
            if supported is not None:
                controls[key] = supported

        def paired(key: str) -> bool:
            # Keep the pairing requirement when the other flag is inaccessible.
            # The command guard will reject enabling instead of writing one flag.
            if not controls.get(key):
                return False
            source = self if key in self.explicit_enables else fallback
            return (
                source.turbo_disables_eco
                if key == "turbo"
                else source.eco_disables_turbo
            )

        return AirconProfile(
            modes=self.modes if self.modes is not None else fallback.modes,
            fan_speeds=self.fan_speeds
            if self.fan_speeds is not None
            else fallback.fan_speeds,
            controls=frozenset(k for k, v in controls.items() if v)
            if controls
            else None,
            described_controls=frozenset(controls) if controls else None,
            explicit_enables=self.explicit_enables | fallback.explicit_enables,
            turbo_disables_eco=paired("turbo"),
            eco_disables_turbo=paired("eco"),
            eco_disabled_modes=(
                self.eco_disabled_modes
                if self.eco_rules_known
                else self.eco_disabled_modes | fallback.eco_disabled_modes
            ),
            eco_rules_known=self.eco_rules_known or fallback.eco_rules_known,
            humidity_read_only=self.humidity_read_only or fallback.humidity_read_only,
            humidity_visible=(
                self.humidity_visible
                if self.humidity_visible is not None
                else fallback.humidity_visible
            ),
        )


# Verified against the SPIW312A2WF inventory and EMEA V1 profile in SDK PR #279.
# This only supplies static model metadata. Live write permissions still apply.
_SPIW312 = AirconProfile(
    modes=frozenset(_MODES),
    fan_speeds=frozenset(_SPEEDS),
    controls=frozenset(_CONTROLS),
    turbo_disables_eco=True,
    eco_disables_turbo=True,
    eco_disabled_modes=frozenset({"2", "4"}),
    humidity_visible=False,
    described_controls=frozenset(_CONTROLS),
    explicit_enables=frozenset(_OTHER),
    eco_rules_known=True,
)


def known_profile(appliance: Aircon) -> AirconProfile | None:
    """A model number or a shared data model key alone is insufficient."""
    info = appliance.appliance_info
    if (
        info.model_number == SPIW312_MODEL
        and isinstance(info.raw_info, dict)
        and info.raw_info.get("DATA_MODEL_KEY") == _AIRCONNECT
    ):
        return _SPIW312
    return None


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _cycle_modes(tree: dict[str, Any]) -> set[str]:
    """Only trust mode names explicitly listed by SetCycle actions."""
    result: set[str] = set()
    pending = [tree]
    while pending:
        item = pending.pop()
        values = _mapping(item.get("Attributes")).get(SETTING_MODE)
        if "Name" in item and isinstance(values, list):
            result.update(name for name in values if isinstance(name, str))
        else:
            pending.extend(child for child in item.values() if isinstance(child, dict))
    return result


def _eco_rules(entry: dict[str, Any]) -> tuple[frozenset[str], bool]:
    rules = _mapping(
        _mapping(entry.get("ApplianceRulesets")).get("AirConditionerCavity")
    )
    blocked: set[str] = set()
    known = isinstance(rules.get("Runtime"), list)
    for section in ("Runtime", "UserSelection"):
        items = rules.get(section)
        if not isinstance(items, list):
            continue
        for rule in items:
            if not isinstance(rule, dict):
                known = False
                continue
            # Attribute-only rules may legitimately omit the features map.
            features = rule.get("features", {})
            if not isinstance(features, dict) or (
                "EcoMode" in features and not isinstance(features["EcoMode"], bool)
            ):
                known = False
                continue
            if features.get("EcoMode") is not False:
                continue
            condition = _mapping(rule.get("condition"))
            codes = condition.get("value")
            if condition.get("key") != SETTING_MODE or condition.get("type") != "value":
                known = False
                continue
            operator = condition.get("valueOperator")
            if operator == "=" and not isinstance(codes, list):
                codes = [codes]
            if (
                operator not in ("in", "=")
                or not isinstance(codes, list)
                or not codes
                or (operator == "=" and len(codes) != 1)
                or not all(type(v) in (str, int) and str(v).isdigit() for v in codes)
            ):
                known = False
                continue
            blocked.update(str(v) for v in codes)
    return frozenset(blocked), known


def parse_profile(model: dict[str, Any]) -> AirconProfile | None:
    """Translate a Whirlpool device data model into a small, typed allowlist."""
    raw_attributes = _mapping(_mapping(model).get("dataModel")).get("attributes")
    entries = _mapping(_mapping(model).get("personality")).get("capability")
    if not isinstance(raw_attributes, list):
        return None
    if not isinstance(entries, list):
        entries = []
    attributes: dict[str, dict[str, Any]] = {}
    for attr in raw_attributes:
        if not isinstance(name := _mapping(attr).get("M2MAttributeName"), str):
            continue
        # A conflicting declaration must never turn a read-only item writable.
        if name in attributes and attributes[name] != attr:
            attributes[name] = {"DeviceIO": "RO"}
        else:
            attributes[name] = attr
    if not attributes:
        return None
    for entry in entries:
        match entry:
            case {
                "Capability": {"AirConditionerCavity": dict() as cavity},
                "Features": {"Common": dict() as common},
            }:
                break
    else:
        # A partial personality cannot grant permissions. Preserve explicit
        # read-only declarations when merging a known model's defaults.
        entry, cavity, common = {}, {}, {}
    mapping = _mapping(
        _mapping(entry.get("AttributesMapping")).get("AirConditionerCavity")
    )

    def writable(feature: str, name: str) -> bool:
        attr = attributes.get(name, {})
        return (
            mapping.get(feature) == name
            and attr.get("DeviceIO") == "RW"
            and attr.get("MappedAttributeName", name) == name
        )

    def visible(feature: str, name: str) -> bool | None:
        option = _mapping(common.get(feature))
        mapped = "HorzLouverSwing" if feature == "Swing" else feature
        if option.get("Visible") is False:
            return False
        if name in attributes and attributes[name].get("DeviceIO") == "RO":
            return False
        if option.get("Visible") is not True:
            return None
        return writable(mapped, name) and (
            feature == "Swing"
            or _mapping(option.get("StateAttributes")).get("State") == name
        )

    def enum_values(feature: str, name: str) -> dict[str, str] | None:
        if (supported := visible(feature, name)) is None:
            return None
        if not supported:
            return {}
        enum = attributes[name].get("EnumValues")
        return enum if isinstance(enum, dict) else None

    modes = None
    mode_enum = enum_values("Mode", SETTING_MODE)
    cycles = cavity.get("SetCycle")
    if mode_enum == {}:
        modes = frozenset()
    elif mode_enum is not None and isinstance(cycles, dict):
        names = _cycle_modes(cycles)
        modes = frozenset(
            mode
            for mode, name in _MODES.items()
            if name in names and mode_enum.get(MODES_MAP[mode]) == name
        )
    speeds = None
    if (fan_enum := enum_values("FanSpeed", SETTING_FAN_SPEED)) is not None:
        speeds = frozenset(
            speed
            for speed, name in _SPEEDS.items()
            if fan_enum.get(FANSPEED_MAP[speed]) == name
        )

    described: set[str] = set()
    controls: set[str] = set()
    explicit: set[str] = set()
    paired: set[str] = set()
    for key, (feature, name) in _CONTROLS.items():
        if (supported := visible(feature, name)) is None:
            continue
        described.add(key)
        if not supported:
            continue
        option = common[feature]
        enum = _mapping(attributes[name].get("EnumValues"))
        on = "1"
        if key == "display":
            if enum.get("0") != "Off" or enum.get("4") != "High":
                continue
            on = "4"
        elif key == "swing":
            if (
                enum.get("0") != "HorzLouverSwingOff"
                or enum.get("1") != "HorzLouverSwingFull"
                or "Payload" not in option
            ):
                continue
        elif attributes[name].get("DataType") != "Boolean":
            continue
        # Reject unknown payloads rather than forwarding arbitrary fields.
        if "Payload" in option:
            payload = _mapping(option["Payload"])
            if payload.get("Disabled") != {name: "0"}:
                continue
            enabled = payload.get("Enabled")
            if enabled != {name: on}:
                if key not in _OTHER:
                    continue
                other_feature, other = _CONTROLS[_OTHER[key]]
                if (
                    enabled != {name: "1", other: "0"}
                    or not writable(other_feature, other)
                    or attributes[other].get("DataType") != "Boolean"
                ):
                    continue
                paired.add(key)
            if key in _OTHER:
                explicit.add(key)
        controls.add(key)

    blocked, rules_known = _eco_rules(entry)
    humidity = visible("Humidity", SETTING_HUMIDITY)
    if (
        not described
        and modes is None
        and speeds is None
        and humidity is None
        and not blocked
    ):
        return None
    return AirconProfile(
        modes=modes,
        fan_speeds=speeds,
        controls=frozenset(controls) if described else None,
        described_controls=frozenset(described) if described else None,
        explicit_enables=frozenset(explicit),
        turbo_disables_eco="turbo" in paired,
        eco_disables_turbo="eco" in paired,
        eco_disabled_modes=blocked,
        eco_rules_known=rules_known,
        humidity_visible=humidity,
        humidity_read_only=attributes.get(SETTING_HUMIDITY, {}).get("DeviceIO") == "RO",
    )


async def download_profiles(
    session: ClientSession, selector: BackendSelector, auth: Auth, saids: list[str]
) -> tuple[dict[str, AirconProfile], str]:
    """Read model metadata once for this account, without changing authentication."""
    if not saids:
        return {}, "not_requested"
    requested = list(dict.fromkeys(saids))
    try:
        # Never use a URL from an appliance payload or redirect an authorized POST.
        base_url = selector.base_url
        if base_url not in URLS.values():
            return {}, "request_failed"
        async with (
            asyncio.timeout(_TIMEOUT),
            session.post(
                f"{base_url}/api/v2/DeviceDataModel",
                headers=auth.create_headers(),
                json={"saIdList": requested},
                allow_redirects=False,
            ) as response,
        ):
            if response.status in (401, 403):
                return {}, "unauthorized"
            if response.status != 200:
                return {}, f"http_{response.status}"
            result = json.loads(await response.text())
    except TimeoutError:
        return {}, "timeout"
    except ClientError, OSError, RuntimeError, AttributeError:
        return {}, "request_failed"
    except ValueError, TypeError, RecursionError:
        return {}, "invalid_response"
    if not isinstance(result, dict):
        return {}, "invalid_response"
    profiles = {
        said: profile
        for said in requested
        if isinstance(model := result.get(said), dict)
        and (profile := parse_profile(model)) is not None
    }
    if not profiles:
        return {}, "missing"
    return profiles, "available" if len(profiles) == len(requested) else "partial"
