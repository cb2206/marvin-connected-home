"""Exception hierarchy."""

from __future__ import annotations


class MarvinError(Exception):
    """Base class for all errors raised by this library."""


class MarvinConnectionError(MarvinError):
    """The API could not be reached (DNS, TCP, TLS, timeout)."""


class MarvinAuthError(MarvinError):
    """Authentication failed or the session could not be renewed.

    Callers should treat this as "credentials need attention" -- in Home
    Assistant terms, trigger a reauth flow rather than retrying.
    """


class MarvinPermissionError(MarvinError):
    """Authenticated, but this account's role does not permit the operation.

    Accounts can be guests or non-admins; writes and commands may be refused.
    Distinct from :class:`MarvinAuthError` because re-authenticating will not
    help.
    """


class MarvinAPIError(MarvinError):
    """The API returned an unexpected status or body."""

    def __init__(self, message: str, *, status: int | None = None, body: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class MarvinCommandError(MarvinAPIError):
    """A command was accepted by the transport but rejected per-item.

    ``/commands`` returns HTTP 200 with per-command result codes, so a failed
    command does not surface as an HTTP error.
    """
