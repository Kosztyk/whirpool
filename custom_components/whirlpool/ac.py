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

from whirlpool.aircon import Mode
from whirlpool.auth import AccountLockedError
from whirlpool.httpapi.aircon import (
    MODES_MAP,
    SETTING_DISPLAY_BRIGHTNESS,
    SETTING_ECO_MODE,
    SETTING_HUMIDITY,
    SETTING_MODE,
    SETTING_QUIET_MODE,
    SETTING_TURBO_MODE,
    SETVAL_DISPLAY_BRIGHTNESS_OFF,
    SETVAL_DISPLAY_BRIGHTNESS_ON,
    SETVAL_MODE_SIXTH_SENSE,
    Aircon,
)
from whirlpool.httpapi.appliance import ATTR_ONLINE

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
# Allow two missed five-minute keepalives and time for network retries.
STALE_SECONDS = 12 * 60
CONFIRM_SECONDS = 3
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


def _writable(item: Any) -> bool:
    if not isinstance(item, dict) or item.get("value") is None:
        return False
    if str(item.get("readOnly", "")).lower() in {"true", "1"}:
        return False
    if any(
        str(item.get(k, "")).lower() in {"false", "0"}
        for k in ("writable", "isWritable", "supported")
    ):
        return False
    return str(item.get("access", "")).lower() not in {
        "r",
        "read",
        "readonly",
        "read_only",
    }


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
        if not _writable(item):
            continue
        value = str(item["value"])
        choices = _values(item)
        if key == "target_humidity":
            if _humidity_range(item) is None:
                continue
        elif key == "sixth_sense":
            if value not in MODES_MAP.values():
                continue
            if choices is not None and (
                SETVAL_MODE_SIXTH_SENSE not in choices
                or not choices.intersection(_MANUAL_MODES)
            ):
                continue
        else:
            codes = (
                {SETVAL_DISPLAY_BRIGHTNESS_OFF, SETVAL_DISPLAY_BRIGHTNESS_ON}
                if key == "display"
                else {"0", "1"}
            )
            if value not in codes or (choices is not None and not codes <= choices):
                continue
        controls[key] = value
    return controls


class AirconState:
    """Manage state freshness and serialize commands for one appliance."""

    def __init__(self, hass: HomeAssistant, appliance: Aircon) -> None:
        self.hass = hass
        self.appliance = appliance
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
        self.controls = supported_controls(attrs)
        self.humidity_range = (
            _humidity_range(attrs[SETTING_HUMIDITY])
            if "target_humidity" in self.controls
            else None
        )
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

    def switch_state(self, key: str) -> bool | None:
        if not self.connected or key not in self.controls:
            return None
        code = {
            "sixth_sense": SETVAL_MODE_SIXTH_SENSE,
            "display": SETVAL_DISPLAY_BRIGHTNESS_ON,
        }.get(key, "1")
        return self.controls[key] == code

    async def command(
        self,
        operation: Callable[[], Awaitable[bool]],
        *following: Callable[[], Awaitable[bool]],
        feature: str | None = None,
    ) -> None:
        """Run the steps under one lock, stopping on the first failure."""
        async with self._lock:
            if not self.connected:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="not_connected"
                )
            if feature is not None and feature not in self.controls:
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
        try:
            async with asyncio.timeout(30):
                await self.appliance.fetch_data()
        except _NETWORK_ERRORS as err:
            _LOGGER.debug("Whirlpool AC readback failed (%s)", type(err).__name__)

    async def set_humidity(self, value: float) -> None:
        async def send() -> bool:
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
            return await self.appliance.set_humidity(humidity)

        await self.command(send, feature="target_humidity")

    async def set_switch(self, key: str, enabled: bool) -> None:
        ac = self.appliance

        async def send() -> bool:
            if key == "sixth_sense":
                # A preceding write might still be waiting for its push update.
                # Never skip the reverse command based on the cached mode.
                if enabled:
                    return await ac.set_mode(Mode.SixthSense)
                mode = self.last_manual or self.read(ac.get_mode)
                item = ac.get_raw_data()["attributes"][SETTING_MODE]
                choices = _values(item)
                if mode not in _MANUAL_MODES.values() or (
                    choices is not None and MODES_MAP[mode] not in choices
                ):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="unsupported_capability",
                    )
                return await ac.set_mode(mode)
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
