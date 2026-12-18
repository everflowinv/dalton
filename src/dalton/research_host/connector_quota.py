"""Generic per-user daily quota primitives and short-TTL override cache for ``dalton-research-host``.

Core-universal module: contains no connector-specific names or branches.
Connectors declare their default limits once via ``ConnectorDailyQuotaSpec``;
optional team overrides are stored in Postgres ``deployment_settings`` under
``DALTON_CONNECTOR_DAILY_QUOTA`` as ``{connector_id: {"internal": N, "external": M}}``.

Override semantics per tier:
- Admin leaving a tier blank (sending ``null``) removes that tier's override and restores
  the connector's declared default; enter ``0`` to pause all quota-counted calls.
- Key absent for a tier -> fall back to the connector's declared default.
- Positive integer ``N`` -> daily cap of ``N`` calls per user.

Kept free of top-level backend/server imports so ``src/dalton/research_host`` stays
importable in isolated staging checkouts and ``--self-test`` probes.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from src.dalton.research_host.external_access import (
    DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S,
    ShortTtlPolicyCache,
    normalize_source_id,
    validate_source_id,
)

logger = logging.getLogger("dalton-research-host")

CONNECTOR_DAILY_QUOTA_KEY: str = "DALTON_CONNECTOR_DAILY_QUOTA"
VALID_QUOTA_TIERS: tuple[str, ...] = ("internal", "external")


def validate_quota_limit(value: Any, *, field_name: str = "quota") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be None or a non-negative integer, got {value!r}")
    return value


@dataclass(frozen=True)
class ConnectorDailyQuotaSpec:
    """Declarative per-user daily quota defaults attached once to a connector class."""

    default_internal: int | None
    default_external: int | None

    def __post_init__(self) -> None:
        validate_quota_limit(self.default_internal, field_name="default_internal")
        validate_quota_limit(self.default_external, field_name="default_external")

    def default_for_tier(self, tier: Any) -> int | None:
        bucket = normalize_quota_tier(tier)
        return self.default_internal if bucket == "internal" else self.default_external


QuotaOverridesMap = dict[str, dict[str, int | None]]
QuotaResolver = Callable[[str, str, ConnectorDailyQuotaSpec], Awaitable[int | None]]


def normalize_quota_tier(tier: Any) -> str:
    """Map caller tier into quota bucket ``internal`` or ``external`` (fail-closed)."""
    cleaned = str(tier or "").strip().lower()
    if cleaned in ("admin", "internal", "company"):
        return "internal"
    return "external"


def _sanitize_overrides_mapping(raw: Any) -> QuotaOverridesMap:
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"Connector quota policy loader returned {type(raw).__name__}, expected Mapping"
        )
    out: QuotaOverridesMap = {}
    for k, v in raw.items():
        cid = validate_source_id(k)
        if cid is None or not isinstance(v, Mapping):
            continue
        tier_map: dict[str, int | None] = {}
        for tier_key in VALID_QUOTA_TIERS:
            if tier_key not in v:
                continue
            raw_val = v[tier_key]
            if raw_val is None:
                tier_map[tier_key] = None
            elif isinstance(raw_val, int) and not isinstance(raw_val, bool) and raw_val >= 0:
                tier_map[tier_key] = raw_val
        if tier_map:
            out[cid] = tier_map
    return out


def _copy_overrides_map(overrides: QuotaOverridesMap) -> QuotaOverridesMap:
    return {cid: dict(tiers) for cid, tiers in overrides.items()}


def parse_connector_quota_overrides_json(raw: str | None) -> QuotaOverridesMap:
    """Parse ``DALTON_CONNECTOR_DAILY_QUOTA`` JSON safely."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("Ignoring malformed %s JSON payload", CONNECTOR_DAILY_QUOTA_KEY)
        return {}
    if not isinstance(parsed, dict):
        return {}
    return _sanitize_overrides_mapping(parsed)


def resolve_connector_daily_quota(
    connector_id: str,
    tier: Any,
    *,
    spec: ConnectorDailyQuotaSpec,
    overrides: Mapping[str, Mapping[str, int | None]] | None = None,
) -> int | None:
    """Resolve effective daily quota for ``(connector_id, tier)``.

    Returns:
    - ``None`` when unlimited (explicit ``null`` override or ``None`` default)
    - ``0`` when paused
    - positive ``int`` daily cap otherwise
    """
    cid = normalize_source_id(connector_id)
    bucket = normalize_quota_tier(tier)
    if overrides and cid in overrides:
        entry = overrides[cid]
        if isinstance(entry, Mapping) and bucket in entry:
            raw_val = entry[bucket]
            if raw_val is None:
                return None
            if isinstance(raw_val, int) and not isinstance(raw_val, bool) and raw_val >= 0:
                return raw_val
    return spec.default_for_tier(bucket)


async def load_connector_quota_overrides_from_db(
    *,
    conn: Any = None,
    pool: Any = None,
) -> QuotaOverridesMap:
    """Load saved ``DALTON_CONNECTOR_DAILY_QUOTA`` overrides via shared encrypted setting reader."""
    from src.dalton.research_source_access import load_encrypted_deployment_setting_from_db

    plaintext = await load_encrypted_deployment_setting_from_db(
        CONNECTOR_DAILY_QUOTA_KEY,
        conn=conn,
        pool=pool,
    )
    return parse_connector_quota_overrides_json(plaintext)


class ConnectorQuotaPolicyCache:
    """Short-TTL async cache for admin connector daily quota overrides.

    Reuses ``ShortTtlPolicyCache`` so reload and cold-start failures both advance
    the retry window by ``ttl_s`` instead of serializing subsequent calls on DB timeouts.
    """

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S,
        loader: Callable[[], Awaitable[Mapping[str, Mapping[str, int | None]]]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache: ShortTtlPolicyCache[QuotaOverridesMap] = ShortTtlPolicyCache(
            ttl_s=ttl_s,
            loader=loader or load_connector_quota_overrides_from_db,
            sanitize=_sanitize_overrides_mapping,
            copy_value=_copy_overrides_map,
            initial_value=dict,
            clock=clock,
            label="Connector daily quota policy",
            cold_start_failure_note="falling back to connector declared defaults",
            throttle_cold_start_failure=True,
        )

    async def get_overrides(self, *, force_refresh: bool = False) -> QuotaOverridesMap:
        loaded = await self._cache.get_or_none(force_refresh=force_refresh)
        return {} if loaded is None else loaded

    async def resolve_limit(
        self,
        connector_id: str,
        tier: Any,
        spec: ConnectorDailyQuotaSpec,
    ) -> int | None:
        overrides = await self.get_overrides()
        return resolve_connector_daily_quota(
            connector_id,
            tier,
            spec=spec,
            overrides=overrides,
        )


__all__ = [
    "CONNECTOR_DAILY_QUOTA_KEY",
    "ConnectorDailyQuotaSpec",
    "ConnectorQuotaPolicyCache",
    "QuotaOverridesMap",
    "QuotaResolver",
    "VALID_QUOTA_TIERS",
    "load_connector_quota_overrides_from_db",
    "normalize_quota_tier",
    "parse_connector_quota_overrides_json",
    "resolve_connector_daily_quota",
    "validate_quota_limit",
]
