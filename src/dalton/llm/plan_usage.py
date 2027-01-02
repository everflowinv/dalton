"""How much of a Dalton-owned subscription plan is used, for the usage meter.

Each provider exposes an ``async read_*_usage(tokens) -> PlanReading`` wired
into ``dalton_subscription_providers()`` plus a pure ``*_plan_reading(payload, now)``
parser that matches ``src.server.services.codex_usage.plan_reading``: invalid
numbers, missing resets, and resets already past ``now`` are omitted. HTTP
failures propagate so ``subscription_usage`` caches and reports them uniformly.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from src.dalton.llm.role_policy import _has_custom_endpoint_override
from src.dalton.timeparse import parse_iso_utc
from src.llms.claude_code import PLAN_LIMITS, PlanWindow
from src.server.models.plan_use import PlanHeld, PlanReading, PlanUse
from src.server.services.codex_usage import _is_number
from src.server.services.oauth_protocol import TokenSet

from .providers.antigravity.client import (
    ANTIGRAVITY_DEFAULT_BASE_URL,
    ANTIGRAVITY_USER_AGENT,
)
from .providers.claude_oauth.client import _ANTHROPIC_OAUTH_BETA
from .providers.xai_grok.oauth import fetch_xai_billing

logger = logging.getLogger(__name__)

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
ANTIGRAVITY_QUOTA_URL = f"{ANTIGRAVITY_DEFAULT_BASE_URL}/v1internal:retrieveUserQuotaSummary"

_USAGE_TIMEOUT_S = 10.0
_CLAUDE_SCOPED_FAMILIES: frozenset[str] = frozenset({"opus", "sonnet", "fable"})
_WINDOW_BY_FAMILY: dict[str, PlanWindow] = {
    family: window
    for window, family in PLAN_LIMITS.items()
    if family is not None
}
_ANTIGRAVITY_WINDOWS: dict[str, Literal["five_hour", "seven_day"]] = {
    "5h": "five_hour",
    "weekly": "seven_day",
}
_GLM_WINDOWS: dict[tuple[int, int], Literal["five_hour", "seven_day"]] = {
    (3, 5): "five_hour",
    (6, 1): "seven_day",
}
_KIMI_USAGES_WINDOWS: dict[str, Literal["five_hour", "seven_day"]] = {
    "limit_5h": "five_hour",
    "limit_7d": "seven_day",
}
_MINIMAX_WINDOWS: tuple[tuple[Literal["five_hour", "seven_day"], str, str, str], ...] = (
    ("five_hour", "end_time", "current_interval_remaining_percent", "current_interval_status"),
    ("seven_day", "weekly_end_time", "current_weekly_remaining_percent", "current_weekly_status"),
)


def _origin(base_url: str) -> str:
    parsed = urlsplit(base_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("coding plan base_url must be an http(s) URL")
    return f"{parsed.scheme}://{parsed.netloc}"


def _parse_ms_utc(raw_ms: Any) -> datetime | None:
    if not _is_number(raw_ms):
        return None
    try:
        return datetime.fromtimestamp(float(raw_ms) / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_flex_number(value: Any) -> float | None:
    if _is_number(value):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _parse_kimi_reset(entry: Mapping[str, Any]) -> datetime | None:
    raw = entry.get("reset_time")
    if raw is None:
        raw = entry.get("resetTime")
    return parse_iso_utc(raw)


def _add_kimi_bucket(
    entry: Mapping[str, Any],
    slot: Literal["five_hour", "seven_day"],
    now: datetime,
    windows: dict[str, PlanUse],
    held: list[PlanHeld],
) -> None:
    limit = _parse_flex_number(entry.get("limit"))
    used = _parse_flex_number(entry.get("used"))
    remaining = _parse_flex_number(entry.get("remaining"))
    if used is None and limit is not None and remaining is not None:
        used = limit - remaining
    resets_at = _parse_kimi_reset(entry)
    if not (limit is not None and limit > 0 and used is not None and resets_at is not None and resets_at > now):
        return
    ratio = max(0.0, used / limit)
    windows[slot] = PlanUse(used=ratio, resets_at=resets_at)
    if ratio >= 1:
        held.append(PlanHeld(window=slot, until=resets_at))


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def claude_plan_reading(payload: Mapping[str, Any], now: datetime) -> PlanReading:
    """Parse Anthropic ``/api/oauth/usage`` JSON into a ``PlanReading``."""
    if not isinstance(payload, Mapping):
        return PlanReading(observed_at=now)
    windows: dict[str, PlanUse] = {}
    held: list[PlanHeld] = []
    for slot in ("five_hour", "seven_day"):
        raw = payload.get(slot)
        if not isinstance(raw, Mapping):
            continue
        utilization = raw.get("utilization")
        resets_at = parse_iso_utc(raw.get("resets_at"))
        if not (_is_number(utilization) and resets_at is not None and resets_at > now):
            continue
        use = PlanUse(used=utilization / 100, resets_at=resets_at)
        windows[slot] = use
        if use.used >= 1:
            held.append(PlanHeld(window=slot, until=resets_at))

    raw_limits = payload.get("limits")
    if isinstance(raw_limits, list):
        for entry in raw_limits:
            if not isinstance(entry, Mapping) or entry.get("kind") != "weekly_scoped":
                continue
            percent = entry.get("percent")
            resets_at = parse_iso_utc(entry.get("resets_at"))
            if not (_is_number(percent) and percent >= 100 and resets_at is not None and resets_at > now):
                continue
            scope = entry.get("scope")
            model = scope.get("model") if isinstance(scope, Mapping) else None
            display_name = model.get("display_name") if isinstance(model, Mapping) else None
            if not isinstance(display_name, str):
                continue
            family = display_name.strip().lower()
            if family not in _CLAUDE_SCOPED_FAMILIES:
                continue
            held.append(
                PlanHeld(
                    window=_WINDOW_BY_FAMILY.get(family),
                    until=resets_at,
                    family=family,  # type: ignore[arg-type]
                )
            )
    return PlanReading(**windows, limits=held, observed_at=now)


async def read_claude_usage(
    tokens: TokenSet,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanReading:
    headers = {
        "Authorization": f"Bearer {tokens.access_token}",
        "anthropic-beta": _ANTHROPIC_OAUTH_BETA,
        "Accept": "application/json",
    }
    if client is not None:
        resp = await client.get(CLAUDE_USAGE_URL, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=_USAGE_TIMEOUT_S) as new_client:
            resp = await new_client.get(CLAUDE_USAGE_URL, headers=headers)
    resp.raise_for_status()
    return claude_plan_reading(resp.json(), _now_utc())


def grok_plan_reading(payload: Mapping[str, Any], now: datetime) -> PlanReading:
    """Parse ``fetch_xai_billing`` output into a ``PlanReading``.

    Raises when ``ok`` is falsy; only ``USAGE_PERIOD_TYPE_WEEKLY`` maps to
    ``seven_day``, and other period types are omitted rather than mislabeled.
    """
    if not isinstance(payload, Mapping) or not payload.get("ok"):
        status = payload.get("status_code") if isinstance(payload, Mapping) else None
        reason = payload.get("error") if isinstance(payload, Mapping) else None
        raise RuntimeError(f"xAI billing failed: {status or reason or 'unavailable'}")
    period = payload.get("current_period")
    if not isinstance(period, Mapping) or period.get("type") != "USAGE_PERIOD_TYPE_WEEKLY":
        return PlanReading(observed_at=now)
    pct = payload.get("credit_usage_percent")
    resets_at = parse_iso_utc(period.get("end"))
    if not (_is_number(pct) and resets_at is not None and resets_at > now):
        return PlanReading(observed_at=now)
    use = PlanUse(used=pct / 100, resets_at=resets_at)
    held = [PlanHeld(window="seven_day", until=resets_at)] if use.used >= 1 else []
    return PlanReading(seven_day=use, limits=held, observed_at=now)


async def read_grok_usage(
    tokens: TokenSet,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanReading:
    billing = await fetch_xai_billing(tokens.access_token, client=client)
    return grok_plan_reading(billing, _now_utc())


def antigravity_plan_reading(payload: Mapping[str, Any], now: datetime) -> PlanReading:
    """Parse Antigravity ``retrieveUserQuotaSummary`` JSON into a ``PlanReading``.

    Each model group has an independent quota pool; only the Gemini group is
    reported. ``limits`` is always empty because an exhausted Gemini group leaves
    the other models usable.
    """
    if not isinstance(payload, Mapping):
        return PlanReading(observed_at=now)
    groups = payload.get("groups")
    if not isinstance(groups, list):
        return PlanReading(observed_at=now)
    windows: dict[str, PlanUse] = {}
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        if "gemini" not in str(group.get("displayName") or "").lower():
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, Mapping):
                continue
            slot = _ANTIGRAVITY_WINDOWS.get(bucket.get("window"))
            remaining = bucket.get("remainingFraction")
            resets_at = parse_iso_utc(bucket.get("resetTime"))
            if not (slot and _is_number(remaining) and resets_at is not None and resets_at > now):
                continue
            used = max(0.0, min(1.0, 1.0 - float(remaining)))
            prev = windows.get(slot)
            if prev is None or used > prev.used:
                windows[slot] = PlanUse(used=used, resets_at=resets_at)
    return PlanReading(**windows, limits=[], observed_at=now)


async def read_antigravity_usage(
    tokens: TokenSet,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanReading:
    headers = {
        "Authorization": f"Bearer {tokens.access_token}",
        "User-Agent": ANTIGRAVITY_USER_AGENT,
        "Accept": "application/json",
    }
    if client is not None:
        resp = await client.post(ANTIGRAVITY_QUOTA_URL, headers=headers, json={})
    else:
        async with httpx.AsyncClient(timeout=_USAGE_TIMEOUT_S) as new_client:
            resp = await new_client.post(ANTIGRAVITY_QUOTA_URL, headers=headers, json={})
    resp.raise_for_status()
    return antigravity_plan_reading(resp.json(), _now_utc())


def glm_coding_plan_reading(payload: Mapping[str, Any], now: datetime) -> PlanReading:
    """Parse GLM (domestic/international) coding plan quota JSON into a ``PlanReading``.

    Raises when ``success`` is not true or when ``data.limits`` is missing.
    Matches windows by ``(unit, number)`` regardless of ``type``; monthly
    ``unit: 5`` and windows without ``nextResetTime`` or past ``now`` are omitted.
    """
    if not isinstance(payload, Mapping) or payload.get("success") is not True:
        raise RuntimeError("GLM quota API returned unsuccessful response")
    data = payload.get("data")
    raw_limits = data.get("limits") if isinstance(data, Mapping) else None
    if not isinstance(raw_limits, list):
        raise ValueError("unexpected GLM quota payload")
    windows: dict[str, PlanUse] = {}
    held: list[PlanHeld] = []
    for entry in raw_limits:
        if not isinstance(entry, Mapping):
            continue
        unit, number = entry.get("unit"), entry.get("number")
        if isinstance(unit, bool) or isinstance(number, bool):
            continue
        slot = _GLM_WINDOWS.get((unit, number))
        percentage = entry.get("percentage")
        resets_at = _parse_ms_utc(entry.get("nextResetTime"))
        if not (slot and _is_number(percentage) and resets_at is not None and resets_at > now):
            continue
        use = PlanUse(used=percentage / 100, resets_at=resets_at)
        windows[slot] = use
        if use.used >= 1:
            held.append(PlanHeld(window=slot, until=resets_at))
    return PlanReading(**windows, limits=held, observed_at=now)


async def read_glm_coding_usage(
    api_key: str,
    base_url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanReading:
    url = f"{_origin(base_url)}/api/monitor/usage/quota/limit"
    headers = {
        "Authorization": api_key,
        "Accept": "application/json",
    }
    if client is not None:
        resp = await client.get(url, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=_USAGE_TIMEOUT_S) as new_client:
            resp = await new_client.get(url, headers=headers)
    resp.raise_for_status()
    return glm_coding_plan_reading(resp.json(), _now_utc())


def kimi_coding_plan_reading(payload: Mapping[str, Any], now: datetime) -> PlanReading:
    """Parse Kimi coding plan ``/usages`` JSON (ratio or count shape) into a ``PlanReading``."""
    if not isinstance(payload, Mapping):
        raise ValueError("unexpected Kimi quota payload")
    windows: dict[str, PlanUse] = {}
    held: list[PlanHeld] = []

    usages = payload.get("usages")
    if isinstance(usages, Mapping):
        for key, slot in _KIMI_USAGES_WINDOWS.items():
            entry = usages.get(key)
            if not isinstance(entry, Mapping):
                continue
            ratio = _parse_flex_number(entry.get("used_ratio"))
            resets_at = _parse_kimi_reset(entry)
            if ratio is None or resets_at is None or resets_at <= now:
                continue
            windows[slot] = PlanUse(used=ratio, resets_at=resets_at)
            if ratio >= 1:
                held.append(PlanHeld(window=slot, until=resets_at))
        return PlanReading(**windows, limits=held, observed_at=now)

    usage = payload.get("usage")
    limits = payload.get("limits")
    if not isinstance(usage, Mapping) and not isinstance(limits, list):
        raise ValueError("unexpected Kimi quota payload")

    if isinstance(usage, Mapping):
        _add_kimi_bucket(usage, "seven_day", now, windows, held)
    if isinstance(limits, list):
        for item in limits:
            if not isinstance(item, Mapping):
                continue
            win = item.get("window")
            detail = item.get("detail")
            if not (isinstance(win, Mapping) and isinstance(detail, Mapping)):
                continue
            duration = win.get("duration")
            if isinstance(duration, bool) or duration != 300 or win.get("timeUnit") != "TIME_UNIT_MINUTE":
                continue
            _add_kimi_bucket(detail, "five_hour", now, windows, held)
    return PlanReading(**windows, limits=held, observed_at=now)


async def read_kimi_coding_usage(
    api_key: str,
    base_url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanReading:
    url = f"{base_url.rstrip('/')}/usages"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    if client is not None:
        resp = await client.get(url, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=_USAGE_TIMEOUT_S) as new_client:
            resp = await new_client.get(url, headers=headers)
    resp.raise_for_status()
    return kimi_coding_plan_reading(resp.json(), _now_utc())


def minimax_coding_plan_reading(payload: Mapping[str, Any], now: datetime) -> PlanReading:
    """Parse MiniMax coding plan ``/v1/token_plan/remains`` JSON into a ``PlanReading``."""
    if not isinstance(payload, Mapping):
        raise ValueError("unexpected MiniMax quota payload")
    base_resp = payload.get("base_resp")
    status_code = base_resp.get("status_code") if isinstance(base_resp, Mapping) else None
    if isinstance(status_code, bool) or status_code != 0:
        raise RuntimeError("MiniMax quota API returned unsuccessful response")
    remains = payload.get("model_remains")
    if not isinstance(remains, list):
        raise ValueError("unexpected MiniMax quota payload")
    general = next(
        (e for e in remains if isinstance(e, Mapping) and e.get("model_name") == "general"),
        None,
    )
    if general is None:
        return PlanReading(observed_at=now)
    windows: dict[str, PlanUse] = {}
    held: list[PlanHeld] = []
    for slot, end_key, rem_key, status_key in _MINIMAX_WINDOWS:
        rem = general.get(rem_key)
        resets_at = _parse_ms_utc(general.get(end_key))
        status = general.get(status_key)
        if not (_is_number(rem) and resets_at is not None and resets_at > now):
            continue
        used = max(0.0, min(1.0, 1.0 - float(rem) / 100.0))
        windows[slot] = PlanUse(used=used, resets_at=resets_at)
        if used >= 1 or (not isinstance(status, bool) and status == 2):
            held.append(PlanHeld(window=slot, until=resets_at))
    return PlanReading(**windows, limits=held, observed_at=now)


async def read_minimax_coding_usage(
    api_key: str,
    base_url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanReading:
    url = f"{_origin(base_url)}/v1/token_plan/remains"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    if client is not None:
        resp = await client.get(url, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=_USAGE_TIMEOUT_S) as new_client:
            resp = await new_client.get(url, headers=headers)
    resp.raise_for_status()
    return minimax_coding_plan_reading(resp.json(), _now_utc())


KeyPlanReader = Callable[[str, str], Awaitable[PlanReading]]

#: Provider slug -> quota reader taking ``(api_key, base_url)``.
KEY_PLAN_READERS: dict[str, KeyPlanReader] = {
    "z-ai-cn-coding": read_glm_coding_usage,
    "z-ai-coding": read_glm_coding_usage,
    "moonshot-coding": read_kimi_coding_usage,
    "moonshot-cn-coding": read_kimi_coding_usage,
    "minimax-coding": read_minimax_coding_usage,
    "minimax-cn-coding": read_minimax_coding_usage,
}


def _key_cache_id(provider: str, api_key: str) -> str:
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    return f"key_plan_usage:{provider}:{digest}"


async def _resolve_key_plan_credential(
    user_id: str,
    provider: str,
    mc: Any,
    *,
    scope: Literal["personal", "team"] | None = None,
) -> tuple[str, str] | None:
    """Resolve ``(api_key, resolved_scope)`` for ``provider``.

    - ``scope=None``: matches a turn (personal saved -> team saved -> env key).
    - ``scope="team"``: team saved key -> env key only (caller must enforce admin session).
    - ``scope="personal"``: caller's own saved key only.

    Returns ``None`` when no key is found or when the selected saved key points
    to a custom ``base_url``.
    """
    from src.dalton.credentials import get_team_credential_owner_id
    from src.dalton.personal_credentials import resolve_byok_route_for_client
    from src.server.services.account import own_access
    from src.server.services.llm.byok import walk_byok_candidates
    from src.server.services.llm.user_models import ModelSource

    prov_info = mc.get_provider_info(provider) or {}
    saved: Any = None
    saved_scope = scope or "team"

    if scope == "team":
        team_owner = get_team_credential_owner_id() or user_id
        saved, _holding = await walk_byok_candidates(user_id, provider, mc, owner_user_id=team_owner)
    elif (await own_access(user_id, sign_ins=False)).api_keys:
        if scope == "personal":
            saved, _holding = await walk_byok_candidates(user_id, provider, mc, owner_user_id=user_id)
        else:
            route = await resolve_byok_route_for_client(
                user_id, "", ModelSource.SYSTEM, {"provider": provider}, mc
            )
            if route is not None:
                saved, saved_scope = route.key, route.credential_scope or "team"

    raw_key = saved.get("api_key") if isinstance(saved, Mapping) else None
    api_key = raw_key.strip() if isinstance(raw_key, str) else ""
    if api_key:
        if _has_custom_endpoint_override(provider, prov_info, {provider: saved.get("base_url")}):
            return None
        return api_key, saved_scope
    if scope == "personal":
        return None

    env_name = prov_info.get("env_key")
    env_val = os.getenv(env_name, "").strip() if isinstance(env_name, str) and env_name else ""
    if env_val:
        return env_val, "team"
    return None


async def key_plan_usage(
    user_id: str,
    provider: str,
    *,
    scope: Literal["personal", "team"] | None = None,
) -> PlanReading | None:
    """Read a key-based coding plan's usage for ``user_id``.

    Returns ``None`` for unregistered providers, missing/custom-routed keys, or
    team/env keys requested by an external member (when ``scope`` is omitted).
    Reuses ``subscription_usage``'s cache TTL, failure marker, and ``UsageUnavailable``.
    """
    read = KEY_PLAN_READERS.get(provider)
    if read is None:
        return None

    from src.dalton.access_tiers import is_internal_or_admin
    from src.dalton.settings import is_dalton_auth_enabled
    from src.llms.llm import LLM as LLMFactory
    from src.server.services.subscription_usage import (
        FRESH_S,
        _FAILED,
        UsageUnavailable,
    )
    from src.utils.cache.redis_cache import get_cache_client

    mc = LLMFactory.get_model_config()
    base_url = str((mc.get_provider_info(provider) or {}).get("base_url") or "").strip()
    if not base_url:
        return None
    resolved = await _resolve_key_plan_credential(user_id, provider, mc, scope=scope)
    if resolved is None:
        return None
    api_key, resolved_scope = resolved
    if scope is None and resolved_scope == "team" and is_dalton_auth_enabled():
        if not await is_internal_or_admin(user_id):
            return None

    cache = get_cache_client()
    cache_key = _key_cache_id(provider, api_key)
    if kept := await cache.get(cache_key):
        if kept == _FAILED:
            raise UsageUnavailable("failed a moment ago")
        return PlanReading.model_validate(kept)
    try:
        reading = await read(api_key, base_url)
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        logger.warning(
            "[plan_usage] %s usage unread for user_id=%s: %s",
            provider,
            user_id,
            status or type(e).__name__,
        )
        if (kept := await cache.get(cache_key)) and kept != _FAILED:
            return PlanReading.model_validate(kept)
        await cache.set(cache_key, _FAILED, ttl=FRESH_S)
        raise UsageUnavailable(type(e).__name__) from e
    await cache.set(cache_key, reading.model_dump(mode="json"), ttl=FRESH_S)
    return reading
