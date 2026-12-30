"""Entry setup and reauthentication, including legacy config and failures."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from whirlpool.auth import AccountLockedError
from whirlpool.backendselector import Brand, Region

from custom_components import whirlpool
from custom_components.whirlpool import config_flow


@pytest.fixture
def setup_env(monkeypatch):
    auth = SimpleNamespace(
        do_auth=AsyncMock(),
        is_access_token_valid=Mock(return_value=True),
        get_access_token=Mock(return_value="test-access"),
    )
    manager = SimpleNamespace(
        connect=AsyncMock(return_value=True),
        disconnect=AsyncMock(),
        has_aws_devices=False,
        aircons=[],
        washers=[],
        dryers=[],
        microwaves=[],
        refrigerators=[],
        ovens=[],
        unsupported_appliances=[],
    )
    auth_factory = Mock(return_value=auth)
    manager_factory = Mock(return_value=manager)
    for module in (whirlpool, config_flow):
        monkeypatch.setattr(module, "Auth", auth_factory)
        monkeypatch.setattr(module, "AppliancesManager", manager_factory)
        monkeypatch.setattr(
            module, "async_get_clientsession", Mock(return_value=object())
        )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_forward_entry_setups=AsyncMock(),
            async_unload_platforms_or_raise=AsyncMock(),
        )
    )
    monkeypatch.setattr(whirlpool.dr, "async_get", Mock(return_value=object()))
    monkeypatch.setattr(
        whirlpool.dr, "async_entries_for_config_entry", Mock(return_value=[])
    )
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={"username": "test@example.invalid", "password": "testing"},
    )
    return SimpleNamespace(
        auth=auth,
        auth_factory=auth_factory,
        manager=manager,
        manager_factory=manager_factory,
        hass=hass,
        entry=entry,
    )


async def test_legacy_defaults_and_no_configuration_changes(setup_env):
    env = setup_env
    original = dict(env.entry.data)
    await whirlpool.async_setup_entry(env.hass, env.entry)
    env.auth.do_auth.assert_awaited_once_with(store=False)
    selector = env.auth_factory.call_args.args[0]
    assert selector.region == Region.EU
    assert selector.brand == Brand.Whirlpool
    assert env.entry.data == original
    assert len(whirlpool.PLATFORMS) == 8
    await whirlpool.async_unload_entry(env.hass, env.entry)
    env.manager.disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    ("exc", "result"),
    [
        (TimeoutError(), ConfigEntryNotReady),
        (AccountLockedError(), ConfigEntryAuthFailed),
    ],
)
async def test_auth_failure_does_not_start_sdk(setup_env, exc, result):
    env = setup_env
    env.auth.do_auth.side_effect = exc
    with pytest.raises(result):
        await whirlpool.async_setup_entry(env.hass, env.entry)
    env.manager_factory.assert_not_called()


async def test_invalid_token_triggers_reauth(setup_env):
    env = setup_env
    env.auth.is_access_token_valid.return_value = False
    with pytest.raises(ConfigEntryAuthFailed):
        await whirlpool.async_setup_entry(env.hass, env.entry)
    env.manager_factory.assert_not_called()


async def test_startup_error_closes_sdk_before_retry(setup_env):
    env = setup_env
    env.manager.connect.return_value = False
    with pytest.raises(ConfigEntryNotReady):
        await whirlpool.async_setup_entry(env.hass, env.entry)
    env.manager.disconnect.assert_awaited_once()
    env.hass.config_entries.async_forward_entry_setups.assert_not_awaited()


async def test_platform_failure_closes_sdk(setup_env):
    env = setup_env
    env.hass.config_entries.async_forward_entry_setups.side_effect = RuntimeError()
    with pytest.raises(RuntimeError):
        await whirlpool.async_setup_entry(env.hass, env.entry)
    env.manager.disconnect.assert_awaited_once()


async def test_unload_failure_preserves_working_connection(setup_env):
    env = setup_env
    await whirlpool.async_setup_entry(env.hass, env.entry)
    env.hass.config_entries.async_unload_platforms_or_raise.side_effect = RuntimeError()
    with pytest.raises(RuntimeError):
        await whirlpool.async_unload_entry(env.hass, env.entry)
    env.manager.disconnect.assert_not_awaited()


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (True, "no_appliances"),
        (False, "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
        (AccountLockedError(), "account_locked"),
    ],
)
async def test_user_flow_always_disconnects(setup_env, result, expected):
    env = setup_env
    if isinstance(result, Exception):
        env.manager.connect.side_effect = result
    else:
        env.manager.connect.return_value = result
    assert await config_flow.authenticate(env.hass, env.entry.data, True) == expected
    env.manager.disconnect.assert_awaited_once()


async def test_reauth_without_extra_session(setup_env):
    env = setup_env
    assert await config_flow.authenticate(env.hass, env.entry.data, False) is None
    env.manager_factory.assert_not_called()


async def test_aws_inventory_evidence_persists_without_identifiers(setup_env):
    env = setup_env
    original = dict(env.entry.data)

    def remember(entry, *, data):
        entry.data = data

    env.hass.config_entries.async_update_entry = Mock(side_effect=remember)
    env.manager.has_aws_devices = True
    whirlpool.dr.async_entries_for_config_entry.return_value = [
        SimpleNamespace(identifiers={("whirlpool", "device-1"), ("other", "unrelated")})
    ]
    await whirlpool.async_setup_entry(env.hass, env.entry)
    assert env.manager_factory.call_args.kwargs == {
        "registered_ids": frozenset({"device-1"}),
        "aws_previously_used": False,
    }
    assert env.entry.data == {**original, "aws_devices_seen": True}
    await whirlpool.async_unload_entry(env.hass, env.entry)
    env.manager.has_aws_devices = False
    await whirlpool.async_setup_entry(env.hass, env.entry)
    assert env.manager_factory.call_args.kwargs["aws_previously_used"] is True
    env.hass.config_entries.async_update_entry.assert_called_once()
    assert env.entry.data == {**original, "aws_devices_seen": True}
    await whirlpool.async_unload_entry(env.hass, env.entry)


async def test_empty_primary_access_token_rejected_even_with_future_expiry(setup_env):
    env = setup_env
    env.auth.get_access_token.return_value = ""
    with pytest.raises(ConfigEntryAuthFailed):
        await whirlpool.async_setup_entry(env.hass, env.entry)
    assert (
        await config_flow.authenticate(env.hass, env.entry.data, True) == "invalid_auth"
    )
    env.manager_factory.assert_not_called()
