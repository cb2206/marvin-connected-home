"""Tests for the SignalR layer.

What matters here is containment: a consumer's bug, a payload the parser
rejects, or a hub that answers the handshake with an error must each cost
exactly what they cost and no more -- never the connection, never the loop.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from marvin_connected_home.exceptions import MarvinAPIError, MarvinConnectionError
from marvin_connected_home.models import Asset
from marvin_connected_home.realtime import (
    RECORD_SEPARATOR,
    MarvinRealtime,
)


class _FakeMessage:
    def __init__(self, kind: Any, data: str = "") -> None:
        self.type = kind
        self.data = data


class _FakeWS:
    """A websocket that yields scripted frames and records what was sent."""

    def __init__(self, *frames: str) -> None:
        from aiohttp import WSMsgType

        self._messages = [_FakeMessage(WSMsgType.TEXT, f + RECORD_SEPARATOR) for f in frames]
        self.sent: list[str] = []
        self.closed = False

    def __aiter__(self) -> _FakeWS:
        return self

    async def __anext__(self) -> _FakeMessage:
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def send_str(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


def _realtime() -> MarvinRealtime:
    return MarvinRealtime(None, None)  # type: ignore[arg-type]


def _invocation(target: str, *records: dict[str, Any]) -> str:
    # arguments[0] is a JSON *string*, as the hub really sends it.
    return json.dumps(
        {"type": 1, "target": target, "arguments": [json.dumps({"data": list(records)})]}
    )


class TestFrames:
    async def test_ping_is_answered(self) -> None:
        rt, ws = _realtime(), _FakeWS()
        assert await rt._handle_frame(json.dumps({"type": 6}), ws) is True
        assert json.loads(ws.sent[0].rstrip(RECORD_SEPARATOR)) == {"type": 6}

    async def test_close_ends_the_connection(self) -> None:
        rt, ws = _realtime(), _FakeWS()
        assert await rt._handle_frame(json.dumps({"type": 7}), ws) is False

    async def test_garbage_is_ignored(self) -> None:
        rt, ws = _realtime(), _FakeWS()
        assert await rt._handle_frame("not json", ws) is True
        assert await rt._handle_frame("[1, 2]", ws) is True

    async def test_asset_update_reaches_callbacks(self) -> None:
        rt, ws = _realtime(), _FakeWS()
        seen: list[Asset] = []
        rt.on_asset_update(seen.append)
        await rt._handle_frame(_invocation("AssetUpdated", {"id": "a1", "name": "Kitchen"}), ws)
        assert [a.asset_id for a in seen] == ["a1"]


class TestContainment:
    async def test_callback_exception_does_not_propagate(self) -> None:
        rt, ws = _realtime(), _FakeWS()
        seen: list[str] = []

        def bad(_asset: Asset) -> None:
            raise RuntimeError("consumer bug")

        rt.on_asset_update(bad)
        rt.on_asset_update(lambda a: seen.append(a.asset_id))
        assert await rt._handle_frame(_invocation("AssetUpdated", {"id": "a1"}), ws) is True
        # Later subscribers still get the update.
        assert seen == ["a1"]

    async def test_async_callback_exception_does_not_propagate(self) -> None:
        rt, ws = _realtime(), _FakeWS()

        async def bad(_asset: Asset) -> None:
            raise RuntimeError("consumer bug")

        rt.on_asset_update(bad)
        assert await rt._handle_frame(_invocation("AssetUpdated", {"id": "a1"}), ws) is True

    async def test_cancellation_is_not_swallowed(self) -> None:
        rt, ws = _realtime(), _FakeWS()

        async def cancelled(_asset: Asset) -> None:
            raise asyncio.CancelledError

        rt.on_asset_update(cancelled)
        with pytest.raises(asyncio.CancelledError):
            await rt._handle_frame(_invocation("AssetUpdated", {"id": "a1"}), ws)

    async def test_unparseable_payload_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rt, ws = _realtime(), _FakeWS()
        called = False

        def boom(_arguments: list[Any]) -> list[Asset]:
            raise ValueError("bad payload")

        monkeypatch.setattr("marvin_connected_home.realtime._parse_assets", boom)
        rt.on_asset_update(lambda _a: None)
        assert await rt._handle_frame(_invocation("AssetUpdated", {"id": "a1"}), ws) is True
        assert not called


class TestHandshake:
    async def test_success_returns_trailing_frames(self) -> None:
        rt = _realtime()
        ws = _FakeWS("{}" + RECORD_SEPARATOR + json.dumps({"type": 6}))
        pending = await rt._await_handshake(ws)  # type: ignore[arg-type]
        assert pending == [json.dumps({"type": 6})]

    async def test_error_is_raised_not_ignored(self) -> None:
        # Silently continuing here would reconnect to the same rejection
        # every two seconds, forever.
        rt = _realtime()
        ws = _FakeWS(json.dumps({"error": "Requested protocol 'json' is not available."}))
        with pytest.raises(MarvinAPIError):
            await rt._await_handshake(ws)  # type: ignore[arg-type]

    async def test_closed_before_reply(self) -> None:
        rt = _realtime()
        with pytest.raises(MarvinConnectionError):
            await rt._await_handshake(_FakeWS())  # type: ignore[arg-type]


class TestConnectionState:
    async def test_connection_callbacks_fire_on_change(self) -> None:
        rt = _realtime()
        seen: list[bool] = []
        rt.on_connection_change(seen.append)
        await rt._set_connected(True)
        await rt._set_connected(True)  # no change, no callback
        await rt._set_connected(False)
        assert seen == [True, False]
        assert rt.connected is False

    async def test_not_running_before_start(self) -> None:
        assert _realtime().running is False


class TestReconnectLoop:
    async def test_short_lived_connection_counts_as_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hub that accepts and immediately drops must back off, not spin."""
        rt = MarvinRealtime(None, None, reconnect_base_delay=1.0)  # type: ignore[arg-type]
        delays: list[float] = []
        attempts = 0

        async def connect_once() -> None:
            nonlocal attempts
            attempts += 1
            import time

            rt._connected_at = time.monotonic()  # connected, then closed at once
            if attempts == 3:
                rt._closing = True

        async def sleep(delay: float) -> None:
            delays.append(delay)

        monkeypatch.setattr(rt, "_connect_once", connect_once)
        monkeypatch.setattr("marvin_connected_home.realtime.asyncio.sleep", sleep)
        monkeypatch.setattr("marvin_connected_home.realtime.random.uniform", lambda a, b: 1.0)
        await rt._run_forever()
        # Doubling, because each attempt counted as a failure.
        assert delays == [1.0, 2.0]
