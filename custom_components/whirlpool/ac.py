"""One subscription per HTTP AC, shared by climate, controls and measurements."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from aiohttp import ClientError
from homeassistant.components.climate import DEFAULT_MAX_HUMIDITY, DEFAULT_MIN_HUMIDITY
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from whirlpool.aircon import FanSpeed, Mode
from whirlpool.auth import AccountLockedError
from whirlpool.httpapi.aircon import (
    FANSPEED_MAP,
    MODES_MAP,
    SETTING_DISPLAY_BRIGHTNESS,
    SETTING_ECO_MODE,
    SETTING_FAN_SPEED,
    SETTING_HORZ_LOUVER_SWING,
    SETTING_HUMIDITY,
    SETTING_MODE,
    SETTING_POWER,
    SETTING_QUIET_MODE,
    SETTING_TURBO_MODE,
    SETVAL_DISPLAY_BRIGHTNESS_OFF,
    SETVAL_DISPLAY_BRIGHTNESS_ON,
    SETVAL_MODE_SIXTH_SENSE,
    Aircon,
)
from whirlpool.httpapi.appliance import ATTR_ONLINE

from .const import DOMAIN
from .profile import SPIW312_MODEL, AirconProfile, known_profile

_LOGGER = logging.getLogger(__name__)
# Allow two missed five-minute keepalives and time for network retries.
STALE_SECONDS = 12 * 60
CONFIRM_SECONDS = 3
PUSH_ONLY = "_whirlpool_native_push_only"
SWITCH_KEYS = {
    "sixth_sense": SETTING_MODE,
    "turbo": SETTING_TURBO_MODE,
    "eco": SETTING_ECO_MODE,
    "quiet": SETTING_QUIET_MODE,
    "display": SETTING_DISPLAY_BRIGHTNESS,
}
CONTROL_KEYS = {**SWITCH_KEYS, "target_humidity": SETTING_HUMIDITY}
_MANUAL_MODES = {
    code: mode for mode, code in MODES_MAP.items() if mode != Mode.SixthSense
}
_NETWORK_ERRORS = (
    ClientError,
    TimeoutError,
    OSError,
    AccountLockedError,
    ValueError,
    TypeError,
    KeyError,
)


def _values(item: dict[str, Any]) -> set[str] | None:
    """Respect capability metadata if supplied by this Whirlpool backend."""
    for name in ("allowedValues", "validValues"):
        if name in item:
            choices = item[name]
            if not isinstance(choices, (list, tuple)):
                return set()
            return {str(value) for value in choices}
    return None


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
        return int(n) if n.is_integer() else None
    except ValueError, TypeError, OverflowError:
        return None


def _restricted(item: dict[str, Any]) -> bool:
    """Explicit permission flags override advertised or previous support."""
    if str(item.get("readOnly", "")).lower() in {"true", "1"}:
        return True
    if any(
        str(item.get(k, "")).lower() in {"false", "0"}
        for k in ("writable", "isWritable", "supported")
    ):
        return True
    return str(item.get("access", "")).lower() in {
        "r",
        "read",
        "readonly",
        "read_only",
    }


def _allowed[T](
    item: Any, model: frozenset[T] | None, mapping: dict[T, str]
) -> frozenset[T] | None:
    """Only offer SDK commands permitted by both the profile and live limits."""
    if not isinstance(item, dict):
        return model
    if _restricted(item):
        return frozenset()
    choices = _values(item)
    if choices is None:
        return model
    return frozenset(
        option
        for option, code in mapping.items()
        if code in choices and (model is None or option in model)
    )


def _switch_restricted(key: str, item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if _restricted(item):
        return True
    choices = _values(item)
    if choices is None:
        return False
    if key == "sixth_sense":
        return SETVAL_MODE_SIXTH_SENSE not in choices or not choices.intersection(
            _MANUAL_MODES
        )
    required = (
        {SETVAL_DISPLAY_BRIGHTNESS_OFF, SETVAL_DISPLAY_BRIGHTNESS_ON}
        if key == "display"
        else {"0", "1"}
    )
    return not required <= choices


def _humidity_range(item: dict[str, Any]) -> tuple[int, int, int] | None:
    """Use reported limits, falling back to HA climate limits for bare attributes."""
    value = _integer(item.get("value"))
    low = _integer(item.get("minValue", item.get("min", DEFAULT_MIN_HUMIDITY)))
    high = _integer(item.get("maxValue", item.get("max", DEFAULT_MAX_HUMIDITY)))
    step = _integer(item.get("step", 1))
    choices = _values(item)
    if choices is not None:
        numbers = sorted(n for s in choices if (n := _integer(s)) is not None)
        if len(numbers) < 2 or len(numbers) != len(choices):
            return None
        low, high, step = numbers[0], numbers[-1], numbers[1] - numbers[0]
        if step <= 0 or any(
            b - a != step for a, b in zip(numbers, numbers[1:], strict=False)
        ):
            return None
    if (
        value is None
        or low is None
        or high is None
        or step is None
        or not 1 <= low < high <= 100
        or not 1 <= step <= high - low
        or not low <= value <= high
        or (value - low) % step
    ):
        return None
    return low, high, step


def supported_controls(attributes: dict[str, Any]) -> dict[str, str]:
    """Accept only usable set attributes. A display reading is not a setpoint."""
    controls = {}
    for key, name in CONTROL_KEYS.items():
        item = attributes.get(name)
        if not isinstance(item, dict) or item.get("value") is None:
            continue
        value = str(item["value"])
        if key == "target_humidity":
            if _restricted(item) or _humidity_range(item) is None:
                continue
        elif _switch_restricted(key, item):
            continue
        elif key == "sixth_sense":
            if value not in MODES_MAP.values():
                continue
        else:
            codes = (
                {SETVAL_DISPLAY_BRIGHTNESS_OFF, SETVAL_DISPLAY_BRIGHTNESS_ON}
                if key == "display"
                else {"0", "1"}
            )
            if value not in codes:
                continue
        controls[key] = value
    return controls


class AirconState:
    """Manage state freshness and serialize commands for one appliance."""

    def __init__(
        self,
        hass: HomeAssistant,
        appliance: Aircon,
        *,
        profile: AirconProfile | None = None,
        profile_status: str = "not_requested",
        registered_switches: set[str] | None = None,
    ) -> None:
        self.hass = hass
        self.appliance = appliance
        # A model match may restrict writes, but cannot create a target.
        self.humidity_requires_auto = (
            appliance.appliance_info.model_number == SPIW312_MODEL
        )
        fallback = known_profile(appliance)
        self.profile = (
            profile.with_fallback(fallback)
            if profile and fallback
            else profile or fallback or AirconProfile()
        )
        self.profile_status = profile_status
        self.profile_source = (
            "cloud_with_model_defaults"
            if profile and fallback
            else "cloud"
            if profile
            else "matched_model"
            if fallback
            else "live_attributes"
        )
        self.modes = self.profile.modes
        self.fan_speeds: frozenset[FanSpeed] | None = self.profile.fan_speeds
        self.swing_supported = self.profile.supports("swing") is not False
        self.discovered: set[str] = set(registered_switches or ())
        self._blocked: set[str] = set()
        self._push_only: set[str] = set()
        self._switch_readings: dict[str, str] = {}
        self._selected: str | None = None
        self._pending: str | None = None
        self._mode_data: object = None
        self.humidity_request: dict[str, Any] | None = None
        self._humidity_limits_source: str | None = None
        self.last_communication: datetime | None = None
        self.last_manual: Mode | None = None
        self.online: bool | None = None
        self.stale = False
        self.controls: dict[str, str] = {}
        self.humidity_range: tuple[int, int, int] | None = None
        self._listeners: list[Callable[[], None]] = []
        self._expiry: asyncio.TimerHandle | None = None
        self._confirm: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self.failed_commands = 0

    @property
    def connected(self) -> bool:
        return self.online is True and not self.stale and not self._closed

    def feature_available(self, key: str) -> bool:
        """A missing reading on a discovered switch is unknown, never false."""
        if key in SWITCH_KEYS:
            return key in self.discovered and key not in self._blocked
        return key in self.controls

    @property
    def sixth_sense_supported(self) -> bool:
        return self.feature_available("sixth_sense")

    @property
    def sixth_sense_selected(self) -> bool:
        return self._selected == SETVAL_MODE_SIXTH_SENSE

    @property
    def sixth_sense_pending(self) -> bool:
        return self._pending == SETVAL_MODE_SIXTH_SENSE

    def mode_accepted(self, mode: Mode) -> None:
        """Guard queued writes without presenting an unconfirmed state to HA."""
        code = MODES_MAP[mode]
        self._pending = code if self._selected != code else None

    def _update_capabilities(self, attrs: dict[str, Any]) -> None:
        model = self.profile
        mode = attrs.get(SETTING_MODE)
        self.modes = _allowed(mode, model.modes, MODES_MAP)
        self.fan_speeds = _allowed(
            attrs.get(SETTING_FAN_SPEED), model.fan_speeds, FANSPEED_MAP
        )
        self.swing_supported = model.supports(
            "swing"
        ) is not False and not _switch_restricted(
            "swing", attrs.get(SETTING_HORZ_LOUVER_SWING)
        )
        value = str(mode.get("value")) if isinstance(mode, dict) else None
        self._selected = value if value in MODES_MAP.values() else None
        # A new full snapshot or a matching push resolves a pending selection.
        # Unrelated push updates reuse the same attributes dictionary.
        if self._mode_data is not attrs or self._pending == self._selected:
            self._pending = None
        self._mode_data = attrs
        self._blocked.clear()
        self._switch_readings = supported_controls(attrs)
        for key, name in SWITCH_KEYS.items():
            supported = (
                (Mode.SixthSense in self.modes if self.modes is not None else None)
                if key == "sixth_sense"
                else model.supports(key)
            )
            if supported is False or _switch_restricted(key, attrs.get(name)):
                self._blocked.add(key)
                self._switch_readings.pop(key, None)
            elif supported:
                self.discovered.add(key)
        # A push can restore a reading on an existing switch, but only a
        # complete snapshot can supply permissions for direct or paired writes.
        self._push_only = {
            name
            for name, item in attrs.items()
            if isinstance(item, dict) and item.get(PUSH_ONLY) is True
        }
        self.controls = {
            key: value
            for key, value in self._switch_readings.items()
            if CONTROL_KEYS[key] not in self._push_only
        }
        self.discovered.update(self.controls)
        self.humidity_range = None
        self._humidity_limits_source = None
        if "target_humidity" in self.controls:
            item = attrs[SETTING_HUMIDITY]
            self.humidity_range = _humidity_range(item)
            self._humidity_limits_source = (
                "appliance"
                if _values(item) is not None
                or (
                    ("minValue" in item or "min" in item)
                    and ("maxValue" in item or "max" in item)
                )
                else "includes_ha_defaults"
            )

    @callback
    def start(self) -> None:
        self.appliance.register_attr_callback(self._receive)
        # HTTP discovery has already attempted a full data read.
        self._expiry = self.hass.loop.call_later(STALE_SECONDS, self._expire)
        if self.appliance.get_raw_data():
            self._receive()

    @callback
    def listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @callback
    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("Whirlpool AC state listener failed")

    @callback
    def _receive(self) -> None:
        """Only data received from the SDK can renew the freshness timer."""
        if self._closed:
            return
        raw = self.appliance.get_raw_data()
        attrs = raw.get("attributes") if isinstance(raw, dict) else None
        online = attrs.get(ATTR_ONLINE) if isinstance(attrs, dict) else None
        if not isinstance(online, dict) or str(online.get("value")) not in ("0", "1"):
            self.online = None
            self.controls = {}
            self.humidity_range = None
            self._notify()
            return
        was_connected = self.connected
        had_data = self.last_communication is not None
        self.last_communication = datetime.now(UTC)
        self.stale = False
        self.online = str(online["value"]) == "1"
        if had_data and was_connected != self.connected:
            _LOGGER.info(
                "Whirlpool AC is %s", "online" if self.connected else "offline"
            )
        self._update_capabilities(attrs)
        manual = _MANUAL_MODES.get(self.controls.get("sixth_sense", ""))
        if manual is not None:
            self.last_manual = manual
        if self._expiry:
            self._expiry.cancel()
        self._expiry = self.hass.loop.call_later(STALE_SECONDS, self._expire)
        self._notify()

    @callback
    def _expire(self) -> None:
        self._expiry = None
        if self.connected or self.online is None:
            _LOGGER.info("No fresh Whirlpool AC data for %s seconds", STALE_SECONDS)
        self.stale = True
        self._notify()

    def read[T](self, getter: Callable[[], T]) -> T | None:
        """A missing or malformed optional measurement must not break its siblings."""
        if not self.connected:
            return None
        try:
            return getter()
        except ValueError, KeyError, TypeError, AttributeError, OverflowError:
            return None

    @property
    def humidity(self) -> int | None:
        value = self.read(self.appliance.get_current_humidity)
        return value if value is not None and 0 <= value <= 100 else None

    @property
    def target_humidity(self) -> int | None:
        return (
            _integer(self.controls.get("target_humidity")) if self.connected else None
        )

    @property
    def humidity_writable(self) -> bool:
        """Only enable the SPIW312 target after power and Auto are confirmed."""
        if (
            not self.connected
            or self.humidity_range is None
            or self.profile.humidity_read_only
        ):
            return False
        if not self.humidity_requires_auto:
            return True
        raw = self.appliance.get_raw_data()
        attrs = raw.get("attributes") if isinstance(raw, dict) else None
        power = attrs.get(SETTING_POWER) if isinstance(attrs, dict) else None
        return (
            self.sixth_sense_selected
            and self._pending is None
            and "sixth_sense" in self.controls
            and isinstance(power, dict)
            and str(power.get("value")) == "1"
        )

    def switch_state(self, key: str) -> bool | None:
        if not self.connected or key not in self._switch_readings:
            return None
        code = {
            "sixth_sense": SETVAL_MODE_SIXTH_SENSE,
            "display": SETVAL_DISPLAY_BRIGHTNESS_ON,
        }.get(key, "1")
        return self._switch_readings[key] == code

    async def command(
        self,
        operation: Callable[[], Awaitable[bool]],
        *following: Callable[[], Awaitable[bool]],
        feature: str | None = None,
        settings: tuple[str, ...] = (),
        validate: Callable[[], None] | None = None,
    ) -> None:
        """Run the steps under one lock, stopping on the first failure."""
        async with self._lock:
            if not self.connected:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="not_connected"
                )
            if validate is not None:
                validate()
            if not self._push_only.isdisjoint(settings) or (
                feature is not None and feature not in self.controls
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="unsupported_capability"
                )
            accepted = False
            try:
                async with asyncio.timeout(45):
                    for step in (operation, *following):
                        if not await step():
                            break
                        accepted = True
                    else:
                        return
            except _NETWORK_ERRORS as err:
                _LOGGER.debug("Whirlpool AC command failed (%s)", type(err).__name__)
            finally:
                # A mode can take effect even if the subsequent setpoint fails.
                if accepted:
                    self._schedule_confirmation()
            self.failed_commands += 1
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="request_failed"
            )

    @callback
    def _schedule_confirmation(self) -> None:
        if self._closed:
            return
        if self._confirm and not self._confirm.done():
            self._confirm.cancel()
        self._confirm = self.hass.async_create_background_task(
            self._refresh_after_write(), "Whirlpool AC state confirmation"
        )

    async def _refresh_after_write(self) -> None:
        """Coalesce rapid changes. Read back once, never replay the write."""
        await asyncio.sleep(CONFIRM_SECONDS)
        request = self.humidity_request
        check_target = request is not None and request["readback"] == "pending"
        try:
            async with asyncio.timeout(30):
                fresh = await self.appliance.fetch_data()
        except _NETWORK_ERRORS as err:
            fresh = False
            _LOGGER.debug("Whirlpool AC readback failed (%s)", type(err).__name__)
        if check_target and request is not None and request is self.humidity_request:
            # A matching cloud echo cannot prove physical humidity regulation.
            reported = self.target_humidity if fresh else None
            request["reported_percent"] = reported
            request["readback"] = (
                "unknown"
                if reported is None
                else "matches"
                if reported == request["requested_percent"]
                else "differs"
            )
            request["checked_utc"] = datetime.now(UTC).isoformat()

    @property
    def humidity_diagnostics(self) -> dict[str, Any]:
        return {
            "model_control_visible": self.profile.humidity_visible,
            "limits_source": self._humidity_limits_source,
            "reported_percent": self.target_humidity,
            "last_request": self.humidity_request,
            "requires_sixth_sense": self.humidity_requires_auto,
            "writable_now": self.humidity_writable,
            "physical_support": "model_tested_in_sixth_sense"
            if self.humidity_requires_auto
            else "unverified",
        }

    async def set_humidity(self, value: float) -> None:
        async def send() -> bool:
            # Recheck under the command lock, including queued mode changes.
            if self.profile.humidity_read_only:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="unsupported_capability"
                )
            if not self.humidity_writable:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="humidity_requires_auto"
                )
            humidity = _integer(value)
            assert self.humidity_range is not None
            low, high, step = self.humidity_range
            if (
                humidity is None
                or not low <= humidity <= high
                or (humidity - low) % step
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_value_set"
                )
            request = {
                "requested_percent": humidity,
                "previous_percent": self.target_humidity,
                "selected_mode": self._selected,
                "requested_utc": datetime.now(UTC).isoformat(),
                "readback": "not_accepted",
            }
            self.humidity_request = request
            if not await self.appliance.set_humidity(humidity):
                return False
            request["readback"] = "pending"
            return True

        await self.command(send, feature="target_humidity")

    async def set_switch(self, key: str, enabled: bool) -> None:
        ac = self.appliance

        async def send() -> bool:
            if key == "sixth_sense":
                # A preceding write might still be waiting for its push update.
                # Never skip the reverse command based on the cached mode.
                mode = (
                    Mode.SixthSense
                    if enabled
                    else self.last_manual or self.read(ac.get_mode)
                )
                if (
                    mode is None
                    or (not enabled and mode not in _MANUAL_MODES.values())
                    or (self.modes is not None and mode not in self.modes)
                ):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="unsupported_capability",
                    )
                if not await ac.set_mode(mode):
                    return False
                self.mode_accepted(mode)
                return True
            if enabled and key == "eco" and self.profile.eco_disabled_modes:
                # Never clear Turbo when Eco is blocked or the mode is uncertain.
                blocked = self.profile.eco_disabled_modes
                if (
                    self._selected is None
                    or self._selected in blocked
                    or self._pending in blocked
                ):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="eco_mode_restricted"
                    )
            if enabled and (
                (key == "turbo" and self.profile.turbo_disables_eco)
                or (key == "eco" and self.profile.eco_disables_turbo)
            ):
                other = "eco" if key == "turbo" else "turbo"
                if other not in self.controls:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="unsupported_capability",
                    )
                # One fixed two-field payload. Never fall back to separate writes.
                return await ac.send_attributes(
                    {SWITCH_KEYS[key]: "1", SWITCH_KEYS[other]: "0"}
                )
            setter = {
                "turbo": ac.set_turbo_mode,
                "quiet": ac.set_quiet_mode,
                "eco": ac.set_eco_mode,
                "display": ac.set_display_on,
            }[key]
            return await setter(enabled)

        await self.command(send, feature=key)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.appliance.unregister_attr_callback(self._receive)
        self._listeners.clear()
        if self._expiry:
            self._expiry.cancel()
        if self._confirm and not self._confirm.done():
            self._confirm.cancel()
            with suppress(asyncio.CancelledError):
                await self._confirm
