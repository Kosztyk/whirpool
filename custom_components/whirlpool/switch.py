"""Optional switches backed by real Whirlpool AC settings."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import WhirlpoolConfigEntry
from .ac import SWITCH_KEYS, AirconState
from .ac_entity import AirconEntity, add_when_supported

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: WhirlpoolConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    for state in config_entry.runtime_data.aircons:
        add_when_supported(state, SWITCH_KEYS, AirconSwitch, async_add_entities)


class AirconSwitch(AirconEntity, SwitchEntity):
    """A switch reflects the latest device update. A write does not imply state."""

    def __init__(self, state: AirconState, key: str) -> None:
        super().__init__(state, key)
        self.feature = key

    @property
    def is_on(self) -> bool | None:
        return self.ac.switch_state(self.feature)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.ac.set_switch(self.feature, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.ac.set_switch(self.feature, False)
