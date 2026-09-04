"""Constants for the Marvin Connected Home API.

Values here were obtained by reverse-engineering the Marvin Home Android app
(``com.marvin.home``). The API is undocumented and unofficial; see API.md.
"""

from __future__ import annotations

from typing import Final

# --- REST ---------------------------------------------------------------

API_BASE: Final = "https://azapi.marvin.com/mch-prd/1.0"

# --- Azure AD B2C -------------------------------------------------------

B2C_TENANT_NAME: Final = "marvinwindowsb2c"
B2C_TENANT_ID: Final = "96f9eb15-6ccd-4351-9ca0-94cd182c0bdb"
B2C_HOST: Final = f"https://{B2C_TENANT_NAME}.b2clogin.com"

#: Public client id of the Marvin Home mobile app. Not a secret -- it ships in
#: the APK. Reused here because Marvin has no separate registration for
#: third-party clients.
B2C_CLIENT_ID: Final = "0d117826-a605-4d81-999e-ae67e85de895"

POLICY_SIGN_IN: Final = "B2C_1A_AuroraSignInRegister"
POLICY_PASSWORD_RESET: Final = "B2C_1A_AuroraPasswordReset"
POLICY_PROFILE_EDIT: Final = "B2C_1A_AuroraProfileEdit"

#: Exactly what the mobile app requests, captured from its authorize call.
#: ``offline_access`` is why refresh tokens are issued. Note the client id is
#: *not* included as a scope -- B2C still audiences the resulting access token
#: to the client itself, and that is the token the API accepts.
B2C_SCOPES: Final = ("openid", "offline_access")

#: The app's own registered redirect. A custom scheme, so only the mobile app
#: can receive it: a browser asked to follow it shows "this site can't be
#: reached", and Safari discards the address entirely.
B2C_REDIRECT_APP: Final = "aurora://login/verify"

#: The redirect this library uses for the interactive leg.
#:
#: ``https://jwt.ms`` is Microsoft's own token-inspection page, and probing the
#: authorize endpoint shows Marvin's client registration **accepts it** -- B2C
#: validates ``redirect_uri`` before rendering the sign-in page and answers
#: ``AADB2C90006`` for anything unregistered, so the registration can be
#: enumerated without credentials. It is almost certainly a leftover from the
#: portal's "Run user flow" default, but it is registered, and that makes it
#: enormously better to redirect to than a custom scheme:
#:
#: * it is a **real page that loads**, in every browser, so the address bar
#:   keeps the URL -- no DevTools, and Safari works;
#: * it is served by Microsoft, static and client-side only.
#:
#: New redirect URIs still cannot be registered against Marvin's tenant, so a
#: loopback listener (which would remove the copy/paste entirely) is not an
#: option: every ``http://localhost*`` and ``127.0.0.1`` spelling is rejected.
#: Verified rejected alongside them: the MSAL conventions
#: (``https://<tenant>.b2clogin.com/oauth2/nativeclient``, ``msal<client>://``,
#: ``urn:ietf:wg:oauth:2.0:oob``) and ``https://my.home-assistant.io``.
B2C_REDIRECT_URI: Final = "https://jwt.ms"

TOKEN_EXPIRY_MARGIN: Final = 300
"""Refresh this many seconds before nominal expiry."""

# --- Timeouts -----------------------------------------------------------
#
# Without explicit timeouts aiohttp's ~5-minute default applies, which is far
# too slow for consumers that fail over to a local control path when the cloud
# is unreachable: "the cloud is down" must be a decision made in seconds.

REQUEST_TIMEOUT: Final = 15.0
"""Total seconds for one REST request, including connect."""

TOKEN_REQUEST_TIMEOUT: Final = 30.0
"""Token endpoint; B2C is occasionally slow, so more generous than REST."""

NEGOTIATE_TIMEOUT: Final = 15.0
"""Each SignalR negotiate leg."""

# --- Real-time ----------------------------------------------------------

SIGNALR_HUB: Final = "home"

# --- Sentinels ----------------------------------------------------------
#
# The API returns *type minimums* rather than null for absent numerics, and it
# is not consistent about which minimum appears in which field: for example
# ``indoorHumidity`` uses the double minimum while ``outdoorHumidity`` uses the
# int minimum stored in a float. Both magnitudes must therefore be checked on
# every numeric field.

SENTINEL_DOUBLE: Final = -1.7976931348623157e308
SENTINEL_INT: Final = -2147483648
SENTINEL_STRINGS: Final = frozenset({"Unknown", ""})

_SENTINEL_DOUBLE_THRESHOLD: Final = SENTINEL_DOUBLE * 0.999
"""Compare by magnitude; exact float equality is not safe across JSON round-trips."""


def denull(value: object) -> object | None:
    """Return ``None`` if *value* is one of the API's "no data" sentinels.

    Applies to every numeric read from the API. Letting a sentinel through is
    not a cosmetic bug: ``-1.79e308`` recorded as a temperature permanently
    corrupts downstream long-term statistics.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == SENTINEL_INT:
            return None
        try:
            magnitude = float(value)
        except OverflowError:  # an int beyond float range is garbage, not data
            return None
        if magnitude <= _SENTINEL_DOUBLE_THRESHOLD:
            return None
        return value
    if isinstance(value, str) and value in SENTINEL_STRINGS:
        return None
    return value
