"""Typed models.

Parsing is deliberately defensive: every field is optional, unknown asset types
are preserved rather than rejected, and all numerics pass through
:func:`~marvin_connected_home.const.denull`. The API has already demonstrated
inconsistent typing between sibling fields, so nothing here assumes a shape it
has not been given.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .const import denull


def _num(raw: Any) -> float | None:
    """Coerce to a number, tolerating the string form.

    ``configSettings`` returns everything as strings -- ``"20"`` for a contact
    position -- because that is how ``setconfig`` writes them, while ``state``
    returns real JSON numbers. Both reach this function.
    """
    value = denull(raw)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            parsed = float(value)
        except OverflowError:  # an int too large for a float is not a reading
            return None
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    # ``float()`` happily produces nan and inf from the strings "nan" and
    # "inf"; neither is a measurement, and either would crash ``int()``.
    if not math.isfinite(parsed):
        return None
    # A sentinel can arrive in string form too; re-check after parsing.
    return None if denull(parsed) is None else parsed


def _int(raw: Any) -> int | None:
    value = _num(raw)
    return None if value is None else int(value)


def _bool(raw: Any) -> bool | None:
    """Coerce a value that may be a real bool or a stringified one.

    ``setconfig`` round-trips booleans as the strings ``"true"``/``"false"``,
    while ``/houses`` returns real JSON booleans. Both appear in practice.
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
    return None


def _str(raw: Any) -> str | None:
    value = denull(raw)
    return value if isinstance(value, str) else None


def _dt(raw: Any) -> datetime | None:
    """Parse an API timestamp, always returning an aware datetime.

    The API writes naive ISO 8601 (``2026-07-27T02:19:07``). Verified
    empirically to be UTC: heartbeats track wall-clock UTC to within minutes on
    a live install, where naive *local* times would sit hours in the past.
    """
    text = _str(raw)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(slots=True)
class Firmware:
    """The several independent firmware versions a device reports.

    These genuinely differ from each other -- on reference hardware the window
    control board was 04.09.00 while the on-unit control was 03.02.00 -- so
    collapsing them to one number would mislead anyone diagnosing
    board-specific behaviour.
    """

    window_control_board: str | None = None
    on_unit: str | None = None
    rain_sensor: str | None = None
    motor_control_board: str | None = None
    remote: str | None = None
    track: str | None = None

    @classmethod
    def parse(cls, state: dict[str, Any]) -> Firmware:
        # Endpoints disagree on casing: /assets/{id} sends ``WCBfirmwareVersion``
        # while SignalR sends ``wcBfirmwareVersion``. Look up case-insensitively
        # rather than betting on either.
        lowered = {k.lower(): v for k, v in state.items()}

        def pick(name: str) -> str | None:
            return _str(lowered.get(name.lower()))

        return cls(
            window_control_board=pick("wcBfirmwareVersion"),
            on_unit=pick("onUnitFirmwareVersion"),
            rain_sensor=pick("rainSensorFirmwareVersion"),
            motor_control_board=pick("mcBfirmwareVersion"),
            remote=pick("remoteFirmwareVersion"),
            track=pick("firmwareTrack"),
        )

    def as_dict(self) -> dict[str, str]:
        """Only the components that actually reported a version."""
        pairs = {
            "window_control_board": self.window_control_board,
            "on_unit": self.on_unit,
            "rain_sensor": self.rain_sensor,
            "motor_control_board": self.motor_control_board,
            "remote": self.remote,
            "track": self.track,
        }
        return {k: v for k, v in pairs.items() if v}


@dataclass(slots=True)
class Capabilities:
    """What this device actually has fitted.

    Consumers must gate feature exposure on these rather than assuming, so that
    skylights, multi-slide doors and privacy glass degrade to "absent" instead
    of erroring.
    """

    sash: bool = False
    shade: bool = False
    led: bool = False
    privacy: bool = False
    tinting: bool = False
    auto_tint: bool = False
    ebrake: bool = False
    closed_sensor: bool = False
    manual_lock_sensor: bool = False

    @classmethod
    def parse(cls, state: dict[str, Any]) -> Capabilities:
        def flag(*keys: str) -> bool:
            return any(_bool(state.get(k)) for k in keys)

        return cls(
            sash=flag("sashInstalled", "hasSash"),
            shade=flag("shadeInstalled", "hasShade"),
            led=flag("ledInstalled", "hasLed"),
            privacy=flag("hasPrivacy"),
            tinting=flag("hasTinting"),
            auto_tint=flag("hasAutoTint"),
            ebrake=flag("hasEBrakeInstalled"),
            closed_sensor=flag("closedSenEnabled"),
            manual_lock_sensor=flag("manLockSenEnabled"),
        )


@dataclass(slots=True)
class NetworkInfo:
    mac: str | None = None
    ip_address: str | None = None
    connection_type: str | None = None
    ip_assignment: str | None = None

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> NetworkInfo:
        raw = raw or {}
        return cls(
            mac=_str(raw.get("mac")),
            ip_address=_str(raw.get("ipaddress")),
            connection_type=_str(raw.get("connectionType")),
            ip_assignment=_str(raw.get("ipassignment")),
        )


@dataclass(slots=True)
class ContactPositions:
    """Dry-contact stop positions, as percentages.

    Firmware 4.x expresses these as percent; older documentation described them
    in degrees. The mapping from these keys to physical terminals is *not*
    documented -- see DESIGN.md. Treat as suggestions to be confirmed against
    the user's own wiring, never as ground truth.
    """

    position_1: int | None = None  # assumed terminal 5
    position_2: int | None = None  # assumed terminal 4
    position_3: int | None = None  # assumed terminal 3

    @classmethod
    def parse(cls, config: dict[str, Any]) -> ContactPositions:
        return cls(
            position_1=_int(config.get("hA2Position")),
            position_2=_int(config.get("hA3Position")),
            position_3=_int(config.get("hA4Position")),
        )


@dataclass(slots=True)
class Device:
    """A physical controller inside an asset."""

    device_id: str
    """Internal id, ``eval3-`` followed by hex. Required by the OTA endpoint --
    which will *not* accept the asset id."""

    board_type: str | None = None
    online: bool | None = None
    firmware: Firmware = field(default_factory=Firmware)
    capabilities: Capabilities = field(default_factory=Capabilities)
    network: NetworkInfo = field(default_factory=NetworkInfo)
    contact_positions: ContactPositions = field(default_factory=ContactPositions)

    sash_position: int | None = None
    target_sash_position: int | None = None
    sash_open: bool | None = None
    locked: bool | None = None
    rain_detected: bool | None = None
    close_when_raining: bool | None = None
    ebrake_triggered: bool | None = None
    on_battery: bool | None = None
    closed_sensor: bool | None = None
    buzzer_disabled: bool | None = None
    led_enabled: bool | None = None
    wifi_rssi: int | None = None
    last_heartbeat: datetime | None = None
    last_command: datetime | None = None

    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Device:
        state = raw.get("state") or {}
        status = raw.get("status") or {}
        config = raw.get("configSettings") or {}

        return cls(
            device_id=str(raw.get("id") or ""),
            board_type=_str(state.get("boardType")),
            online=_bool(status.get("deviceOnline")),
            firmware=Firmware.parse(state),
            capabilities=Capabilities.parse(state),
            network=NetworkInfo.parse(state.get("networkInfo")),
            contact_positions=ContactPositions.parse(config),
            sash_position=_int(state.get("sashOpen")),
            target_sash_position=_int(state.get("targetSashPercent")),
            sash_open=_bool(state.get("isSashOpen")),
            locked=_bool(state.get("windowLocked")),
            rain_detected=_bool(state.get("sensorDetectedRain")),
            # Present at device level as a bool and in configSettings as a
            # string, under two different spellings.
            close_when_raining=_bool(state.get("closeWhenRaining"))
            if state.get("closeWhenRaining") is not None
            else _bool(config.get("closeWhenRain")),
            ebrake_triggered=_bool(state.get("eBrakeStatus")),
            on_battery=_bool(state.get("onBattery")),
            closed_sensor=_bool(state.get("closedSensor")),
            buzzer_disabled=_bool(config.get("buzzerDisabled")),
            led_enabled=_bool(config.get("oucLEDEnabled")),
            wifi_rssi=_int(state.get("wiFiRSSI")),
            last_heartbeat=_dt(status.get("lastHeartbeat")),
            last_command=_dt(status.get("lastCommandReceived")),
            raw=raw,
        )


@dataclass(slots=True)
class Asset:
    """A window, skylight, door or privacy-glass unit."""

    asset_id: str
    name: str | None = None
    asset_type: str | None = None
    ota_opt_in: bool | None = None
    error_count: int | None = None
    devices: list[Device] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Asset:
        return cls(
            asset_id=str(raw.get("id") or ""),
            name=_str(raw.get("name")),
            asset_type=_str(raw.get("assetType")),
            ota_opt_in=_bool(raw.get("otaOptIn")),
            error_count=_int((raw.get("errors") or {}).get("errorCount")),
            devices=[
                Device.parse(d) for d in (raw.get("devices") or []) if isinstance(d, dict)
            ],
            raw=raw,
        )

    @property
    def primary(self) -> Device | None:
        """The device carrying this asset's state.

        Assets seen so far hold exactly one device; this returns the first and
        tolerates the multi-device case rather than assuming it away.
        """
        return self.devices[0] if self.devices else None


def merge_assets(existing: Asset, pushed: Asset) -> Asset:
    """Merge a pushed asset update over a cached one, field-preservingly.

    API.md records ``AssetUpdated`` as carrying the full asset, but that has
    only been observed, never guaranteed -- and ``GET /houses/{id}`` already
    demonstrates that Marvin sends *stub* assets in some contexts. If a push
    ever arrives without ``configSettings`` or ``status``, replacing the cached
    asset wholesale would flip contact positions, config switches and
    online-status to unknown until the next poll repairs them.

    So: pushed values win key-by-key, but sections absent from the push retain
    their cached values. Devices are matched by id; cached devices missing from
    the push entirely are kept. Merging works on the ``raw`` payloads and
    re-parses, so every model invariant (sentinels, casing) still applies.
    """
    if not existing.raw:
        return pushed
    if not pushed.raw:
        # Nothing to merge in; keeping the cache is the safe direction.
        return existing

    merged = {**existing.raw, **pushed.raw}

    cached_devices = {
        device.get("id"): device
        for device in existing.raw.get("devices") or []
        if isinstance(device, dict)
    }
    devices: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for pushed_device in pushed.raw.get("devices") or []:
        if not isinstance(pushed_device, dict):
            continue
        device_id = pushed_device.get("id")
        seen.add(device_id)
        cached = cached_devices.get(device_id)
        if cached is None:
            devices.append(pushed_device)
            continue
        merged_device = {**cached, **pushed_device}
        # The stateful sections merge key-wise: a push that carries only a few
        # state keys must not erase the rest.
        for section in ("state", "status", "configSettings"):
            old_section = cached.get(section)
            new_section = pushed_device.get(section)
            if isinstance(old_section, dict) and isinstance(new_section, dict):
                merged_device[section] = {**old_section, **new_section}
        devices.append(merged_device)
    devices.extend(
        device for device_id, device in cached_devices.items() if device_id not in seen
    )
    merged["devices"] = devices

    return Asset.parse(merged)


@dataclass(slots=True)
class Environment:
    """House-level climate readings.

    Every field here was a sentinel on reference hardware, with auto-venting
    disabled. Whether that is cause or coincidence is unresolved -- see
    DESIGN.md. Fields are therefore expected to be ``None`` and consumers must
    handle that as the normal case, not an error.
    """

    indoor_temperature: float | None = None
    indoor_humidity: float | None = None
    indoor_dew_point: float | None = None
    indoor_co2: float | None = None
    indoor_voc: float | None = None
    indoor_pm25: float | None = None
    indoor_air_quality: float | None = None
    outdoor_temperature: float | None = None
    outdoor_humidity: float | None = None
    outdoor_dew_point: float | None = None
    outdoor_air_quality: float | None = None
    outdoor_conditions: str | None = None
    is_raining: bool | None = None

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Environment:
        rain = denull(raw.get("isRaining"))
        return cls(
            indoor_temperature=_num(raw.get("indoorTemperature")),
            indoor_humidity=_num(raw.get("indoorHumidity")),
            indoor_dew_point=_num(raw.get("indoorDewPoint")),
            indoor_co2=_num(raw.get("indoorCO2")),
            indoor_voc=_num(raw.get("indoorVOC")),
            indoor_pm25=_num(raw.get("indoorPM25")),
            indoor_air_quality=_num(raw.get("indoorAirQuality")),
            outdoor_temperature=_num(raw.get("outdoorTemperature")),
            outdoor_humidity=_num(raw.get("outdoorHumidity")),
            outdoor_dew_point=_num(raw.get("outdoorDewPoint")),
            outdoor_air_quality=_num(raw.get("outdoorAirQuality")),
            outdoor_conditions=_str(raw.get("outdoorConditionsDesc")),
            is_raining=None if rain is None else bool(rain),
        )

    def populated(self) -> dict[str, float | str | bool]:
        """Only the readings that actually carried data."""
        return {
            name: value
            for name in self.__dataclass_fields__
            if (value := getattr(self, name)) is not None
        }


@dataclass(slots=True)
class House:
    house_id: str
    name: str | None = None
    zip_code: str | None = None
    auto_venting_enabled: bool | None = None
    away_mode: bool | None = None
    open_condition_met: bool | None = None
    environment: Environment = field(default_factory=Environment)
    assets: list[Asset] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    group_states: dict[str, Any] = field(default_factory=dict)
    preferences: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any], assets: list[dict[str, Any]] | None = None) -> House:
        """Parse a house.

        ``GET /houses/{id}`` returns house-level data with only *stub* assets
        (``{id, name}``); the full asset tree comes from
        ``GET /houses/{id}/assets``. Pass that payload as *assets* to get a
        fully populated house, or omit it for house-level data only.
        """
        prefs = raw.get("preferences") or {}
        # The list and detail endpoints are complementary rather than
        # overlapping: `GET /houses` populates `state` and nulls `preferences`,
        # `GET /houses/{id}` does the reverse, and SignalR's
        # `PreferencesUpdated` sends preferences with `state` null. So every
        # source has to be consulted and none can be assumed present.
        state = raw.get("state") or {}
        environment = raw.get("environment")
        # Older payloads (and SignalR) inline the readings at house level.
        env_source = environment if isinstance(environment, dict) else raw

        asset_records = assets if assets is not None else (raw.get("assets") or [])

        def _first(key: str) -> Any:
            """First non-None of preferences / state / top level.

            Not `a or b or c`: these are booleans, so a legitimate False would
            fall through to the next source and read as None.
            """
            for source in (prefs, state, raw):
                if (value := source.get(key)) is not None:
                    return value
            return None

        return cls(
            house_id=str(raw.get("id") or raw.get("houseId") or ""),
            name=_str(raw.get("name")),
            zip_code=_str(raw.get("zipCode")),
            auto_venting_enabled=_bool(_first("autoVentingEnabled")),
            away_mode=_bool(_first("awayModeIsActive")),
            open_condition_met=_bool(_first("openConditionMet")),
            environment=Environment.parse(env_source),
            assets=[
                asset
                for item in asset_records
                if isinstance(item, dict) and (asset := Asset.parse(item)).asset_id
            ],
            group_states=raw.get("groupStates") or {},
            preferences=prefs,
            raw=raw,
        )
