"""Network-free tests of the exact 2.2.0 AWS discovery and logging boundary."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientConnectionError
from whirlpool.awsiot.auth import COGNITO_URL, WHIRLPOOL_COGNITO_URL
from whirlpool.awsiot.things import Things
from whirlpool.backendselector import BackendSelector, Brand, Region

from custom_components.whirlpool.appliances_manager import (
    AppliancesManager,
    SharedAppliancesStatus,
)


def make_entry(
    *,
    region=Region.EU,
    previously_used=False,
    registered_ids=frozenset(),
    supported=True,
    snapshot=True,
    owned=True,
    status=401,
    final_url=WHIRLPOOL_COGNITO_URL,
    gate=None,
):
    """Use real AWS code and mock only network access and completed HTTP discovery."""
    requests = []
    released = []
    auth = SimpleNamespace(
        get_access_token=Mock(return_value="synthetic-access"),
        is_access_token_valid=Mock(return_value=True),
        do_auth=AsyncMock(return_value=False),
    )

    @asynccontextmanager
    async def get(url, **kwargs):
        assert url == WHIRLPOOL_COGNITO_URL
        requests.append(url)
        if gate:
            await gate.wait()
        if isinstance(status, Exception):
            raise status
        r = SimpleNamespace(
            status=status,
            url=final_url,
            json=AsyncMock(
                return_value={"identityId": "region:synthetic", "token": "test-only"}
            ),
        )
        try:
            yield r
        finally:
            released.append(url)

    session = SimpleNamespace(
        get=get, post=Mock(side_effect=AssertionError("unexpected POST"))
    )
    manager = AppliancesManager(
        BackendSelector(Brand.Whirlpool, region),
        auth,
        session,
        registered_ids=registered_ids,
        aws_previously_used=previously_used,
    )
    http = manager._http_appliances_manager
    http.connect = AsyncMock(return_value=True)
    http.owned_status = (
        SharedAppliancesStatus.AVAILABLE if owned else SharedAppliancesStatus.EMPTY
    )
    http.shared_status = SharedAppliancesStatus.EMPTY
    if supported:
        http._add_appliance(
            {
                "SAID": "AC_TEST",
                "DATA_MODEL_KEY": "test_airconditioner",
                "APPLIANCE_NAME": "AC",
                "CATEGORY_NAME": "AirConditioner",
            }
        )
        if snapshot:
            http.aircons[0]._data_dict = {"attributes": {"Online": {"value": "1"}}}
    aws = manager._aws_appliances_manager
    aws._mqtt.connect = AsyncMock(
        side_effect=AssertionError("no MQTT connection allowed")
    )
    return SimpleNamespace(
        manager=manager,
        aws=aws,
        http=http,
        auth=auth,
        session=session,
        requests=requests,
        released=released,
    )


def errors(caplog):
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.parametrize(
    "reason",
    ["previous_aws", "missing_device", "us", "no_snapshot", "no_supported", "no_owned"],
)
async def test_real_identity_denial_stays_visible(reason, caplog):
    case = make_entry(
        region=Region.US if reason == "us" else Region.EU,
        previously_used=reason == "previous_aws",
        registered_ids=frozenset({"AC_TEST", "other"})
        if reason == "missing_device"
        else frozenset(),
        snapshot=reason != "no_snapshot",
        supported=reason != "no_supported",
        owned=reason != "no_owned",
    )
    try:
        assert await case.manager.connect() == (reason != "no_supported")
        assert case.manager.discovery_diagnostics["aws_status"] == "identity_401"
        assert len(errors(caplog)) == 1
        assert "401" in errors(caplog)[0].getMessage()
        assert case.requests == case.released == [WHIRLPOOL_COGNITO_URL]
        assert case.aws._aws_auth._session is case.session
        assert "synthetic-access" not in caplog.text
        assert "AC_TEST" not in json.dumps(case.manager.discovery_diagnostics)
    finally:
        await case.manager.disconnect()


@pytest.mark.parametrize(
    "status", [403, 500, TimeoutError(), ClientConnectionError("offline")]
)
async def test_other_aws_failures_not_hidden(status, caplog):
    case = make_entry(status=status)
    try:
        assert await case.manager.connect()
        assert case.manager.discovery_diagnostics["aws_status"] == "failed"
        assert any(r.name.startswith("whirlpool.awsiot.") for r in errors(caplog))
        assert case.aws._aws_auth._session is case.session
        assert len(case.requests) == 1
    finally:
        await case.manager.disconnect()


async def test_same_http_status_different_url_stays_visible(caplog):
    case = make_entry(final_url="https://example.invalid/elsewhere")
    try:
        assert await case.manager.connect()
        assert case.manager.discovery_diagnostics["aws_status"] == "failed"
        assert any("401" in r.getMessage() for r in errors(caplog))
    finally:
        await case.manager.disconnect()


async def test_aws_credential_denial_after_good_identity(caplog):
    case = make_entry(status=200)

    @asynccontextmanager
    async def post(url, **kwargs):
        assert url == COGNITO_URL
        yield SimpleNamespace(status=401)

    case.session.post = post
    try:
        assert await case.manager.connect()
        assert case.manager.discovery_diagnostics["aws_status"] == "failed"
        assert any(
            "Failed to get AWS credentials: 401" in r.getMessage()
            for r in errors(caplog)
        )
        assert case.aws._aws_auth._session is case.session
    finally:
        await case.manager.disconnect()


async def test_successful_aws_devices_are_still_discovered(monkeypatch, caplog):
    case = make_entry(status=200)
    case.aws._mqtt.connect = AsyncMock(return_value=True)

    async def list_things(things):
        identity = await things._auth.get_cognito_identity_id()
        assert identity == "region:synthetic"
        return [{"thingName": "synthetic"}]

    async def add_thing(thing):
        case.aws._microwaves[thing["thingName"]] = SimpleNamespace(
            fetch_data=AsyncMock()
        )

    monkeypatch.setattr(Things, "list_things", list_things)
    case.aws._add_appliance = add_thing
    try:
        assert await case.manager.connect()
        assert case.manager.discovery_diagnostics["aws_status"] == "connected"
        assert case.manager.has_aws_devices
        assert len(case.manager.microwaves) == 1
        case.manager.microwaves[0].fetch_data.assert_awaited_once()
        assert not errors(caplog)
        assert case.aws._aws_auth._session is case.session
    finally:
        await case.manager.disconnect()


async def test_expired_primary_token_not_silenced(caplog):
    case = make_entry()
    case.auth.is_access_token_valid.return_value = False
    try:
        assert await case.manager.connect()
        case.auth.do_auth.assert_awaited_once()
        assert not case.requests
        assert case.manager.discovery_diagnostics["aws_status"] == "failed"
        assert any(
            "Failed to renew access token" in r.getMessage() for r in errors(caplog)
        )
    finally:
        await case.manager.disconnect()


async def test_cancellation_restores_sdk_session():
    gate = asyncio.Event()
    case = make_entry(gate=gate)
    task = asyncio.create_task(case.manager.connect())
    await asyncio.sleep(0)
    try:
        assert case.requests
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert case.aws._aws_auth._session is case.session
    finally:
        await case.manager.disconnect()


async def test_concurrent_entries_cannot_hide_each_others_errors(caplog):
    gate = asyncio.Event()
    first = make_entry(gate=gate)
    second = make_entry(gate=gate, previously_used=True)
    sdk_logger = logging.getLogger("whirlpool.awsiot.auth")
    original = (sdk_logger.level, sdk_logger.disabled, tuple(sdk_logger.filters))
    tasks = [asyncio.create_task(item.manager.connect()) for item in (first, second)]
    await asyncio.sleep(0)
    try:
        assert first.requests and second.requests
        assert (
            sdk_logger.level,
            sdk_logger.disabled,
            tuple(sdk_logger.filters),
        ) == original
        sdk_logger.error("Independent account denial")
        gate.set()
        assert await asyncio.gather(*tasks) == [True, True]
        assert (
            first.manager.discovery_diagnostics["aws_status"] == "optional_identity_401"
        )
        assert second.manager.discovery_diagnostics["aws_status"] == "identity_401"
        assert [r.getMessage() for r in errors(caplog)][
            0
        ] == "Independent account denial"
        assert len(errors(caplog)) == 2
        assert first.aws._aws_auth._session is first.session
        assert second.aws._aws_auth._session is second.session
    finally:
        gate.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(first.manager.disconnect(), second.manager.disconnect())


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"Online": {"value": "0"}}, "optional_identity_401"),
        ({"Online": {"value": "unknown"}}, "identity_401"),
        ({"error": {"code": 401}}, "identity_401"),
    ],
)
async def test_http_snapshot_required(data, expected, caplog):
    case = make_entry()
    case.http.aircons[0]._data_dict = {"attributes": data}
    try:
        assert await case.manager.connect()
        assert case.manager.discovery_diagnostics["aws_status"] == expected
        assert bool(errors(caplog)) == (expected == "identity_401")
    finally:
        await case.manager.disconnect()


async def test_http_discovery_rejection_never_reclassified(caplog):
    case = make_entry()
    case.http.connect = AsyncMock(return_value=False)
    try:
        assert not await case.manager.connect()
        assert not case.requests
        assert case.manager.discovery_diagnostics["aws_status"] == "not_attempted"
    finally:
        await case.manager.disconnect()
