"""Whirlpool Native. Adapted from Home Assistant Core 2026.12.4."""

from dataclasses import dataclass

from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_REGION, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from whirlpool.auth import AccountLockedError as WhirlpoolAccountLocked
from whirlpool.backendselector import BackendSelector

from .ac import SWITCH_KEYS, AirconState
from .appliances_manager import AppliancesManager
from .auth_health import TrackedAuth as Auth
from .const import (
    AWS_DEVICES_SEEN,
    BRANDS_CONF_MAP,
    CONF_BRAND,
    DOMAIN,
    REGIONS_CONF_MAP,
)
from .profile import download_profiles

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


@dataclass(slots=True)
class WhirlpoolRuntime:
    """One manager and one shared state object per AC in this entry."""

    manager: AppliancesManager
    aircons: list[AirconState]

    async def close(self) -> None:
        """Release timers and listeners before shutting down the SDK."""
        for ac in self.aircons:
            await ac.close()
        await self.manager.disconnect()


type WhirlpoolConfigEntry = ConfigEntry[WhirlpoolRuntime]


async def async_setup_entry(hass: HomeAssistant, entry: WhirlpoolConfigEntry) -> None:
    """Use the original config entry without migrating credentials or registry IDs."""
    session = async_get_clientsession(hass)
    region = REGIONS_CONF_MAP[entry.data.get(CONF_REGION, "EU")]
    brand = BRANDS_CONF_MAP[entry.data.get(CONF_BRAND, "Whirlpool")]
    selector = BackendSelector(brand, region)
    auth = Auth(selector, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD], session)
    runtime = None
    ready = False
    try:
        try:
            await auth.do_auth(store=False)
            if not auth.is_access_token_valid() or not auth.get_access_token():
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                )
            registered_ids = frozenset(
                identifier
                for device in dr.async_entries_for_config_entry(
                    dr.async_get(hass), entry.entry_id
                )
                for domain, identifier in device.identifiers
                if domain == DOMAIN
            )
            runtime = WhirlpoolRuntime(
                AppliancesManager(
                    selector,
                    auth,
                    session,
                    registered_ids=registered_ids,
                    aws_previously_used=entry.data.get(AWS_DEVICES_SEEN, False),
                ),
                [],
            )
            if not await runtime.manager.connect():
                raise ConfigEntryNotReady(
                    translation_domain=DOMAIN, translation_key="cannot_connect"
                )
        except (ClientError, TimeoutError, ValueError, KeyError, TypeError) as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except WhirlpoolAccountLocked as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="account_locked"
            ) from err

        aircons = runtime.manager.aircons
        profiles, status = await download_profiles(
            session, selector, auth, [appliance.said for appliance in aircons]
        )
        for appliance in aircons:
            # A temporary missing sample on a reload must not orphan a switch.
            registry = er.async_get(hass)
            existing = {
                key
                for key in SWITCH_KEYS
                if registry.async_get_entity_id(
                    "switch", DOMAIN, f"{appliance.said}-{key}"
                )
            }
            state = AirconState(
                hass,
                appliance,
                profile=profiles.get(appliance.said),
                profile_status=status,
                registered_switches=existing,
            )
            runtime.aircons.append(state)
            state.start()
        entry.runtime_data = runtime
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        if runtime.manager.has_aws_devices and not entry.data.get(AWS_DEVICES_SEEN):
            # Some AWS-only devices have no HA entity and therefore no registry ID.
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, AWS_DEVICES_SEEN: True}
            )
        ready = True
    finally:
        if runtime is not None and not ready:
            await runtime.close()


async def async_unload_entry(hass: HomeAssistant, entry: WhirlpoolConfigEntry) -> None:
    """Keep the live connection if a platform refuses to unload."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.close()
