"""Regression tests with actual SDK AC methods, no account, hardware or network."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
import pytest_asyncio
from aiohttp import ClientConnectionError
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from whirlpool.aircon import Mode
from whirlpool.httpapi.aircon import Aircon
from whirlpool.types import ApplianceInfo

from custom_components.whirlpool import ac
from custom_components.whirlpool.ac import AirconState
from custom_components.whirlpool.binary_sensor import AirconConnection
from custom_components.whirlpool.climate import AirConEntity
from custom_components.whirlpool.diagnostics import async_get_config_entry_diagnostics
from custom_components.whirlpool.number import TargetHumidity
from custom_components.whirlpool.sensor import (
    AirconHumidity,
    AirconTemperature,
    LastCommunication,
)
from custom_components.whirlpool.switch import AirconSwitch


@pytest_asyncio.fixture
async def state():
    def background(coro, name):
        return asyncio.create_task(coro, name=name)

    hass = SimpleNamespace(
        loop=asyncio.get_running_loop(), async_create_background_task=background
    )
    ac_unit = Aircon(
        None,
        None,
        None,
        ApplianceInfo(
            "FAKE_ID",
            "Room name",
            "aircon",
            "EXAMPLE-MODEL",
            "private-serial",
            {"secret": "secret-raw-info"},
        ),
    )
    attrs = {
        "Online": "1",
        "Cavity_OpStatusMode": "1",
        "Cavity_OpSetMode": "1",
        "Cavity_OpSetTurboMode": "0",
        "Sys_OpSetEcoModeEnabled": "0",
        "Sys_OpSetQuietModeEnabled": "0",
        "Sys_DisplaySetBrightness": "4",
        "Sys_OpSetTargetHumidity": "50",
        "Sys_OpSetPowerOn": "1",
        "Sys_OpStatusDisplayTemp": "251",
        "Sys_OpStatusDisplayHumidity": "47",
        "Sys_OpSetTargetTemp": "230",
        "Cavity_OpSetHorzLouverSwing": "1",
    }
    ac_unit._data_dict = {
        "attributes": {k: {"value": v} for k, v in attrs.items()},
        "private": "private-data",
    }
    ac_unit.send_attributes = AsyncMock(return_value=True)
    ac_unit.fetch_data = AsyncMock(return_value=True)
    state = AirconState(hass, ac_unit)
    state.start()
    try:
        yield state
    finally:
        await state.close()


@pytest.mark.parametrize(
    ("key", "attr", "on", "off"),
    [
        ("turbo", "Cavity_OpSetTurboMode", "1", "0"),
        ("eco", "Sys_OpSetEcoModeEnabled", "1", "0"),
        ("quiet", "Sys_OpSetQuietModeEnabled", "1", "0"),
        ("display", "Sys_DisplaySetBrightness", "4", "0"),
        ("sixth_sense", "Cavity_OpSetMode", "4", "1"),
    ],
)
async def test_switch_commands_and_state_confirmations(state, key, attr, on, off):
    unit = state.appliance
    unit.update_attributes({attr: off}, 1)
    switch = AirconSwitch(state, key)
    assert switch.available and switch.is_on is False
    await switch.async_turn_on()
    unit.send_attributes.assert_awaited_once_with({attr: on})
    assert switch.is_on is False
    unit.update_attributes({attr: on}, 2)
    assert switch.is_on is True
    await switch.async_turn_off()
    unit.send_attributes.assert_awaited_with({attr: off})
    assert unit.send_attributes.await_count == 2
    unit.update_attributes({attr: off}, 3)
    assert switch.is_on is False


@pytest.mark.parametrize(
    ("key", "attr", "item"),
    [
        ("display", "Sys_DisplaySetBrightness", {"value": "2"}),
        ("eco", "Sys_OpSetEcoModeEnabled", {"value": "0", "readOnly": True}),
        ("quiet", "Sys_OpSetQuietModeEnabled", {"value": "0", "writable": False}),
        ("quiet", "Sys_OpSetQuietModeEnabled", {"value": "0", "allowedValues": [0]}),
        ("turbo", "Cavity_OpSetTurboMode", {"value": None}),
        ("turbo", "Cavity_OpSetTurboMode", {"value": "2"}),
        ("sixth_sense", "Cavity_OpSetMode", {"value": "1", "allowedValues": [1, 2, 3]}),
        ("sixth_sense", "Cavity_OpSetMode", {"value": "1", "access": "read_only"}),
        ("target_humidity", "Sys_OpSetTargetHumidity", {"value": "0"}),
        (
            "target_humidity",
            "Sys_OpSetTargetHumidity",
            {"value": "50", "isWritable": False},
        ),
        (
            "target_humidity",
            "Sys_OpSetTargetHumidity",
            {"value": "50", "allowedValues": [40, 50, 53]},
        ),
    ],
)
async def test_unsupported_features_rejected_before_cloud(state, key, attr, item):
    unit = state.appliance
    unit._data_dict["attributes"][attr] = item
    unit.update_attributes({"Online": "1"}, 42)
    assert key not in state.controls
    with pytest.raises(ServiceValidationError) as error:
        if key == "target_humidity":
            assert state.humidity == 47
            await state.set_humidity(50)
        else:
            assert not AirconSwitch(state, key).available
            await state.set_switch(key, True)
    assert error.value.translation_key == "unsupported_capability"
    unit.send_attributes.assert_not_awaited()


async def test_target_humidity_constraints(state):
    unit = state.appliance
    number = TargetHumidity(state, "target_humidity")
    climate = AirConEntity(state)
    unit._data_dict["attributes"]["Sys_OpSetTargetHumidity"]["allowedValues"] = [
        40,
        45,
        50,
        55,
        60,
    ]
    unit.update_attributes({"Online": "1"}, 42)
    assert number.native_value == climate.target_humidity == 50
    assert (
        climate.min_humidity,
        climate.max_humidity,
        climate.target_humidity_step,
    ) == (40, 60, 5)
    for value in (35, 40.1, 41, 65, float("nan"), True):
        with pytest.raises(ServiceValidationError):
            await number.async_set_native_value(value)
    unit.send_attributes.assert_not_awaited()
    await number.async_set_native_value(55.0)
    unit.send_attributes.assert_awaited_once_with({"Sys_OpSetTargetHumidity": "55"})
    assert climate.current_humidity == 47


@pytest.mark.parametrize(
    "error", [False, TimeoutError(), ClientConnectionError("private-url")]
)
async def test_rejection_stops_power_on(state, error):
    unit = state.appliance
    unit.update_attributes({"Sys_OpSetPowerOn": "0"}, 42)
    if error is False:
        unit.send_attributes.return_value = False
    else:
        unit.send_attributes.side_effect = error
    with pytest.raises(HomeAssistantError) as failure:
        await AirConEntity(state).async_set_hvac_mode(HVACMode.AUTO)
    assert failure.value.translation_key == "request_failed"
    assert state.failed_commands == 1
    assert state._confirm is None
    unit.send_attributes.assert_awaited_once_with({"Cavity_OpSetMode": "4"})


async def test_mode_power_and_restore(state):
    unit = state.appliance
    unit.update_attributes({"Sys_OpSetPowerOn": "0", "Cavity_OpSetMode": "3"}, 42)
    climate = AirConEntity(state)
    assert climate.hvac_mode == HVACMode.OFF
    assert state.last_manual == Mode.Heat
    await climate.async_set_hvac_mode(HVACMode.AUTO)
    assert unit.send_attributes.await_args_list == [
        call({"Cavity_OpSetMode": "4"}),
        call({"Sys_OpSetPowerOn": "1"}),
    ]
    unit.update_attributes(
        {"Sys_OpSetPowerOn": "1", "Cavity_OpSetMode": "4", "Cavity_OpStatusMode": "7"},
        43,
    )
    assert climate.hvac_mode == HVACMode.AUTO
    await state.set_switch("sixth_sense", False)
    unit.send_attributes.assert_awaited_with({"Cavity_OpSetMode": "3"})


async def test_stale_recovery_and_offline(state):
    connection = AirconConnection(state, "connection")
    time = LastCommunication(state, "last_communication")
    sensor = AirconTemperature(state, "current_temperature")
    mode = AirconSwitch(state, "eco")
    stamp = time.native_value
    assert connection.is_on and sensor.native_value == 25.1
    assert stamp.tzinfo is not None
    assert state._expiry.when() - state.hass.loop.time() == pytest.approx(720, abs=1)
    state._expiry.cancel()
    state._expire()
    assert state.stale and not connection.is_on and connection.available
    assert not mode.available and not sensor.available and time.available
    assert time.native_value == stamp
    with pytest.raises(HomeAssistantError) as error:
        await mode.async_turn_on()
    assert error.value.translation_key == "not_connected"
    state.appliance.send_attributes.assert_not_awaited()
    state.appliance.update_attributes({"Online": "0"}, 42)
    assert not connection.is_on and not state.stale
    state.appliance.update_attributes({"Online": "1"}, 43)
    assert connection.is_on and sensor.available and time.native_value >= stamp


async def test_bad_values_and_missing_data(state):
    unit = state.appliance
    unit.update_attributes(
        {"Sys_OpStatusDisplayTemp": "broken", "Sys_OpStatusDisplayHumidity": "130"}, 42
    )
    assert AirconTemperature(state, "current_temperature").native_value is None
    assert AirconHumidity(state, "current_humidity").native_value is None
    assert AirConEntity(state).native_target_temperature == 23
    stamp = state.last_communication
    for bad in (None, {}, {"Online": None}, {"Online": {"value": "other"}}):
        unit._data_dict = {"attributes": bad}
        state._receive()
        assert state.last_communication == stamp
        assert not state.connected


async def test_single_refresh_and_cleanup(state, monkeypatch):
    monkeypatch.setattr(ac, "CONFIRM_SECONDS", 0.01)
    await state.set_switch("eco", True)
    await state.set_switch("quiet", True)
    await state.set_switch("turbo", True)
    await state._confirm
    state.appliance.fetch_data.assert_awaited_once()
    await state.set_switch("turbo", False)
    await state.close()
    assert not state.appliance._attr_changed
    assert state._expiry.cancelled()
    assert state._confirm.done()
    state.appliance.fetch_data.assert_awaited_once()


async def test_diagnostics_contains_no_identifiers(state):
    manager = SimpleNamespace(
        discovery_diagnostics={"owned_count": 1},
        washers=[],
        dryers=[],
        ovens=[],
        microwaves=[],
        refrigerators=[],
        unsupported_appliances=[],
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(manager=manager, aircons=[state]),
        data={
            "username": "private-login",
            "password": "private-password",
            "token": "private-token",
        },
    )
    data = await async_get_config_entry_diagnostics(state.hass, entry)
    serialized = json.dumps(data)
    for private in (
        "FAKE_ID",
        "Room name",
        "private",
        "secret-raw-info",
        "password",
        "username",
        "token",
    ):
        assert private not in serialized
    assert data["aircons"][0]["model_number"] == "EXAMPLE-MODEL"
    assert set(data["aircons"][0]["controls"].values()) == {"available"}


async def test_quick_auto_reversal_before_push(state):
    await state.set_switch("sixth_sense", True)
    await state.set_switch("sixth_sense", False)
    assert state.appliance.send_attributes.await_args_list == [
        call({"Cavity_OpSetMode": "4"}),
        call({"Cavity_OpSetMode": "1"}),
    ]


async def test_combined_temp_and_mode(state):
    unit = state.appliance
    unit.update_attributes({"Sys_OpSetPowerOn": "0"}, 42)
    climate = AirConEntity(state)
    with pytest.raises(ServiceValidationError):
        await climate.async_set_temperature(temperature=20, hvac_mode="dry")
    unit.send_attributes.assert_not_awaited()
    await climate.async_set_temperature(temperature=23, hvac_mode="heat")
    assert unit.send_attributes.await_args_list == [
        call({"Cavity_OpSetMode": "3"}),
        call({"Sys_OpSetTargetTemp": "230"}),
        call({"Sys_OpSetPowerOn": "1"}),
    ]
    unit.send_attributes.reset_mock()
    await climate.async_set_temperature(temperature=22)
    unit.send_attributes.assert_awaited_once_with({"Sys_OpSetTargetTemp": "220"})


async def test_combined_failure_never_powers_up(state):
    unit = state.appliance
    unit.update_attributes({"Sys_OpSetPowerOn": "0"}, 42)
    unit.send_attributes.side_effect = [True, False]
    with pytest.raises(HomeAssistantError):
        await AirConEntity(state).async_set_temperature(
            temperature=25, hvac_mode="auto"
        )
    assert unit.send_attributes.await_args_list == [
        call({"Cavity_OpSetMode": "4"}),
        call({"Sys_OpSetTargetTemp": "250"}),
    ]


async def test_empty_start_and_late_recovery(state):
    unit = state.appliance
    hass = state.hass
    await state.close()
    original = unit._data_dict
    unit._data_dict = {}
    runtime = AirconState(hass, unit)
    runtime.start()
    try:
        diagnostic = AirconConnection(runtime, "connection")
        assert runtime.last_communication is None and diagnostic.is_on is None
        assert runtime._expiry is not None
        runtime._expiry.cancel()
        runtime._expire()
        assert diagnostic.is_on is False
        unit._data_dict = original
        unit.update_attributes({"Online": "1"}, 42)
        assert diagnostic.is_on is True
        assert runtime.last_communication is not None
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    ("replies", "mode", "power", "writes"),
    [
        (
            [True, False],
            "heat",
            "0",
            [{"Cavity_OpSetMode": "3"}, {"Sys_OpSetTargetTemp": "230"}],
        ),
        (
            [True, TimeoutError()],
            "heat",
            "0",
            [{"Cavity_OpSetMode": "3"}, {"Sys_OpSetTargetTemp": "230"}],
        ),
        (
            [True, True, False],
            "heat",
            "0",
            [
                {"Cavity_OpSetMode": "3"},
                {"Sys_OpSetTargetTemp": "230"},
                {"Sys_OpSetPowerOn": "1"},
            ],
        ),
        (
            [True, False],
            "off",
            "1",
            [{"Sys_OpSetPowerOn": "0"}, {"Sys_OpSetTargetTemp": "230"}],
        ),
    ],
)
async def test_partial_change_refreshes_once(
    state, monkeypatch, replies, mode, power, writes
):
    """Stop at a rejected step and read state once after a successful prefix."""
    monkeypatch.setattr(ac, "CONFIRM_SECONDS", 0)
    unit = state.appliance
    unit.update_attributes({"Sys_OpSetPowerOn": power}, 42)
    unit.send_attributes.side_effect = replies
    with pytest.raises(HomeAssistantError) as failure:
        await AirConEntity(state).async_set_temperature(temperature=23, hvac_mode=mode)
    assert failure.value.translation_key == "request_failed"
    assert state.failed_commands == 1
    assert state._confirm is not None
    await state._confirm
    unit.fetch_data.assert_awaited_once_with()
    assert unit.send_attributes.await_args_list == [call(payload) for payload in writes]


@pytest.mark.parametrize(
    ("mode", "key", "value"),
    [
        ("cool", "Cavity_OpSetMode", "1"),
        ("fan_only", "Cavity_OpSetMode", "2"),
        ("auto", "Cavity_OpSetMode", "4"),
        ("off", "Sys_OpSetPowerOn", "0"),
    ],
)
async def test_combined_other_modes(state, mode, key, value):
    """Preserve the other modes, including 6th Sense and explicit off."""
    await AirConEntity(state).async_set_temperature(temperature=22, hvac_mode=mode)
    assert state.appliance.send_attributes.await_args_list == [
        call({key: value}),
        call({"Sys_OpSetTargetTemp": "220"}),
    ]


async def test_concurrent_combined_actions(state):
    """A second action cannot send its mode between the first mode and setpoint."""

    async def accept(_payload):
        await asyncio.sleep(0)
        return True

    state.appliance.send_attributes.side_effect = accept
    climate = AirConEntity(state)
    await asyncio.gather(
        climate.async_set_temperature(temperature=23, hvac_mode="heat"),
        climate.async_set_temperature(temperature=21, hvac_mode="cool"),
    )
    assert state.appliance.send_attributes.await_args_list == [
        call({"Cavity_OpSetMode": "3"}),
        call({"Sys_OpSetTargetTemp": "230"}),
        call({"Cavity_OpSetMode": "1"}),
        call({"Sys_OpSetTargetTemp": "210"}),
    ]
