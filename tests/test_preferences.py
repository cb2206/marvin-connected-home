"""Tests for house preferences and the read/write key asymmetry.

Every fact pinned here came from a proxy capture of the Android app, and each
one contradicts a reasonable assumption:

* the temperature keys are spelled differently on read and write, while their
  humidity neighbours are not;
* the app sends one key per request, not a merged object;
* a legitimate ``False`` is a value, not an absence.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from marvin_connected_home.client import PREFERENCE_WRITE_KEYS, MarvinClient
from marvin_connected_home.models import House

HOUSE = "House_00000000-0000-4000-8000-000000000001"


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
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        return _FakeResponse(200, "Success")


class _FakeTokens:
    async def async_get_access_token(self, *, rejected: str | None = None) -> str:
        return "jwt"


def _client() -> tuple[MarvinClient, _FakeSession]:
    session = _FakeSession()
    return MarvinClient(session, _FakeTokens()), session  # type: ignore[arg-type]


class TestWriteKeyTranslation:
    @pytest.mark.parametrize(
        ("read_name", "write_name"),
        [
            ("temperatureUpperLimit", "tempUpperLimit"),
            ("temperatureLowerLimit", "tempLowerLimit"),
            ("temperatureOpenIfEnabled", "tempOpenIfEnabled"),
            ("temperatureCloseIfEnabled", "tempCloseIfEnabled"),
        ],
    )
    async def test_temperature_keys_are_renamed(self, read_name: str, write_name: str) -> None:
        client, session = _client()
        await client.async_set_house_preferences(HOUSE, **{read_name: 68})
        assert session.requests[0]["json"] == {write_name: 68}

    @pytest.mark.parametrize(
        "name",
        [
            "autoVentingEnabled",
            "humidityUpperLimit",
            "humidityLowerLimit",
            "humidityDewPointToggle",
            "humidityDewPointOpenIfEnabled",
            "humidityDewPointCloseIfEnabled",
        ],
    )
    async def test_other_keys_pass_through_unchanged(self, name: str) -> None:
        """The humidity keys look like the temperature ones and behave the
        opposite way. Renaming them 'for consistency' would break them."""
        client, session = _client()
        await client.async_set_house_preferences(HOUSE, **{name: True})
        assert session.requests[0]["json"] == {name: True}

    async def test_write_spelling_is_accepted_directly(self) -> None:
        client, session = _client()
        await client.async_set_house_preferences(HOUSE, tempUpperLimit=68)
        assert session.requests[0]["json"] == {"tempUpperLimit": 68}

    def test_mapping_covers_only_temperature(self) -> None:
        assert set(PREFERENCE_WRITE_KEYS) == {
            "temperatureUpperLimit",
            "temperatureLowerLimit",
            "temperatureOpenIfEnabled",
            "temperatureCloseIfEnabled",
        }


class TestBatching:
    async def test_several_keys_go_in_one_request(self) -> None:
        """The app posts both ends of a range together. Splitting them would
        leave the house transiently holding lower > upper."""
        client, session = _client()
        await client.async_set_house_preferences(
            HOUSE, temperatureLowerLimit=65, temperatureUpperLimit=77
        )
        assert len(session.requests) == 1
        assert session.requests[0]["json"] == {"tempLowerLimit": 65, "tempUpperLimit": 77}

    async def test_translation_applies_to_every_key_in_a_batch(self) -> None:
        client, session = _client()
        await client.async_set_house_preferences(
            HOUSE, temperatureUpperLimit=68, humidityLowerLimit=38
        )
        assert session.requests[0]["json"] == {"tempUpperLimit": 68, "humidityLowerLimit": 38}

    async def test_path_and_method(self) -> None:
        client, session = _client()
        await client.async_set_auto_venting(HOUSE, True)
        request = session.requests[0]
        assert request["method"] == "POST"
        assert request["url"].endswith(f"/houses/{HOUSE}/preferences")
        assert request["json"] == {"autoVentingEnabled": True}

    async def test_empty_is_rejected(self) -> None:
        client, _ = _client()
        with pytest.raises(ValueError):
            await client.async_set_house_preferences(HOUSE)


class TestFalseIsAValue:
    """`prefs.get(k) or state.get(k)` reads a legitimate False as absent.

    That turned "auto-venting is off" into "auto-venting is unknown", which in
    Home Assistant is an unavailable entity rather than an off one.
    """

    @pytest.mark.parametrize(
        "field", ["auto_venting_enabled", "away_mode", "open_condition_met"]
    )
    def test_false_survives_parsing(self, field: str) -> None:
        house = House.parse(
            {
                "id": HOUSE,
                "preferences": {"autoVentingEnabled": False, "openConditionMet": False},
                "state": {"awayModeIsActive": False},
            }
        )
        assert getattr(house, field) is False

    def test_absent_is_still_none(self) -> None:
        house = House.parse({"id": HOUSE})
        assert house.auto_venting_enabled is None
        assert house.away_mode is None


class TestComplementaryEndpoints:
    """`GET /houses` fills `state` and nulls `preferences`; `GET /houses/{id}`
    does the reverse. A parser that reads only one of them loses fields."""

    def test_state_only_payload(self) -> None:
        """Shape of `GET /houses`."""
        house = House.parse(
            {"id": HOUSE, "preferences": None, "state": {"awayModeIsActive": True}}
        )
        assert house.away_mode is True

    def test_preferences_only_payload(self) -> None:
        """Shape of `GET /houses/{id}` and SignalR `PreferencesUpdated`."""
        house = House.parse(
            {
                "id": HOUSE,
                "state": None,
                "preferences": {"autoVentingEnabled": True, "openConditionMet": True},
            }
        )
        assert house.auto_venting_enabled is True
        assert house.open_condition_met is True


class TestPreferencesUpdatedPush:
    def test_parses_a_real_frame(self) -> None:
        """`PreferencesUpdated` carries assets: null. Parsing must not present
        that as "the house has no windows"."""
        from marvin_connected_home.realtime import _parse_houses

        payload = json.dumps(
            {
                "data": [
                    {
                        "id": HOUSE,
                        "name": "Inca",
                        "state": None,
                        "assets": None,
                        "preferences": {
                            "temperatureUpperLimit": 68,
                            "autoVentingEnabled": False,
                            "openConditionMet": False,
                        },
                    }
                ]
            }
        )
        # arguments[0] is a JSON *string*, so the frame decodes twice.
        houses = _parse_houses([payload])
        assert len(houses) == 1
        assert houses[0].house_id == HOUSE
        assert houses[0].auto_venting_enabled is False
        assert houses[0].preferences["temperatureUpperLimit"] == 68
        assert houses[0].assets == []
