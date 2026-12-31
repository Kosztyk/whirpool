"""Common state subscription and conditional entity setup for air conditioners."""

from collections.abc import Callable, Iterable

from homeassistant.core import callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .ac import AirconState
from .entity import WhirlpoolEntity


class AirconEntity(WhirlpoolEntity):
    """Use one freshness clock for all data displayed for this AC."""

    always_available = False
    feature: str | None = None

    def __init__(self, state: AirconState, key: str = "") -> None:
        super().__init__(state.appliance, unique_id_suffix=f"-{key}" if key else "")
        self.ac = state
        if key:
            self._attr_translation_key = key

    @property
    def available(self) -> bool:
        return self.always_available or (
            self.ac.connected
            and (self.feature is None or self.ac.feature_available(self.feature))
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.ac.listen(self.async_write_ha_state))

    async def async_will_remove_from_hass(self) -> None:
        """The SDK listener belongs to the entry, not to an individual entity."""


@callback
def add_when_supported(
    ac: AirconState,
    keys: Iterable[str],
    factory: Callable[[AirconState, str], Entity],
    add: AddConfigEntryEntitiesCallback,
) -> None:
    """Discover controls once, including after a failed initial data request."""
    pending = set(keys)

    @callback
    def discover() -> None:
        available = pending.intersection(ac.discovered)
        if available:
            pending.difference_update(available)
            add([factory(ac, key) for key in sorted(available)])
        if not pending:
            remove()

    remove = ac.listen(discover)
    discover()
