"""Opt-in local snapshot evaluation and aggregated hit reporting."""

from __future__ import annotations

import json
import random
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from .errors import APIError, NetworkError

SDK_VERSION = "1.0.0"

_FNV_OFFSET_BASIS = 14695981039346656037
_FNV_PRIME = 1099511628211
_MASK_64 = 0xFFFFFFFFFFFFFFFF
_COHORT_REGEX = re.compile(r"^[A-Za-z0-9._@+:-]+$")
_MAX_BACKOFF_SECONDS = 300.0
_MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class LocalConfig:
    """Configuration for opt-in local snapshot evaluation (Teams+)."""

    token: str
    environment: Optional[str] = None
    refresh_interval_seconds: float = 30.0
    report_hits: bool = True
    flush_interval_seconds: float = 60.0
    fallback_to_remote: bool = True
    bootstrap_snapshot: Optional[Union[Mapping[str, Any], str]] = None
    on_error: Optional[Callable[[Exception], None]] = None


@dataclass
class _HitBucket:
    flag_id: str
    environment: str
    hits: int = 0
    decision_true: int = 0


def fnv1a64(value: str) -> int:
    """Compute FNV-1a 64-bit hash over UTF-8 bytes."""
    h = _FNV_OFFSET_BASIS
    for byte in value.encode("utf-8"):
        h ^= byte
        h = (h * _FNV_PRIME) & _MASK_64
    return h


def bucket(flag_id: str, key: str) -> int:
    """Compute the deterministic 0..99 rollout bucket for flag_id and key."""
    return fnv1a64(f"{flag_id}:{key}") % 100


def _match_condition(cond: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    key = cond.get("key")
    if not isinstance(key, str) or key not in context:
        return False
    raw = context[key]
    if raw is None:
        return False
    val = str(raw).lower() if isinstance(raw, bool) else str(raw)
    values = cond.get("values") or []
    if not values:
        return False
    op = cond.get("op")
    if op == "in":
        return val in values
    if op == "not_in":
        return val not in values
    if op == "starts_with":
        return any(val.startswith(prefix) for prefix in values)
    return False


def match_audience(audience: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    """Match an audience snapshot against a user context."""
    rules = audience.get("rules") or []
    for rule in rules:
        conditions = rule.get("conditions") or []
        if not conditions:
            continue
        if all(_match_condition(cond, context) for cond in conditions):
            return True
    return False


def _decide(
    flag_id: str,
    enabled: bool,
    traffic_percentage: int,
    cohorts: Optional[List[str]],
    audience: Optional[Mapping[str, Any]],
    context: Mapping[str, Any],
    cohort: str,
    targeting_key: str,
) -> bool:
    if not enabled:
        return False
    effective_cohorts = cohorts or []
    has_cohorts = len(effective_cohorts) > 0
    if has_cohorts and cohort and cohort in effective_cohorts:
        return True
    if audience is not None:
        if not match_audience(audience, context):
            return False
    elif has_cohorts:
        return False

    if traffic_percentage >= 100:
        return True
    if traffic_percentage <= 0:
        return False
    key = targeting_key if targeting_key else cohort
    if key:
        return bucket(flag_id, key) < traffic_percentage
    return random.randrange(100) < traffic_percentage


def evaluate_flag_from_map(
    flags_by_id: Mapping[str, Mapping[str, Any]],
    flag_id: str,
    user_context: Mapping[str, Any],
    default_env: Optional[str] = None,
    snapshot_env: Optional[str] = None,
) -> Tuple[str, str, bool, str]:
    """Evaluate a flag from an indexed snapshot map.

    Returns (id, name, enabled, resolved_environment).
    """
    flag = flags_by_id.get(flag_id)
    if flag is None:
        raise APIError("API request failed with status 404", 404, "Not Found")

    raw_cohort = user_context.get("cohort")
    cohort = "" if raw_cohort is None else (str(raw_cohort).lower() if isinstance(raw_cohort, bool) else str(raw_cohort))
    if cohort and not _COHORT_REGEX.fullmatch(cohort):
        raise APIError("Invalid cohort query parameter", 400, "Bad Request")

    raw_tk = user_context.get("targetingKey")
    targeting_key = "" if raw_tk is None else (str(raw_tk).lower() if isinstance(raw_tk, bool) else str(raw_tk))

    flag_name = str(flag.get("name", ""))
    if flag.get("kind") == "flag" or "enabled" in flag:
        resolved_env = str(flag.get("environment") or "")
        enabled = _decide(
            flag_id,
            bool(flag.get("enabled", False)),
            int(flag.get("trafficPercentage", 0)),
            flag.get("cohorts"),
            flag.get("audience"),
            user_context,
            cohort,
            targeting_key,
        )
        return flag_id, flag_name, enabled, resolved_env

    raw_env = user_context.get("env")
    env = str(raw_env) if raw_env is not None else (default_env or snapshot_env or "")
    envs = flag.get("environments") or {}
    env_cfg = envs.get(env) if env else None
    if env_cfg is None:
        return flag_id, flag_name, False, env

    enabled = _decide(
        flag_id,
        bool(env_cfg.get("enabled", False)),
        int(env_cfg.get("trafficPercentage", 0)),
        env_cfg.get("cohorts"),
        env_cfg.get("audience"),
        user_context,
        cohort,
        targeting_key,
    )
    return flag_id, flag_name, enabled, env


def _parse_snapshot(raw: Union[Mapping[str, Any], str]) -> Dict[str, Any]:
    parsed: Any = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("flags"), list):
        raise ValueError("Invalid RocketFlag snapshot payload")
    return parsed


class LocalEvaluator:
    """Manages snapshot polling, in-memory evaluation, and hit-count flushing."""

    def __init__(
        self,
        api_url: str,
        config: LocalConfig,
        timeout_seconds: float,
        opener: Optional[urllib.request.OpenerDirector] = None,
    ) -> None:
        if not config.token:
            raise ValueError("local_eval.token is required")
        self._base_url = api_url.rstrip("/")
        self._token = config.token
        self._environment = config.environment
        self._refresh_interval = max(5.0, float(config.refresh_interval_seconds))
        self._report_hits = bool(config.report_hits)
        self._flush_interval = max(10.0, float(config.flush_interval_seconds))
        self.fallback_to_remote = bool(config.fallback_to_remote)
        self._on_error = config.on_error
        self._timeout_seconds = timeout_seconds
        self._uses_default_opener = opener is None
        self._opener = opener or urllib.request.build_opener()

        self._state_lock = threading.Lock()
        self._snapshot: Optional[Dict[str, Any]] = None
        self._flags_by_id: Dict[str, Mapping[str, Any]] = {}
        self._etag: Optional[str] = None

        self._hits_lock = threading.Lock()
        self._hit_buckets: Dict[Tuple[str, str], _HitBucket] = {}

        self._ready_event = threading.Event()
        self._ready_error: Optional[Exception] = None
        self._stop_event = threading.Event()
        self._closed = False

        if config.bootstrap_snapshot is not None:
            snap = _parse_snapshot(config.bootstrap_snapshot)
            self._apply_snapshot(snap, None)
            self._ready_event.set()

        self._refresh_thread = threading.Thread(
            target=self._refresh_loop, name="rocketflag-snapshot-poller", daemon=True
        )
        self._refresh_thread.start()

        self._flush_thread: Optional[threading.Thread] = None
        if self._report_hits:
            self._flush_thread = threading.Thread(
                target=self._flush_loop, name="rocketflag-hits-flusher", daemon=True
            )
            self._flush_thread.start()

    def _apply_snapshot(self, snap: Dict[str, Any], etag: Optional[str]) -> None:
        by_id: Dict[str, Mapping[str, Any]] = {}
        for f in snap["flags"]:
            if isinstance(f, Mapping) and isinstance(f.get("id"), str):
                by_id[f["id"]] = f
        with self._state_lock:
            self._snapshot = snap
            self._flags_by_id = by_id
            if etag is not None:
                self._etag = etag

    def has_snapshot(self) -> bool:
        with self._state_lock:
            return self._snapshot is not None

    def wait_ready(self, timeout: Optional[float] = None) -> None:
        if not self._ready_event.wait(timeout=timeout):
            raise NetworkError("Timed out waiting for RocketFlag snapshot")
        if self._ready_error is not None:
            raise self._ready_error

    def evaluate(self, flag_id: str, user_context: Mapping[str, Any]) -> Tuple[str, str, bool]:
        with self._state_lock:
            snap = self._snapshot
            by_id = self._flags_by_id
        if snap is None:
            raise NetworkError("Local snapshot is not loaded")

        fid, fname, enabled, resolved_env = evaluate_flag_from_map(
            by_id,
            flag_id,
            user_context,
            default_env=self._environment,
            snapshot_env=snap.get("environment"),
        )
        if self._report_hits:
            key = (fid, resolved_env)
            with self._hits_lock:
                bucket_entry = self._hit_buckets.get(key)
                if bucket_entry is None:
                    bucket_entry = _HitBucket(flag_id=fid, environment=resolved_env)
                    self._hit_buckets[key] = bucket_entry
                bucket_entry.hits += 1
                if enabled:
                    bucket_entry.decision_true += 1
        return fid, fname, enabled

    def _notify_error(self, exc: Exception) -> None:
        if self._on_error is None:
            return
        try:
            self._on_error(exc)
        except Exception:
            pass

    def _open(self, req: urllib.request.Request) -> Any:
        if self._uses_default_opener:
            return self._opener.open(req, timeout=self._timeout_seconds)
        return self._opener.open(req)

    def refresh_once(self) -> Tuple[Optional[Exception], bool]:
        url = f"{self._base_url}/api/v1/snapshot"
        if self._environment:
            url = f"{url}?{urllib.parse.urlencode({'env': self._environment})}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "X-RocketFlag-Client": f"python-sdk/{SDK_VERSION}",
        }
        with self._state_lock:
            if self._etag:
                headers["If-None-Match"] = self._etag

        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._open(req) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if status == 304:
                    self._ready_event.set()
                    return None, False
                if status != 200:
                    reason = getattr(resp, "reason", "") or ""
                    return APIError(f"Snapshot fetch failed with status {status}", status, reason), status in (401, 403)
                raw = resp.read(_MAX_SNAPSHOT_BYTES + 1)
                if len(raw) > _MAX_SNAPSHOT_BYTES:
                    return NetworkError("Snapshot exceeds maximum size"), False
                etag = resp.headers.get("ETag") if getattr(resp, "headers", None) else None
                snap = _parse_snapshot(raw.decode("utf-8"))
                self._apply_snapshot(snap, etag)
                self._ready_event.set()
                return None, False
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                self._ready_event.set()
                return None, False
            return APIError(f"Snapshot fetch failed with status {exc.code}", exc.code, exc.reason or ""), exc.code in (
                401,
                403,
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return NetworkError(f"Snapshot fetch failed: {exc}"), False

    def _refresh_loop(self) -> None:
        failures = 0
        while not self._stop_event.is_set():
            err, terminal_auth = self.refresh_once()
            if err is None:
                failures = 0
                wait = self._refresh_interval
            else:
                if self._stop_event.is_set():
                    return
                self._notify_error(err)
                if terminal_auth and not self.has_snapshot() and not self.fallback_to_remote:
                    self._ready_error = err
                    self._ready_event.set()
                    return
                failures += 1
                base = min(_MAX_BACKOFF_SECONDS, self._refresh_interval * (2 ** min(failures, 5)))
                wait = base + random.uniform(0.0, min(5.0, base * 0.2))
            self._stop_event.wait(timeout=wait)

    def flush_hits(self) -> None:
        if not self._report_hits:
            return
        with self._hits_lock:
            if not self._hit_buckets:
                return
            buckets = list(self._hit_buckets.values())
            self._hit_buckets.clear()

        entries = []
        for b in buckets:
            item: Dict[str, Any] = {
                "flagId": b.flag_id,
                "hits": b.hits,
                "decisionTrue": b.decision_true,
            }
            if b.environment:
                item["environment"] = b.environment
            entries.append(item)

        payload = json.dumps({"entries": entries}).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}/api/v1/snapshot/hits",
            data=payload,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "X-RocketFlag-Client": f"python-sdk/{SDK_VERSION}",
            },
            method="POST",
        )
        try:
            with self._open(req) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if status != 200:
                    self._notify_error(APIError(f"Hit report failed with status {status}", status, ""))
        except urllib.error.HTTPError as exc:
            self._notify_error(APIError(f"Hit report failed with status {exc.code}", exc.code, exc.reason or ""))
        except (urllib.error.URLError, OSError) as exc:
            self._notify_error(NetworkError(f"Hit report failed: {exc}"))

    def _flush_loop(self) -> None:
        while not self._stop_event.wait(timeout=self._flush_interval):
            self.flush_hits()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        if self._refresh_thread.is_alive() and threading.current_thread() is not self._refresh_thread:
            self._refresh_thread.join(timeout=2.0)
        if (
            self._flush_thread is not None
            and self._flush_thread.is_alive()
            and threading.current_thread() is not self._flush_thread
        ):
            self._flush_thread.join(timeout=2.0)
        self.flush_hits()
