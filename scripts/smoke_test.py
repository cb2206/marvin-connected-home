#!/usr/bin/env python3
"""Read-only smoke test against a live Marvin account.

Exercises the client end to end without touching any device: no commands, no
config writes, nothing that moves a window.

    MARVIN_ACCESS_TOKEN=... python scripts/smoke_test.py

or, to also exercise refresh:

    MARVIN_REFRESH_TOKEN=... python scripts/smoke_test.py

Tokens are read from the environment and never printed.
"""

from __future__ import annotations

import asyncio
import os
import sys

import aiohttp

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "src"))

from marvin_connected_home import (
    B2CTokenProvider,
    MarvinClient,
    MarvinError,
    MarvinRealtime,
    StaticTokenProvider,
)

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"
results: list[tuple[str, str, str]] = []


def record(name: str, status: str, detail: str = "") -> None:
    results.append((name, status, detail))
    print(f"  [{status}] {name}{': ' + detail if detail else ''}", flush=True)


async def main() -> int:
    access = os.environ.get("MARVIN_ACCESS_TOKEN", "").strip()
    refresh = os.environ.get("MARVIN_REFRESH_TOKEN", "").strip()
    if not access and not refresh:
        print("Set MARVIN_ACCESS_TOKEN and/or MARVIN_REFRESH_TOKEN", file=sys.stderr)
        return 2

    async with aiohttp.ClientSession() as session:
        provider = (
            B2CTokenProvider(session, refresh_token=refresh, access_token=access or None)
            if refresh
            else StaticTokenProvider(access)
        )

        # --- refresh ------------------------------------------------------
        print("\nAuth")
        if refresh:
            try:
                await provider.async_refresh()  # type: ignore[union-attr]
                record("refresh token exchange", PASS, "new access token issued")
            except MarvinError as err:
                record("refresh token exchange", FAIL, str(err))
        else:
            record("refresh token exchange", SKIP, "no MARVIN_REFRESH_TOKEN set")

        client = MarvinClient(session, provider)

        # --- auth header shape --------------------------------------------
        try:
            single_ok = await client.async_probe_auth_header()
            record(
                "single 'Bearer' header accepted",
                PASS if single_ok else FAIL,
                "spec-correct form works" if single_ok else "API requires the doubled scheme",
            )
        except MarvinError as err:
            record("single 'Bearer' header accepted", FAIL, str(err))
            return 1

        # --- reads ---------------------------------------------------------
        print("\nREST")
        try:
            user = await client.async_get_user()
            record("GET /users", PASS, f"{len(user)} top-level keys")
        except MarvinError as err:
            record("GET /users", FAIL, str(err))

        try:
            defaults = await client.async_get_defaults()
            keys = _flatten_keys(defaults)
            unit_keys = [k for k in keys if "unit" in k.lower() or "temp" in k.lower()]
            record(
                "GET /defaults",
                PASS,
                f"unit-ish keys: {unit_keys[:5]}" if unit_keys else "no unit keys found",
            )
        except MarvinError as err:
            record("GET /defaults", FAIL, str(err))

        try:
            houses = await client.async_get_houses()
            record("GET /houses", PASS, f"{len(houses)} house(s)")
        except MarvinError as err:
            record("GET /houses", FAIL, str(err))
            return 1

        house_id = _first_id(houses)
        if not house_id:
            record("house id discovery", FAIL, "no id in /houses payload")
            return 1

        try:
            house = await client.async_get_house(house_id)
            record("GET /houses/{id} + parse", PASS, f"{len(house.assets)} asset(s)")
        except MarvinError as err:
            record("GET /houses/{id} + parse", FAIL, str(err))
            return 1

        # --- model integrity -----------------------------------------------
        print("\nModel")
        for asset in house.assets:
            device = asset.primary
            if device is None:
                record(f"asset {asset.name!r}", FAIL, "no device parsed")
                continue
            record(
                f"asset {asset.name!r}",
                PASS,
                f"pos={device.sash_position}% locked={device.locked} "
                f"online={device.online} rssi={device.wifi_rssi} "
                f"fw={device.firmware.window_control_board}",
            )

        sentinel_leaks = _find_sentinels(house)
        record(
            "no sentinel values leaked into models",
            PASS if not sentinel_leaks else FAIL,
            "clean" if not sentinel_leaks else f"leaked: {sentinel_leaks}",
        )

        env = house.environment
        populated = list(env.populated())
        record(
            "environment sensors",
            PASS,
            f"populated: {populated}" if populated else "all absent (expected on this account)",
        )

        if house.assets:
            try:
                config = await client.async_get_config(house.assets[0].asset_id)
                record("GET /requestconfig/{asset}", PASS, f"{len(_flatten_keys(config))} keys")
            except MarvinError as err:
                record("GET /requestconfig/{asset}", FAIL, str(err))

        # --- realtime -------------------------------------------------------
        print("\nRealtime")
        realtime = MarvinRealtime(session, provider)
        seen: list[str] = []
        realtime.on_raw_message(lambda target, _args: seen.append(target))
        try:
            await realtime.async_start()
            await asyncio.sleep(20)
            record("SignalR connect + handshake", PASS, "connected without error")
            record(
                "SignalR messages received",
                PASS if seen else SKIP,
                f"targets: {sorted(set(seen))}" if seen else "none in 20s (idle house is normal)",
            )
        except Exception as err:
            record("SignalR connect + handshake", FAIL, str(err))
        finally:
            await realtime.async_stop()

    print("\n" + "-" * 60)
    failed = [r for r in results if r[1] == FAIL]
    print(f"{sum(1 for r in results if r[1] == PASS)} passed, "
          f"{len(failed)} failed, {sum(1 for r in results if r[1] == SKIP)} skipped")
    return 1 if failed else 0


def _flatten_keys(obj: object, prefix: str = "") -> list[str]:
    keys: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            keys.append(f"{prefix}{key}")
            keys.extend(_flatten_keys(value, f"{prefix}{key}."))
    elif isinstance(obj, list):
        for item in obj[:3]:
            keys.extend(_flatten_keys(item, prefix))
    return keys


def _first_id(houses: list[dict]) -> str | None:
    for house in houses:
        if isinstance(house, dict):
            for key in ("id", "houseId"):
                if house.get(key):
                    return str(house[key])
            data = house.get("data")
            if isinstance(data, list) and data and isinstance(data[0], dict):
                return str(data[0].get("id") or "") or None
    return None


def _find_sentinels(house: object) -> list[str]:
    """Any sentinel surviving into a parsed model is a normalisation bug."""
    leaks: list[str] = []

    def walk(obj: object, path: str) -> None:
        if isinstance(obj, (int, float)) and not isinstance(obj, bool):
            if obj == -2147483648 or float(obj) <= -1.7976931348623157e308 * 0.999:
                leaks.append(path)
        elif hasattr(obj, "__dataclass_fields__"):
            for field in obj.__dataclass_fields__:  # type: ignore[attr-defined]
                if field != "raw":
                    walk(getattr(obj, field), f"{path}.{field}")
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                walk(item, f"{path}[{i}]")

    walk(house, "house")
    return leaks


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
