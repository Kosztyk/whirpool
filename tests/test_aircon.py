"""Regression tests with actual SDK AC methods, no account, hardware or network."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
import pytest_asyncio
from aiohttp import ClientConnectionError
from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from whirlpool.aircon import FanSpeed, Mode
from whirlpool.httpapi.aircon import Aircon
from whirlpool.types import ApplianceInfo

from custom_components.whirlpool import ac
from custom_components.whirlpool.ac import AirconState
from custom_components.whirlpool.binary_sensor import AirconConnection
from custom_components.whirlpool.climate import AirConEntity
from custom_components.whirlpool.diagnostics import async_get_config_entry_diagnostics
from custom_components.whirlpool.number import TargetHumidity
from custom_components.whirlpool.profile import AirconProfile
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
        ("turbo", "Cavity_OpSetTurboMode", {"value": None}),
        ("turbo", "Cavity_OpSetTurboMode", {"value": "2"}),
    ],
)
async def test_invalid_switch_reading_is_unknown_and_blocks_writes(
    state, key, attr, item
):
    switch = AirconSwitch(state, key)
    state.appliance._data_dict["attributes"][attr] = item
    state._receive()
    assert switch.available and switch.is_on is None
    with pytest.raises(ServiceValidationError) as error:
        await switch.async_turn_on()
    assert error.value.translation_key == "unsupported_capability"
    state.appliance.send_attributes.assert_not_awaited()


@pytest.mark.parametrize(
    ("key", "attr", "item"),
    [
        ("eco", "Sys_OpSetEcoModeEnabled", {"value": "0", "readOnly": True}),
        ("quiet", "Sys_OpSetQuietModeEnabled", {"value": "0", "writable": False}),
        ("quiet", "Sys_OpSetQuietModeEnabled", {"value": "0", "allowedValues": [0]}),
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


async def test_combined_auto_is_rejected_before_mode_or_temperature(state):
    unit = state.appliance
    unit.update_attributes({"Sys_OpSetPowerOn": "0"}, 42)
    with pytest.raises(ServiceValidationError) as error:
        await AirConEntity(state).async_set_temperature(
            temperature=25, hvac_mode="auto"
        )
    assert error.value.translation_key == "sixth_sense_temperature"
    unit.send_attributes.assert_not_awaited()
    assert state._confirm is None
    assert not state.failed_commands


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
        ("off", "Sys_OpSetPowerOn", "0"),
    ],
)
async def test_combined_other_modes(state, mode, key, value):
    """Keep the original manual modes and explicit off outside 6th Sense."""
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


@pytest.mark.parametrize("value", [None, "invalid", ""])
async def test_unknown_climate_readings_are_not_off(state, value):
    unit = state.appliance
    climate = AirConEntity(state)
    attrs = unit._data_dict["attributes"]
    keys = ("Sys_OpSetPowerOn", "Cavity_OpSetFanSpeed", "Cavity_OpSetHorzLouverSwing")
    for key in keys:
        if value is None:
            attrs.pop(key, None)
        else:
            attrs[key] = {"value": value}
    state._receive()
    assert climate.available
    assert climate.hvac_mode is climate.fan_mode is climate.swing_mode is None
    attrs.update({key: {"value": "0"} for key in keys})
    state._receive()
    assert climate.hvac_mode == climate.fan_mode == climate.swing_mode == "off"
    unit.update_attributes({"Online": "0"}, 42)
    assert not climate.available
    assert climate.hvac_mode is climate.fan_mode is climate.swing_mode is None


async def test_loss_of_one_optional_reading_does_not_change_other_settings(state):
    climate = AirConEntity(state)
    attrs = state.appliance._data_dict["attributes"]
    assert climate.hvac_mode == HVACMode.COOL
    assert climate.fan_mode is None
    assert climate.swing_mode == "horizontal"
    del attrs["Cavity_OpSetHorzLouverSwing"]
    attrs["Cavity_OpSetFanSpeed"] = {"value": "2"}
    state._receive()
    assert climate.hvac_mode == HVACMode.COOL
    assert climate.fan_mode == "low"
    assert climate.swing_mode is None
    assert climate.native_target_temperature == 23


@pytest.mark.parametrize(
    ("power", "reported"), [("1", "auto"), ("0", "off"), (None, None)]
)
@pytest.mark.parametrize("request_mode", [None, "off", "auto"])
async def test_selected_auto_hides_and_blocks_target(
    state, power, reported, request_mode
):
    """The selected mode protects the setpoint even if the AC reports a manual cycle."""
    unit = state.appliance
    if power is None:
        del unit._data_dict["attributes"]["Sys_OpSetPowerOn"]
    else:
        unit.update_attributes({"Sys_OpSetPowerOn": power}, 42)
    unit.update_attributes({"Cavity_OpSetMode": "4", "Cavity_OpStatusMode": "7"}, 43)
    climate = AirConEntity(state)
    assert climate.hvac_mode == reported
    assert climate.native_target_temperature is None
    assert climate.native_current_temperature == 25.1
    assert climate.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
    data = {"temperature": 23}
    if request_mode is not None:
        data["hvac_mode"] = request_mode
    with pytest.raises(ServiceValidationError) as error:
        await climate.async_set_temperature(**data)
    assert error.value.translation_key == "sixth_sense_temperature"
    unit.send_attributes.assert_not_awaited()
    assert not state.failed_commands
    assert state._confirm is None


async def test_auto_allows_standalone_off_and_manual_mode_with_target(state):
    unit = state.appliance
    climate = AirConEntity(state)
    unit.update_attributes({"Cavity_OpSetMode": "4"}, 42)
    await climate.async_set_hvac_mode(HVACMode.OFF)
    unit.send_attributes.assert_awaited_once_with({"Sys_OpSetPowerOn": "0"})
    unit.update_attributes({"Sys_OpSetPowerOn": "0"}, 43)
    unit.send_attributes.reset_mock()
    await climate.async_set_temperature(hvac_mode="heat", temperature=22)
    assert unit.send_attributes.await_args_list == [
        call({"Cavity_OpSetMode": "3"}),
        call({"Sys_OpSetTargetTemp": "220"}),
        call({"Sys_OpSetPowerOn": "1"}),
    ]
    unit.update_attributes(
        {
            "Cavity_OpSetMode": "3",
            "Sys_OpSetTargetTemp": "220",
            "Sys_OpSetPowerOn": "1",
        },
        44,
    )
    assert climate.native_target_temperature == 22


@pytest.mark.parametrize("use_switch", [True, False])
async def test_auto_pending_blocks_queued_temperature_before_readback(
    state, use_switch
):
    """Only appliance feedback updates the displayed state, even in a race."""
    unit = state.appliance
    climate = AirConEntity(state)
    started = asyncio.Event()
    release = asyncio.Event()

    async def accept(_payload):
        started.set()
        await release.wait()
        return True

    unit.send_attributes.side_effect = accept
    select_auto = asyncio.create_task(
        state.set_switch("sixth_sense", True)
        if use_switch
        else climate.async_set_hvac_mode(HVACMode.AUTO)
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        change_target = asyncio.create_task(
            climate.async_set_temperature(temperature=22)
        )
        await asyncio.sleep(0)
    finally:
        release.set()
        await select_auto
    with pytest.raises(ServiceValidationError) as error:
        await change_target
    assert error.value.translation_key == "sixth_sense_temperature"
    assert climate.hvac_mode == HVACMode.COOL
    unit.send_attributes.assert_awaited_once_with({"Cavity_OpSetMode": "4"})


async def test_model_specific_climate_controls(state):
    state.profile = AirconProfile(
        modes=frozenset({Mode.Cool}),
        fan_speeds=frozenset({FanSpeed.Low, FanSpeed.High}),
        controls=frozenset({"eco", "turbo"}),
    )
    state._receive()
    climate = AirConEntity(state)
    assert climate.hvac_modes == ["off", "cool"]
    assert climate.fan_modes == ["low", "high"]
    assert climate.supported_features & ClimateEntityFeature.FAN_MODE
    assert not climate.swing_modes
    assert not climate.supported_features & ClimateEntityFeature.SWING_MODE
    for action, args in (
        (climate.async_set_temperature, {"temperature": 23, "hvac_mode": "heat"}),
        (climate.async_set_hvac_mode, {"hvac_mode": "auto"}),
        (climate.async_set_fan_mode, {"fan_mode": "auto"}),
        (climate.async_set_swing_mode, {"swing_mode": "horizontal"}),
    ):
        with pytest.raises(ServiceValidationError) as error:
            await action(**args)
        assert error.value.translation_key == "unsupported_capability"
    state.appliance.send_attributes.assert_not_awaited()
    await climate.async_set_fan_mode("high")
    state.appliance.send_attributes.assert_awaited_once_with(
        {"Cavity_OpSetFanSpeed": "6"}
    )
    state.appliance._data_dict["attributes"]["Cavity_OpSetFanSpeed"] = {
        "readOnly": True,
        "value": "2",
    }
    state._receive()
    assert not climate.fan_modes
    assert not climate.supported_features & ClimateEntityFeature.FAN_MODE


def _use_pair_profile(state, **overrides):
    options = dict(
        turbo_disables_eco=True,
        eco_disables_turbo=True,
        eco_disabled_modes=frozenset({"2", "4"}),
    )
    state.profile = AirconProfile(**(options | overrides))
    state._receive()


@pytest.mark.parametrize("key,peer", [("turbo", "eco"), ("eco", "turbo")])
@pytest.mark.parametrize("mode", ["1", "3"])
async def test_profile_one_request_and_single_disable(state, key, peer, mode):
    _use_pair_profile(state)
    unit = state.appliance
    own, other = ac.SWITCH_KEYS[key], ac.SWITCH_KEYS[peer]
    unit.update_attributes({ac.SETTING_MODE: mode, other: "1"}, 1)
    await AirconSwitch(state, key).async_turn_on()
    unit.send_attributes.assert_awaited_once_with({own: "1", other: "0"})
    assert state.switch_state(peer) and not state.switch_state(key)
    unit.update_attributes({other: "0", own: "1"}, 2)
    assert not state.switch_state(peer) and state.switch_state(key)
    await AirconSwitch(state, key).async_turn_off()
    unit.send_attributes.assert_awaited_with({own: "0"})
    assert unit.send_attributes.await_count == 2


@pytest.mark.parametrize("mode", ["2", "4", None, "bad"])
async def test_blocked_or_uncertain_eco_never_clears_turbo(state, mode):
    _use_pair_profile(state)
    unit = state.appliance
    unit.update_attributes({ac.SETTING_TURBO_MODE: "1"}, 1)
    attrs = unit._data_dict["attributes"]
    if mode is None:
        del attrs[ac.SETTING_MODE]
    else:
        attrs[ac.SETTING_MODE]["value"] = mode
    state._receive()
    with pytest.raises(ServiceValidationError) as err:
        await state.set_switch("eco", True)
    assert err.value.translation_key == "eco_mode_restricted"
    unit.send_attributes.assert_not_awaited()
    assert state.failed_commands == 0
    assert state.switch_state("turbo")
    await state.set_switch("eco", False)
    unit.send_attributes.assert_awaited_once_with({ac.SETTING_ECO_MODE: "0"})


async def test_mode_change_blocks_eco_before_device_confirms(state):
    _use_pair_profile(state)
    await AirConEntity(state).async_set_hvac_mode(HVACMode.FAN_ONLY)
    state.appliance.update_attributes({"Sys_OpStatusDisplayTemp": "269"}, 1)
    with pytest.raises(ServiceValidationError):
        await state.set_switch("eco", True)
    state.appliance.send_attributes.assert_awaited_once_with({ac.SETTING_MODE: "2"})


async def test_only_one_direction_and_no_retry_on_refusal(state):
    _use_pair_profile(state, eco_disables_turbo=False)
    await state.set_switch("eco", True)
    unit = state.appliance
    unit.send_attributes.assert_awaited_once_with({ac.SETTING_ECO_MODE: "1"})
    unit.send_attributes.reset_mock()
    unit.send_attributes.return_value = False
    with pytest.raises(HomeAssistantError) as failure:
        await state.set_switch("turbo", True)
    assert failure.value.translation_key == "request_failed"
    assert state.failed_commands == 1
    unit.send_attributes.assert_awaited_once_with(
        {ac.SETTING_TURBO_MODE: "1", ac.SETTING_ECO_MODE: "0"}
    )


@pytest.mark.parametrize(
    "peer", [None, {"value": "1", "writable": False}, {"value": "2"}]
)
async def test_paired_request_needs_usable_peer(state, peer):
    _use_pair_profile(state)
    unit = state.appliance
    unit._data_dict["attributes"][ac.SETTING_TURBO_MODE] = peer
    state._receive()
    with pytest.raises(ServiceValidationError):
        await state.set_switch("eco", True)
    unit.send_attributes.assert_not_awaited()
    await state.set_switch("eco", False)
    unit.send_attributes.assert_awaited_once_with({ac.SETTING_ECO_MODE: "0"})


@pytest.mark.parametrize("key", list(ac.SWITCH_KEYS))
async def test_switch_missing_then_recovers_without_recreation(state, key):
    unit = state.appliance
    switch = AirconSwitch(state, key)
    field = ac.SWITCH_KEYS[key]
    attrs = unit._data_dict["attributes"]
    before = attrs.pop(field)
    state._receive()
    assert switch.available and switch.is_on is None
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    unit.send_attributes.assert_not_awaited()
    unit.update_attributes({"Online": "0"}, 1)
    assert not switch.available
    attrs[field] = before
    unit.update_attributes({"Online": "1"}, 2)
    assert switch.available and switch.is_on is not None


@pytest.mark.parametrize(
    "reported,expected", [(55, "matches"), (50, "differs"), (None, "unknown")]
)
async def test_target_readback_is_never_physical_evidence(
    state, monkeypatch, reported, expected
):
    monkeypatch.setattr(ac, "CONFIRM_SECONDS", 0)
    unit = state.appliance

    async def receive():
        if reported is None:
            raise TimeoutError
        unit.update_attributes({ac.SETTING_HUMIDITY: reported}, 1)
        return True

    unit.fetch_data.side_effect = receive
    await AirConEntity(state).async_set_humidity(55)
    assert state.target_humidity == 50
    assert state.humidity_diagnostics["last_request"]["readback"] == "pending"
    await state._confirm
    report = state.humidity_diagnostics
    assert report["limits_source"] == "includes_ha_defaults"
    assert report["last_request"]["previous_percent"] == 50
    assert report["last_request"]["reported_percent"] == reported
    assert report["last_request"]["readback"] == expected
    assert report["physical_support"] == "unverified"
    unit.send_attributes.assert_awaited_once_with({ac.SETTING_HUMIDITY: "55"})


@pytest.mark.parametrize(
    "mode,power",
    [
        ("1", "1"),
        ("2", "1"),
        ("3", "1"),
        ("", "1"),
        ("4", "0"),
        ("4", ""),
        ("4", "invalid"),
    ],
)
async def test_humidity_needs_confirmed_auto_and_power_on_spiw312(state, mode, power):
    unit = state.appliance
    unit.appliance_info.model_number = "SPIW312A2WF"
    restricted = AirconState(state.hass, unit)
    restricted.start()
    try:
        unit.update_attributes({ac.SETTING_MODE: mode, ac.SETTING_POWER: power}, 1)
        climate = AirConEntity(restricted)
        number = TargetHumidity(restricted, "target_humidity")
        assert not climate.supported_features & ClimateEntityFeature.TARGET_HUMIDITY
        assert number.native_value == 50 and climate.current_humidity == 47
        for send in (climate.async_set_humidity, number.async_set_native_value):
            with pytest.raises(ServiceValidationError) as err:
                await send(55)
            assert err.value.translation_key == "humidity_requires_auto"
        unit.send_attributes.assert_not_awaited()
    finally:
        await restricted.close()


async def test_spiw312_humidity_pending_manual_and_read_only(state):
    unit = state.appliance
    unit.appliance_info.model_number = "SPIW312A2WF"
    unit.appliance_info.raw_info["DATA_MODEL_KEY"] = (
        "DDM_AIRCONDITIONER_AIRCONNECT_EMEA_V1"
    )
    for read_only in (False, True):
        other = AirconState(
            state.hass, unit, profile=AirconProfile(humidity_read_only=read_only)
        )
        other.start()
        try:
            unit.update_attributes({ac.SETTING_MODE: "1"}, 1)
            other.mode_accepted(Mode.SixthSense)
            with pytest.raises(ServiceValidationError):
                await other.set_humidity(55)
            unit.update_attributes({ac.SETTING_MODE: "4"}, 2)
            assert other.humidity_writable is not read_only
            if not read_only:
                other.mode_accepted(Mode.Heat)
            with pytest.raises(ServiceValidationError):
                await other.set_humidity(55)
            unit.send_attributes.assert_not_awaited()
        finally:
            await other.close()
