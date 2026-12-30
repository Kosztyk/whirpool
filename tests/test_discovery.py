"""Offline regression tests for the Whirlpool 2.2.0 discovery adapter."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientConnectionError
from whirlpool.backendselector import BackendSelector, Brand, Region
from whirlpool.httpapi.aircon import Aircon

from custom_components.whirlpool import appliances_manager as adapter


def device(said="unit", name="Living"):
    return {
        "SAID": said,
        "APPLIANCE_NAME": name,
        "DATA_MODEL_KEY": "DDM_AIRCONDITIONER_AIRCONNECT_EMEA_V1",
        "CATEGORY_NAME": "AirConditioner",
    }


def owned(*items):
    return {
        "account": {"location": {"legacyAppliance": list(items), "tsAppliance": []}}
    }


def shared(*items):
    return {"sharedAppliances": [{"appliances": list(items)}]}


def response(payload):
    result = AsyncMock()
    result.__aenter__.return_value = result
    if isinstance(payload, Exception):
        result.__aenter__.side_effect = payload
    result.status = payload if isinstance(payload, int) else 200
    result.json.return_value = payload
    return result


def manager(owned_reply, shared_reply):
    backend = BackendSelector(Brand.Whirlpool, Region.EU)
    auth = SimpleNamespace(
        get_account_id=AsyncMock(return_value="account"),
        create_headers=lambda: {"Authorization": "account-secret"},
    )
    session = Mock()
    session.get.side_effect = [response(owned_reply), response(shared_reply)]
    mgr = adapter.AppliancesManager(backend, auth, session)
    # Use the actual 2.2.0 discovery and appliance factories without opening sockets.
    mgr._http_appliances_manager.start_event_listener = AsyncMock()
    mgr._aws_appliances_manager.connect = AsyncMock(return_value=False)
    return mgr


class TestDiscovery(unittest.IsolatedAsyncioTestCase):
    async def test_v3_lists_shared_and_duplicate_ids(self):
        payload = owned(device())
        payload["account"]["location"]["tsAppliance"] = [device("b")]
        mgr = manager(payload, shared(device("c"), device("unit", "Guest")))
        self.assertTrue(await mgr.connect())
        self.assertEqual([a.said for a in mgr.aircons], ["unit", "b", "c"])
        self.assertEqual(mgr.aircons[0].name, "Living")
        self.assertIsInstance(mgr.aircons[0], Aircon)
        self.assertEqual(
            mgr.discovery_diagnostics,
            {
                "aws_status": "failed",
                "owned_status": "available",
                "shared_status": "available",
                "owned_count": 2,
                "shared_count": 2,
            },
        )
        headers = mgr._http_appliances_manager._session.get.call_args.kwargs["headers"]
        self.assertEqual(headers["WP-CLIENT-BRAND"], "Whirlpool")

    async def test_no_account_stops_discovery(self):
        mgr = manager(owned(device()), shared())
        http = mgr._http_appliances_manager
        http._auth.get_account_id.return_value = None
        self.assertFalse(await mgr.connect())
        self.assertEqual(mgr.shared_appliances_status, "not_requested")
        http._session.get.assert_not_called()

    async def test_shared_404_is_optional_for_owned_appliances(self):
        mgr = manager(owned(device()), 404)
        self.assertTrue(await mgr.connect())
        self.assertEqual(mgr.shared_appliances_status, "endpoint_unavailable")
        self.assertEqual(len(mgr.aircons), 1)

    async def test_shared_404_with_no_devices_must_retry(self):
        mgr = manager(owned(), 404)
        self.assertFalse(await mgr.connect())
        with self.assertNoLogs("whirlpool.httpapi.appliancesmanager"):
            await mgr.disconnect()

    async def test_aws_appliance_during_optional_outage(self):
        mgr = manager(owned(), 404)
        mgr._aws_appliances_manager._microwaves["microwave"] = object()
        mgr._aws_appliances_manager._aircons["stub"] = object()
        self.assertTrue(await mgr.connect())
        self.assertEqual(mgr.aircons, [])

    async def test_valid_empty_inventory_is_distinct_from_failure(self):
        mgr = manager(owned(), shared())
        self.assertTrue(await mgr.connect())
        self.assertEqual(mgr.owned_appliances_status, "empty")
        self.assertEqual(mgr.shared_appliances_status, "empty")

    async def test_empty_shared_list_cannot_hide_owned_failure(self):
        for failure in (500, TimeoutError(), {}, {"account": {"location": {}}}):
            with self.subTest(failure=failure), self.assertLogs(adapter._LOGGER):
                mgr = manager(failure, shared())
                self.assertFalse(await mgr.connect())
                self.assertEqual(mgr.owned_appliances_status, "error")

    async def test_real_shared_device_can_survive_owned_failure(self):
        mgr = manager(503, shared(device("guest")))
        with self.assertLogs(adapter._LOGGER):
            self.assertTrue(await mgr.connect())
        self.assertEqual([a.said for a in mgr.aircons], ["guest"])

    async def test_optional_failures_are_atomic_and_sanitized(self):
        for failure in (
            TimeoutError("account-secret"),
            ClientConnectionError("account-secret"),
            503,
            {"sharedAppliances": {}},
            shared(device("partial"), {"SAID": "account-secret"}),
            shared(device("partial"), device([])),
            shared(device("partial"), device() | {"DATA_MODEL_KEY": None}),
        ):
            mgr = manager(owned(device()), failure)
            with self.subTest(failure=failure), self.assertLogs(adapter._LOGGER) as log:
                self.assertTrue(await mgr.connect())
                self.assertEqual(mgr.shared_appliances_status, "error")
                self.assertEqual([a.said for a in mgr.aircons], ["unit"])
                self.assertNotIn("account-secret", str(log.output))
                self.assertNotIn("account-secret", str(mgr.discovery_diagnostics))

    async def test_event_dispatch_ignores_invalid_envelopes(self):
        mgr = manager(owned(device()), shared())
        await mgr.connect()
        http = mgr._http_appliances_manager
        callback = Mock()
        ac = mgr.aircons[0]
        ac._data_dict = {"attributes": {"Online": {"value": "0"}}}
        ac.register_attr_callback(callback)
        for message in (
            "{",
            "[]",
            "{}",
            '{"said":"unit","attributeMap":null}',
            '{"said":"unit","attributeMap":{"Online":null},"timestamp":9}',
        ):
            http._event_socket_callback(message)
        callback.assert_not_called()
        http._event_socket_callback(
            json.dumps(
                {"said": "unit", "attributeMap": {"Online": "1"}, "timestamp": 10}
            )
        )
        callback.assert_called_once_with()
        self.assertTrue(ac.get_online())

    async def test_sdk_lifecycle_cancels_the_only_keepalive(self):
        mgr = manager(owned(device()), shared())
        http = mgr._http_appliances_manager
        del http.start_event_listener
        data = response({})
        data.text.return_value = json.dumps({"attributes": {"Online": {"value": "1"}}})
        http._session.get.side_effect = [
            response(owned(device())),
            response(shared()),
            data,
        ]
        http._getWebsocketUrl = AsyncMock(return_value="wss://example.invalid")
        socket = Mock(stop=AsyncMock())
        with patch(
            "whirlpool.httpapi.appliancesmanager.EventSocket", return_value=socket
        ):
            try:
                self.assertTrue(await mgr.connect())
                socket.start.assert_called_once()
                self.assertTrue(mgr.aircons[0].get_online())
                task = http._keepalive_task
                self.assertIsNotNone(task)
                self.assertFalse(task.done())
            finally:
                await mgr.disconnect()
        self.assertIsNone(http._keepalive_task)
        self.assertTrue(task.cancelled())
        socket.stop.assert_awaited_once()

    async def test_keepalive_is_sequential_and_cancellable_after_timeout(self):
        mgr = manager(owned(device(), device("b")), shared())
        await mgr.connect()
        first, second = mgr.aircons
        first.fetch_data = AsyncMock(side_effect=TimeoutError("account-secret"))

        async def verify_order():
            first.fetch_data.assert_awaited_once()
            return True

        second.fetch_data = AsyncMock(side_effect=verify_order)
        sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
        with (
            patch.object(
                adapter,
                "asyncio",
                SimpleNamespace(sleep=sleep, timeout=asyncio.timeout),
            ),
            self.assertLogs(adapter._LOGGER) as log,
            self.assertRaises(asyncio.CancelledError),
        ):
            await mgr._http_appliances_manager._keepalive()
        self.assertEqual(sleep.await_args_list[0].args, (300,))
        self.assertNotIn("account-secret", str(log.output))
        second.fetch_data.assert_awaited_once()

    async def test_account_lock_stops_background_retries(self):
        mgr = manager(owned(device()), shared())
        await mgr.connect()
        mgr.aircons[0].fetch_data = AsyncMock(side_effect=adapter.AccountLockedError())
        sleep = AsyncMock(side_effect=[None, AssertionError("unexpected retry")])
        with (
            patch.object(
                adapter,
                "asyncio",
                SimpleNamespace(sleep=sleep, timeout=asyncio.timeout),
            ),
            self.assertLogs(adapter._LOGGER, "ERROR"),
        ):
            await mgr._http_appliances_manager._keepalive()
        sleep.assert_awaited_once_with(300)
        mgr.aircons[0].fetch_data.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
