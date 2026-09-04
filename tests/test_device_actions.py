"""Tests for the three device-action endpoints.

These pin the exact request line, because that is the part that was got wrong.
Both ``gen2`` routes were guessed by analogy with ``performota`` before they
were captured, and both guesses were wrong -- a test that only asserted "some
POST happened" would have passed against the wrong URL. The paths here are
transcribed from a proxy capture of the Android app.
"""

from __future__ import annotations

from typing import Any

import pytest

from marvin_connected_home.client import MarvinClient
from marvin_connected_home.exceptions import MarvinAPIError

DEVICE = "eval3-0123456789ABCDEF01234567"


class _FakeResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self.headers: dict[str, str] = {}
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeSession:
    def __init__(self, status: int = 200, text: str = "OK") -> None:
        self._response = _FakeResponse(status, text)
        self.requests: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        return self._response


class _FakeTokens:
    async def async_get_access_token(self, *, rejected: str | None = None) -> str:
        return "jwt"


def _client(status: int = 200, text: str = "OK") -> tuple[MarvinClient, _FakeSession]:
    session = _FakeSession(status, text)
    return MarvinClient(session, _FakeTokens()), session  # type: ignore[arg-type]


class TestRequestShape:
    """Path and body, exactly as the app sends them."""

    @pytest.mark.parametrize(
        ("action", "path"),
        [
            ("async_perform_ota", f"/devices/performota/{DEVICE}"),
            ("async_reboot_device", f"/devices/gen2/reset/reboot/{DEVICE}"),
            ("async_recalibrate_device", f"/devices/gen2/activate/calibrate/{DEVICE}"),
        ],
    )
    async def test_path_and_body(self, action: str, path: str) -> None:
        client, session = _client()
        await getattr(client, action)(DEVICE)

        assert len(session.requests) == 1
        request = session.requests[0]
        assert request["method"] == "POST"
        assert request["url"].endswith(path)
        # An empty JSON object, not an empty body -- the app sends
        # content-type: application/json with `{}`.
        assert request["json"] == {}

    async def test_reboot_and_calibrate_are_distinct_routes(self) -> None:
        """Guard against someone "tidying" these into one shared helper: they
        live under different route groups (reset/ vs activate/), so a shared
        f-string would have to reintroduce the guesswork."""
        client, session = _client()
        await client.async_reboot_device(DEVICE)
        await client.async_recalibrate_device(DEVICE)

        reboot, calibrate = (r["url"] for r in session.requests)
        assert "/gen2/reset/reboot/" in reboot
        assert "/gen2/activate/calibrate/" in calibrate


class TestResponseHandling:
    """These endpoints answer with a bare sentence, not JSON."""

    async def test_text_acknowledgement_is_not_an_error(self) -> None:
        client, _ = _client(text=f"Reboot sent to device: '{DEVICE}'")
        # Returns None; the point is that decoding plain text does not raise.
        assert await client.async_reboot_device(DEVICE) is None

    async def test_calibrate_text_acknowledgement(self) -> None:
        client, _ = _client(text=f"Successfully sent calibrate to device: '{DEVICE}'")
        assert await client.async_recalibrate_device(DEVICE) is None

    async def test_failure_raises(self) -> None:
        client, _ = _client(status=404, text="Not Found")
        with pytest.raises(MarvinAPIError):
            await client.async_reboot_device(DEVICE)
