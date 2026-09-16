# Changelog

## Unreleased

### Documentation

- Expanded the "unofficial" note into a full disclaimer covering affiliation,
  trademarks, how the API was worked out, the absence of any
  backward-compatibility commitment from Marvin, and the lack of warranty.
  It now appears in both the README and the package docstring.

## 0.5.0 — 2026-09-04

### Breaking

- `TokenProvider.async_get_access_token` takes a keyword-only `rejected`
  argument: the token a caller just had refused with 401. `B2CTokenProvider`
  refreshes once for it (coalescing concurrent rejections); custom providers
  must accept the argument.
- `MarvinClient.async_get_houses` returns the house records, not the
  `{"data": [...]}` envelope.
- HTTP 5xx, 408 and 429 from the API now raise `MarvinConnectionError` rather
  than `MarvinAPIError`, so a consumer with a local fallback treats them as
  "cloud down". Persistent 401s raise `MarvinAuthError` only after one forced
  refresh and retry.
- `merge_assets` returns the cached asset, not the empty push, when the push
  carries no payload.
- Parsed timestamps are timezone-aware (UTC).

### Fixed

- Non-JSON or empty token-endpoint bodies escaped as raw `JSONDecodeError` /
  `AttributeError`; they are `MarvinConnectionError` now. 429 from the token
  endpoint is a connection error, not an auth error.
- A consumer callback raising, or a payload the parser rejected, dropped the
  websocket. Both are now contained to the one update.
- A hub that accepted and immediately closed the socket was reconnected to
  every two seconds forever; short-lived connections now count as failures
  and the handshake reply is validated. Backoff is jittered.
- The websocket upgrade had no timeout. A non-TLS hub URL is refused.
- `nan`, `inf` and oversized integers in numeric fields raised instead of
  parsing as "no data".
- Path parameters are URL-quoted. Unparseable per-command result codes no
  longer raise.
- `__version__` is the single source of the package version.

### Added

- `MarvinRealtime.connected`, `.running` and `on_connection_change()`.
- One retry with a short delay on transient failures (never on timeouts).
- Tests for the request core, the realtime frame handling and reconnect loop.
- Release workflow gated on lint, types and tests; all actions SHA-pinned.
