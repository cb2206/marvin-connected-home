"""Real-time state via Azure SignalR Service.

Implements just enough of the SignalR JSON hub protocol to subscribe -- a
handshake, ping handling and invocation dispatch. That is a few dozen lines and
avoids taking a heavyweight SignalR dependency into every consumer, which
matters for a library destined for Home Assistant.

Connection sequence:

1. ``POST /v1.1/messages/negotiate`` on the Marvin API, which returns the Azure
   SignalR endpoint and a *separate* access token.
2. ``POST {url}/negotiate`` against that endpoint, using the new token, for a
   connection token.
3. WebSocket to ``{url}&id={connectionToken}``, then the protocol handshake.

Verified to deliver sub-second updates, including for changes originating
outside the cloud entirely (a dry-contact close produced live progressive
position updates and the final lock confirmation).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType

from .auth import TokenProvider
from .const import API_BASE, NEGOTIATE_TIMEOUT
from .exceptions import MarvinAPIError, MarvinAuthError, MarvinConnectionError
from .models import Asset, House

_LOGGER = logging.getLogger(__name__)

RECORD_SEPARATOR = "\x1e"
"""SignalR frames are separator-delimited, not one-per-message."""

FAILURES_BEFORE_WARNING = 10
"""Individual connection failures are normal (Wi-Fi blips, cloud restarts) and
logged at debug. This many *consecutive* failures suggests something structural
-- a protocol change on Marvin's side, a broken network path -- and is worth one
visible warning, after which the loop keeps retrying quietly."""

_HANDSHAKE = json.dumps({"protocol": "json", "version": 1}) + RECORD_SEPARATOR
_PING = json.dumps({"type": 6}) + RECORD_SEPARATOR

AssetCallback = Callable[[Asset], Awaitable[None] | None]
HouseCallback = Callable[[House], Awaitable[None] | None]
RawCallback = Callable[[str, list[Any]], Awaitable[None] | None]


class MarvinRealtime:
    """Maintains a SignalR subscription and dispatches asset updates."""

    def __init__(
        self,
        session: ClientSession,
        token_provider: TokenProvider,
        *,
        base_url: str = API_BASE,
        reconnect_base_delay: float = 2.0,
        reconnect_max_delay: float = 300.0,
    ) -> None:
        self._session = session
        self._tokens = token_provider
        self._base = base_url.rstrip("/")
        self._reconnect_base = reconnect_base_delay
        self._reconnect_max = reconnect_max_delay
        self._asset_callbacks: list[AssetCallback] = []
        self._house_callbacks: list[HouseCallback] = []
        self._raw_callbacks: list[RawCallback] = []
        self._task: asyncio.Task[None] | None = None
        self._closing = False

    # -- subscription ---------------------------------------------------

    def on_asset_update(self, callback: AssetCallback) -> Callable[[], None]:
        """Register a callback for ``AssetUpdated``. Returns an unsubscribe."""
        self._asset_callbacks.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._asset_callbacks.remove(callback)

        return _remove

    def on_house_update(self, callback: HouseCallback) -> Callable[[], None]:
        """Register a callback for ``PreferencesUpdated``. Returns an unsubscribe.

        The hub pushes the whole house document whenever a preference changes,
        so auto-venting and its limits stay live rather than waiting for the
        next poll. Note the payload carries ``assets: null`` and ``state:
        null`` -- it is house-level only, so consumers must merge it over
        cached state rather than replacing the house wholesale.
        """
        self._house_callbacks.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._house_callbacks.remove(callback)

        return _remove

    def on_raw_message(self, callback: RawCallback) -> Callable[[], None]:
        """Register a callback for every hub invocation, by target name.

        Useful for targets this library does not model yet, such as
        ``GroupStateUpdated`` and ``GroupListChanged``.
        """
        self._raw_callbacks.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._raw_callbacks.remove(callback)

        return _remove

    # -- lifecycle ------------------------------------------------------

    async def async_start(self) -> None:
        if self._task and not self._task.done():
            return
        self._closing = False
        self._task = asyncio.create_task(self._run_forever())

    async def async_stop(self) -> None:
        self._closing = True
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def _stop_requested(self) -> bool:
        """Read the stop flag.

        Deliberately a method rather than a bare attribute read: ``async_stop``
        can flip the flag while ``_connect_once`` is awaiting, so a type checker
        must not narrow it to a constant after the first check.
        """
        return self._closing

    async def _run_forever(self) -> None:
        delay = self._reconnect_base
        failures = 0
        while not self._stop_requested():
            try:
                await self._connect_once()
                delay = self._reconnect_base
                failures = 0
            except asyncio.CancelledError:
                raise
            except MarvinAuthError as err:
                # Retrying cannot mint a valid token. Stop and leave recovery to
                # the consumer: its own auth path (polling, commands) will hit
                # the same wall, trigger re-authentication, and restart us.
                _LOGGER.warning("Realtime stopped: authentication failed (%s)", err)
                return
            except Exception as err:  # must never kill the reconnect loop
                failures += 1
                if failures == FAILURES_BEFORE_WARNING:
                    _LOGGER.warning(
                        "Realtime connection has failed %d times in a row (last: %s); "
                        "still retrying, but state updates are falling back to polling",
                        failures,
                        err,
                    )
                else:
                    _LOGGER.debug("Realtime connection ended (%s); retrying in %.0fs", err, delay)
            if self._stop_requested():
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._reconnect_max)

    # -- connection -----------------------------------------------------

    async def _negotiate(self) -> tuple[str, str]:
        """Return the SignalR ``(url, access_token)`` from the Marvin API."""
        token = await self._tokens.async_get_access_token()
        url = f"{self._base}/v1.1/messages/negotiate?negotiateVersion=1"
        try:
            async with self._session.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=ClientTimeout(total=NEGOTIATE_TIMEOUT),
            ) as response:
                if response.status != 200:
                    raise MarvinAPIError(
                        f"SignalR negotiate failed with {response.status}", status=response.status
                    )
                body = await response.json(content_type=None)
        except (TimeoutError, ClientError) as err:
            raise MarvinConnectionError(f"SignalR negotiate failed: {err}") from err

        hub_url = body.get("url")
        hub_token = body.get("accessToken")
        if not hub_url or not hub_token:
            raise MarvinAPIError("SignalR negotiate response missing url or accessToken")
        return hub_url, hub_token

    async def _connection_token(self, hub_url: str, hub_token: str) -> str:
        parsed = urlparse(hub_url)
        negotiate_url = urlunparse(parsed._replace(path=parsed.path.rstrip("/") + "/negotiate"))
        joiner = "&" if parsed.query else "?"
        negotiate_url = f"{negotiate_url}{joiner}negotiateVersion=1"
        try:
            async with self._session.post(
                negotiate_url,
                headers={"Authorization": f"Bearer {hub_token}"},
                timeout=ClientTimeout(total=NEGOTIATE_TIMEOUT),
            ) as response:
                if response.status != 200:
                    raise MarvinAPIError(
                        f"Hub negotiate failed with {response.status}", status=response.status
                    )
                body = await response.json(content_type=None)
        except (TimeoutError, ClientError) as err:
            raise MarvinConnectionError(f"Hub negotiate failed: {err}") from err

        token = body.get("connectionToken") or body.get("connectionId")
        if not token:
            raise MarvinAPIError("Hub negotiate response missing connectionToken")
        return str(token)

    async def _connect_once(self) -> None:
        hub_url, hub_token = await self._negotiate()
        connection_token = await self._connection_token(hub_url, hub_token)

        parsed = urlparse(hub_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        query = f"{parsed.query}&" if parsed.query else ""
        ws_url = urlunparse(
            parsed._replace(
                scheme=scheme, query=query + urlencode({"id": connection_token})
            )
        )

        async with self._session.ws_connect(
            ws_url, headers={"Authorization": f"Bearer {hub_token}"}, heartbeat=30
        ) as ws:
            await ws.send_str(_HANDSHAKE)
            _LOGGER.debug("SignalR connected")

            async for message in ws:
                if message.type is WSMsgType.TEXT:
                    for frame in message.data.split(RECORD_SEPARATOR):
                        if frame:
                            await self._handle_frame(frame, ws)
                elif message.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                    break

    async def _handle_frame(self, frame: str, ws: Any) -> None:
        try:
            payload = json.loads(frame)
        except ValueError:
            _LOGGER.debug("Ignoring non-JSON frame")
            return
        if not isinstance(payload, dict):
            return

        kind = payload.get("type")
        if kind == 6:  # ping
            await ws.send_str(_PING)
            return
        if kind == 7:  # close
            _LOGGER.debug("Server closed the hub connection: %s", payload.get("error"))
            return
        if kind != 1:  # only invocations carry state
            return

        target = payload.get("target") or ""
        arguments = payload.get("arguments") or []

        for raw_callback in list(self._raw_callbacks):
            await _maybe_await(raw_callback(target, arguments))

        if target == "AssetUpdated":
            for asset in _parse_assets(arguments):
                for callback in list(self._asset_callbacks):
                    await _maybe_await(callback(asset))
        elif target == "PreferencesUpdated":
            for house in _parse_houses(arguments):
                for house_callback in list(self._house_callbacks):
                    await _maybe_await(house_callback(house))


def _records(arguments: list[Any]) -> Iterator[dict[str, Any]]:
    """Yield the record dicts inside a hub invocation's arguments.

    Each argument is a JSON *string* rather than an object, so it needs
    decoding a second time before the usual ``{"data": [...]}`` envelope. Every
    target observed so far shares this shape.
    """
    for argument in arguments:
        data = argument
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                continue
        if not isinstance(data, dict):
            continue
        records = data.get("data", data)
        if isinstance(records, dict):
            records = [records]
        for record in records or []:
            if isinstance(record, dict) and record.get("id"):
                yield record


def _parse_assets(arguments: list[Any]) -> list[Asset]:
    """Extract assets from an ``AssetUpdated`` payload."""
    return [Asset.parse(record) for record in _records(arguments)]


def _parse_houses(arguments: list[Any]) -> list[House]:
    """Extract houses from a ``PreferencesUpdated`` payload.

    ``assets`` is null in this payload, and passing it through to
    ``House.parse`` would produce a house with an empty asset list -- which a
    caller that replaced rather than merged would read as "all the windows
    disappeared". The empty list is passed explicitly to make that shape
    obvious at the call site.
    """
    return [House.parse(record, assets=[]) for record in _records(arguments)]


async def _maybe_await(result: Any) -> None:
    if asyncio.iscoroutine(result):
        await result

