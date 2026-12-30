# Adapted from Home Assistant Core 2026.12.4 for Whirlpool Native 1.1.2.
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
    _attr_fan_modes = [*FAN_MODE_TO_AIRCON_FANSPEED.keys()]

    _attr_max_temp = SUPPORTED_MAX_TEMP
    _attr_min_temp = SUPPORTED_MIN_TEMP
    _base_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.SWING_MODE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
    )
    _attr_swing_modes = SUPPORTED_SWING_MODES
    _attr_target_temperature_step = SUPPORTED_TARGET_TEMPERATURE_STEP
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

    @property
    def supported_features(self) -> ClimateEntityFeature:
        if self.ac.humidity_range:
            return self._base_features | ClimateEntityFeature.TARGET_HUMIDITY
        return self._base_features

    @property
    def hvac_modes(self) -> list[HVACMode]:
        modes = [HVACMode.OFF, *HVAC_MODE_TO_AIRCON_MODE]
        if "sixth_sense" in self.ac.controls:
            modes.append(HVACMode.AUTO)
        return modes

    @property
    @override
    def native_current_temperature(self) -> float | None:
        return self.ac.read(self.ac.appliance.get_current_temp)

    @property
    @override
    def native_target_temperature(self) -> float | None:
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

    @property
    def hvac_mode(self) -> HVACMode | None:
        power = self.ac.read(self.ac.appliance.get_power_on)
        if power is None:
            return None
        if not power:
            return HVACMode.OFF
        if self.ac.switch_state("sixth_sense"):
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
        if hvac_mode is not None and hvac_mode not in self.hvac_modes:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unsupported_capability"
            )
        auto = hvac_mode == HVACMode.AUTO
        appliance = self.ac.appliance

        steps: list[Callable[[], Awaitable[bool]]] = []
        if hvac_mode == HVACMode.OFF:
            steps.append(partial(appliance.set_power_on, False))
        elif hvac_mode is not None:
            mode = (
                AirconMode.SixthSense if auto else HVAC_MODE_TO_AIRCON_MODE[hvac_mode]
            )
            steps.append(partial(appliance.set_mode, mode))

        if temperature is not None:
            steps.append(partial(appliance.set_temp, temperature))

        if hvac_mode not in (None, HVACMode.OFF):
            steps.append(self._ensure_power_on)

        await self.ac.command(*steps, feature="sixth_sense" if auto else None)

    async def _ensure_power_on(self) -> bool:
        """Check power under the command lock after the settings were accepted."""
        appliance = self.ac.appliance
        return appliance.get_power_on() or await appliance.set_power_on(True)

    @property
    def fan_mode(self) -> str:
        return AIRCON_FANSPEED_MAP.get(
            self.ac.read(self.ac.appliance.get_fanspeed), FAN_OFF
        )

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        speed = FAN_MODE_TO_AIRCON_FANSPEED[fan_mode]
        await self.ac.command(lambda: self.ac.appliance.set_fanspeed(speed))

    @property
    def swing_mode(self) -> str:
        return (
            SWING_HORIZONTAL
            if self.ac.read(self.ac.appliance.get_h_louver_swing)
            else SWING_OFF
        )

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self.ac.command(
            lambda: self.ac.appliance.set_h_louver_swing(swing_mode == SWING_HORIZONTAL)
        )

    async def async_turn_on(self) -> None:
        await self.ac.command(lambda: self.ac.appliance.set_power_on(True))

    async def async_turn_off(self) -> None:
        await self.ac.command(lambda: self.ac.appliance.set_power_on(False))
