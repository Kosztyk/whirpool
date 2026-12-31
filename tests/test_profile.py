"""Model detection and metadata fetch with synthetic device descriptions only."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientConnectionError
from homeassistant.exceptions import ServiceValidationError
from whirlpool.aircon import FanSpeed, Mode
from whirlpool.backendselector import BackendSelector, Brand, Region

from custom_components.whirlpool.ac import AirconState
from custom_components.whirlpool.profile import (
    AirconProfile,
    download_profiles,
    known_profile,
    parse_profile,
)

MODE = "Cavity_OpSetMode"
FAN = "Cavity_OpSetFanSpeed"
ECO = "Sys_OpSetEcoModeEnabled"
TURBO = "Cavity_OpSetTurboMode"
QUIET = "Sys_OpSetQuietModeEnabled"
SWING = "Cavity_OpSetHorzLouverSwing"
DISPLAY = "Sys_DisplaySetBrightness"
HUMIDITY = "Sys_OpSetTargetHumidity"
MODEL = "DDM_AIRCONDITIONER_AIRCONNECT_EMEA_V1"


def appliance(name="SPIW312A2WF", key=MODEL):
    info = SimpleNamespace(model_number=name, raw_info={"DATA_MODEL_KEY": key})
    return SimpleNamespace(appliance_info=info)


@pytest.fixture
def model():
    mapping = {
        "Mode": MODE,
        "FanSpeed": FAN,
        "EcoMode": ECO,
        "TurboMode": TURBO,
        "QuietMode": QUIET,
        "HorzLouverSwing": SWING,
        "Brightness": DISPLAY,
        "Humidity": HUMIDITY,
    }
    options = {
        k: {"Visible": k != "Humidity", "StateAttributes": {"State": v}}
        for k, v in mapping.items()
        if v != SWING
    }
    options["Swing"] = {
        "Visible": True,
        "Payload": {"Enabled": {SWING: "1"}, "Disabled": {SWING: "0"}},
    }
    for key, name, other in [("EcoMode", ECO, TURBO), ("TurboMode", TURBO, ECO)]:
        options[key]["Payload"] = {
            "Enabled": {name: "1", other: "0"},
            "Disabled": {name: "0"},
        }
    mode_names = {
        "1": "AcModeCooling",
        "2": "AcModeAir",
        "3": "AcModeHeating",
        "4": "AcModeSixthSenseAuto",
    }
    enums = {
        MODE: mode_names,
        FAN: {"0": "Off", "1": "Automatic", "2": "Low", "4": "Medium", "6": "High"},
        DISPLAY: {"0": "Off", "4": "High"},
        SWING: {"0": "HorzLouverSwingOff", "1": "HorzLouverSwingFull"},
    }
    attrs = [
        {
            "M2MAttributeName": name,
            "DeviceIO": "RW",
            "DataType": "enum" if name in enums else "Boolean",
            "EnumValues": enums.get(name),
        }
        for name in mapping.values()
    ]
    cycles = {
        name: {"Name": name, "Attributes": {MODE: [name]}}
        for name in mode_names.values()
    }
    rule = {
        "condition": {
            "type": "value",
            "valueOperator": "in",
            "key": MODE,
            "value": [2, 4],
        },
        "features": {"EcoMode": False},
    }
    entry = {
        "AttributesMapping": {"AirConditionerCavity": mapping},
        "Features": {"Common": options},
        "Capability": {"AirConditionerCavity": {"SetCycle": cycles}},
        "ApplianceRulesets": {"AirConditionerCavity": {"Runtime": [rule]}},
    }
    return {"dataModel": {"attributes": attrs}, "personality": {"capability": [entry]}}


def test_exact_fallback(model):
    assert known_profile(appliance(name="OTHER")) is None
    assert known_profile(appliance(key="DDM_AIRCONDITIONER_AIRCONNECT_EMEA_V2")) is None
    assert known_profile(appliance(key=None)) is None
    profile = parse_profile(model)
    assert profile == known_profile(appliance())
    assert profile.controls == {"turbo", "eco", "quiet", "display", "swing"}
    assert profile.humidity_visible is False
    assert profile.modes == set(Mode)
    assert profile.fan_speeds == set(FanSpeed)
    assert profile.turbo_disables_eco and profile.eco_disables_turbo
    assert profile.eco_disabled_modes == {"2", "4"}


def test_mode_codes_visibility_and_permissions(model):
    entry = model["personality"]["capability"][0]
    del entry["Capability"]["AirConditionerCavity"]["SetCycle"]["AcModeSixthSenseAuto"]
    features = entry["Features"]["Common"]
    features["TurboMode"]["Visible"] = False
    features["EcoMode"]["StateAttributes"] = None
    features["Swing"]["Payload"]["Enabled"] = {"Cavity_OpSetVertLouverSwing": "1"}
    attrs = {a["M2MAttributeName"]: a for a in model["dataModel"]["attributes"]}
    attrs[MODE]["EnumValues"]["3"] = "AcModeCooling"
    attrs[FAN]["EnumValues"] = {"1": "Automatic", "3": "High"}
    attrs[QUIET]["DeviceIO"] = "RO"
    del attrs[DISPLAY]["EnumValues"]["4"]
    profile = parse_profile(model).with_fallback(known_profile(appliance()))
    assert profile.modes == {Mode.Cool, Mode.Fan}
    assert profile.fan_speeds == {FanSpeed.Auto}
    assert profile.controls == set()
    assert not profile.eco_disables_turbo and not profile.turbo_disables_eco


def test_partial_metadata(model):
    entry = model["personality"]["capability"][0]
    entry["Features"]["Common"] = {"QuietMode": {"Visible": False}}
    del entry["ApplianceRulesets"]
    partial = parse_profile(model)
    assert partial.supports("quiet") is False
    assert partial.supports("display") is None
    assert partial.humidity_visible is None
    assert partial.modes is None and partial.fan_speeds is None
    assert not partial.eco_disables_turbo and not partial.turbo_disables_eco
    merged = partial.with_fallback(known_profile(appliance()))
    assert merged.supports("quiet") is False and merged.supports("display") is True
    assert merged.eco_disabled_modes == {"2", "4"}
    assert merged.eco_disables_turbo and merged.turbo_disables_eco
    assert merged.humidity_visible is False


def test_explicit_single_write_and_different_restrictions(model):
    entry = model["personality"]["capability"][0]
    entry["Features"]["Common"]["TurboMode"]["Payload"]["Enabled"] = {TURBO: "1"}
    rule = entry["ApplianceRulesets"]["AirConditionerCavity"]["Runtime"][0]
    rule["condition"].update(valueOperator="=", value="3")
    profile = parse_profile(model).with_fallback(known_profile(appliance()))
    assert profile.eco_disables_turbo and not profile.turbo_disables_eco
    assert profile.eco_disabled_modes == {"3"}


@pytest.mark.parametrize(
    "change", ["mapping", "readonly", "type", "extra", "bad_disable", "bad_enable"]
)
def test_incompatible_pairs_stay_rejected(model, change):
    entry = model["personality"]["capability"][0]
    attrs = {a["M2MAttributeName"]: a for a in model["dataModel"]["attributes"]}
    payload = entry["Features"]["Common"]["EcoMode"]["Payload"]
    if change == "mapping":
        entry["AttributesMapping"]["AirConditionerCavity"]["EcoMode"] = "Unrelated"
    elif change == "readonly":
        attrs[ECO]["DeviceIO"] = "RO"
    elif change == "type":
        attrs[ECO]["DataType"] = "Integer"
    elif change == "extra":
        payload["Enabled"]["Sys_OpSetPowerOn"] = "1"
    elif change == "bad_disable":
        payload["Disabled"][TURBO] = "1"
    else:
        payload["Enabled"] = {ECO: "1", TURBO: "1"}
    remote = parse_profile(model)
    assert remote.supports("eco") is False and not remote.eco_disables_turbo
    profile = remote.with_fallback(known_profile(appliance()))
    assert profile.supports("eco") is False
    assert not profile.eco_disables_turbo
    if profile.supports("turbo"):
        assert profile.turbo_disables_eco


def test_hidden_peer_does_not_turn_required_pair_into_a_single_write(model):
    entry = model["personality"]["capability"][0]
    del entry["Features"]["Common"]["TurboMode"]["Payload"]
    entry["Features"]["Common"]["EcoMode"]["Visible"] = False
    profile = parse_profile(model).with_fallback(known_profile(appliance()))
    assert profile.supports("eco") is False
    assert profile.turbo_disables_eco


def test_conflicting_permissions_are_read_only(model):
    model["dataModel"]["attributes"].insert(
        0, {"M2MAttributeName": ECO, "DeviceIO": "RO"}
    )
    profile = parse_profile(model)
    assert profile.supports("eco") is False
    assert not profile.turbo_disables_eco


@pytest.mark.parametrize("missing", ["Features", "Capability", "personality"])
async def test_partial_profile_cannot_restore_readonly_peer(model, missing):
    attrs = {a["M2MAttributeName"]: a for a in model["dataModel"]["attributes"]}
    attrs[ECO]["DeviceIO"] = "RO"
    if missing == "personality":
        del model["personality"]
    else:
        del model["personality"]["capability"][0][missing]
    device = appliance()
    device.send_attributes = AsyncMock()
    state = AirconState(Mock(), device, profile=parse_profile(model))
    state.online = True
    state._update_capabilities(
        {MODE: {"value": "1"}, ECO: {"value": "1"}, TURBO: {"value": "0"}}
    )
    assert state.profile.supports("eco") is False
    assert state.profile.supports("quiet") is True
    with pytest.raises(ServiceValidationError):
        await state.set_switch("turbo", True)
    device.send_attributes.assert_not_awaited()


@pytest.mark.parametrize(
    "features", [None, [], {"EcoMode": None}, {"EcoMode": 0}, {"EcoMode": "false"}]
)
def test_invalid_features_cannot_clear_eco_restrictions(model, features):
    rule = model["personality"]["capability"][0]["ApplianceRulesets"][
        "AirConditionerCavity"
    ]["Runtime"][0]
    rule["features"] = features
    profile = parse_profile(model)
    assert profile.eco_rules_known is False
    assert profile.with_fallback(known_profile(appliance())).eco_disabled_modes == {
        "2",
        "4",
    }


def test_attribute_only_rules_are_valid(model):
    rules = model["personality"]["capability"][0]["ApplianceRulesets"][
        "AirConditionerCavity"
    ]["Runtime"]
    rules.append({"attributes": {FAN: False}})
    profile = parse_profile(model)
    assert profile.eco_rules_known is True
    assert profile.eco_disabled_modes == {"2", "4"}


@pytest.mark.parametrize("value", [None, True, [2, False], [-1], ["4", {}], []])
def test_bad_rules_preserve_known_restrictions(model, value):
    rule = model["personality"]["capability"][0]["ApplianceRulesets"][
        "AirConditionerCavity"
    ]["Runtime"][0]
    rule["condition"]["value"] = value
    partial = parse_profile(model)
    assert partial.eco_rules_known is False
    assert partial.with_fallback(known_profile(appliance())).eco_disabled_modes == {
        "2",
        "4",
    }


def test_unrecognized_models():
    for obj in [
        None,
        {},
        {"dataModel": []},
        {
            "dataModel": {"attributes": [None, {"M2MAttributeName": {}}]},
            "personality": {"capability": [None]},
        },
    ]:
        assert parse_profile(obj) is None
    assert AirconProfile().supports("eco") is None


@pytest.fixture
def cloud():
    selector = BackendSelector(Brand.Whirlpool, Region.EU)
    session = Mock()
    auth = Mock()
    response = AsyncMock(status=200)
    session.post.return_value = AsyncMock()
    session.post.return_value.__aenter__.return_value = response
    return session, selector, auth, response


async def test_lookup_once_for_account(cloud, model):
    session, selector, auth, response = cloud
    response.text.return_value = json.dumps({"ac1": model, "ac2": None, "other": model})
    found, status = await download_profiles(
        session, selector, auth, ["ac1", "ac2", "ac1"]
    )
    assert found == {"ac1": parse_profile(model)}
    assert status == "partial"
    session.post.assert_called_once_with(
        selector.base_url + "/api/v2/DeviceDataModel",
        headers=auth.create_headers.return_value,
        allow_redirects=False,
        json={"saIdList": ["ac1", "ac2"]},
    )
    auth.do_auth.assert_not_called()


async def test_no_download_without_known_destination(cloud):
    session, selector, auth, _ = cloud
    assert await download_profiles(session, selector, auth, []) == ({}, "not_requested")
    other = SimpleNamespace(base_url="https://invalid.example")
    assert await download_profiles(session, other, auth, ["ac"]) == (
        {},
        "request_failed",
    )
    session.post.assert_not_called()
    auth.create_headers.assert_not_called()


@pytest.mark.parametrize(
    ("http", "body", "expected"),
    [
        (401, None, "unauthorized"),
        (403, None, "unauthorized"),
        (307, None, "http_307"),
        (504, None, "http_504"),
        (200, "{}", "missing"),
        (200, "null", "invalid_response"),
        (200, "bad", "invalid_response"),
    ],
)
async def test_unavailable_models_are_optional(cloud, http, body, expected):
    session, selector, auth, response = cloud
    response.status = http
    response.text.return_value = body
    assert await download_profiles(session, selector, auth, ["ac"]) == ({}, expected)
    auth.do_auth.assert_not_called()
    assert session.post.call_count == 1


async def test_timeout_and_cancellation(cloud, caplog):
    session, selector, auth, response = cloud
    for error, status in [
        (TimeoutError(), "timeout"),
        (ClientConnectionError("private"), "request_failed"),
    ]:
        response.text.side_effect = error
        assert await download_profiles(session, selector, auth, ["ac"]) == ({}, status)
    assert "private" not in caplog.text
    response.text.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await download_profiles(session, selector, auth, ["ac"])


def test_differentiate_hidden_and_read_only_humidity(model):
    assert not parse_profile(model).humidity_read_only
    item = next(
        a for a in model["dataModel"]["attributes"] if a["M2MAttributeName"] == HUMIDITY
    )
    item["DeviceIO"] = "RO"
    profile = parse_profile(model).with_fallback(known_profile(appliance()))
    assert profile.humidity_read_only
