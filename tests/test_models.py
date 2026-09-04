"""Tests for parsing, concentrating on the API's sharper edges."""

from __future__ import annotations

from datetime import timedelta

import pytest

from marvin_connected_home.const import SENTINEL_DOUBLE, SENTINEL_INT, denull
from marvin_connected_home.models import Asset, Environment, Firmware, House, _dt, _int, _num


class TestSentinels:
    """The API returns type minimums instead of null for absent numerics.

    Letting one through is not cosmetic: -1.79e308 recorded as a temperature
    permanently corrupts long-term statistics downstream.
    """

    @pytest.mark.parametrize(
        "value",
        [
            SENTINEL_DOUBLE,
            SENTINEL_INT,
            float(SENTINEL_INT),  # int sentinel in a float field: outdoorHumidity
            -1.7976931348623157e308,
        ],
    )
    def test_sentinels_become_none(self, value: float) -> None:
        assert denull(value) is None

    @pytest.mark.parametrize("value", [0, -1, 0.0, -40.0, 100, 23.5, -2147483647])
    def test_real_values_survive(self, value: float) -> None:
        """Notably -40 (a legitimate temperature) and the value adjacent to the sentinel."""
        assert denull(value) == value

    @pytest.mark.parametrize("value", ["nan", "inf", "-inf", float("nan"), float("inf"), 10**400])
    def test_non_finite_and_oversized_become_none(self, value: object) -> None:
        # float() accepts these; int() and the recorder do not.
        assert _num(value) is None
        assert _int(value) is None

    def test_naive_timestamp_is_treated_as_utc(self) -> None:
        parsed = _dt("2026-07-27T02:19:07")
        assert parsed is not None
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == timedelta(0)

    def test_aware_timestamp_is_kept(self) -> None:
        parsed = _dt("2026-07-27T02:19:07+02:00")
        assert parsed is not None
        assert parsed.utcoffset() == timedelta(hours=2)

    def test_booleans_are_not_numerics(self) -> None:
        assert denull(True) is True
        assert denull(False) is False

    def test_unknown_string_becomes_none(self) -> None:
        assert denull("Unknown") is None
        assert denull("Partly cloudy") == "Partly cloudy"

    def test_environment_all_sentinel(self) -> None:
        """The observed real-world case: every field absent."""
        env = Environment.parse(
            {
                "indoorTemperature": SENTINEL_DOUBLE,
                "indoorHumidity": SENTINEL_DOUBLE,
                "outdoorHumidity": float(SENTINEL_INT),
                "indoorVOC": SENTINEL_INT,
                "isRaining": SENTINEL_INT,
                "outdoorConditionsDesc": "Unknown",
            }
        )
        assert env.indoor_temperature is None
        assert env.indoor_humidity is None
        assert env.outdoor_humidity is None
        assert env.indoor_voc is None
        assert env.is_raining is None
        assert env.outdoor_conditions is None


class TestFirmware:
    def test_components_are_kept_distinct(self) -> None:
        """Reference hardware genuinely reports different versions per board."""
        fw = Firmware.parse(
            {
                "wcBfirmwareVersion": "04.09.00",
                "onUnitFirmwareVersion": "03.02.00",
                "rainSensorFirmwareVersion": "03.02.00",
                "mcBfirmwareVersion": "03.01.00",
                "remoteFirmwareVersion": "",
            }
        )
        assert fw.window_control_board == "04.09.00"
        assert fw.on_unit == "03.02.00"
        assert fw.motor_control_board == "03.01.00"
        assert fw.remote is None, "empty version should not be reported"
        assert "remote" not in fw.as_dict()
        assert len(fw.as_dict()) == 4


class TestAsset:
    def _window(self) -> dict:
        return {
            "id": "Asset_169dba5d",
            "name": "Primary Awning",
            "assetType": "window",
            "otaOptIn": True,
            "errors": {"errorCount": 0},
            "devices": [
                {
                    "id": "eval3-0123456789ABCDEF01234567",
                    "configSettings": {
                        "hA2Position": "20",
                        "hA3Position": "60",
                        "hA4Position": "100",
                        "closeWhenRain": "true",
                        "buzzerDisabled": "false",
                        "oucLEDEnabled": "true",
                    },
                    "state": {
                        "boardType": "CAAWNE",
                        "sashInstalled": True,
                        "shadeInstalled": False,
                        "sashOpen": 0,
                        "targetSashPercent": 0,
                        "isSashOpen": False,
                        "windowLocked": True,
                        "sensorDetectedRain": True,
                        "wiFiRSSI": -53,
                        "wcBfirmwareVersion": "04.09.00",
                        "networkInfo": {"mac": "00:11:22:33:44:55", "ipaddress": "10.0.2.231"},
                    },
                    "status": {"deviceOnline": True, "lastHeartbeat": "2026-07-27T02:19:07"},
                }
            ],
        }

    def test_parses_reference_window(self) -> None:
        asset = Asset.parse(self._window())
        device = asset.primary
        assert device is not None
        assert asset.name == "Primary Awning"
        assert device.sash_position == 0
        assert device.locked is True
        assert device.rain_detected is True
        assert device.wifi_rssi == -53
        assert device.network.mac == "00:11:22:33:44:55"
        assert device.last_heartbeat is not None

    def test_stringified_booleans_from_configsettings(self) -> None:
        """setconfig round-trips booleans as "true"/"false" strings."""
        device = Asset.parse(self._window()).primary
        assert device is not None
        assert device.close_when_raining is True
        assert device.buzzer_disabled is False
        assert device.led_enabled is True

    def test_contact_positions(self) -> None:
        device = Asset.parse(self._window()).primary
        assert device is not None
        assert device.contact_positions.position_1 == 20
        assert device.contact_positions.position_2 == 60
        assert device.contact_positions.position_3 == 100

    def test_capabilities_gate_on_installed_flags(self) -> None:
        device = Asset.parse(self._window()).primary
        assert device is not None
        assert device.capabilities.sash is True
        assert device.capabilities.shade is False
        assert device.capabilities.led is False

    def test_missing_fields_do_not_raise(self) -> None:
        """Hardware we cannot test against must degrade, not explode."""
        asset = Asset.parse({"id": "Asset_x", "assetType": "skylight"})
        assert asset.primary is None
        assert asset.name is None

    def test_device_with_empty_state(self) -> None:
        asset = Asset.parse({"id": "Asset_x", "devices": [{"id": "dev1"}]})
        device = asset.primary
        assert device is not None
        assert device.sash_position is None
        assert device.capabilities.sash is False


class TestHouse:
    """``GET /houses/{id}`` shape, as actually returned by the API."""

    def _house(self) -> dict:
        return {
            "id": "House_71ae0033",
            "name": "Inca",
            "type": "house",
            "zipCode": "80303",
            "groupStates": {"hasSash": True, "sashOpen": False, "windowLocked": True},
            "preferences": {"autoVentingEnabled": False, "temperatureUpperLimit": 24},
            "environment": {
                "indoorTemperature": SENTINEL_DOUBLE,
                "outdoorTemperature": 18.5,
                "indoorCO2": SENTINEL_INT,
                "outdoorConditionsDesc": "Unknown",
            },
            # Only stubs here -- the full tree comes from a separate endpoint.
            "assets": [{"id": "Asset_1", "name": "Kyra"}],
        }

    def test_house_level_fields(self) -> None:
        house = House.parse(self._house())
        assert house.name == "Inca"
        assert house.zip_code == "80303", "zipCode sits at house root, not in preferences"
        assert house.auto_venting_enabled is False
        assert house.preferences["temperatureUpperLimit"] == 24
        assert house.group_states["hasSash"] is True

    def test_environment_read_from_nested_object(self) -> None:
        env = House.parse(self._house()).environment
        assert env.outdoor_temperature == 18.5
        assert env.indoor_temperature is None, "sentinel must not survive"
        assert env.indoor_co2 is None
        assert env.outdoor_conditions is None
        assert env.populated() == {"outdoor_temperature": 18.5}

    def test_stub_assets_used_when_no_asset_payload(self) -> None:
        house = House.parse(self._house())
        assert [a.asset_id for a in house.assets] == ["Asset_1"]
        assert house.assets[0].primary is None, "a stub carries no device"

    def test_full_assets_override_stubs(self) -> None:
        """The separate assets endpoint supplies the real device tree."""
        full = [
            {
                "id": "Asset_1",
                "name": "Kyra",
                "assetType": "window",
                "devices": [{"id": "eval3-abc", "state": {"sashOpen": 40, "sashInstalled": True}}],
            }
        ]
        house = House.parse(self._house(), assets=full)
        assert len(house.assets) == 1
        device = house.assets[0].primary
        assert device is not None
        assert device.sash_position == 40
        assert device.capabilities.sash is True

    def test_environment_inline_at_root(self) -> None:
        """SignalR and older payloads inline the readings instead of nesting."""
        house = House.parse({"id": "House_x", "outdoorTemperature": 11.0})
        assert house.environment.outdoor_temperature == 11.0

    def test_empty_house(self) -> None:
        house = House.parse({"id": "House_x"})
        assert house.assets == []
        assert house.environment.indoor_temperature is None
        assert house.environment.populated() == {}
