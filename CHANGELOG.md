# Changelog

## 1.0.0

- Promote the Python SDK to `1.0.0` (`Development Status :: 5 - Production/Stable`).
- Add opt-in local snapshot evaluation (`LocalConfig` via `local_eval`) with `ETag` / `304 Not Modified` polling, last-known-snapshot resilience, cold-start remote fallback, `wait_ready()`, `close()`, `with` context manager support, and default-on aggregated hit reporting (`report_hits=True`).
- Add `timeout_seconds` parity on `create_client()` and per-call `get_flag()`, `get_flag_async()` for `asyncio` callers, monotonic TTL cache expiration, and strict rejection of non-finite floats and invalid timeouts.
- Enforce `mypy --strict` across Python 3.9 to 3.13 in CI.

## 0.2.1

- Validate and path-escape `flag_id` values (rejecting dot segments `.` / `..`, slashes, whitespace, and control characters) and validate `api_url` schemes (`http` / `https` only).
- Set a default HTTP request timeout of `5.0` seconds (`timeout` option on `Client` and `create_client`) and cap response bodies to 64 KiB.

## 0.2.0

- Sticky percentage rollouts and audiences: `targetingKey` and audience attributes are documented, and `UserContext` / `ContextValue` are exported for type hints.
- `env` values containing hyphens or underscores (for example `prod-portals`, `staging_v2`) were rejected before the request was made, although RocketFlag allows them in environment names. An `env` with a trailing newline, or a non-string `env` such as `True`, is now rejected.
- The cache holds at most 10,000 entries by default (`max_entries` on `Client` and `create_client`) and evicts the least recently used entry when full. Cache access is now thread-safe.

## 0.1.0

- Initial release. `create_client` / `Client.get_flag` matching the Node and Go SDKs.
- Optional in-memory TTL cache, cohort/env user context, typed errors.
