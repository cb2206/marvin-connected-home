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
import random
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, TypeVar
from urllib.parse import urlencode, urlparse, urlunparse

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    ClientWebSocketResponse,
    WSMsgType,
    WSServerHandshakeError,
)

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

MIN_STABLE_SECONDS = 30.0
"""A connection that lived shorter than this before the server dropped it is
counted as a failure, so the backoff still grows. Without this a hub that
accepts the socket and closes it at once -- a protocol change, a quota --
would be reconnected to every two seconds, forever, with no warning."""

_HANDSHAKE = json.dumps({"protocol": "json", "version": 1}) + RECORD_SEPARATOR
_PING = json.dumps({"type": 6}) + RECORD_SEPARATOR

AssetCallback = Callable[[Asset], Awaitable[None] | None]
HouseCallback = Callable[[House], Awaitable[None] | None]
RawCallback = Callable[[str, list[Any]], Awaitable[None] | None]
ConnectionCallback = Callable[[bool], Awaitable[None] | None]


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
        self._connection_callbacks: list[ConnectionCallback] = []
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self._connected = False
        self._connected_at: float | None = None

    # -- state ----------------------------------------------------------

    @property
    def connected(self) -> bool:
        """True while a hub connection is up and past its handshake."""
        return self._connected

    @property
    def running(self) -> bool:
        """True while the reconnect loop is alive.

        False after :meth:`async_stop`, and after the loop gave up on an
        authentication failure -- the one case it does not retry. A consumer
        that later recovers its credentials should check this and call
        :meth:`async_start` again.
        """
        return self._task is not None and not self._task.done()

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

    def on_connection_change(self, callback: ConnectionCallback) -> Callable[[], None]:
        """Register a callback for hub connect/disconnect. Returns an unsubscribe.

        Called with ``True`` once the handshake completes and ``False`` when
        the connection ends for any reason. Lets a consumer that also polls
        tighten its interval while push is down.
        """
        self._connection_callbacks.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._connection_callbacks.remove(callback)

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
            self._connected_at = None
            try:
                await self._connect_once()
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
                _log_failure(failures, err, delay)
            else:
                lived = (
                    time.monotonic() - self._connected_at
                    if self._connected_at is not None
                    else 0.0
                )
                if lived >= MIN_STABLE_SECONDS:
                    delay = self._reconnect_base
                    failures = 0
                else:
                    failures += 1
                    _log_failure(failures, f"closed after {lived:.0f}s", delay)
            if self._stop_requested():
                return
            # Jitter so a fleet of consumers restarting after the same outage
            # does not reconnect in lockstep.
            await asyncio.sleep(delay * random.uniform(0.8, 1.2))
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
        if parsed.scheme != "https":
            # The hub bearer goes in a header on this socket; never let a
            # tampered negotiate answer downgrade that to cleartext.
            raise MarvinAPIError(f"Refusing non-TLS hub URL scheme {parsed.scheme!r}")
        query = f"{parsed.query}&" if parsed.query else ""
        ws_url = urlunparse(
            parsed._replace(scheme="wss", query=query + urlencode({"id": connection_token}))
        )

        # The upgrade and the handshake get the same bound as every other leg;
        # without one they inherit aiohttp's five-minute default, the one
        # place in this library that would.
        try:
            async with asyncio.timeout(NEGOTIATE_TIMEOUT):
                ws = await self._session.ws_connect(
                    ws_url, headers={"Authorization": f"Bearer {hub_token}"}, heartbeat=30
                )
        except WSServerHandshakeError as err:
            # Its message carries the URL, connection token included; keep
            # only the status.
            raise MarvinConnectionError(
                f"WebSocket upgrade rejected with {err.status}"
            ) from err
        except TimeoutError as err:
            raise MarvinConnectionError("WebSocket upgrade timed out") from err

        try:
            async with asyncio.timeout(NEGOTIATE_TIMEOUT):
                await ws.send_str(_HANDSHAKE)
                pending = await self._await_handshake(ws)
            self._connected_at = time.monotonic()
            await self._set_connected(True)
            _LOGGER.debug("SignalR connected")

            for frame in pending:
                if not await self._handle_frame(frame, ws):
                    return
            async for message in ws:
                if message.type is WSMsgType.TEXT:
                    for frame in message.data.split(RECORD_SEPARATOR):
                        if frame and not await self._handle_frame(frame, ws):
                            return
                elif message.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        except TimeoutError as err:
            raise MarvinConnectionError("SignalR handshake timed out") from err
        finally:
            await self._set_connected(False)
            await ws.close()

    async def _await_handshake(self, ws: ClientWebSocketResponse) -> list[str]:
        """Read the handshake reply; return any frames that followed it.

        The reply is ``{}`` on success or ``{"error": "..."}`` when the hub
        rejects the protocol. Treating a rejection as a normal close would
        reconnect to the same answer every time.
        """
        async for message in ws:
            if message.type is not WSMsgType.TEXT:
                break
            frames = [frame for frame in message.data.split(RECORD_SEPARATOR) if frame]
            if not frames:
                continue
            try:
                reply = json.loads(frames[0])
            except ValueError as err:
                raise MarvinAPIError("SignalR handshake reply was not JSON") from err
            if isinstance(reply, dict) and reply.get("error"):
                raise MarvinAPIError(f"SignalR handshake rejected: {reply['error']}")
            return frames[1:]
        raise MarvinConnectionError("Hub closed the socket before answering the handshake")

    async def _set_connected(self, connected: bool) -> None:
        if self._connected == connected:
            return
        self._connected = connected
        for callback in list(self._connection_callbacks):
            await _dispatch(callback, connected)

    async def _handle_frame(self, frame: str, ws: ClientWebSocketResponse) -> bool:
        """Process one hub frame. Returns False when the server is closing."""
        try:
            payload = json.loads(frame)
        except ValueError:
            _LOGGER.debug("Ignoring non-JSON frame")
            return True
        if not isinstance(payload, dict):
            return True

        kind = payload.get("type")
        if kind == 6:  # ping
            await ws.send_str(_PING)
            return True
        if kind == 7:  # close
            _LOGGER.debug("Server closed the hub connection: %s", payload.get("error"))
            return False
        if kind != 1:  # only invocations carry state
            return True

        target = payload.get("target") or ""
        arguments = payload.get("arguments") or []

        for raw_callback in list(self._raw_callbacks):
            await _dispatch(raw_callback, target, arguments)

        # A consumer's bug, or one asset the parser chokes on, must cost that
        # one update -- not the socket. Everything below is isolated so a
        # persistent bad payload cannot turn into a reconnect storm.
        if target == "AssetUpdated":
            for asset in _parse_safely(_parse_assets, arguments):
                for callback in list(self._asset_callbacks):
                    await _dispatch(callback, asset)
        elif target == "PreferencesUpdated":
            for house in _parse_safely(_parse_houses, arguments):
                for house_callback in list(self._house_callbacks):
                    await _dispatch(house_callback, house)
        return True


def _log_failure(failures: int, err: object, delay: float) -> None:
    if failures == FAILURES_BEFORE_WARNING:
        _LOGGER.warning(
            "Realtime connection has failed %d times in a row (last: %s); "
            "still retrying, but state updates are falling back to polling",
            failures,
            err,
        )
    else:
        _LOGGER.debug("Realtime connection ended (%s); retrying in %.0fs", err, delay)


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


_T = TypeVar("_T")


def _parse_safely(parser: Callable[[list[Any]], list[_T]], arguments: list[Any]) -> list[_T]:
    try:
        return parser(arguments)
    except Exception:  # a bad payload costs one update, not the connection
        _LOGGER.exception("Could not parse a hub payload; ignoring it")
        return []


async def _dispatch(callback: Callable[..., Awaitable[None] | None], *args: Any) -> None:
    """Invoke a consumer callback, containing whatever it raises."""
    try:
        result = callback(*args)
        if asyncio.iscoroutine(result):
            await result
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Realtime callback %r raised; ignoring", callback)

