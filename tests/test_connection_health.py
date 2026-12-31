"""Connection health tests with the actual SDK and fake sessions."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientConnectionError
from whirlpool.auth import AccountLockedError
from whirlpool.backendselector import BackendSelector, Brand, Region

from custom_components.whirlpool.appliances_manager import AppliancesManager
from custom_components.whirlpool.auth_health import TrackedAuth
from custom_components.whirlpool.diagnostics import async_get_config_entry_diagnostics


def connection(session=None):
    if session is None:
        session = Mock()
    selector = BackendSelector(Brand.Whirlpool, Region.EU)
    auth = TrackedAuth(selector, "secret-user", "secret-password", session)
    auth._do_auth = AsyncMock(
        return_value={
            "access_token": "secret-access",
            "refresh_token": "secret-refresh",
            "expires_in": 3600,
        }
    )
    manager = AppliancesManager(selector, auth, session)
    http = manager._http_appliances_manager
    http._add_appliance(
        {
            "SAID": "secret-id",
            "CATEGORY_NAME": "AirConditioner",
            "APPLIANCE_NAME": "secret-name",
            "DATA_MODEL_KEY": "test_airconditioner",
        }
    )
    return manager, http, auth


def check_utc(value):
    assert datetime.fromisoformat(value).tzinfo is UTC


async def test_real_http_401_renewal_is_separate_from_optional_aws():
    session = Mock()
    denied, ok = AsyncMock(), AsyncMock()
    denied.__aenter__.return_value = Mock(status=401)
    ok.__aenter__.return_value = Mock(
        status=200, text=AsyncMock(return_value='{"attributes":{}}')
    )
    session.get.side_effect = [denied, ok]
    manager, http, auth = connection(session)
    assert await auth.do_auth()
    manager._aws_status = "optional_identity_401"
    assert manager.connection_diagnostics["authentication"]["renewal"]["successes"] == 0
    await http._fetch_all_data()
    entry = SimpleNamespace(
        data={}, runtime_data=SimpleNamespace(manager=manager, aircons=[])
    )
    data = await async_get_config_entry_diagnostics(None, entry)
    connection_health = data["connection"]
    assert session.get.call_count == 2
    assert data["discovery"]["aws_status"] == "optional_identity_401"
    assert connection_health["http_refresh"]["successes"] == 1
    assert connection_health["authentication"]["login"]["successes"] == 1
    assert connection_health["authentication"]["renewal"]["successes"] == 1
    assert connection_health["authentication"]["signed_in"]
    assert "secret-" not in json.dumps(data)


async def test_auth_failures_and_recovery_are_entry_scoped():
    manager, _, auth = connection()
    other, _, _ = connection()
    assert await auth.do_auth()
    auth._do_auth.side_effect = TimeoutError("secret-url")
    with pytest.raises(TimeoutError):
        await auth.do_auth()
    assert auth.diagnostics["renewal"]["last_failure_reason"] == "timeout"
    auth._do_auth.side_effect = AccountLockedError("secret-lock")
    with pytest.raises(AccountLockedError):
        await auth.do_auth()
    assert auth.diagnostics["renewal"]["last_failure_reason"] == "account_locked"
    auth._do_auth.side_effect = [None]
    assert not await auth.do_auth()
    assert auth.diagnostics["renewal"]["last_failure_reason"] == "rejected"
    assert not auth.diagnostics["signed_in"]
    auth._do_auth.side_effect = None
    assert await auth.do_auth()
    status = manager.connection_diagnostics["authentication"]["renewal"]
    assert status["successes"] == status["recoveries"] == 1
    assert status["failures"] == 3 and not status["consecutive_failures"]
    check_utc(status["last_failure_utc"])
    assert status["last_recovery_utc"] == status["last_success_utc"]
    assert other.connection_diagnostics["authentication"]["renewal"]["failures"] == 0
    assert "secret-" not in json.dumps(manager.connection_diagnostics)


async def test_invalid_login_and_cancel():
    _, _, auth = connection()
    auth._do_auth.side_effect = [{"expires_in": 3600}, asyncio.CancelledError()]
    await auth.do_auth()
    previous = auth.diagnostics
    assert previous["login"]["last_failure_reason"] == "invalid_response"
    assert not previous["signed_in"]
    with pytest.raises(asyncio.CancelledError):
        await auth.do_auth()
    assert previous == auth.diagnostics


async def test_batch_refresh_resets_only_after_all_devices_recover(caplog):
    manager, http, _ = connection()
    first = manager.aircons[0]
    first.fetch_data = AsyncMock(
        side_effect=[False, TimeoutError("secret-url"), True, AccountLockedError()]
    )
    second = Mock(fetch_data=AsyncMock(return_value=True))
    http.all_appliances["secret-other"] = second
    await http._fetch_all_data()
    assert (
        manager.connection_diagnostics["http_refresh"]["last_failure_reason"]
        == "fetch_failed"
    )
    await http._fetch_all_data()
    assert manager.connection_diagnostics["http_refresh"]["consecutive_failures"] == 2
    await http._fetch_all_data()
    status = manager.connection_diagnostics["http_refresh"]
    assert status["last_failure_reason"] == "timeout"
    assert status["successes"] == status["recoveries"] == 1
    assert second.fetch_data.await_count == 3
    with pytest.raises(AccountLockedError):
        await http._fetch_all_data()
    assert (
        manager.connection_diagnostics["http_refresh"]["last_failure_reason"]
        == "account_locked"
    )
    assert "secret-" not in json.dumps(manager.connection_diagnostics) + caplog.text


async def test_websocket_drop_retry_event_and_normal_stop():
    session = Mock()
    opened, failed, restored = AsyncMock(), AsyncMock(), AsyncMock()
    failed.__aenter__.side_effect = TimeoutError("secret-uri")
    opened.__aenter__.return_value = restored.__aenter__.return_value = Mock(
        closed=False
    )
    session.ws_connect.side_effect = [opened, failed, restored]
    manager, http, _ = connection(session)
    async with http._session.ws_connect("wss://secret-url"):
        assert manager.connection_diagnostics["websocket"]["open"]
    with pytest.raises(ClientConnectionError) as error:
        async with http._session.ws_connect("wss://secret-url"):
            pytest.fail("connection should have failed")
    assert str(error.value) == "timeout"
    assert manager.connection_diagnostics["websocket"]["consecutive_failures"] == 2
    async with http._session.ws_connect("wss://secret-url"):
        http._event_socket_callback("bad-message")
        assert manager.connection_diagnostics["websocket"]["last_event_utc"] is None
        manager.aircons[0]._data_dict = {"attributes": {"Online": {"value": "0"}}}
        http._event_socket_callback(
            '{"said":"secret-id","attributeMap":{"Online":"1"},"timestamp":123}'
        )
        await http.stop_event_listener()
    status = manager.connection_diagnostics["websocket"]
    assert not status["open"]
    assert status["last_failure_reason"] == "timeout"
    assert status["reconnections"] == status["recoveries"] == 1
    assert status["failures"] == 2 and not status["consecutive_failures"]
    check_utc(status["last_recovery_utc"])
    check_utc(status["last_event_utc"])
    assert session.ws_connect.call_count == 3
    assert "secret-" not in json.dumps(manager.connection_diagnostics)


async def test_sdk_event_loop_retries_once_and_stops_cleanly(monkeypatch, caplog):
    """The real SDK can reconnect with its single listener and keepalive."""
    from whirlpool import eventsocket

    monkeypatch.setattr(eventsocket, "RECONNECT_SHORT_DELAY", 0)
    receiving = asyncio.Event()

    async def hold_open():
        receiving.set()
        await asyncio.Event().wait()

    failed, opened = AsyncMock(), AsyncMock()
    failed.__aenter__.side_effect = ClientConnectionError("secret-failure-url")
    socket = Mock(
        send_str=AsyncMock(), receive=hold_open, closed=False, close=AsyncMock()
    )
    opened.__aenter__.return_value = socket
    session = Mock()
    session.ws_connect.side_effect = [failed, opened]
    manager, http, auth = connection(session)
    await auth.do_auth()
    manager.aircons[0].fetch_data = AsyncMock(return_value=True)
    http._getWebsocketUrl = AsyncMock(return_value="wss://example.invalid")
    try:
        await http.start_event_listener()
        async with asyncio.timeout(2):
            await receiving.wait()
        status = manager.connection_diagnostics
        assert status["keepalive_running"]
        assert status["websocket"]["open"]
        assert status["websocket"]["recoveries"] == 1
        assert status["websocket"]["last_failure_reason"] == "network_error"
        assert not status["websocket"]["last_event_utc"]
        assert not status["authentication"]["renewal"]["successes"]
        assert "secret-failure-url" not in caplog.text
    finally:
        await http.stop_event_listener()
    assert session.ws_connect.call_count == 2
    assert not manager.connection_diagnostics["keepalive_running"]
    assert not manager.connection_diagnostics["websocket"]["open"]
    assert manager.connection_diagnostics["websocket"]["failures"] == 1
    assert http._keepalive_task is http._event_socket is None


def command_reply(body, status=200):
    response = AsyncMock()
    response.__aenter__.return_value = Mock(
        status=status, text=AsyncMock(return_value=body)
    )
    return response


@pytest.mark.parametrize("body", ['{"status":"00"}', "{}", "", "not-json", "[]"])
async def test_success_and_legacy_command_replies(body):
    session = Mock()
    session.post.return_value = command_reply(body)
    manager, _, _ = connection(session)
    assert await manager.aircons[0].set_temp(23)
    session.post.assert_called_once()


@pytest.mark.parametrize("reason", ["02", "-1", "secret-unrecognized", -1, None])
@pytest.mark.parametrize("refusal_step", [1, 2])
async def test_command_error_never_activates_ac(reason, refusal_step, caplog):
    """The real SDK 2.2.0 cannot advance to power after refusal or timeout."""
    from homeassistant.components.climate import HVACMode
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.whirlpool.ac import AirconState
    from custom_components.whirlpool.climate import AirConEntity

    session = Mock()
    failure = command_reply(json.dumps({"status": reason, "message": "secret-body"}))
    calls = [command_reply('{"status":"00"}')] if refusal_step == 2 else []
    session.post.side_effect = [*calls, failure]
    manager, _, _ = connection(session)
    ac = manager.aircons[0]
    ac._data_dict = {
        "attributes": {
            "Online": {"value": "1"},
            "Sys_OpSetPowerOn": {"value": "0"},
            "Cavity_OpSetMode": {"value": "1"},
        }
    }
    hass = SimpleNamespace(loop=asyncio.get_running_loop())
    state = AirconState(hass, ac)
    state._schedule_confirmation = Mock()
    state.start()
    try:
        with pytest.raises(HomeAssistantError) as error:
            await AirConEntity(state).async_set_temperature(
                hvac_mode=HVACMode.HEAT, temperature=23
            )
        assert error.value.translation_key == "request_failed"
        assert state.failed_commands == 1
        assert [c.kwargs["json"]["body"] for c in session.post.call_args_list] == [
            {"Cavity_OpSetMode": "3"},
            {"Sys_OpSetTargetTemp": "230"},
        ][:refusal_step]
        assert state._schedule_confirmation.call_count == refusal_step - 1
        failure.__aexit__.assert_awaited_once()
        assert "secret-" not in caplog.text + str(failure.__aexit__.await_args.args[1])
    finally:
        await state.close()


async def test_noncommand_posts_and_401_do_not_use_appliance_status():
    session = Mock()
    first = command_reply('{"status":"02"}', 401)
    session.post.side_effect = [first, command_reply('{"status":"00"}')]
    manager, http, auth = connection(session)
    assert await auth.do_auth()
    assert await manager.aircons[0].set_temp(23)
    assert auth.renewal.successes == 1
    assert session.post.call_count == 2
    session.post.side_effect = None
    other = command_reply('{"status":"-1"}')
    session.post.return_value = other
    for url, command in (
        ("https://example.invalid/api/v1/appliance/command", "setAttributes"),
        (http._backend_selector.appliance_command_url, "unrelated"),
    ):
        assert http._session.post(url, json={"header": {"command": command}}) is other
    other.__aenter__.assert_not_awaited()


async def test_other_appliances_keep_sdk_acknowledgement_handling():
    session = Mock()
    reply = command_reply('{"status":"02"}')
    session.post.return_value = reply
    _, http, _ = connection(session)
    request = http._session.post(
        http._backend_selector.appliance_command_url,
        json={"header": {"command": "setAttributes", "said": "other-device"}},
    )
    assert request is reply
    reply.__aenter__.assert_not_awaited()
