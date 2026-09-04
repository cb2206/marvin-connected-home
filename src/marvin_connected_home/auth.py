"""Authentication against Azure AD B2C.

Design note -- why this is pluggable
------------------------------------
Marvin's B2C policy (``B2C_1A_AuroraSignInRegister``) is an interactive
sign-in/sign-up policy, so the standard flow is authorization-code-with-PKCE
through a browser. We cannot register a redirect URI of our own against
Marvin's tenant, which constrains how the interactive leg can be completed.

What the tenant *does* accept was settled by probing the authorize endpoint,
which validates ``redirect_uri`` before rendering any sign-in page: besides the
app's own ``aurora://login/verify``, the registration includes
``https://jwt.ms``. See :data:`~.const.B2C_REDIRECT_URI`. That is the default
here, because it is a real page every browser can load -- the user copies the
address bar instead of reading a ``Location`` header out of DevTools.

This module separates *obtaining* a token from *using* one:

* :class:`TokenProvider` is the only interface the API client depends on.
* :class:`StaticTokenProvider` makes the library usable with a token acquired
  by any means.
* :class:`B2CTokenProvider` owns refresh, and the code exchange.
* :meth:`B2CTokenProvider.build_authorization_url` supports the interactive leg
  for whichever registered redirect the embedding application prefers.

Not available, and checked rather than assumed:

* **Device authorization grant** (RFC 8628), which would suit headless
  consumers best and which Marvin's own Control4 driver appears to offer. Azure
  AD B2C does not implement it: the policy's OIDC discovery document advertises
  no ``device_authorization_endpoint``. That driver's verification URL and user
  code must therefore be Chowmain's own relay service, holding a registration we
  have no access to.
* **A loopback redirect**, which would let a consumer capture the code with no
  copy/paste at all. Every ``http://localhost`` and ``127.0.0.1`` spelling is
  rejected as unregistered.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlencode

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import (
    B2C_CLIENT_ID,
    B2C_HOST,
    B2C_SCOPES,
    B2C_TENANT_NAME,
    POLICY_SIGN_IN,
    TOKEN_EXPIRY_MARGIN,
    TOKEN_REQUEST_TIMEOUT,
)
from .exceptions import MarvinAuthError, MarvinConnectionError

_LOGGER = logging.getLogger(__name__)


@runtime_checkable
class TokenProvider(Protocol):
    """Supplies a currently-valid access token.

    ``rejected`` is the token a caller just had refused with HTTP 401. A
    provider that can renew must then return a *different* token -- refreshing
    unless another caller already has -- so that one early-invalidated access
    token costs one refresh rather than a full interactive sign-in. Providers
    that cannot renew simply return what they have.
    """

    async def async_get_access_token(self, *, rejected: str | None = None) -> str: ...


class StaticTokenProvider:
    """Wraps a token obtained elsewhere.

    Useful for testing and for consumers that manage the OAuth dance
    themselves. Performs no renewal, so it will start raising once the token
    expires (nominally one hour).
    """

    def __init__(self, access_token: str) -> None:
        self._token = access_token

    async def async_get_access_token(self, *, rejected: str | None = None) -> str:
        return self._token


def generate_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` for PKCE S256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


class B2CTokenProvider:
    """Holds a refresh token and exchanges it for access tokens as needed.

    Parameters
    ----------
    on_refresh_token_update:
        Called with the new refresh token every time it rotates. B2C rotates
        the refresh token on each redemption and the old one must be assumed
        single-use, so a consumer that persists sessions across restarts MUST
        store the value it receives here -- persisting only the token from the
        initial sign-in leaves a stale credential on disk after the first
        renewal. Exceptions raised by the callback are logged and swallowed;
        a broken persistence layer should not take authentication down with it.
    """

    def __init__(
        self,
        session: ClientSession,
        *,
        refresh_token: str | None = None,
        access_token: str | None = None,
        expires_at: float | None = None,
        policy: str = POLICY_SIGN_IN,
        client_id: str = B2C_CLIENT_ID,
        on_refresh_token_update: Callable[[str], None] | None = None,
    ) -> None:
        self._session = session
        self._refresh_token = refresh_token
        self._access_token = access_token
        self._expires_at = expires_at or 0.0
        self._policy = policy
        self._client_id = client_id
        self._on_refresh_token_update = on_refresh_token_update
        self._lock = asyncio.Lock()

    # -- properties for persisting the session --------------------------

    @property
    def refresh_token(self) -> str | None:
        """Persist this. It rotates, so re-read it after every renewal."""
        return self._refresh_token

    @property
    def expires_at(self) -> float:
        return self._expires_at

    # -- interactive leg ------------------------------------------------

    def build_authorization_url(
        self, redirect_uri: str, code_challenge: str, *, state: str | None = None
    ) -> str:
        """Build the B2C authorize URL for an authorization-code + PKCE flow.

        ``redirect_uri`` must be one Marvin's tenant already accepts for this
        client id; we cannot add new ones. See the module docstring.
        """
        query = {
            "client_id": self._client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(B2C_SCOPES),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            # Fragment, not query: a fragment is never sent to the redirect
            # target's server, so with the default `https://jwt.ms` redirect the
            # authorization code stays in the user's browser instead of being
            # handed to Microsoft. The code is single-use and PKCE-bound either
            # way, but there is no reason to disclose it. B2C confirms fragment
            # is supported for this policy.
            "response_mode": "fragment",
        }
        if state:
            query["state"] = state
        return f"{self._authority}/oauth2/v2.0/authorize?{urlencode(query)}"

    async def async_exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str
    ) -> None:
        """Exchange an authorization code for tokens."""
        await self._token_request(
            {
                "grant_type": "authorization_code",
                "client_id": self._client_id,
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
                "scope": " ".join(B2C_SCOPES),
            }
        )

    # -- token lifecycle ------------------------------------------------

    async def async_get_access_token(self, *, rejected: str | None = None) -> str:
        async with self._lock:
            # A rejected token forces a refresh -- unless the token has already
            # rotated since that caller read it, in which case the refresh has
            # been done and every waiter on the lock gets the new one.
            stale = rejected is not None and rejected == self._access_token
            if (
                not stale
                and self._access_token
                and time.time() < self._expires_at - TOKEN_EXPIRY_MARGIN
            ):
                return self._access_token
            if not self._refresh_token:
                raise MarvinAuthError(
                    "No valid access token and no refresh token available; "
                    "interactive sign-in is required"
                )
            await self._async_refresh_locked()
            assert self._access_token is not None
            return self._access_token

    async def async_refresh(self) -> None:
        async with self._lock:
            await self._async_refresh_locked()

    async def _async_refresh_locked(self) -> None:
        if not self._refresh_token:
            raise MarvinAuthError("No refresh token available")
        await self._token_request(
            {
                "grant_type": "refresh_token",
                "client_id": self._client_id,
                "refresh_token": self._refresh_token,
                "scope": " ".join(B2C_SCOPES),
            }
        )

    @property
    def _authority(self) -> str:
        return f"{B2C_HOST}/{B2C_TENANT_NAME}.onmicrosoft.com/{self._policy}"

    async def _token_request(self, data: dict[str, str]) -> None:
        url = f"{self._authority}/oauth2/v2.0/token"
        try:
            async with self._session.post(
                url, data=data, timeout=ClientTimeout(total=TOKEN_REQUEST_TIMEOUT)
            ) as response:
                status = response.status
                text = await response.text()
        except TimeoutError as err:
            raise MarvinConnectionError(
                f"Token endpoint timed out after {TOKEN_REQUEST_TIMEOUT}s"
            ) from err
        except ClientError as err:
            raise MarvinConnectionError(f"Could not reach the token endpoint: {err}") from err

        body = _json_object(text)
        if body is None:
            # Not B2C talking: an HTML error page from a front door, a captive
            # portal, an empty 502. Whatever it is, it says nothing about the
            # credential, so it must not become a reauth prompt.
            raise MarvinConnectionError(
                f"Token endpoint returned a non-JSON response ({status})"
            )
        if status != 200:
            detail = body.get("error_description") or body.get("error") or "unknown error"
            # A 5xx is B2C having a bad moment and a 429 is it asking for
            # patience; neither is a bad credential. Only the remaining 4xx
            # mean re-authentication could help. Conflating them turns a
            # transient outage into a reauth prompt.
            if status >= 500 or status == 429:
                raise MarvinConnectionError(
                    f"Token endpoint unavailable ({status}): {detail}"
                )
            raise MarvinAuthError(f"Token request failed ({status}): {detail}")

        # Marvin requests only "openid offline_access" -- no resource scope -- so
        # B2C returns an id_token and refresh_token but *no* access_token. The
        # mobile app sends that id_token as its bearer, which is why the token
        # the API accepts carries aud=<client_id> and an emailAddress claim.
        token = body.get("access_token") or body.get("id_token")
        if not token:
            present = ", ".join(sorted(k for k in body if "token" in k.lower())) or "none"
            raise MarvinAuthError(
                "Token response contained neither access_token nor id_token "
                f"(token-ish fields present: {present})"
            )

        self._access_token = token
        # Refresh tokens rotate on use; keep the old one only if none was sent.
        new_refresh = body.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            if self._on_refresh_token_update is not None:
                try:
                    self._on_refresh_token_update(new_refresh)
                except Exception:  # persistence must not break auth
                    _LOGGER.exception("refresh-token persistence callback failed")
        try:
            lifetime = int(body.get("expires_in", 3600))
        except (TypeError, ValueError):
            lifetime = 3600
        self._expires_at = time.time() + lifetime
        _LOGGER.debug("Renewed access token, valid for %ss", lifetime)


def _json_object(text: str) -> dict[str, Any] | None:
    """Decode *text* as a JSON object, or ``None`` if it is anything else."""
    try:
        parsed = json.loads(text) if text.strip() else None
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
