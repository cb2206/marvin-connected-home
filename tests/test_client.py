"""Tests for the request core: status classification, the single 401 retry,
and the single transient retry.

The distinction under test is the one the Home Assistant integration acts on:
:class:`MarvinConnectionError` means "try the other control path",
:class:`MarvinAuthError` means "ask the user to sign in", and nothing else
should be allowed to blur into either.
"""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import ClientConnectionError

from marvin_connected_home.client import MarvinClient
from marvin_connected_home.exceptions import (
    MarvinAPIError,
    MarvinAuthError,
    MarvinConnectionError,
    MarvinPermissionError,
)


class _FakeResponse:
    def __init__(self, status: int, text: str, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.headers = headers or {}
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeSession:
    """Answers requests from a script of responses, in order.

    An exception in the script is raised from the request call itself, which
    is where aiohttp raises connection errors.
    """

    def __init__(self, *script: _FakeResponse | Exception) -> None:
        self._script = list(script)
        self.requests: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        item = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        if isinstance(item, Exception):
            raise item
        return item


class _FakeTokens:
    """Counts refreshes; mints a new token each time one is rejected."""

    def __init__(self) -> None:
        self.serial = 1
        self.rejected: list[str] = []

    async def async_get_access_token(self, *, rejected: str | None = None) -> str:
        if rejected is not None:
            self.rejected.append(rejected)
            self.serial += 1
        return f"jwt-{self.serial}"


def _client(*script: _FakeResponse | Exception) -> tuple[MarvinClient, _FakeSession, _FakeTokens]:
    session = _FakeSession(*script)
    tokens = _FakeTokens()
    return MarvinClient(session, tokens), session, tokens  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_delay: float) -> None:
        return None

    monkeypatch.setattr("marvin_connected_home.client.asyncio.sleep", instant)


class TestUnauthorized:
    async def test_401_refreshes_once_and_retries(self) -> None:
        client, session, tokens = _client(_FakeResponse(401, ""), _FakeResponse(200, "{}"))
        await client.async_get_user()
        assert tokens.rejected == ["jwt-1"]
        assert [r["headers"]["Authorization"] for r in session.requests] == [
            "Bearer jwt-1",
            "Bearer jwt-2",
        ]

    async def test_second_401_is_auth_error(self) -> None:
        client, session, tokens = _client(_FakeResponse(401, ""))
        with pytest.raises(MarvinAuthError):
            await client.async_get_user()
        # Exactly one refresh, exactly two attempts: no loop.
        assert tokens.rejected == ["jwt-1"]
        assert len(session.requests) == 2

    async def test_403_is_permission_error_without_refresh(self) -> None:
        client, _session, tokens = _client(_FakeResponse(403, "forbidden"))
        with pytest.raises(MarvinPermissionError):
            await client.async_get_user()
        assert tokens.rejected == []


class TestTransient:
    @pytest.mark.parametrize("status", [429, 502, 503, 504])
    async def test_retried_once_then_succeeds(self, status: int) -> None:
        client, session, _tokens = _client(_FakeResponse(status, ""), _FakeResponse(200, "{}"))
        await client.async_get_user()
        assert len(session.requests) == 2

    @pytest.mark.parametrize("status", [429, 503])
    async def test_persistent_transient_is_connection_error(self, status: int) -> None:
        # Not MarvinAPIError: the consumer falls back to dry contacts on
        # connection errors only, and a 503 from the front door is exactly
        # the situation the fallback exists for.
        client, session, _tokens = _client(_FakeResponse(status, "busy"))
        with pytest.raises(MarvinConnectionError):
            await client.async_get_user()
        assert len(session.requests) == 2

    async def test_500_is_connection_error(self) -> None:
        client, _session, _tokens = _client(_FakeResponse(500, "boom"))
        with pytest.raises(MarvinConnectionError):
            await client.async_get_user()

    async def test_dropped_connection_is_retried_once(self) -> None:
        client, session, _tokens = _client(
            ClientConnectionError("reset"), _FakeResponse(200, "{}")
        )
        await client.async_get_user()
        assert len(session.requests) == 2

    async def test_persistent_drop_is_connection_error(self) -> None:
        client, _session, _tokens = _client(ClientConnectionError("reset"))
        with pytest.raises(MarvinConnectionError):
            await client.async_get_user()

    async def test_timeout_is_not_retried(self) -> None:
        # One timeout has already cost REQUEST_TIMEOUT seconds; a consumer
        # with a local fallback needs the answer now.
        client, session, _tokens = _client(TimeoutError())
        with pytest.raises(MarvinConnectionError):
            await client.async_get_user()
        assert len(session.requests) == 1


class TestPermanent:
    async def test_404_is_api_error_with_body(self) -> None:
        client, session, _tokens = _client(_FakeResponse(404, "no such house"))
        with pytest.raises(MarvinAPIError) as excinfo:
            await client.async_get_user()
        assert excinfo.value.status == 404
        assert excinfo.value.body == "no such house"
        assert len(session.requests) == 1


class TestShape:
    async def test_houses_are_unwrapped(self) -> None:
        client, _session, _tokens = _client(
            _FakeResponse(200, '{"data": [{"id": "h1"}, {"id": "h2"}], "meta": {}}')
        )
        assert await client.async_get_houses() == [{"id": "h1"}, {"id": "h2"}]

    async def test_ids_are_quoted_in_paths(self) -> None:
        client, session, _tokens = _client(_FakeResponse(200, "{}"))
        await client.async_get_asset_state("a/b?c")
        assert session.requests[0]["url"].endswith("/assets/a%2Fb%3Fc")

    async def test_unparseable_command_code_is_not_a_failure(self) -> None:
        client, _session, _tokens = _client(
            _FakeResponse(200, '{"response": [{"code": "accepted"}]}')
        )
        await client.async_send_commands([{"Command": "sash"}])
