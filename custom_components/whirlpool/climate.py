# Adapted from Home Assistant Core 2026.12.4 for Whirlpool Native 1.1.3.
"""Platform for climate integration."""

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, override

from homeassistant.components.climate import (
    DEFAULT_MAX_HUMIDITY,
    DEFAULT_MIN_HUMIDITY,
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    FAN_OFF,
    SWING_HORIZONTAL,
    SWING_OFF,
    ClimateEntity,
    ClimateEntityFeature,
    ClimateServiceArgument,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from whirlpool.aircon import FanSpeed as AirconFanSpeed
from whirlpool.aircon import Mode as AirconMode
from whirlpool.httpapi.aircon import (
    SETTING_FAN_SPEED,
    SETTING_HORZ_LOUVER_SWING,
    SETTING_MODE,
    SETTING_POWER,
)

from . import WhirlpoolConfigEntry
from .ac_entity import AirconEntity
from .const import DOMAIN

PARALLEL_UPDATES = 1

AIRCON_MODE_MAP = {
    AirconMode.Cool: HVACMode.COOL,
    AirconMode.Heat: HVACMode.HEAT,
    AirconMode.Fan: HVACMode.FAN_ONLY,
}

HVAC_MODE_TO_AIRCON_MODE = {v: k for k, v in AIRCON_MODE_MAP.items()}
HVAC_MODE_TO_AIRCON_MODE[HVACMode.AUTO] = AirconMode.SixthSense

AIRCON_FANSPEED_MAP = {
    AirconFanSpeed.Off: FAN_OFF,
    AirconFanSpeed.Auto: FAN_AUTO,
    AirconFanSpeed.Low: FAN_LOW,
    AirconFanSpeed.Medium: FAN_MEDIUM,
    AirconFanSpeed.High: FAN_HIGH,
}

FAN_MODE_TO_AIRCON_FANSPEED = {v: k for k, v in AIRCON_FANSPEED_MAP.items()}

SUPPORTED_MAX_TEMP = 30
SUPPORTED_MIN_TEMP = 16
SUPPORTED_SWING_MODES = [SWING_HORIZONTAL, SWING_OFF]
SUPPORTED_TARGET_TEMPERATURE_STEP = 1


def _require_supported(supported: bool) -> None:
    if not supported:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unsupported_capability"
        )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: WhirlpoolConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up entry."""
    async_add_entities(
        AirConEntity(state) for state in config_entry.runtime_data.aircons
    )


class AirConEntity(AirconEntity, ClimateEntity):
    """Representation of an air conditioner."""

    _attr_name = None

    _attr_max_temp = SUPPORTED_MAX_TEMP
    _attr_min_temp = SUPPORTED_MIN_TEMP
    _base_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
    )
    _attr_target_temperature_step = SUPPORTED_TARGET_TEMPERATURE_STEP
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = self._base_features
        if self.fan_modes:
            features |= ClimateEntityFeature.FAN_MODE
        if self.ac.swing_supported:
            features |= ClimateEntityFeature.SWING_MODE
        if self.ac.humidity_writable:
            features |= ClimateEntityFeature.TARGET_HUMIDITY
        return features

    @property
    def hvac_modes(self) -> list[HVACMode]:
        supported = self.ac.modes
        modes = [HVACMode.OFF]
        modes.extend(
            mode
            for key, mode in AIRCON_MODE_MAP.items()
            if supported is None or key in supported
        )
        if self.ac.sixth_sense_supported:
            modes.append(HVACMode.AUTO)
        return modes

    @property
    def fan_modes(self) -> list[str]:
        supported = self.ac.fan_speeds
        return [
            mode
            for key, mode in AIRCON_FANSPEED_MAP.items()
            if supported is None or key in supported
        ]

    @property
    def swing_modes(self) -> list[str]:
        return SUPPORTED_SWING_MODES if self.ac.swing_supported else []

    @property
    @override
    def native_current_temperature(self) -> float | None:
        return self.ac.read(self.ac.appliance.get_current_temp)

    @property
    @override
    def native_target_temperature(self) -> float | None:
        # 6th Sense controls the target even when it reports a manual cycle.
        if self.ac.sixth_sense_selected:
            return None
        return self.ac.read(self.ac.appliance.get_temp)

    @override
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Apply the optional HVAC mode and target temperature in one action."""
        await self._set_mode_and_temperature(
            hvac_mode=kwargs.get(ClimateServiceArgument.HVAC_MODE),
            temperature=kwargs[ClimateServiceArgument.TEMPERATURE],
        )

    @property
    def current_humidity(self) -> int | None:
        return self.ac.humidity

    @property
    def target_humidity(self) -> int | None:
        return self.ac.target_humidity

    @property
    def min_humidity(self) -> int:
        return (
            self.ac.humidity_range[0]
            if self.ac.humidity_range
            else DEFAULT_MIN_HUMIDITY
        )

    @property
    def max_humidity(self) -> int:
        return (
            self.ac.humidity_range[1]
            if self.ac.humidity_range
            else DEFAULT_MAX_HUMIDITY
        )

    @property
    def target_humidity_step(self) -> int | None:
        return self.ac.humidity_range[2] if self.ac.humidity_range else None

    async def async_set_humidity(self, humidity: int) -> None:
        await self.ac.set_humidity(humidity)

    def _binary_setting(self, key: str) -> bool | None:
        """SDK 2.2.0 treats every non-null value other than "1" as off."""
        raw = self.ac.read(self.ac.appliance.get_raw_data)
        attributes = raw.get("attributes") if isinstance(raw, dict) else None
        item = attributes.get(key) if isinstance(attributes, dict) else None
        if isinstance(item, dict):
            value = item.get("value")
            if isinstance(value, (str, int)) and value in ("0", "1", 0, 1):
                return value in ("1", 1)
        return None

    @property
    def hvac_mode(self) -> HVACMode | None:
        power = self._binary_setting(SETTING_POWER)
        if power is None:
            return None
        if not power:
            return HVACMode.OFF
        if self.ac.sixth_sense_selected:
            return HVACMode.AUTO
        return AIRCON_MODE_MAP.get(self.ac.read(self.ac.appliance.get_mode))

    @override
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Change mode without writing a temperature."""
        await self._set_mode_and_temperature(hvac_mode=hvac_mode, temperature=None)

    async def _set_mode_and_temperature(
        self, hvac_mode: HVACMode | None, temperature: float | None
    ) -> None:
        """Serialize a combined HA request and stop on the first rejected step."""

        def validate() -> None:
            # Check under the command lock before sending even the Off step.
            if hvac_mode is not None:
                _require_supported(hvac_mode in self.hvac_modes)
            if temperature is not None and (
                hvac_mode == HVACMode.AUTO
                or (
                    hvac_mode in (None, HVACMode.OFF)
                    and (self.ac.sixth_sense_selected or self.ac.sixth_sense_pending)
                )
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="sixth_sense_temperature"
                )

        appliance = self.ac.appliance

        steps: list[Callable[[], Awaitable[bool]]] = []
        settings: tuple[str, ...] = ()
        if hvac_mode == HVACMode.OFF:
            settings = (SETTING_POWER,)
            steps.append(partial(appliance.set_power_on, False))
        elif hvac_mode is not None:
            settings = (SETTING_MODE, SETTING_POWER)
            steps.append(partial(self._send_mode, hvac_mode))

        if temperature is not None:
            steps.append(partial(appliance.set_temp, temperature))

        if hvac_mode not in (None, HVACMode.OFF):
            steps.append(self._ensure_power_on)

        await self.ac.command(
            *steps,
            feature="sixth_sense" if hvac_mode == HVACMode.AUTO else None,
            settings=settings,
            validate=validate,
        )

    async def _send_mode(self, hvac_mode: HVACMode) -> bool:
        mode = HVAC_MODE_TO_AIRCON_MODE[hvac_mode]
        if not await self.ac.appliance.set_mode(mode):
            return False
        self.ac.mode_accepted(mode)
        return True

    async def _ensure_power_on(self) -> bool:
        """Check power under the command lock after the settings were accepted."""
        if self._binary_setting(SETTING_POWER):
            return True
        return await self.ac.appliance.set_power_on(True)

    @property
    def fan_mode(self) -> str | None:
        speed = self.ac.read(self.ac.appliance.get_fanspeed)
        return AIRCON_FANSPEED_MAP.get(speed) if speed is not None else None

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self.ac.command(
            lambda: self.ac.appliance.set_fanspeed(
                FAN_MODE_TO_AIRCON_FANSPEED[fan_mode]
            ),
            settings=(SETTING_FAN_SPEED,),
            validate=lambda: _require_supported(fan_mode in self.fan_modes),
        )

    @property
    def swing_mode(self) -> str | None:
        swing = self._binary_setting(SETTING_HORZ_LOUVER_SWING)
        if swing is None:
            return None
        return SWING_HORIZONTAL if swing else SWING_OFF

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self.ac.command(
            lambda: self.ac.appliance.set_h_louver_swing(
                swing_mode == SWING_HORIZONTAL
            ),
            settings=(SETTING_HORZ_LOUVER_SWING,),
            validate=lambda: _require_supported(swing_mode in self.swing_modes),
        )

    async def async_turn_on(self) -> None:
        await self.ac.command(
            lambda: self.ac.appliance.set_power_on(True), settings=(SETTING_POWER,)
        )

    async def async_turn_off(self) -> None:
        await self.ac.command(
            lambda: self.ac.appliance.set_power_on(False), settings=(SETTING_POWER,)
        )
