"""REST client for the Marvin Connected Home API."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any
from urllib.parse import quote

from aiohttp import ClientConnectionError, ClientError, ClientSession, ClientTimeout

from .auth import TokenProvider
from .const import API_BASE, REQUEST_TIMEOUT
from .exceptions import (
    MarvinAPIError,
    MarvinAuthError,
    MarvinCommandError,
    MarvinConnectionError,
    MarvinError,
    MarvinPermissionError,
)
from .models import House

_LOGGER = logging.getLogger(__name__)

PREFERENCE_WRITE_KEYS = {
    "temperatureUpperLimit": "tempUpperLimit",
    "temperatureLowerLimit": "tempLowerLimit",
    "temperatureOpenIfEnabled": "tempOpenIfEnabled",
    "temperatureCloseIfEnabled": "tempCloseIfEnabled",
}
"""House preferences whose write name differs from their read name.

Reading a house gives ``temperatureUpperLimit``; writing it back under that
name does nothing. The write spelling is ``tempUpperLimit``.

Only the four temperature keys are affected. ``humidityUpperLimit``,
``humidityDewPointToggle``, ``autoVentingEnabled`` and the rest are spelled
identically both ways, so there is no rule here to derive -- just a fact,
established by capturing the app. Anything not listed is sent unchanged.

The write names of the remaining read-only keys (``dewPoint*``,
``indoorAirQuality*``, ``outdoorAirQuality*``, ``rainCloseIfEnabled``) are
**unknown**: the app never wrote them, and given the asymmetry above they
cannot be guessed. Capture them before offering them for write.
"""


class MarvinClient:
    """Async client for the Marvin cloud API.

    Parameters
    ----------
    double_bearer:
        The Marvin app sends ``Authorization: Bearer Bearer <jwt>`` -- a doubled
        scheme, evidently a bug on their side that the API tolerates. Whether a
        single ``Bearer`` is *also* accepted has not been tested. This defaults
        to the spec-correct single form; set it to ``True`` if the API rejects
        that. See :meth:`async_probe_auth_header`.
    request_timeout:
        Total seconds allowed per request. Deliberately short: consumers with a
        local fallback path (dry contacts) need "the cloud is unreachable" to be
        a decision made in seconds, not aiohttp's five-minute default.
    """

    def __init__(
        self,
        session: ClientSession,
        token_provider: TokenProvider,
        *,
        base_url: str = API_BASE,
        double_bearer: bool = False,
        request_timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        self._session = session
        self._tokens = token_provider
        self._base = base_url.rstrip("/")
        self._double_bearer = double_bearer
        self._timeout = ClientTimeout(total=request_timeout)

    # -- reads ----------------------------------------------------------

    async def async_get_user(self) -> dict[str, Any]:
        return await self._request("GET", "/users")

    async def async_get_houses(self) -> list[dict[str, Any]]:
        """The account's houses, as raw records with the envelope removed."""
        payload = await self._request("GET", "/houses")
        return _records(payload)

    async def async_get_house(self, house_id: str, *, with_assets: bool = True) -> House:
        """Fetch a house.

        ``GET /houses/{id}`` returns house-level data but only *stub* assets
        (``{id, name}``), so by default this also fetches
        ``GET /houses/{id}/assets`` for the full device tree. Pass
        ``with_assets=False`` to skip that second call when only house-level
        data is wanted.
        """
        payload = await self._request("GET", f"/houses/{_seg(house_id)}")
        records = _records(payload)
        if not records:
            raise MarvinAPIError(f"No house data returned for {house_id}")
        assets = await self.async_get_assets(house_id) if with_assets else None
        return House.parse(records[0], assets=assets)

    async def async_get_assets(self, house_id: str) -> list[dict[str, Any]]:
        """Full asset records, including nested devices and their state."""
        payload = await self._request("GET", f"/houses/{_seg(house_id)}/assets")
        return _records(payload)

    async def async_get_asset_state(self, asset_id: str) -> dict[str, Any]:
        """Flat device state for one asset.

        Note this endpoint uses different key casing from the rest of the API
        (``WCBfirmwareVersion`` rather than ``wcBfirmwareVersion``); the model
        layer resolves that case-insensitively.
        """
        return await self._request("GET", f"/assets/{_seg(asset_id)}")

    async def async_get_defaults(self) -> dict[str, Any]:
        """Server-side defaults. Believed to carry unit preferences, unconfirmed."""
        return await self._request("GET", "/defaults")

    async def async_get_config(self, asset_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/requestconfig/{_seg(asset_id)}")

    async def async_get_request_status(self, target_id: str) -> dict[str, Any]:
        """Poll the result of an async command or config write.

        Accepts an asset id or a house id.
        """
        return await self._request("GET", f"/requeststatus/{_seg(target_id)}")

    # -- commands -------------------------------------------------------

    async def async_send_commands(self, commands: list[dict[str, Any]]) -> dict[str, Any]:
        """Send a batch of commands.

        ``/commands`` answers HTTP 200 even when individual commands fail, so
        per-item codes are checked here and surfaced as
        :class:`MarvinCommandError`.
        """
        payload = await self._request("POST", "/commands", json={"commands": commands})

        failures = [
            item
            for item in _as_list(payload.get("response"))
            if isinstance(item, dict) and _status_code(item.get("code")) >= 400
        ]
        if failures:
            detail = "; ".join(
                f"{f.get('command')} on {f.get('deviceId')}: {f.get('message')}" for f in failures
            )
            raise MarvinCommandError(f"Command(s) rejected: {detail}")
        return payload

    async def async_set_sash_position(self, target_id: str, position: int) -> None:
        """Move a sash to *position* percent.

        ``target_id`` may be an asset id, or a **house id** to broadcast to every
        asset in that house -- which is what the app's "airflow" control does.
        ``0`` closes and locks.
        """
        if not 0 <= position <= 100:
            raise ValueError("position must be between 0 and 100")
        await self.async_send_commands(
            [
                {
                    "DeviceId": target_id,
                    "Type": "sash",
                    "Command": "sash",
                    "Value": int(position),
                    "Schema": "integer",
                }
            ]
        )

    async def async_stop_sash(self, asset_id: str, current_position: int) -> None:
        """Halt travel.

        The API has no stop command; the app achieves it by re-issuing the
        current position as the target. Callers must therefore supply the live
        position. (Note the *hardware* dry-contact terminal 2 is a true stop --
        the cloud has no equivalent.)
        """
        await self.async_set_sash_position(asset_id, current_position)

    # -- writes ---------------------------------------------------------

    async def async_set_config(self, asset_id: str, key: str, value: Any) -> None:
        """Write a single ``configSettings`` key.

        The API expects every value as a **string**, including integers and
        booleans, so they are coerced here. Booleans must be lowercase
        ``"true"``/``"false"`` rather than Python's capitalised ``str(True)``.
        """
        encoded = ("true" if value else "false") if isinstance(value, bool) else str(value)
        await self._request(
            "POST", f"/setconfig/{_seg(asset_id)}", json={"key": key, "value": encoded}
        )

    async def async_set_contact_position(self, asset_id: str, index: int, percent: int) -> None:
        """Set dry-contact stop *index* (1-3) to *percent*.

        The index-to-terminal mapping is an assumption, not documented; see
        DESIGN.md. Callers should treat these as values the user confirms
        against their own wiring.
        """
        if index not in (1, 2, 3):
            raise ValueError("index must be 1, 2 or 3")
        if not 0 <= percent <= 100:
            raise ValueError("percent must be between 0 and 100")
        await self.async_set_config(asset_id, f"hA{index + 1}Position", int(percent))

    async def async_rename_asset(
        self, house_id: str, asset_id: str, name: str, asset_type: str
    ) -> None:
        """Rename an asset. ``asset_type`` is required by the API."""
        await self._request(
            "PUT",
            f"/houses/{_seg(house_id)}/assets/{_seg(asset_id)}",
            json={"assetName": name, "assetType": asset_type},
        )

    async def async_set_house_preferences(self, house_id: str, **preferences: Any) -> None:
        """Update house preferences in a single request.

        Unlike ``setconfig``, this endpoint takes real JSON types.

        Keys are the names as they appear when *reading* a house; they are
        translated to their write spelling on the way out (see
        :data:`PREFERENCE_WRITE_KEYS`). Passing a write spelling directly also
        works, since the translation is a no-op for names that match.

        Sending several keys at once is deliberate and matches the app, which
        posts ``{"tempLowerLimit": 65, "tempUpperLimit": 77}`` when a range
        slider moves. Splitting a range across two requests would leave the
        house briefly holding ``lower > upper`` -- a state the auto-venting
        algorithm is under no obligation to handle sensibly.
        """
        if not preferences:
            raise ValueError("no preferences given")
        await self._request(
            "POST",
            f"/houses/{_seg(house_id)}/preferences",
            json={PREFERENCE_WRITE_KEYS.get(key, key): value for key, value in preferences.items()},
        )

    async def async_set_auto_venting(self, house_id: str, enabled: bool) -> None:
        await self.async_set_house_preferences(house_id, autoVentingEnabled=enabled)

    # -- device actions -------------------------------------------------

    # All three take the **internal device id** (``eval3-...``); an asset id
    # will not work. Note that the two ``gen2`` paths are *not* reachable by
    # analogy from ``performota`` -- the routes were guessed as
    # ``/devices/reboot/{id}`` before capture and both guesses were wrong. Do
    # not extrapolate a fourth action from these three; capture it.

    async def async_perform_ota(self, device_id: str) -> None:
        """Trigger a firmware update check."""
        await self._request("POST", f"/devices/performota/{_seg(device_id)}", json={})

    async def async_reboot_device(self, device_id: str) -> None:
        """Reboot the on-window controller.

        Fire-and-forget: the API answers immediately with a text acknowledgement
        and there is nothing to poll afterwards. The device drops off Wi-Fi for
        roughly a minute, so expect ``deviceOnline`` to go false and the SignalR
        connection to re-negotiate.

        Does not move the sash.
        """
        await self._request("POST", f"/devices/gen2/reset/reboot/{_seg(device_id)}", json={})

    async def async_recalibrate_device(self, device_id: str) -> None:
        """Run the sash calibration routine.

        **This physically drives the sash through its full travel range.** On an
        installed window that means it opens completely and closes again, which
        is a poor surprise in rain or a locked-up house. Callers should put a
        confirmation in front of it.

        Fire-and-forget, like :meth:`async_reboot_device`. The endpoint is spelled
        ``calibrate`` even though the app labels the control *Recalibrate*.
        """
        await self._request("POST", f"/devices/gen2/activate/calibrate/{_seg(device_id)}", json={})

    # -- diagnostics ----------------------------------------------------

    async def async_probe_auth_header(self) -> bool:
        """Return ``True`` if the spec-correct single ``Bearer`` is accepted.

        Lets a consumer settle the doubled-scheme question at runtime instead of
        cargo-culting the app's bug.
        """
        original = self._double_bearer
        self._double_bearer = False
        try:
            await self.async_get_user()
        except (MarvinAuthError, MarvinPermissionError):
            self._double_bearer = True
            return False
        except MarvinError:
            self._double_bearer = original
            raise
        return True

    # -- plumbing -------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """One API call, with the two recoveries worth attempting in-line.

        * A **401** gets exactly one forced token refresh and retry. Access
          tokens are cached until shortly before their nominal expiry, and B2C
          can invalidate one early; without this, that costs the user a full
          interactive sign-in when a silent refresh would have done.
        * A **transient** failure -- 429, 502/503/504, a dropped connection --
          gets one short-delay retry. Every write in this API is idempotent
          (absolute positions, key/value config, whole preferences), so a
          repeat cannot double-apply anything. Timeouts are *not* retried: one
          has already cost :data:`REQUEST_TIMEOUT` seconds, and consumers with
          a local fallback need "the cloud is down" decided quickly.

        What the transport could not deliver becomes :class:`MarvinConnectionError`,
        whether that was a socket error or a 5xx from Marvin's front door: both
        mean "try the other path", and a consumer that must decide whether to
        fall back needs them under one type.
        """
        url = f"{self._base}{path}"
        rejected: str | None = None
        retried = False
        while True:
            token = await self._tokens.async_get_access_token(rejected=rejected)
            headers = self._headers_for(token)
            try:
                async with self._session.request(
                    method, url, headers=headers, timeout=self._timeout, **kwargs
                ) as response:
                    status = response.status
                    retry_after = response.headers.get("Retry-After")
                    text = await response.text()
            except TimeoutError as err:
                raise MarvinConnectionError(
                    f"{method} {path} timed out after {self._timeout.total}s"
                ) from err
            except ClientConnectionError as err:
                if not retried:
                    retried = True
                    await asyncio.sleep(_retry_delay(None))
                    continue
                raise MarvinConnectionError(f"{method} {path} failed: {err}") from err
            except ClientError as err:
                raise MarvinConnectionError(f"{method} {path} failed: {err}") from err

            if status == 401 and rejected is None:
                rejected = token
                continue
            if status in _TRANSIENT_STATUSES and not retried:
                retried = True
                await asyncio.sleep(_retry_delay(retry_after))
                continue
            break

        if status == 401:
            raise MarvinAuthError(f"{method} {path} returned 401 after a token refresh")
        if status == 403:
            # 403 with a body usually means "role may not do this", which
            # re-authenticating will not fix.
            raise MarvinPermissionError(f"{method} {path} refused for this account's role")
        if status in _TRANSIENT_STATUSES or status >= 500:
            raise MarvinConnectionError(f"{method} {path} failed with {status}")
        if status >= 400:
            raise MarvinAPIError(
                f"{method} {path} failed with {status}", status=status, body=text[:500]
            )
        return _decode(text)

    def _headers_for(self, token: str) -> dict[str, str]:
        prefix = "Bearer Bearer" if self._double_bearer else "Bearer"
        return {"Authorization": f"{prefix} {token}", "Accept": "application/json"}


_TRANSIENT_STATUSES = frozenset({408, 429, 502, 503, 504})
"""Statuses that describe the moment rather than the request."""

_RETRY_DELAY = 1.0
"""Seconds before the single retry, absent a usable ``Retry-After``."""

_RETRY_DELAY_MAX = 5.0
"""Cap on honouring ``Retry-After``; beyond this the caller should decide."""


def _retry_delay(retry_after: str | None) -> float:
    """Delay before the retry: ``Retry-After`` if sane, else a jittered second."""
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), _RETRY_DELAY_MAX)
        except ValueError:
            pass  # an HTTP-date; not worth parsing for a one-shot retry
    return _RETRY_DELAY * random.uniform(0.8, 1.2)


def _seg(value: str) -> str:
    """Quote an id for use as one path segment."""
    return quote(str(value), safe="")


def _status_code(value: Any) -> int:
    """A per-command result code, treating anything unparseable as success.

    The transport already answered 200; a code we cannot read is not evidence
    of failure, and raising on it would turn an accepted command into an error.
    """
    try:
        return int(value) if value is not None else 200
    except (TypeError, ValueError):
        return 200


_MAX_JSON_NESTING = 3
"""Bound on repeated decoding, so a pathological body cannot spin."""


def _decode(text: str) -> dict[str, Any]:
    """Parse a response body, which may be text, JSON, or JSON inside JSON.

    Two separate quirks are handled here.

    Write endpoints answer with bare text, inconsistently: ``Ok`` from
    setconfig, ``OK`` from rename, ``Success`` from preferences, a sentence from
    performota.

    Read endpoints answer with **double-encoded JSON** -- the body is a JSON
    *string* whose content is the real JSON document, so it begins with a quote
    rather than a brace and needs decoding twice. The same double encoding
    appears in SignalR's ``arguments[0]``, so it looks deliberate on Marvin's
    side rather than accidental.
    """
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped[0] not in '{["':
        return {"message": stripped}

    import json

    parsed: Any = stripped
    for attempt in range(_MAX_JSON_NESTING):
        if not isinstance(parsed, str):
            break
        try:
            parsed = json.loads(parsed)
        except ValueError as err:
            if attempt == 0:
                raise MarvinAPIError(
                    f"Malformed JSON in response: {err}", body=stripped[:500]
                ) from err
            # Decoded once already and the result is just a string -- that is
            # the message, not a nested document.
            break

    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, str):
        # Decoded to a plain string rather than a document.
        return {"message": parsed}
    return {"data": parsed}


def _records(payload: Any) -> list[dict[str, Any]]:
    """Unwrap the ``{"data": [...], "meta": ..., "errors": ...}`` envelope."""
    if isinstance(payload, dict) and "data" in payload:
        payload = payload["data"]
    return [item for item in _as_list(payload) if isinstance(item, dict)]


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]
