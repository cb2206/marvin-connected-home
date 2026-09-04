#!/usr/bin/env python3
"""Interactive sign-in, producing a refresh token.

New redirects cannot be registered against Marvin's tenant, so the
authorization code is collected by hand, in two steps.

Step 1 -- get the sign-in URL::

    python scripts/login.py

Step 2 -- sign in, then redeem the address you land on::

    python scripts/login.py --redirect 'https://jwt.ms#code=...'

The PKCE verifier is held in .marvin-pkce.json between the two steps, so this
never depends on interactive stdin (pasting a long URL at an ``input()`` prompt
is unreliable in some terminals).

Recovering the redirect URL is the easy part: the flow redirects to
``https://jwt.ms``, a real Microsoft page that loads in any browser, so the
address bar holds the URL. The page may report that it found no token -- that
is expected, since this is a code flow rather than an implicit one.

PKCE means the code alone is useless to anyone who intercepts it -- only the
verifier stored locally can redeem it. The authorize URL also asks for
``response_mode=fragment``, so the code never reaches jwt.ms's server at all.
Tokens are written to .marvin-tokens.json (mode 0600) and never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
from urllib.parse import parse_qs, urlparse

import aiohttp

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from marvin_connected_home import B2CTokenProvider, MarvinError, generate_pkce_pair
from marvin_connected_home.const import B2C_REDIRECT_URI

PKCE_FILE = pathlib.Path(".marvin-pkce.json")
TOKENS_FILE = pathlib.Path(".marvin-tokens.json")
STATE = "cli"
"""Sent on the authorize call and checked on the way back. With a manual
copy/paste there is no automatic redirect for CSRF to ride, so this is belt
and braces; it does catch pasting the URL from a different sign-in."""


def _write_private(path: pathlib.Path, payload: dict[str, object]) -> None:
    """Write *payload* to *path* with mode 0600, atomically.

    A fresh file is created with the mode already applied, then renamed over
    the target. Opening the target itself with ``O_CREAT`` would only apply the
    mode on creation, so a pre-existing world-readable file would receive the
    secret before any ``chmod`` could repair it.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(payload, indent=2))
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


async def start() -> int:
    verifier, challenge = generate_pkce_pair()
    async with aiohttp.ClientSession() as session:
        url = B2CTokenProvider(session).build_authorization_url(
            B2C_REDIRECT_URI, challenge, state=STATE
        )
    _write_private(PKCE_FILE, {"verifier": verifier})

    print("\n1. Open this URL in your browser and sign in:\n")
    print(url)
    print(
        f"\n2. You will land on {B2C_REDIRECT_URI}. It may say it found no token --"
        "\n   that is expected. Copy the whole address from the address bar.\n"
        "\n3. Then run:\n"
        "\n   python scripts/login.py --redirect '<paste the address here>'\n"
    )
    return 0


async def redeem(redirect: str) -> int:
    if not PKCE_FILE.exists():
        print("No pending sign-in. Run without --redirect first.", file=sys.stderr)
        return 1

    code = _extract_code(redirect)
    if not code:
        print("No ?code= found in that value.", file=sys.stderr)
        if "error" in redirect:
            print(f"It looks like an error response: {redirect}", file=sys.stderr)
        return 1
    returned_state = _extract_param(redirect, "state")
    if returned_state is not None and returned_state != STATE:
        print(
            "That URL came from a different sign-in; run without --redirect again.",
            file=sys.stderr,
        )
        return 1

    verifier = json.loads(PKCE_FILE.read_text())["verifier"]

    async with aiohttp.ClientSession() as session:
        provider = B2CTokenProvider(session)
        try:
            await provider.async_exchange_code(code, verifier, B2C_REDIRECT_URI)
        except MarvinError as err:
            print(f"Code exchange failed: {err}", file=sys.stderr)
            return 1

        if not provider.refresh_token:
            print(
                "Exchange succeeded but no refresh token was issued, so the session "
                "cannot be renewed. Check that 'offline_access' is in the scopes.",
                file=sys.stderr,
            )
            return 1

        _write_private(
            TOKENS_FILE,
            {"refresh_token": provider.refresh_token, "expires_at": provider.expires_at},
        )
        print(f"Signed in. Refresh token written to {TOKENS_FILE} (not printed).")

        # Renewal is the whole reason this script exists -- prove it works now
        # rather than discovering an hour later that it does not.
        try:
            await provider.async_refresh()
        except MarvinError as err:
            print(f"Warning: refresh failed on first use: {err}", file=sys.stderr)
            return 1
        _write_private(
            TOKENS_FILE,
            {"refresh_token": provider.refresh_token, "expires_at": provider.expires_at},
        )
        print("Refresh verified: the session renews without signing in again.")

    PKCE_FILE.unlink(missing_ok=True)
    return 0


def _extract_code(value: str) -> str | None:
    """Accept a full redirect URL, a bare query string, or just the code.

    Reads the fragment as well as the query: the authorize call asks for
    ``response_mode=fragment``, so the redirect looks like
    ``https://jwt.ms#code=...``.
    """
    value = value.strip().strip("'\"")
    if not value:
        return None
    if "=" not in value:
        return value
    return _extract_param(value, "code")


def _extract_param(value: str, name: str) -> str | None:
    parsed = urlparse(value.strip().strip("'\""))
    query = parse_qs(parsed.fragment or parsed.query or value.lstrip("#?"))
    found = query.get(name)
    return found[0] if found else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--redirect",
        help="the https://jwt.ms#code=... address you were redirected to",
    )
    args = parser.parse_args()
    return asyncio.run(redeem(args.redirect) if args.redirect else start())


if __name__ == "__main__":
    sys.exit(main())
