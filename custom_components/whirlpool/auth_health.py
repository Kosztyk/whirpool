"""Per-entry connection telemetry and HTTP command replies for SDK 2.2.0."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from socket import gaierror
from typing import Any, override

from aiohttp import (
    ClientConnectionError,
    ClientError,
    ClientResponse,
    ClientSession,
    ClientWebSocketResponse,
)

from whirlpool.auth import AccountLockedError, Auth
from whirlpool.backendselector import BackendSelector, Brand, Region

_COMMAND_URLS = frozenset(
    BackendSelector(Brand.Whirlpool, region).appliance_command_url for region in Region
)


@asynccontextmanager
async def _check_command(request: Any) -> AsyncIterator[ClientResponse]:
    """Apply the SDK 4.0.2 acknowledgement rule before 2.2.0 accepts HTTP 200."""
    async with request as response:
        if response.status == 200:
            # aiohttp caches this body. The SDK still reads it for accepted replies.
            try:
                reply = json.loads(await response.text())
            except json.JSONDecodeError:
                reply = None
            if (
                isinstance(reply, dict)
                and "status" in reply
                and reply["status"] != "00"
            ):
                # Raising stops the SDK loop without replaying a potentially applied
                # command. Do not expose the body, even for an unfamiliar status.
                reason = {"02": "refused", "-1": "timed out"}.get(
                    str(reply["status"]), "returned an unknown status"
                )
                raise ClientError(f"Whirlpool command {reason}")
        yield response


def failure_reason(error: Exception) -> str:
    """Only export known categories. Exception messages may contain URLs or IDs."""
    if isinstance(error, AccountLockedError):
        return "account_locked"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, (ClientError, OSError)):
        return "network_error"
    return "invalid_response"


@dataclass(slots=True)
class Health:
    """Keep the last outage visible even after recovery, without an event log."""

    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    recoveries: int = 0
    last_success_utc: str | None = None
    last_failure_utc: str | None = None
    last_failure_reason: str | None = None
    last_recovery_utc: str | None = None

    def success(self) -> None:
        self.successes += 1
        self.last_success_utc = datetime.now(UTC).isoformat()
        if self.consecutive_failures:
            self.consecutive_failures = 0
            self.recoveries += 1
            self.last_recovery_utc = self.last_success_utc

    def failure(self, reason: str) -> None:
        self.failures += 1
        self.consecutive_failures += 1
        self.last_failure_reason = reason
        self.last_failure_utc = datetime.now(UTC).isoformat()


class TrackedAuth(Auth):
    """Distinguish sign-in from SDK-initiated renewals for this config entry."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.login = Health()
        self.renewal = Health()

    @override
    async def do_auth(self, store: bool = False) -> bool:
        health = self.renewal if self.login.successes else self.login
        try:
            accepted = await super().do_auth(store=store)
        except (
            AccountLockedError,
            ClientError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
        ) as err:
            health.failure(failure_reason(err))
            raise
        if not accepted:
            health.failure("rejected")
        elif not self.is_access_token_valid() or not self.get_access_token():
            health.failure("invalid_response")
        else:
            health.success()
        return accepted

    @property
    def diagnostics(self) -> dict[str, Any]:
        return {
            "signed_in": bool(self.is_access_token_valid() and self.get_access_token()),
            "login": asdict(self.login),
            "renewal": asdict(self.renewal),
        }


class ObservedSession:
    """Observe transport sessions while the SDK owns reconnects and backoff."""

    def __init__(
        self, session: ClientSession, is_aircon: Callable[[str], bool]
    ) -> None:
        self._session = session
        self._is_aircon = is_aircon
        self.transport = Health()
        self.last_event_utc: str | None = None
        self._socket: ClientWebSocketResponse | None = None
        self.stopping = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    def post(self, url: str, **kwargs: Any) -> Any:
        """Check AC writes only. Other POSTs retain their original semantics."""
        request = self._session.post(url, **kwargs)
        if url in _COMMAND_URLS:
            match kwargs.get("json"):
                case {
                    "header": {"command": "setAttributes", "said": str() as said}
                } if self._is_aircon(said):
                    return _check_command(request)
        return request

    @asynccontextmanager
    async def ws_connect(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[ClientWebSocketResponse]:
        self.stopping = False
        try:
            async with self._session.ws_connect(*args, **kwargs) as socket:
                self._socket = socket
                self.transport.success()
                yield socket
            if not self.stopping:
                self.transport.failure("closed")
        except (ClientError, TimeoutError, gaierror) as err:
            reason = failure_reason(err)
            if not self.stopping:
                self.transport.failure(reason)
            # The SDK logs the exception text verbatim before retrying.
            raise ClientConnectionError(reason) from None
        finally:
            self._socket = None

    @property
    def diagnostics(self) -> dict[str, Any]:
        return {
            **asdict(self.transport),
            "open": self._socket is not None and not self._socket.closed,
            "reconnections": max(self.transport.successes - 1, 0),
            "last_event_utc": self.last_event_utc,
        }
