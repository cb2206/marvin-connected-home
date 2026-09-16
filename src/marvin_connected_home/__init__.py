"""Async client for the Marvin Connected Home cloud API.

DISCLAIMER: this is an independent, unofficial project. It is not affiliated
with, authorized by, endorsed by, or sponsored by Marvin (Marvin Windows and
Doors). "Marvin" and "Marvin Connected Home" are trademarks of their respective
owners, used here only to identify the hardware this software talks to.

Marvin publishes no public API. Everything here was worked out by observing the
network traffic of the author's own account and the author's own windows; no
confidential information from Marvin was used. Marvin makes no
backward-compatibility commitment for these interfaces, so authentication,
endpoints, data structures and behaviour may change without notice and break
this library. Marvin has already re-platformed the service once (Google Cloud
IoT Core to Azure). Marvin does not support this library.

Provided under the MIT licence, as is and without warranty of any kind. It
drives motorised windows: use at your own risk.
"""

from __future__ import annotations

from .auth import (
    B2CTokenProvider,
    StaticTokenProvider,
    TokenProvider,
    generate_pkce_pair,
)
from .client import PREFERENCE_WRITE_KEYS, MarvinClient
from .const import denull
from .exceptions import (
    MarvinAPIError,
    MarvinAuthError,
    MarvinCommandError,
    MarvinConnectionError,
    MarvinError,
    MarvinPermissionError,
)
from .models import (
    Asset,
    Capabilities,
    ContactPositions,
    Device,
    Environment,
    Firmware,
    House,
    NetworkInfo,
    merge_assets,
)
from .realtime import MarvinRealtime

__version__ = "0.5.0"

__all__ = [
    "PREFERENCE_WRITE_KEYS",
    "Asset",
    "B2CTokenProvider",
    "Capabilities",
    "ContactPositions",
    "Device",
    "Environment",
    "Firmware",
    "House",
    "MarvinAPIError",
    "MarvinAuthError",
    "MarvinClient",
    "MarvinCommandError",
    "MarvinConnectionError",
    "MarvinError",
    "MarvinPermissionError",
    "MarvinRealtime",
    "NetworkInfo",
    "StaticTokenProvider",
    "TokenProvider",
    "__version__",
    "denull",
    "generate_pkce_pair",
    "merge_assets",
]
