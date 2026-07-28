"""Tests for token lifecycle: rotation persistence and error classification.

The provider only touches ``session.post``, so a small fake stands in for
aiohttp; mocking at the transport layer buys nothing here and ties the tests
to aiohttp internals.
"""

from __future__ import annotations

from typing import Any

import pytest

from marvin_connected_home.auth import B2CTokenProvider
from marvin_connected_home.exceptions import MarvinAuthError, MarvinConnectionError


class _FakeResponse:
    def __init__(self, status: int, payload: dict[str, Any]) -> None:
        self.status = status
        self._payload = payload

    async def json(self, content_type: str | None = None) -> dict[str, Any]:
        return self._payload

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeSession:
    """Answers every POST with a canned token response."""

    def __init__(self, status: int, payload: dict[str, Any]) -> None:
        self._response = _FakeResponse(status, payload)
        self.requests: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.requests.append({"url": url, **kwargs})
        return self._response


def _provider(
    status: int = 200,
    payload: dict[str, Any] | None = None,
    **kwargs: Any,
) -> B2CTokenProvider:
    session = _FakeSession(
        status,
        payload
        if payload is not None
        else {"id_token": "at-1", "refresh_token": "rt-new", "expires_in": 3600},
    )
    return B2CTokenProvider(session, refresh_token="rt-old", **kwargs)  # type: ignore[arg-type]


class TestRotationCallback:
    """B2C rotates the refresh token on every redemption, and the old one must
    be assumed single-use -- so every rotation must reach the consumer's
    persistence layer, not just the one from initial sign-in."""

    async def test_callback_fires_on_rotation(self) -> None:
        seen: list[str] = []
        provider = _provider(on_refresh_token_update=seen.append)
        await provider.async_refresh()
        assert seen == ["rt-new"]
        assert provider.refresh_token == "rt-new"

    async def test_no_callback_when_token_unchanged(self) -> None:
        seen: list[str] = []
        provider = _provider(
            payload={"id_token": "at-1", "refresh_token": "rt-old", "expires_in": 3600},
            on_refresh_token_update=seen.append,
        )
        await provider.async_refresh()
        assert seen == []

    async def test_no_callback_when_no_token_sent(self) -> None:
        """The old token is kept, so there is nothing new to persist."""
        seen: list[str] = []
        provider = _provider(
            payload={"id_token": "at-1", "expires_in": 3600},
            on_refresh_token_update=seen.append,
        )
        await provider.async_refresh()
        assert seen == []
        assert provider.refresh_token == "rt-old"

    async def test_broken_callback_does_not_break_auth(self) -> None:
        def explode(_token: str) -> None:
            raise RuntimeError("storage offline")

        provider = _provider(on_refresh_token_update=explode)
        await provider.async_refresh()
        # Auth succeeded and the provider still advanced to the new token.
        assert provider.refresh_token == "rt-new"


class TestErrorClassification:
    """4xx means the credential is bad and re-auth could help; 5xx means B2C is
    having a bad moment. Conflating them turns an outage into a reauth prompt
    -- or permanently stops a realtime loop over a transient blip."""

    async def test_4xx_is_auth_error(self) -> None:
        provider = _provider(status=400, payload={"error_description": "AADB2C90080 expired"})
        with pytest.raises(MarvinAuthError):
            await provider.async_refresh()

    async def test_5xx_is_connection_error(self) -> None:
        provider = _provider(status=503, payload={"error": "temporarily unavailable"})
        with pytest.raises(MarvinConnectionError):
            await provider.async_refresh()

    async def test_access_token_is_served_after_refresh(self) -> None:
        provider = _provider()
        assert await provider.async_get_access_token() == "at-1"
