"""Whirlpool 2.2.0 discovery and keepalive for a single config entry."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import Any

from aiohttp import ClientError, ClientResponse, ClientSession

from whirlpool.appliancesmanager import AppliancesManager as SdkAppliancesManager
from whirlpool.auth import AccountLockedError, Auth
from whirlpool.awsiot.auth import WHIRLPOOL_COGNITO_URL
from whirlpool.backendselector import BackendSelector, Region
from whirlpool.httpapi.aircon import Aircon
from whirlpool.httpapi.appliance import ATTR_ONLINE
from whirlpool.httpapi.appliancesmanager import KEEPALIVE_INTERVAL_SECONDS
from whirlpool.httpapi.appliancesmanager import (
    AppliancesManager as HttpAppliancesManager,
)

_LOGGER = logging.getLogger(__name__)
_REQUEST_TIMEOUT = 30


class _IdentityRejected(Exception):
    """The first Whirlpool Cognito identity lookup returned HTTP 401."""


class _IdentitySession:
    """Observe one SDK 2.2.0 identity GET without modifying HA's shared session.

    The SDK logs the same 401 in both Auth and AppliancesManager. Intercept
    this response before either handler, while letting aiohttp release it.
    AWS credentials, MQTT and all subsequent requests keep their SDK handling.
    """

    def __init__(self, session: ClientSession) -> None:
        self._session = session
        self._pending = True

    @asynccontextmanager
    async def get(self, url: str, **kwargs: Any) -> AsyncIterator[ClientResponse]:
        first_identity = self._pending and url == WHIRLPOOL_COGNITO_URL
        if first_identity:
            self._pending = False
        async with self._session.get(url, **kwargs) as response:
            if (
                first_identity
                and response.status == 401
                and str(response.url) == WHIRLPOOL_COGNITO_URL
            ):
                raise _IdentityRejected
            yield response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


class SharedAppliancesStatus(StrEnum):
    """Distinguish a valid empty inventory from a discovery failure."""

    NOT_REQUESTED = "not_requested"
    AVAILABLE = "available"
    EMPTY = "empty"
    ENDPOINT_UNAVAILABLE = "endpoint_unavailable"
    ERROR = "error"


def _parse_inventory(
    payload: Any, account_id: str, *, shared: bool
) -> list[dict[str, Any]]:
    """Validate a whole response before adding any devices to the SDK."""
    if shared:
        locations = payload["sharedAppliances"]
        if not isinstance(locations, list):
            raise ValueError
        keys = ("appliances",)
    else:
        account = payload[account_id]
        if not isinstance(account, dict):
            raise ValueError
        locations = list(account.values())
        keys = ("legacyAppliance", "tsAppliance")

    appliances: list[dict[str, Any]] = []
    for location in locations:
        if not isinstance(location, dict) or not any(k in location for k in keys):
            raise ValueError
        for key in keys:
            items = location.get(key, [])
            if not isinstance(items, list):
                raise TypeError
            for item in items:
                if not isinstance(item, dict):
                    raise TypeError
                for field in ("SAID", "DATA_MODEL_KEY"):
                    if not isinstance(item[field], str) or not item[field].strip():
                        raise ValueError
                for field in ("APPLIANCE_NAME", "CATEGORY_NAME"):
                    if item[field] is not None and not isinstance(item[field], str):
                        raise ValueError
                appliances.append(item)
    return appliances


class _HttpManager(HttpAppliancesManager):
    """Keep the upstream device factories, event socket and task lifecycle."""

    owned_status = SharedAppliancesStatus.NOT_REQUESTED
    shared_status = SharedAppliancesStatus.NOT_REQUESTED
    owned_count = 0
    shared_count = 0

    async def _inventory(
        self, account_id: str, *, shared: bool
    ) -> tuple[SharedAppliancesStatus, list[dict[str, Any]]]:
        source = "shared" if shared else "owned"
        headers = self._auth.create_headers()
        if shared:
            url = self._backend_selector.shared_appliances_url
            headers["WP-CLIENT-BRAND"] = self._backend_selector.brand.name
        else:
            url = self._backend_selector.get_owned_appliances_url(account_id)
        try:
            async with (
                asyncio.timeout(_REQUEST_TIMEOUT),
                self._session.get(url, headers=headers) as response,
            ):
                if shared and response.status == 404:
                    _LOGGER.debug("Shared appliance discovery is unavailable (404)")
                    return SharedAppliancesStatus.ENDPOINT_UNAVAILABLE, []
                if response.status != 200:
                    _LOGGER.warning(
                        "Whirlpool %s discovery returned HTTP %s",
                        source,
                        response.status,
                    )
                    return SharedAppliancesStatus.ERROR, []
                devices = _parse_inventory(
                    await response.json(), account_id, shared=shared
                )
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError) as err:
            # Response bodies, URLs and exception messages may contain identifiers.
            _LOGGER.warning(
                "Whirlpool %s discovery failed (%s)", source, type(err).__name__
            )
            return SharedAppliancesStatus.ERROR, []

        if devices:
            return SharedAppliancesStatus.AVAILABLE, devices
        return SharedAppliancesStatus.EMPTY, []

    async def _fetch_appliances(self) -> bool:
        self.owned_status = self.shared_status = SharedAppliancesStatus.NOT_REQUESTED
        self.owned_count = self.shared_count = 0
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                account_id = await self._auth.get_account_id()
        except ClientError, TimeoutError, ValueError, TypeError, KeyError:
            return False
        if not account_id:
            return False

        self.owned_status, owned = await self._inventory(account_id, shared=False)
        self.shared_status, shared = await self._inventory(account_id, shared=True)
        self.owned_count, self.shared_count = len(owned), len(shared)
        seen: set[str] = set()
        for item in (*owned, *shared):
            # Preserve the owner's metadata if the cloud lists a device twice.
            if item["SAID"] not in seen:
                self._add_appliance(item)
                seen.add(item["SAID"])
        # An empty shared list cannot rescue a failed owned request.
        return self.owned_status != SharedAppliancesStatus.ERROR or bool(shared)

    async def _fetch_all_data(self) -> None:
        """Isolate a slow or unreachable appliance from its siblings."""
        for device in self.all_appliances.values():
            try:
                async with asyncio.timeout(_REQUEST_TIMEOUT):
                    await device.fetch_data()
            except (
                ClientError,
                OSError,
                RuntimeError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as err:
                _LOGGER.warning(
                    "Whirlpool device refresh failed (%s)", type(err).__name__
                )

    async def _keepalive(self) -> None:
        """Refresh all devices sequentially using the SDK's single managed task."""
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL_SECONDS)
            try:
                await self._fetch_all_data()
            except AccountLockedError:
                # A locked account needs operator action. Stop background retries.
                _LOGGER.error("Whirlpool account locked, stopping periodic refresh")
                return

    async def stop_event_listener(self) -> None:
        """Allow cleanup when discovery failed before any tasks were started."""
        if self._event_socket is not None or self._keepalive_task is not None:
            await super().stop_event_listener()

    def _event_socket_callback(self, msg: str) -> None:
        """Discard malformed events without dropping the SDK listener."""
        try:
            event = json.loads(msg)
            device = self.all_appliances.get(event["said"])
            attributes = event["attributeMap"]
            if device is None or not attributes or not isinstance(attributes, dict):
                return
            values = {
                key: int(value) if isinstance(value, bool) else value
                for key, value in attributes.items()
                if isinstance(value, (str, int, float))
            }
            if values:
                device.update_attributes(values, event["timestamp"])
        except ValueError, KeyError, TypeError, AttributeError:
            _LOGGER.debug("Ignoring malformed Whirlpool event")


class AppliancesManager(SdkAppliancesManager):
    """Use a per-entry HTTP adapter alongside the upstream AWS IoT manager."""

    def __init__(
        self,
        backend_selector: BackendSelector,
        auth: Auth,
        session: ClientSession,
        *,
        registered_ids: frozenset[str] = frozenset(),
        aws_previously_used: bool = False,
    ) -> None:
        super().__init__(backend_selector, auth, session)
        self._registered_ids = registered_ids
        self._aws_previously_used = aws_previously_used
        self._aws_status = "not_attempted"
        # 2.2.0 constructs the HTTP manager without starting tasks until connect().
        self._http_appliances_manager = _HttpManager(
            backend_selector, auth, session, self._update_appliances
        )

    @property
    def aircons(self) -> list[Aircon]:
        """Only HTTP ACs implement the control methods in SDK 2.2.0."""
        return self._http_appliances_manager.aircons

    @property
    def shared_appliances_status(self) -> SharedAppliancesStatus:
        """Return the shared discovery result."""
        return self._http_appliances_manager.shared_status

    @property
    def owned_appliances_status(self) -> SharedAppliancesStatus:
        """Return the owned discovery result."""
        return self._http_appliances_manager.owned_status

    @property
    def discovery_diagnostics(self) -> dict[str, str | int]:
        """Report discovery outcomes without account or appliance identifiers."""
        return {
            "aws_status": self._aws_status,
            "owned_status": self.owned_appliances_status.value,
            "shared_status": self.shared_appliances_status.value,
            "owned_count": self._http_appliances_manager.owned_count,
            "shared_count": self._http_appliances_manager.shared_count,
        }

    @property
    def has_aws_devices(self) -> bool:
        """A successful AWS inventory is evidence that AWS may be required later."""
        return self._aws_status == "connected" and bool(
            self._aws_appliances_manager.all_appliances
        )

    def _identity_is_optional(self) -> bool:
        """Classify only the known EU case with a working HTTP account."""
        http = self._http_appliances_manager
        if (
            http._backend_selector.region != Region.EU
            or self._aws_previously_used
            or self.owned_appliances_status != SharedAppliancesStatus.AVAILABLE
            or not http._auth.is_access_token_valid()
            or not http._auth.get_access_token()
        ):
            return False
        supported = [
            *http.aircons,
            *http.washers,
            *http.dryers,
            *http.ovens,
            *http.refrigerators,
        ]
        if not self._registered_ids.issubset({device.said for device in supported}):
            return False
        for device in supported:
            snapshot = device.get_raw_data()
            attrs = snapshot.get("attributes") if isinstance(snapshot, dict) else None
            online = attrs.get(ATTR_ONLINE) if isinstance(attrs, dict) else None
            # A cloud snapshot can be valid even when it reports a device offline.
            if isinstance(online, dict) and str(online.get("value")) in ("0", "1"):
                return True
        return False

    async def _connect_aws(self) -> None:
        """Always try discovery. Limit handling to this config entry and setup."""
        aws = self._aws_appliances_manager
        auth = aws._aws_auth
        original = auth._session
        auth._session = _IdentitySession(original)
        try:
            self._aws_status = "connected" if await aws.connect() else "failed"
        except _IdentityRejected:
            if self._identity_is_optional():
                self._aws_status = "optional_identity_401"
                _LOGGER.debug(
                    "Optional AWS IoT identity lookup returned HTTP 401 for a working EU Whirlpool account"
                )
            else:
                self._aws_status = "identity_401"
                _LOGGER.error(
                    "Whirlpool AWS IoT authentication failed at Cognito identity lookup (HTTP 401). "
                    "AWS devices may be unavailable"
                )
        finally:
            auth._session = original

    async def connect(self) -> bool:
        """Keep working HTTP devices available when AWS discovery fails."""
        self._aws_status = "not_attempted"
        if not await self._http_appliances_manager.connect():
            return False
        await self._connect_aws()
        if self._aws_status == "identity_401" or self.shared_appliances_status in (
            SharedAppliancesStatus.ENDPOINT_UNAVAILABLE,
            SharedAppliancesStatus.ERROR,
        ):
            return bool(
                self.aircons
                or self.washers
                or self.dryers
                or self.ovens
                or self.refrigerators
                or self.microwaves
            )
        return True
