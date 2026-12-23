"""Standalone external-readability policy primitives and short-TTL cache for ``dalton-research-host``.

Kept free of top-level backend/server imports so ``src/dalton/research_host`` stays
importable in isolated staging checkouts and ``--self-test`` probes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Generic, TypeVar

T = TypeVar("T")

logger = logging.getLogger("dalton-research-host")

RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: str = "DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE"
DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S: float = 10.0
MIN_EXTERNAL_ACCESS_CACHE_TTL_S: float = 0.0
MAX_EXTERNAL_ACCESS_CACHE_TTL_S: float = 300.0
EXTERNAL_ACCESS_POOL_TIMEOUT_S: float = 5.0
EXTERNAL_ACCESS_STATEMENT_TIMEOUT_SQL: str = "SET LOCAL statement_timeout = '3s'"

_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_EXCLUDED_META_ROUTES: frozenset[str] = frozenset({"federated"})


def normalize_source_id(value: Any) -> str:
    return str(value or "").strip().lower()


def validate_source_id(value: Any) -> str | None:
    """Return normalized source_id if valid and configurable, else ``None``."""
    norm = normalize_source_id(value)
    if not norm or norm in _EXCLUDED_META_ROUTES:
        return None
    if not _SOURCE_ID_RE.fullmatch(norm):
        return None
    return norm


def parse_overrides_json(raw: str | None, *, strict: bool = False) -> dict[str, bool]:
    """Parse ``DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE`` JSON.

    When ``strict=True``, ``None`` returns ``{}`` while any non-string, empty
    string, malformed JSON, non-object payload, or invalid entry raises
    ``ValueError``. When ``strict=False``, malformed inputs are ignored.
    """
    if raw is None:
        return {}
    try:
        if not isinstance(raw, str):
            raise ValueError("external overrides payload must be a string")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("external overrides payload must be a JSON object")
    except ValueError:
        if strict:
            raise
        logger.warning("Ignoring malformed %s JSON payload", RESEARCH_SOURCE_EXTERNAL_READABLE_KEY)
        return {}
    out: dict[str, bool] = {}
    for k, v in parsed.items():
        sid = validate_source_id(k)
        if sid is not None and isinstance(v, bool):
            out[sid] = v
        elif strict:
            raise ValueError("external overrides entry is invalid")
    return out


def serialize_overrides_json(overrides: Mapping[str, bool]) -> str:
    cleaned = {
        sid: bool(v)
        for k, v in sorted(overrides.items())
        if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
    }
    return json.dumps(cleaned, sort_keys=True, separators=(",", ":"))


def resolve_source_external_readable(
    source_id: str,
    *,
    default: bool,
    overrides: Mapping[str, bool] | None = None,
) -> bool:
    """Compute effective external readability: admin override wins, else connector default."""
    norm = normalize_source_id(source_id)
    if overrides and norm in overrides:
        val = overrides[norm]
        if isinstance(val, bool):
            return val
    return default is True


def is_downgraded_internal_caller(caller: Any) -> bool:
    """Return True for a verified internal/admin member running their own call at ``tier='external'``.

    A call billed to someone else is not a downgrade: a real external runner of a
    job an internal member created carries that member's quota tier.
    """
    if caller is None or not getattr(caller, "verified", False):
        return False
    user = getattr(caller, "user", "")
    return (
        bool(user)
        and getattr(caller, "effective_quota_user", "") == user
        and getattr(caller, "tier", "external") == "external"
        and getattr(caller, "effective_quota_tier", "external") in ("internal", "admin")
    )


def resolve_caller_source_external_readable(
    source_id: str,
    *,
    default: bool,
    overrides: Mapping[str, bool] | None,
    caller: Any = None,
) -> bool:
    """Resolve external readability for ``source_id`` shared by host dispatch and federation.

    Verified internal/admin callers downgraded to ``tier='external'`` follow the
    connector's code-level ``default``; real external and unverified callers remain
    governed by admin ``overrides`` (failing closed when ``overrides is None``).
    """
    norm = normalize_source_id(source_id)
    if not norm:
        return False
    if is_downgraded_internal_caller(caller):
        return default is True
    if overrides is None:
        return False
    return resolve_source_external_readable(norm, default=default, overrides=overrides)


def resolve_cache_ttl_s(environ: Mapping[str, str] | None = None) -> float:
    env = os.environ if environ is None else environ
    raw = str(env.get("DALTON_RESEARCH_EXTERNAL_ACCESS_CACHE_TTL_S") or "").strip()
    if not raw:
        return DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S
    return max(MIN_EXTERNAL_ACCESS_CACHE_TTL_S, min(MAX_EXTERNAL_ACCESS_CACHE_TTL_S, parsed))


async def _default_db_overrides_loader() -> dict[str, bool]:
    """Lazily load overrides from Postgres ``deployment_settings``.

    Propagates connection, query, and decryption errors so callers can
    distinguish a read failure from a clean empty override set.
    """
    from src.dalton.research_source_access import _load_overrides_from_db

    return await _load_overrides_from_db()


class ShortTtlPolicyCache(Generic[T]):
    """Shared short-TTL async policy cache with LKG retention and failure-window backoff."""

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S,
        loader: Callable[[], Awaitable[Any]],
        sanitize: Callable[[Any], T],
        copy_value: Callable[[T], T],
        initial_value: Callable[[], T],
        clock: Callable[[], float] = time.monotonic,
        label: str = "Policy",
        cold_start_failure_note: str = "failing closed",
        throttle_cold_start_failure: bool = False,
    ) -> None:
        self.ttl_s = max(0.0, float(ttl_s))
        self._loader = loader
        self._sanitize = sanitize
        self._copy_value = copy_value
        self._clock = clock
        self._label = label
        self._cold_start_failure_note = cold_start_failure_note
        self._throttle_cold_start_failure = throttle_cold_start_failure
        self._value: T = initial_value()
        self._has_loaded: bool = False
        self._loaded_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def has_loaded(self) -> bool:
        return self._has_loaded

    def get_cached(self) -> T:
        return self._copy_value(self._value)

    def set_value(self, raw: Any) -> None:
        self._value = self._sanitize(raw)
        self._has_loaded = True
        self._loaded_at = self._clock()

    def invalidate(self) -> None:
        self._loaded_at = None

    def _is_fresh(self, now: float) -> bool:
        return self._loaded_at is not None and (now - self._loaded_at) < self.ttl_s

    async def get_or_none(self, *, force_refresh: bool = False) -> T | None:
        """Return cached/refreshed policy value, or ``None`` if no load has ever succeeded."""
        now = self._clock()
        if not force_refresh and self._is_fresh(now):
            return self._copy_value(self._value) if self._has_loaded else None

        async with self._lock:
            now = self._clock()
            if not force_refresh and self._is_fresh(now):
                return self._copy_value(self._value) if self._has_loaded else None
            try:
                loaded = await self._loader()
                self._value = self._sanitize(loaded)
                self._has_loaded = True
                self._loaded_at = self._clock()
                return self._copy_value(self._value)
            except Exception as exc:
                if self._has_loaded:
                    self._loaded_at = self._clock()
                    logger.warning(
                        "%s reload failed (%s); retaining last known-good overrides",
                        self._label,
                        type(exc).__name__,
                    )
                    return self._copy_value(self._value)
                if self._throttle_cold_start_failure:
                    self._loaded_at = self._clock()
                logger.warning(
                    "%s initial load failed (%s); %s",
                    self._label,
                    type(exc).__name__,
                    self._cold_start_failure_note,
                )
                return None


def _sanitize_external_overrides(loaded: Any) -> dict[str, bool]:
    if not isinstance(loaded, Mapping):
        raise TypeError(
            f"External access policy loader returned {type(loaded).__name__}, expected Mapping"
        )
    return {
        sid: bool(v)
        for k, v in loaded.items()
        if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
    }


class ExternalAccessPolicyCache:
    """Short-TTL async cache for admin external-readability overrides.

    Distinguishes three states:
    - Never successfully loaded (``has_loaded is False``): ``get_overrides_or_none()``
      returns ``None`` so external callers fail closed (unreadable).
    - Loaded with empty overrides (``{}``): connector defaults apply.
    - Reload failure after a prior successful load/push: retains the last
      known-good overrides and advances the retry window by ``ttl_s``.
    """

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S,
        loader: Callable[[], Awaitable[Mapping[str, bool]]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache: ShortTtlPolicyCache[dict[str, bool]] = ShortTtlPolicyCache(
            ttl_s=ttl_s,
            loader=loader or _default_db_overrides_loader,
            sanitize=_sanitize_external_overrides,
            copy_value=dict,
            initial_value=dict,
            clock=clock,
            label="External access policy",
            cold_start_failure_note="failing closed for external callers",
            throttle_cold_start_failure=False,
        )
        self.ttl_s = self._cache.ttl_s

    @property
    def has_loaded(self) -> bool:
        return self._cache.has_loaded

    def get_cached_overrides(self) -> dict[str, bool]:
        return self._cache.get_cached()

    def update_overrides(self, overrides: Mapping[str, bool]) -> None:
        self._cache.set_value(overrides)

    def invalidate(self) -> None:
        self._cache.invalidate()

    async def get_overrides_or_none(self, *, force_refresh: bool = False) -> dict[str, bool] | None:
        """Return effective overrides, or ``None`` if no load/push has ever succeeded."""
        return await self._cache.get_or_none(force_refresh=force_refresh)

    async def get_overrides(self, *, force_refresh: bool = False) -> dict[str, bool]:
        loaded = await self.get_overrides_or_none(force_refresh=force_refresh)
        return {} if loaded is None else loaded
