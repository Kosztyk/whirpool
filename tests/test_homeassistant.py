"""Offline smoke test against Home Assistant Core 2026.12.4 and the real SDK.

Run from the source root with Python 3.14 and the project's test dependencies:
    python -m pytest -q tests/test_homeassistant.py
"""

import json
import logging
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, call

import pytest
import pytest_asyncio
from homeassistant import bootstrap, config_entries, loader
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from whirlpool.auth import Auth
from whirlpool.httpapi.aircon import Aircon

SOURCE_ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "whirlpool"
SAID = "TESTAC0001"
CLIMATE = "climate.renamed_ac"
TEMP = "sensor.custom_air_temperature"
HUMIDITY = "sensor.custom_air_humidity"
ATTRIBUTES = {
    "Online": "1",
    "Cavity_OpStatusMode": "1",
    "Cavity_OpSetMode": "1",
    "Cavity_OpSetFanSpeed": "2",
    "Cavity_OpSetHorzLouverSwing": "0",
    "Sys_OpSetPowerOn": "1",
    "Sys_OpStatusDisplayTemp": "240",
    "Sys_OpStatusDisplayHumidity": "50",
    "Sys_OpSetTargetTemp": "220",
    "Sys_OpSetTargetHumidity": "50",
    "Sys_OpSetEcoModeEnabled": "0",
    "Sys_OpSetQuietModeEnabled": "0",
    "Cavity_OpSetTurboMode": "0",
    "Sys_DisplaySetBrightness": "4",
}


def _block_connection(*args, **kwargs) -> None:
    raise AssertionError("This test must never access the network")


async def _connect(manager) -> bool:
    """Populate real SDK data structures without establishing a network session."""
    http = manager._http_appliances_manager
    http._add_appliance(
        {
            "SAID": SAID,
            "APPLIANCE_NAME": "Test air conditioner",
            "CATEGORY_NAME": "Air Conditioner",
            "DATA_MODEL_KEY": "test_airconditioner",
            "MODEL_NO": "AC-TEST",
        }
    )
    ac = http.aircons[0]
    assert isinstance(ac, Aircon)
    ac._data_dict = {"attributes": {k: {"value": v} for k, v in ATTRIBUTES.items()}}
    return True


@pytest_asyncio.fixture
async def hass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[HomeAssistant]:
    """Start HA with local storage and registries but no HTTP server or discovery."""
    monkeypatch.syspath_prepend(str(SOURCE_ROOT))
    monkeypatch.setattr(socket, "getaddrinfo", _block_connection)
    monkeypatch.setattr(socket.socket, "connect", _block_connection)
    monkeypatch.setattr(socket.socket, "connect_ex", _block_connection)
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    try:
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        assert await bootstrap.async_load_base_functionality(hass)
        for domain in ("homeassistant", "persistent_notification"):
            assert await async_setup_component(hass, domain, {})
        await async_process_ha_core_config(hass, {})
        await hass.async_start()
        integration = await loader.async_get_integration(hass, DOMAIN)
        assert not integration.is_built_in
        yield hass
    finally:
        await hass.async_stop(force=True)


async def _seed_registry(hass: HomeAssistant):
    """Add a disabled legacy entry and custom entity IDs before setup runs."""
    entry = config_entries.ConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=1,
        source=config_entries.SOURCE_USER,
        unique_id="offline@example.invalid",
        title="Offline Whirlpool",
        data={
            "username": "offline@example.invalid",
            "password": "no-account",
            "region": "EU",
            "brand": "Whirlpool",
        },
        options={},
        discovery_keys=MappingProxyType({}),
        subentries_data=(),
        disabled_by=config_entries.ConfigEntryDisabler.USER,
    )
    await hass.config_entries.async_add(entry)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SAID)}, name="AC"
    )
    registry = er.async_get(hass)
    legacy = {}
    for entity_id, uid in (
        (CLIMATE, SAID),
        (TEMP, f"{SAID}-current_temperature"),
        (HUMIDITY, f"{SAID}-current_humidity"),
    ):
        domain, object_id = entity_id.split(".")
        record = registry.async_get_or_create(
            domain,
            DOMAIN,
            uid,
            config_entry=entry,
            device_id=device.id,
            suggested_object_id=object_id,
        )
        assert record.entity_id == entity_id
        legacy[entity_id] = record.id

    return entry, device, legacy


@pytest.fixture
def cloud(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch):
    """Replace network operations only. Use real SDK getters and setters."""
    from custom_components import whirlpool

    monkeypatch.setattr(
        whirlpool, "async_get_clientsession", Mock(return_value=object())
    )
    monkeypatch.setattr(Auth, "do_auth", AsyncMock())
    monkeypatch.setattr(Auth, "is_access_token_valid", Mock(return_value=True))
    monkeypatch.setattr(
        Auth, "get_access_token", Mock(return_value="private-test-token")
    )
    monkeypatch.setattr(whirlpool.AppliancesManager, "connect", _connect)
    monkeypatch.setattr(
        whirlpool, "download_profiles", AsyncMock(return_value=({}, "missing"))
    )
    disconnect = AsyncMock()
    monkeypatch.setattr(whirlpool.AppliancesManager, "disconnect", disconnect)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(Aircon, "send_attributes", send)
    monkeypatch.setattr(Aircon, "fetch_data", AsyncMock(return_value=True))
    return send, disconnect


@pytest.mark.asyncio
async def test_real_ha_upgrade(
    hass: HomeAssistant, cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Upgrade, control, simulate events, reload, and unload one synthetic AC."""
    send, disconnect = cloud
    entry, device, legacy = await _seed_registry(hass)
    registry = er.async_get(hass)

    def assert_legacy_entities():
        for entity_id, registry_id in legacy.items():
            current = registry.async_get(entity_id)
            assert current.id == registry_id
            assert current.device_id == device.id
            assert current.config_entry_id == entry.entry_id
        assert hass.states.get(CLIMATE).state == "cool"
        assert hass.states.get(CLIMATE).attributes["temperature"] == 22
        assert float(hass.states.get(TEMP).state) == 24
        assert float(hass.states.get(HUMIDITY).state) == 50

    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert_legacy_entities()

    def entity_ids():
        return {
            item.entity_id: item.id
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        }

    initial = entity_ids()
    assert len(initial) == 11
    controls = {
        item.translation_key: item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.translation_key
    }
    assert {
        "sixth_sense",
        "turbo",
        "eco",
        "quiet",
        "display",
        "target_humidity",
        "connection",
        "last_communication",
    } <= controls.keys()

    runtime = entry.runtime_data
    ac = runtime.manager.aircons[0]
    assert len(ac._attr_changed) == 1
    assert hass.states.get(controls["connection"]).state == "on"
    assert hass.states.get(controls["eco"]).state == "off"

    async def service(entity_id, name, **data):
        await hass.services.async_call(
            entity_id.split(".", 1)[0],
            name,
            {"entity_id": entity_id, **data},
            blocking=True,
        )

    await service(CLIMATE, "set_temperature", temperature=23)
    send.assert_awaited_once_with({"Sys_OpSetTargetTemp": "230"})
    await service(CLIMATE, "set_fan_mode", fan_mode="high")
    send.assert_awaited_with({"Cavity_OpSetFanSpeed": "6"})
    await service(controls["eco"], "turn_on")
    send.assert_awaited_with({"Sys_OpSetEcoModeEnabled": "1"})
    await service(controls["target_humidity"], "set_value", value=55)
    send.assert_awaited_with({"Sys_OpSetTargetHumidity": "55"})
    await service(CLIMATE, "set_humidity", humidity=55)
    send.assert_awaited_with({"Sys_OpSetTargetHumidity": "55"})
    await service(CLIMATE, "set_hvac_mode", hvac_mode="auto")
    send.assert_awaited_with({"Cavity_OpSetMode": "4"})
    # The device hasn't confirmed any writes yet.
    assert_legacy_entities()
    assert hass.states.get(controls["eco"]).state == "off"
    send.return_value = False
    with pytest.raises(HomeAssistantError) as failure:
        await service(CLIMATE, "turn_off")
    assert failure.value.translation_key == "request_failed"
    assert send.await_count == 7

    ac.update_attributes(
        {
            "Sys_OpStatusDisplayTemp": "245",
            "Sys_OpStatusDisplayHumidity": "53",
            "Sys_OpSetTargetTemp": "230",
            "Sys_OpSetEcoModeEnabled": "1",
            "Cavity_OpSetMode": "4",
        },
        1,
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(TEMP).state) == 24.5
    assert float(hass.states.get(HUMIDITY).state) == 53
    assert hass.states.get(CLIMATE).attributes.get("temperature") is None
    assert hass.states.get(controls["eco"]).state == "on"
    assert hass.states.get(CLIMATE).state == "auto"
    assert hass.states.get(controls["sixth_sense"]).state == "on"
    send.return_value = True
    await service(controls["sixth_sense"], "turn_off")
    send.assert_awaited_with({"Cavity_OpSetMode": "1"})
    ac.update_attributes({"Online": "0", "Cavity_OpSetMode": "1"}, 2)
    await hass.async_block_till_done()
    assert hass.states.get(controls["connection"]).state == "off"
    assert all(hass.states.get(key).state == "unavailable" for key in legacy)
    ac.update_attributes({"Online": "1"}, 3)
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).state == "cool"

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert disconnect.await_count == 1
    assert not ac._attr_changed
    assert entity_ids() == initial
    assert_legacy_entities()
    replacement = entry.runtime_data.manager.aircons[0]
    assert replacement is not ac
    assert len(replacement._attr_changed) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not replacement._attr_changed
    assert disconnect.await_count == 2
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


@pytest.mark.asyncio
async def test_delayed_capabilities(
    hass: HomeAssistant,
    cloud,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Start without an initial read, then discover writable controls once."""
    from custom_components import whirlpool

    async def missing_data(manager):
        await _connect(manager)
        manager.aircons[0]._data_dict = {}
        return True

    monkeypatch.setattr(whirlpool.AppliancesManager, "connect", missing_data)
    send, disconnect = cloud
    entry, device, legacy = await _seed_registry(hass)
    registry = er.async_get(hass)

    def controls():
        return {
            item.translation_key: item.entity_id
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
            if item.domain in ("switch", "number")
        }

    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    assert all(hass.states.get(key).state == "unavailable" for key in legacy)
    assert controls() == {}
    ac = entry.runtime_data.manager.aircons[0]
    attributes = {
        key: {"value": value, "readOnly": True} for key, value in ATTRIBUTES.items()
    }
    ac._data_dict = {"attributes": attributes}
    ac.update_attributes({"Online": "1"}, 1)
    await hass.async_block_till_done()
    assert controls() == {}
    assert hass.states.get(CLIMATE).state == "cool"
    assert "auto" not in hass.states.get(CLIMATE).attributes["hvac_modes"]
    assert (
        not hass.states.get(CLIMATE).attributes["supported_features"]
        & ClimateEntityFeature.TARGET_HUMIDITY
    )
    assert float(hass.states.get(HUMIDITY).state) == 50

    attributes["Sys_OpSetTargetHumidity"] = {
        "value": "50",
        "minValue": 40,
        "maxValue": 70,
        "step": 5,
    }
    attributes["Cavity_OpSetMode"] = {"value": "1", "allowedValues": ["1", "4"]}
    for timestamp in (2, 3):
        ac.update_attributes({"Online": "1"}, timestamp)
        await hass.async_block_till_done()
    assert set(controls()) == {"sixth_sense", "target_humidity"}
    assert len(er.async_entries_for_config_entry(registry, entry.entry_id)) == 7
    assert "auto" in hass.states.get(CLIMATE).attributes["hvac_modes"]
    assert (
        hass.states.get(CLIMATE).attributes["supported_features"]
        & ClimateEntityFeature.TARGET_HUMIDITY
    )
    target = controls()["target_humidity"]
    assert registry.async_get(target).device_id == device.id
    limits = hass.states.get(target).attributes
    assert (limits["min"], limits["max"], limits["step"]) == (40, 70, 5)
    await hass.services.async_call(
        "climate", "set_humidity", {"entity_id": CLIMATE, "humidity": 55}, blocking=True
    )
    send.assert_awaited_once_with({"Sys_OpSetTargetHumidity": "55"})
    attributes["Sys_OpSetTargetHumidity"]["readOnly"] = True
    ac.update_attributes({"Online": "1"}, 4)
    await hass.async_block_till_done()
    assert hass.states.get(target).state == "unavailable"
    assert (
        not hass.states.get(CLIMATE).attributes["supported_features"]
        & ClimateEntityFeature.TARGET_HUMIDITY
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not ac._attr_changed
    disconnect.assert_awaited_once()
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


@pytest.mark.asyncio
async def test_upgrade_preserves_recorder_statistics(
    hass: HomeAssistant, cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Append real Recorder aggregates to both pre-upgrade SQLite series."""
    from datetime import UTC, datetime, timedelta

    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import (
        async_import_statistics,
        get_last_statistics,
        get_metadata,
    )
    from homeassistant.components.recorder.tasks import StatisticsTask, SynchronizeTask
    from homeassistant.helpers.recorder import async_initialize_recorder, get_instance

    # HA's default SQLite path lives in the fixture's temporary config directory.
    async_initialize_recorder(hass)
    assert await async_setup_component(
        hass, "recorder", {"recorder": {"commit_interval": 0, "db_max_retries": 1}}
    )
    recorder = get_instance(hass)

    async def flush() -> None:
        # A dequeued statistics task can still be writing to SQLite even when
        # the queue looks empty. Always wait for an explicit commit barrier.
        done = hass.loop.create_future()
        recorder.queue_task(SynchronizeTask(done))
        await done

    entry, _, _ = await _seed_registry(hass)
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    previous = {TEMP: (19.5, "°C", "temperature"), HUMIDITY: (47, "%", "unitless")}
    for entity_id, (mean, unit, unit_class) in previous.items():
        async_import_statistics(
            hass,
            {
                "statistic_id": entity_id,
                "source": "recorder",
                "unit_of_measurement": unit,
                "unit_class": unit_class,
                "name": None,
                "mean_type": StatisticMeanType.ARITHMETIC,
                "has_sum": False,
            },
            [
                {
                    "start": hour - timedelta(hours=1),
                    "mean": mean,
                    "min": mean,
                    "max": mean,
                }
            ],
        )
    await flush()
    before = await recorder.async_add_executor_job(get_metadata, hass)
    assert set(previous) <= before.keys()
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    await flush()

    # Simulate the final five-minute window of the current sensor hour.
    # HA's sensor platform computes the aggregates and Recorder rolls them up.
    window = datetime.now(UTC).replace(minute=55, second=0, microsecond=0)
    recorder.queue_task(StatisticsTask(window, False))
    await flush()
    after = await recorder.async_add_executor_job(get_metadata, hass)
    for entity_id, reading in ((TEMP, 24), (HUMIDITY, 50)):
        assert after[entity_id][0] == before[entity_id][0]
        assert after[entity_id][1]["unit_of_measurement"] == previous[entity_id][1]
        rows = await recorder.async_add_executor_job(
            get_last_statistics, hass, 2, entity_id, False, {"mean"}
        )
        assert [row["mean"] for row in rows[entity_id]] == pytest.approx(
            [reading, previous[entity_id][0]]
        )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


@pytest.mark.asyncio
async def test_optional_aws_identity_401_on_ha_reload(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A healthy EU AC survives AWS discovery refusing identity on both setups."""
    from contextlib import asynccontextmanager

    from whirlpool.awsiot.auth import WHIRLPOOL_COGNITO_URL
    from whirlpool.backendselector import BackendSelector, Brand, Region
    from whirlpool.eventsocket import EventSocket

    from custom_components import whirlpool
    from custom_components.whirlpool.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    backend = BackendSelector(Brand.Whirlpool, Region.EU)
    inventory = {
        "SAID": SAID,
        "APPLIANCE_NAME": "Test air conditioner",
        "CATEGORY_NAME": "Air Conditioner",
        "DATA_MODEL_KEY": "test_airconditioner",
        "MODEL_NO": "AC-TEST",
    }
    location = {"legacyAppliance": [inventory], "tsAppliance": []}
    replies = {
        backend.get_owned_appliances_url("account"): (
            200,
            {"account": {"location": location}},
        ),
        backend.shared_appliances_url: (404, {}),
        backend.get_appliance_data_url(SAID): (
            200,
            {"attributes": {k: {"value": v} for k, v in ATTRIBUTES.items()}},
        ),
        backend.websocket_url: (200, {"url": "wss://offline.invalid"}),
        WHIRLPOOL_COGNITO_URL: (401, {"message": "private-error-body"}),
    }
    requests = []

    @asynccontextmanager
    async def get(url, **kwargs):
        requests.append(url)
        assert url in replies, f"Unexpected GET {url}"
        status, data = replies[url]
        response = Mock(status=status, url=url)
        response.json = AsyncMock(return_value=data)
        response.text = AsyncMock(return_value=json.dumps(data))
        if callable(check := kwargs.get("raise_for_status")):
            await check(response)
        yield response

    @asynccontextmanager
    async def post(url, **kwargs):
        requests.append(url)
        assert url == f"{backend.base_url}/api/v2/DeviceDataModel"
        assert kwargs["json"] == {"saIdList": [SAID]}
        assert kwargs["allow_redirects"] is False
        yield Mock(status=404)

    session = Mock(get=get, post=post)
    monkeypatch.setattr(whirlpool, "async_get_clientsession", lambda _: session)
    login = AsyncMock(
        return_value={
            "access_token": "private-test-token",
            "accountId": "account",
            "expires_in": 3600,
        }
    )
    monkeypatch.setattr(Auth, "_do_auth", login)
    monkeypatch.setattr(EventSocket, "start", Mock())

    entry, device, legacy = await _seed_registry(hass)
    registry = er.async_get(hass)
    initial = None
    for attempt in (1, 2):
        if attempt == 1:
            assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
        else:
            assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is config_entries.ConfigEntryState.LOADED
        assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert login.await_count == attempt
        assert requests.count(WHIRLPOOL_COGNITO_URL) == attempt
        records = er.async_entries_for_config_entry(registry, entry.entry_id)
        assert len(records) == 11
        assert all(item.device_id == device.id for item in records)
        assert all(
            hass.states.get(item.entity_id).state not in ("unavailable", "unknown")
            for item in records
        )
        ids = {item.entity_id: item.id for item in records}
        assert legacy.items() <= ids.items()
        if initial is None:
            initial = ids
        else:
            assert ids == initial
        assert hass.states.get(CLIMATE).state == "cool"
        assert float(hass.states.get(TEMP).state) == 24
        assert float(hass.states.get(HUMIDITY).state) == 50
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["aircons"][0]["connected"] is True
        assert (
            diagnostics["aircons"][0]["capabilities"]["download_status"] == "http_404"
        )
        assert diagnostics["connection"]["authentication"]["signed_in"]
        assert diagnostics["discovery"]["aws_status"] == "optional_identity_401"
        for private in ("private-test-token", "private-error-body", SAID):
            assert private not in json.dumps(diagnostics)
            assert private not in caplog.text
        assert not [
            record.getMessage()
            for record in caplog.records
            if record.name.startswith(("whirlpool.", "custom_components.whirlpool"))
            and record.levelno >= logging.WARNING
        ]
    assert requests.count(f"{backend.base_url}/api/v2/DeviceDataModel") == 2
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason"), [(401, "invalid_auth"), (423, "account_locked")]
)
async def test_primary_login_still_starts_reauth(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    reason: str,
) -> None:
    """A denied primary login must trigger HA reauthentication before discovery."""
    from custom_components import whirlpool

    response = AsyncMock(status=status)
    response.__aenter__.return_value = response
    session = Mock()
    session.post.return_value = response
    monkeypatch.setattr(whirlpool, "async_get_clientsession", lambda _: session)
    entry, _, _ = await _seed_registry(hass)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    assert session.post.called
    session.get.assert_not_called()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == reason
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == config_entries.SOURCE_REAUTH
    assert flows[0]["context"]["entry_id"] == entry.entry_id
    assert any(
        "could not authenticate" in record.getMessage() for record in caplog.records
    )
    assert "no-account" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["cool", "off"])
async def test_combined_heat_service(hass: HomeAssistant, cloud, initial: str) -> None:
    """One HA action sends heat and 23 °C, powering up only if needed."""
    send, _ = cloud
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    unit = entry.runtime_data.manager.aircons[0]
    unit.update_attributes({"Sys_OpSetPowerOn": "0" if initial == "off" else "1"}, 1)
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).state == initial

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"temperature": 23, "hvac_mode": "heat"},
        target={"entity_id": CLIMATE},
        blocking=True,
    )
    expected = [
        call({"Cavity_OpSetMode": "3"}),
        call({"Sys_OpSetTargetTemp": "230"}),
    ]
    if initial == "off":
        expected.append(call({"Sys_OpSetPowerOn": "1"}))
    assert send.await_args_list == expected
    assert hass.states.get(CLIMATE).state == initial
    assert hass.states.get(CLIMATE).attributes["temperature"] == 22

    unit.update_attributes(
        {
            "Cavity_OpStatusMode": "3",
            "Cavity_OpSetMode": "3",
            "Sys_OpSetTargetTemp": "230",
            "Sys_OpSetPowerOn": "1",
        },
        2,
    )
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).state == "heat"
    assert hass.states.get(CLIMATE).attributes["temperature"] == 23
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_combined_mode_rejection(hass: HomeAssistant, cloud) -> None:
    """An unsupported or rejected mode must prevent the setpoint write."""
    send, _ = cloud
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()

    async def set_mode(mode: str) -> None:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"temperature": 23, "hvac_mode": mode},
            target={"entity_id": CLIMATE},
            blocking=True,
        )

    with pytest.raises(ServiceValidationError):
        await set_mode("dry")
    send.assert_not_awaited()
    send.return_value = False
    with pytest.raises(HomeAssistantError) as error:
        await set_mode("heat")
    assert error.value.translation_key == "request_failed"
    send.assert_awaited_once_with({"Cavity_OpSetMode": "3"})
    assert entry.runtime_data.aircons[0]._confirm is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_combined_partial_readback(
    hass: HomeAssistant, cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refresh after an accepted mode and refused temperature, without retrying."""
    from custom_components.whirlpool import ac

    monkeypatch.setattr(ac, "CONFIRM_SECONDS", 0)
    send, _ = cloud
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    state = entry.runtime_data.aircons[0]
    unit = state.appliance

    async def read_device() -> bool:
        unit.update_attributes({"Cavity_OpStatusMode": "3", "Cavity_OpSetMode": "3"}, 3)
        return True

    unit.fetch_data = AsyncMock(side_effect=read_device)
    send.side_effect = [True, False]
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"temperature": 23, "hvac_mode": "heat"},
            target={"entity_id": CLIMATE},
            blocking=True,
        )
    assert error.value.translation_key == "request_failed"
    assert state.failed_commands == 1
    assert state._confirm is not None
    await state._confirm
    await hass.async_block_till_done()
    unit.fetch_data.assert_awaited_once_with()
    assert send.await_args_list == [
        call({"Cavity_OpSetMode": "3"}),
        call({"Sys_OpSetTargetTemp": "230"}),
    ]
    assert hass.states.get(CLIMATE).state == "heat"
    assert hass.states.get(CLIMATE).attributes["temperature"] == 22
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_profile_switch_services_and_auto_guards(hass, cloud, monkeypatch):
    """Use Home Assistant service routing and the real SDK's serialized request."""
    from custom_components import whirlpool
    from custom_components.whirlpool.diagnostics import (
        async_get_config_entry_diagnostics,
    )
    from custom_components.whirlpool.profile import AirconProfile

    send, _ = cloud
    profile = AirconProfile(
        controls=frozenset({"turbo", "eco", "quiet", "display", "swing"}),
        eco_disables_turbo=True,
        turbo_disables_eco=True,
        eco_disabled_modes=frozenset({"2", "4"}),
        humidity_visible=False,
    )
    lookup = AsyncMock(return_value=({SAID: profile}, "available"))
    monkeypatch.setattr(whirlpool, "download_profiles", lookup)
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    assert lookup.await_args.args[-1] == [SAID]
    lookup.assert_awaited_once()
    registry = er.async_get(hass)
    controls = {
        item.translation_key: item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }

    async def service(entity_id, service, **kw):
        await hass.services.async_call(
            entity_id.split(".")[0],
            service,
            {"entity_id": entity_id, **kw},
            blocking=True,
        )

    send.assert_not_awaited()
    await service(controls["turbo"], "turn_on")
    send.assert_awaited_once_with(
        {"Cavity_OpSetTurboMode": "1", "Sys_OpSetEcoModeEnabled": "0"}
    )
    await service(controls["eco"], "turn_on")
    send.assert_awaited_with(
        {"Cavity_OpSetTurboMode": "0", "Sys_OpSetEcoModeEnabled": "1"}
    )
    unit = entry.runtime_data.manager.aircons[0]
    unit.update_attributes({"Cavity_OpSetMode": "4", "Cavity_OpStatusMode": "7"}, 1)
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).state == "auto"
    assert hass.states.get(CLIMATE).attributes.get("temperature") is None
    send.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await service(controls["eco"], "turn_on")
    assert err.value.translation_key == "eco_mode_restricted"
    for kw in [{}, {"hvac_mode": "auto"}, {"hvac_mode": "off"}]:
        with pytest.raises(ServiceValidationError) as err:
            await service(CLIMATE, "set_temperature", temperature=25, **kw)
        assert err.value.translation_key == "sixth_sense_temperature"
    send.assert_not_awaited()
    await service(CLIMATE, "set_temperature", temperature=23, hvac_mode="heat")
    assert send.await_args_list == [
        call({"Cavity_OpSetMode": "3"}),
        call({"Sys_OpSetTargetTemp": "230"}),
    ]
    info = (await async_get_config_entry_diagnostics(hass, entry))["aircons"][0]
    assert info["capabilities"]["source"] == "cloud"
    assert info["target_humidity"]["model_control_visible"] is False
    assert info["target_humidity"]["physical_support"] == "unverified"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_unknown_switch_states_survive_reload(hass, cloud, monkeypatch):
    """Missing snapshots after a reload retain the same registry IDs and state semantics."""
    from custom_components import whirlpool
    from custom_components.whirlpool.ac import SWITCH_KEYS

    send, _ = cloud
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    registry = er.async_get(hass)

    def switch_ids():
        return {
            r.entity_id: r.id
            for r in er.async_entries_for_config_entry(registry, entry.entry_id)
            if r.domain == "switch"
        }

    initial = switch_ids()
    assert len(initial) == 5
    expected = {e: hass.states.get(e).state for e in initial}
    assert sorted(expected.values()) == ["off", "off", "off", "off", "on"]

    async def missing_switches(manager):
        await _connect(manager)
        attrs = manager.aircons[0]._data_dict["attributes"]
        for field in SWITCH_KEYS.values():
            attrs.pop(field, None)
        for key in [
            "Cavity_OpSetFanSpeed",
            "Cavity_OpSetHorzLouverSwing",
            "Sys_OpSetPowerOn",
        ]:
            attrs.pop(key, None)
        return True

    monkeypatch.setattr(whirlpool.AppliancesManager, "connect", missing_switches)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert switch_ids() == initial
    assert all(hass.states.get(e).state == "unknown" for e in initial)
    assert hass.states.get(CLIMATE).attributes.get("swing_mode") is None
    assert hass.states.get(CLIMATE).attributes.get("fan_mode") is None
    ac = entry.runtime_data.manager.aircons[0]
    manager = entry.runtime_data.manager._http_appliances_manager
    manager._event_socket_callback(
        json.dumps(
            {
                "said": SAID,
                "timestamp": 1,
                "attributeMap": {
                    "Sys_OpSetPowerOn": "1",
                    "Cavity_OpSetMode": "4",
                    "Sys_DisplaySetBrightness": "4",
                    "Cavity_OpSetFanSpeed": "4",
                    "Cavity_OpSetHorzLouverSwing": "1",
                    "not_a_setting": "1",
                },
            }
        )
    )
    await hass.async_block_till_done()
    display = registry.async_get_entity_id("switch", DOMAIN, SAID + "-display")
    assert hass.states.get(display).state == "on"
    climate = hass.states.get(CLIMATE)
    assert climate.state == "auto"
    assert climate.attributes.get("temperature") is None
    assert climate.attributes["fan_mode"] == "medium"
    assert climate.attributes["swing_mode"] == "horizontal"
    assert "not_a_setting" not in ac.get_raw_data()["attributes"]
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": CLIMATE, "temperature": 23},
            blocking=True,
        )
    assert err.value.translation_key == "sixth_sense_temperature"
    for entity, action, params in [
        (display, "turn_off", {}),
        (CLIMATE, "turn_off", {}),
        (CLIMATE, "set_hvac_mode", {"hvac_mode": "cool"}),
        (CLIMATE, "set_fan_mode", {"fan_mode": "low"}),
        (CLIMATE, "set_swing_mode", {"swing_mode": "off"}),
    ]:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                entity.split(".")[0],
                action,
                {"entity_id": entity, **params},
                blocking=True,
            )
        assert err.value.translation_key == "unsupported_capability"
    ac.update_attributes({"Online": "0"}, 1)
    await hass.async_block_till_done()
    assert all(hass.states.get(e).state == "unavailable" for e in initial)
    ac._data_dict = {"attributes": {k: {"value": v} for k, v in ATTRIBUTES.items()}}
    ac.update_attributes({"Online": "1"}, 2)
    await hass.async_block_till_done()
    assert switch_ids() == initial
    assert {e: hass.states.get(e).state for e in initial} == expected
    send.assert_not_awaited()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": display}, blocking=True
    )
    send.assert_awaited_once_with({"Sys_DisplaySetBrightness": "0"})
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_push_cannot_authorize_paired_peer(hass, cloud, monkeypatch):
    """Unconfirmed or read-only attributes cannot become writable by push."""
    from custom_components import whirlpool
    from custom_components.whirlpool.profile import AirconProfile

    async def missing_peer(manager):
        await _connect(manager)
        attrs = manager.aircons[0]._data_dict["attributes"]
        del attrs["Sys_OpSetEcoModeEnabled"]
        attrs["Sys_OpSetQuietModeEnabled"]["readOnly"] = True
        return True

    profile = AirconProfile(turbo_disables_eco=True)
    monkeypatch.setattr(whirlpool.AppliancesManager, "connect", missing_peer)
    monkeypatch.setattr(
        whirlpool,
        "download_profiles",
        AsyncMock(return_value=({SAID: profile}, "available")),
    )
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    manager = entry.runtime_data.manager._http_appliances_manager
    manager._event_socket_callback(
        json.dumps(
            {
                "said": SAID,
                "timestamp": 1,
                "attributeMap": {
                    "Sys_OpSetEcoModeEnabled": "1",
                    "Sys_OpSetQuietModeEnabled": "1",
                },
            }
        )
    )
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    for key in ["eco", "quiet"]:
        assert registry.async_get_entity_id("switch", DOMAIN, f"{SAID}-{key}") is None
    turbo = registry.async_get_entity_id("switch", DOMAIN, SAID + "-turbo")
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": turbo}, blocking=True
        )
    assert err.value.translation_key == "unsupported_capability"
    cloud[0].assert_not_awaited()
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_partial_websocket_message_clears_only_explicit_nulls(hass, cloud):
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    manager = entry.runtime_data.manager._http_appliances_manager
    registry = er.async_get(hass)
    display = registry.async_get_entity_id("switch", DOMAIN, SAID + "-display")
    turbo = registry.async_get_entity_id("switch", DOMAIN, SAID + "-turbo")
    assert hass.states.get(display).state == "on"

    async def push(changes, stamp):
        manager._event_socket_callback(
            json.dumps({"said": SAID, "attributeMap": changes, "timestamp": stamp})
        )
        await hass.async_block_till_done()

    await push(
        {
            "Sys_DisplaySetBrightness": None,
            "Cavity_OpSetFanSpeed": None,
            "Cavity_OpSetHorzLouverSwing": None,
            "Sys_OpSetTargetHumidity": None,
            "Sys_OpStatusDisplayHumidity": None,
        },
        10,
    )
    assert hass.states.get(display).state == "unknown"
    assert hass.states.get(turbo).state == "off"
    assert hass.states.get(CLIMATE).state == "cool"
    assert hass.states.get(CLIMATE).attributes.get("fan_mode") is None
    assert hass.states.get(CLIMATE).attributes.get("swing_mode") is None
    assert hass.states.get(CLIMATE).attributes.get("humidity") is None
    assert hass.states.get(HUMIDITY).state == "unknown"
    await push(
        {
            "Sys_OpSetPowerOn": None,
            "Sys_DisplaySetBrightness": "0",
            "Cavity_OpSetFanSpeed": "4",
            "Cavity_OpSetHorzLouverSwing": "1",
            "Sys_OpSetTargetHumidity": "55",
            "Sys_OpStatusDisplayHumidity": "45",
        },
        11,
    )
    assert hass.states.get(CLIMATE).state == "unknown"
    assert hass.states.get(display).state == "off"
    assert hass.states.get(CLIMATE).attributes["fan_mode"] == "medium"
    assert hass.states.get(CLIMATE).attributes["swing_mode"] == "horizontal"
    assert hass.states.get(CLIMATE).attributes["humidity"] == 55
    assert float(hass.states.get(HUMIDITY).state) == 45
    cloud[0].assert_not_awaited()
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_spiw312_humidity_auto_remote_feedback_and_both_services(
    hass, cloud, monkeypatch
):
    """Preserve the target entity across operating modes and reject unsafe writes."""
    from custom_components import whirlpool

    async def connect_model(manager):
        await _connect(manager)
        info = manager.aircons[0].appliance_info
        info.model_number = "SPIW312A2WF"
        info.raw_info["DATA_MODEL_KEY"] = "DDM_AIRCONDITIONER_AIRCONNECT_EMEA_V1"
        return True

    monkeypatch.setattr(whirlpool.AppliancesManager, "connect", connect_model)
    send, _ = cloud
    entry, _, _ = await _seed_registry(hass)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
    await hass.async_block_till_done()
    state = entry.runtime_data.aircons[0]
    unit = state.appliance
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert len(entries) == 11
    number = next(
        e.entity_id for e in entries if e.translation_key == "target_humidity"
    )
    identity = registry.async_get(number).id

    def supports_target():
        return bool(
            hass.states.get(CLIMATE).attributes["supported_features"]
            & ClimateEntityFeature.TARGET_HUMIDITY
        )

    async def set_number(value):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": number, "value": value}, blocking=True
        )

    assert not supports_target()
    assert float(hass.states.get(number).state) == 50
    with pytest.raises(ServiceValidationError) as err:
        await set_number(55)
    assert err.value.translation_key == "humidity_requires_auto"
    send.assert_not_awaited()
    unit.update_attributes({"Cavity_OpSetMode": "4"}, 1)
    await hass.async_block_till_done()
    assert supports_target()
    assert hass.states.get(CLIMATE).state == "auto"
    assert hass.states.get(CLIMATE).attributes.get("temperature") is None
    for i, target in enumerate([45, 50, 55, 50, 55], 2):
        unit.update_attributes({"Sys_OpSetTargetHumidity": str(target)}, i)
        await hass.async_block_till_done()
        assert float(hass.states.get(number).state) == target
        assert hass.states.get(CLIMATE).attributes["humidity"] == target
        assert float(hass.states.get(HUMIDITY).state) == 50
    send.assert_not_awaited()
    await set_number(50)
    assert float(hass.states.get(number).state) == 55
    unit.update_attributes({"Sys_OpSetTargetHumidity": "50"}, 7)
    await hass.services.async_call(
        "climate", "set_humidity", {"entity_id": CLIMATE, "humidity": 55}, blocking=True
    )
    assert send.await_args_list == [
        call({"Sys_OpSetTargetHumidity": "50"}),
        call({"Sys_OpSetTargetHumidity": "55"}),
    ]
    assert state.humidity_diagnostics["writable_now"]
    unit.update_attributes(
        {"Sys_OpSetTargetHumidity": "55", "Cavity_OpSetMode": "3"}, 8
    )
    await hass.async_block_till_done()
    assert not supports_target()
    assert float(hass.states.get(number).state) == 55
    assert registry.async_get(number).id == identity
    with pytest.raises(ServiceValidationError):
        await set_number(50)
    assert send.await_count == 2
    assert await hass.config_entries.async_unload(entry.entry_id)
