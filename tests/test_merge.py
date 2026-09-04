"""Tests for merging pushed asset updates over cached state.

``AssetUpdated`` has carried the full asset in every capture so far, but the
API has already shown it sends stub assets in other contexts, so the merge must
survive a partial push without flipping cached fields to unknown.
"""

from __future__ import annotations

from marvin_connected_home.models import Asset, merge_assets


def _asset(**overrides: object) -> Asset:
    raw: dict = {
        "id": "asset-1",
        "name": "Primary bedroom",
        "assetType": "window",
        "devices": [
            {
                "id": "eval3-AAA",
                "state": {
                    "sashOpen": 40,
                    "targetSashPercent": 40,
                    "windowLocked": False,
                    "boardType": "wcb",
                },
                "status": {"deviceOnline": True},
                "configSettings": {
                    "hA2Position": "20",
                    "hA3Position": "60",
                    "hA4Position": "100",
                    "closeWhenRain": "true",
                },
            }
        ],
    }
    raw.update(overrides)
    return Asset.parse(raw)


class TestFullPush:
    def test_pushed_values_win(self) -> None:
        cached = _asset()
        pushed = _asset()
        pushed.raw["devices"][0]["state"]["sashOpen"] = 75
        merged = merge_assets(cached, pushed)
        assert merged.primary is not None
        assert merged.primary.sash_position == 75

    def test_result_is_reparsed_not_spliced(self) -> None:
        """The merge works on raw payloads, so sentinel handling still applies."""
        cached = _asset()
        pushed = _asset()
        pushed.raw["devices"][0]["state"]["sashOpen"] = -2147483648  # int sentinel
        merged = merge_assets(cached, pushed)
        assert merged.primary is not None
        assert merged.primary.sash_position is None


class TestPartialPush:
    def test_missing_config_settings_are_retained(self) -> None:
        cached = _asset()
        pushed = _asset()
        del pushed.raw["devices"][0]["configSettings"]
        merged = merge_assets(cached, pushed)
        assert merged.primary is not None
        assert merged.primary.contact_positions.position_1 == 20
        assert merged.primary.close_when_raining is True

    def test_missing_status_is_retained(self) -> None:
        cached = _asset()
        pushed = _asset()
        del pushed.raw["devices"][0]["status"]
        merged = merge_assets(cached, pushed)
        assert merged.primary is not None
        assert merged.primary.online is True

    def test_partial_state_keeps_other_keys(self) -> None:
        """A push carrying only the moving keys must not erase the rest."""
        cached = _asset()
        pushed = _asset()
        pushed.raw["devices"][0]["state"] = {"sashOpen": 10, "targetSashPercent": 0}
        merged = merge_assets(cached, pushed)
        assert merged.primary is not None
        assert merged.primary.sash_position == 10
        assert merged.primary.locked is False  # from the cache
        assert merged.primary.board_type == "wcb"

    def test_stub_asset_keeps_devices(self) -> None:
        """The /houses/{id} stub shape: nothing but id and name."""
        cached = _asset()
        pushed = Asset.parse({"id": "asset-1", "name": "Renamed"})
        merged = merge_assets(cached, pushed)
        assert merged.name == "Renamed"
        assert merged.primary is not None
        assert merged.primary.sash_position == 40


class TestDeviceIdentity:
    def test_unknown_pushed_device_is_added(self) -> None:
        cached = _asset()
        pushed = _asset()
        pushed.raw["devices"].append({"id": "eval3-BBB", "state": {"sashOpen": 5}})
        merged = merge_assets(cached, pushed)
        assert [d.device_id for d in merged.devices] == ["eval3-AAA", "eval3-BBB"]

    def test_cached_device_missing_from_push_is_kept(self) -> None:
        cached = _asset()
        cached.raw["devices"].append({"id": "eval3-BBB", "state": {"sashOpen": 5}})
        cached = Asset.parse(cached.raw)
        pushed = _asset()
        merged = merge_assets(cached, pushed)
        assert [d.device_id for d in merged.devices] == ["eval3-AAA", "eval3-BBB"]


class TestDegenerateInput:
    def test_empty_cached_raw_returns_push(self) -> None:
        pushed = _asset()
        assert merge_assets(Asset(asset_id="asset-1"), pushed) is pushed

    def test_empty_pushed_raw_keeps_cache(self) -> None:
        # A push with nothing in it has nothing to say; discarding the cache
        # for it would blank every entity until the next poll.
        cached = _asset()
        pushed = Asset(asset_id="asset-1")
        assert merge_assets(cached, pushed) is cached
