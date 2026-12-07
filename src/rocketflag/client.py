"""RocketFlag evaluation client.

Mirrors the Node and Go SDKs: GET {api_url}/{version}/flags/{flag_id}
with optional query-string user context (cohort, env, targetingKey and
audience attributes), an opt-in in-memory TTL cache capped at a maximum number
of entries, and opt-in local snapshot evaluation via /api/v1/snapshot.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Union

from .errors import APIError, InvalidResponseError, NetworkError
from .local import LocalConfig, LocalEvaluator

DEFAULT_API_URL = "https://api.rocketflag.app"
DEFAULT_VERSION = "v1"
DEFAULT_MAX_CACHE_ENTRIES = 10_000
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 1_048_576
_ENV_NAME = re.compile(r"[A-Za-z0-9_-]+")

ContextValue = Union[str, int, float, bool]
# Every key is sent as a query parameter: cohort, env, targetingKey (a stable
# user identifier that makes percentage rollouts sticky) and any other key as
# an audience attribute. None is not a value; leave the key out instead.
UserContext = Mapping[str, ContextValue]


@dataclass(frozen=True)
class Flag:
    """A evaluated feature flag."""

    name: str
    enabled: bool
    id: str


def _validate_timeout(timeout: float, name: str = "timeout_seconds") -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    val = float(timeout)
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return val


def _validate_flag(payload: Any) -> Flag:
    if not isinstance(payload, dict):
        raise InvalidResponseError("Invalid response format: response is not an object")
    name = payload.get("name")
    enabled = payload.get("enabled")
    flag_id = payload.get("id")
    if not isinstance(name, str) or not isinstance(enabled, bool) or not isinstance(flag_id, str):
        raise InvalidResponseError("Invalid response from server")
    return Flag(name=name, enabled=enabled, id=flag_id)


def _validate_context(user_context: UserContext) -> None:
    for key, value in user_context.items():
        if isinstance(value, bool) or isinstance(value, (str, int)):
            if key == "env" and (not isinstance(value, str) or not _ENV_NAME.fullmatch(value)):
                raise ValueError(
                    "env values may only contain letters, numbers, hyphens and underscores. "
                    f"Invalid value for env: {value!r}"
                )
            continue
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"userContext numeric values must be finite. Invalid value for key: {key}")
            if key == "env":
                raise ValueError(
                    "env values may only contain letters, numbers, hyphens and underscores. "
                    f"Invalid value for env: {value!r}"
                )
            continue
        raise ValueError(
            f"userContext values must be of type str, int, float, or bool. Invalid value for key: {key}"
        )


def _cache_key(flag_id: str, params: Mapping[str, str]) -> str:
    items = sorted(params.items())
    query = urllib.parse.urlencode(items)
    return f"{flag_id}?{query}"


def _atexit_close(client_ref: weakref.ref[Client]) -> None:
    client = client_ref()
    if client is not None:
        client.close()


class Client:
    """RocketFlag API client."""

    def __init__(
        self,
        version: str = DEFAULT_VERSION,
        api_url: str = DEFAULT_API_URL,
        *,
        ttl_seconds: Optional[float] = None,
        max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        local_eval: Optional[LocalConfig] = None,
        opener: Optional[urllib.request.OpenerDirector] = None,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        validated_timeout = _validate_timeout(timeout_seconds)
        cleaned_url = api_url.rstrip("/")
        parsed_url = urllib.parse.urlparse(cleaned_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise ValueError("api_url must use http:// or https://")
        self.version = version.strip("/")
        self.api_url = cleaned_url
        self._default_ttl_ms = 0.0 if ttl_seconds is None else float(ttl_seconds) * 1000.0
        self._max_entries = max_entries
        self._timeout_seconds = validated_timeout
        # Least recently used first; a hit moves its entry to the end.
        self._cache: OrderedDict[str, tuple[Flag, float]] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._uses_default_opener = opener is None
        self._opener = opener or urllib.request.build_opener()
        self._local: Optional[LocalEvaluator] = (
            LocalEvaluator(cleaned_url, local_eval, validated_timeout, opener=opener)
            if local_eval is not None
            else None
        )
        if self._local is not None:
            atexit.register(_atexit_close, weakref.ref(self))

    def wait_ready(self, timeout: Optional[float] = None) -> None:
        """Block until the initial local snapshot has loaded (no-op in remote mode)."""
        if self._local is not None:
            self._local.wait_ready(timeout=timeout)

    def close(self) -> None:
        """Stop background local-eval threads and flush buffered hits."""
        if self._local is not None:
            self._local.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def get_flag(
        self,
        flag_id: str,
        user_context: Optional[UserContext] = None,
        *,
        ttl_seconds: Optional[float] = None,
        timeout_seconds: Optional[float] = None,
    ) -> Flag:
        if not flag_id:
            raise ValueError("flagId is required")
        if not isinstance(flag_id, str):
            raise TypeError("flagId must be a string")
        if flag_id in (".", "..") or "/" in flag_id or "\\" in flag_id:
            raise ValueError("flagId must not contain path separators or relative segments")

        context: UserContext = user_context or {}
        if not isinstance(context, Mapping):
            raise TypeError("userContext must be an object")
        _validate_context(context)

        effective_timeout = (
            self._timeout_seconds if timeout_seconds is None else _validate_timeout(timeout_seconds)
        )

        if self._local is not None:
            if self._local.has_snapshot():
                fid, fname, enabled = self._local.evaluate(flag_id, context)
                return Flag(name=fname, enabled=enabled, id=fid)
            if not self._local.fallback_to_remote:
                raise NetworkError("Local snapshot is not ready")

        params = {key: str(value).lower() if isinstance(value, bool) else str(value) for key, value in context.items()}
        path = f"{self.api_url}/{self.version}/flags/{urllib.parse.quote(flag_id, safe='')}"
        url = f"{path}?{urllib.parse.urlencode(params)}" if params else path

        effective_ttl_ms = self._default_ttl_ms if ttl_seconds is None else float(ttl_seconds) * 1000.0
        cache_key = ""
        if effective_ttl_ms > 0:
            cache_key = _cache_key(flag_id, params)
            with self._cache_lock:
                entry = self._cache.get(cache_key)
                if entry is not None:
                    flag, expires_at = entry
                    if expires_at > time.monotonic() * 1000.0:
                        self._cache.move_to_end(cache_key)
                        return Flag(name=flag.name, enabled=flag.enabled, id=flag.id)
                    del self._cache[cache_key]

        request = urllib.request.Request(url, method="GET")
        try:
            open_ctx = (
                self._opener.open(request, timeout=effective_timeout)
                if self._uses_default_opener
                else self._opener.open(request)
            )
            with open_ctx as response:
                status = getattr(response, "status", None) or response.getcode()
                if status != 200:
                    status_text = getattr(response, "reason", "") or ""
                    raise APIError(f"API request failed with status {status}", status, status_text)
                try:
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                except TypeError:
                    raw = response.read()
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise InvalidResponseError("Response body exceeds maximum size")
        except APIError:
            raise
        except urllib.error.HTTPError as exc:
            raise APIError(f"API request failed with status {exc.code}", exc.code, exc.reason or "") from exc
        except urllib.error.URLError as exc:
            raise NetworkError(f"Network error: {exc.reason}") from exc
        except OSError as exc:
            raise NetworkError(f"Network error: {exc}") from exc

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise InvalidResponseError("Failed to parse JSON response") from exc

        flag = _validate_flag(payload)
        if effective_ttl_ms > 0:
            with self._cache_lock:
                self._cache.pop(cache_key, None)
                if len(self._cache) >= self._max_entries:
                    self._cache.popitem(last=False)
                self._cache[cache_key] = (flag, time.monotonic() * 1000.0 + effective_ttl_ms)
        return flag

    async def get_flag_async(
        self,
        flag_id: str,
        user_context: Optional[UserContext] = None,
        *,
        ttl_seconds: Optional[float] = None,
        timeout_seconds: Optional[float] = None,
    ) -> Flag:
        """Evaluate a flag without blocking an asyncio event loop."""
        if self._local is not None and self._local.has_snapshot():
            return self.get_flag(flag_id, user_context, ttl_seconds=ttl_seconds, timeout_seconds=timeout_seconds)
        return await asyncio.to_thread(
            self.get_flag,
            flag_id,
            user_context,
            ttl_seconds=ttl_seconds,
            timeout_seconds=timeout_seconds,
        )


def create_client(
    version: str = DEFAULT_VERSION,
    api_url: str = DEFAULT_API_URL,
    ttl_seconds: Optional[float] = None,
    max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    local_eval: Optional[LocalConfig] = None,
) -> Client:
    """Create a client. Matches Node's createRocketflagClient."""
    return Client(
        version,
        api_url,
        ttl_seconds=ttl_seconds,
        max_entries=max_entries,
        timeout_seconds=timeout_seconds,
        local_eval=local_eval,
    )
