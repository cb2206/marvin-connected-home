"""Async client for the Marvin Connected Home cloud API.

Unofficial and reverse-engineered. Marvin has re-platformed this service once
already (Google Cloud IoT Core to Azure), so treat the API as liable to change.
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

__version__ = "0.3.0"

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
