"""Unit tests for key-based coding plan usage (GLM parser, reader, key/scope/cache, route)."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
from fastapi import HTTPException

from src.dalton import access_tiers as _access_tiers_mod
from src.dalton import credentials as _creds_mod
from src.dalton import personal_credentials as _personal_credentials_mod
from src.dalton import settings as _settings_mod
from src.dalton.app import router as dalton_router
from src.dalton.deployment_credentials import auth as _deploy_auth_mod
from src.dalton.llm import plan_usage
from src.llms.llm import LLM as _LLM_cls
from src.server.database import api_keys as _api_keys_db_mod
from src.server.models.plan_use import PlanReading, PlanUse
from src.server.services import account as account_mod
from src.server.services import subscription_usage as sub_usage_mod
from src.server.services.llm.clients import OwnKeyRoute
from src.utils.cache import redis_cache as redis_cache_mod

_ORIG_IS_AUTH_ENABLED = _settings_mod.is_dalton_auth_enabled
_ORIG_IS_INTERNAL_OR_ADMIN = _access_tiers_mod.is_internal_or_admin
_ORIG_OWN_ACCESS = account_mod.own_access
_ORIG_RESOLVE_BYOK_ROUTE = _personal_credentials_mod.resolve_byok_route_for_client
_ORIG_GET_TEAM_OWNER = _personal_credentials_mod.get_team_credential_owner_id
_ORIG_GET_BYOK_CONFIGS = _api_keys_db_mod.get_byok_configs_for_providers
_ORIG_GET_MODEL_CONFIG = _LLM_cls.get_model_config
_ORIG_GET_CACHE_CLIENT = redis_cache_mod.get_cache_client
_ORIG_REQUIRE_ADMIN_SESSION = _deploy_auth_mod.require_deployment_admin_session

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
SOON = NOW + timedelta(hours=3)
LATER = NOW + timedelta(days=5)
PAST = NOW - timedelta(minutes=10)
MANIFEST_BASE = "https://open.bigmodel.cn/api/anthropic"


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class _MemCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.store[key] = value


class _FakeMC:
    def get_provider_info(self, provider: str) -> dict[str, Any]:
        if provider == "z-ai-cn-coding":
            return {
                "base_url": MANIFEST_BASE,
                "env_key": "ZAI_CN_CODING_API_KEY",
                "access_type": "coding_plan",
            }
        return {}

    def get_parent_provider(self, provider: str) -> str | None:
        return None

    def get_child_variants(self, provider: str) -> list[str]:
        return []

    def shares_api_key(self, provider: str, holder: str) -> bool:
        return provider == holder

    def connection_of(self, provider: str) -> str:
        return provider

    def models_from(self, provider: str) -> str:
        return provider


def test_glm_coding_plan_reading_windows_missing_full_and_failure() -> None:
    payload = {
        "code": 200,
        "msg": "ok",
        "data": {
            "limits": [
                {
                    "type": "TOKENS_LIMIT",
                    "unit": 3,
                    "number": 5,
                    "percentage": 12,
                    "nextResetTime": _ms(SOON),
                },
                {
                    "type": "CREDIT_LIMIT",
                    "unit": 6,
                    "number": 1,
                    "percentage": 100,
                    "nextResetTime": _ms(LATER),
                },
                {
                    "type": "TIME_LIMIT",
                    "unit": 5,
                    "number": 1,
                    "percentage": 99,
                    "nextResetTime": _ms(LATER),
                },
            ]
        },
        "success": True,
    }
    reading = plan_usage.glm_coding_plan_reading(payload, NOW)
    assert reading.five_hour == PlanUse(used=0.12, resets_at=SOON)
    assert reading.seven_day == PlanUse(used=1.0, resets_at=LATER)
    assert [(h.window, h.until) for h in reading.limits] == [("seven_day", LATER)]

    # Missing nextResetTime (unused) and expired reset are omitted.
    partial = {
        "success": True,
        "data": {
            "limits": [
                {"unit": 3, "number": 5, "percentage": 0},
                {"unit": 6, "number": 1, "percentage": 50, "nextResetTime": _ms(PAST)},
                {"unit": True, "number": 5, "percentage": 10, "nextResetTime": _ms(SOON)},
            ]
        },
    }
    empty = plan_usage.glm_coding_plan_reading(partial, NOW)
    assert empty.five_hour is None and empty.seven_day is None and empty.limits == []

    for bad in ({}, {"success": False, "data": {}}, {"success": 1, "data": {}}):
        with pytest.raises(RuntimeError):
            plan_usage.glm_coding_plan_reading(bad, NOW)
    with pytest.raises(ValueError):
        plan_usage.glm_coding_plan_reading({"success": True, "data": {}}, NOW)


def test_kimi_and_minimax_parsers() -> None:
    # Kimi shape A: ratios, monthly ignored.
    kimi_a = plan_usage.kimi_coding_plan_reading(
        {
            "usages": {
                "limit_5h": {"used_ratio": 0.25, "reset_time": SOON.isoformat()},
                "limit_7d": {"used_ratio": 1.0, "resetTime": LATER.isoformat()},
                "limit_month_total": {"used_ratio": 0.9, "reset_time": LATER.isoformat()},
            }
        },
        NOW,
    )
    assert kimi_a.five_hour == PlanUse(used=0.25, resets_at=SOON)
    assert kimi_a.seven_day == PlanUse(used=1.0, resets_at=LATER)
    assert [(h.window, h.until) for h in kimi_a.limits] == [("seven_day", LATER)]

    # Kimi shape B: string numbers, used derived from limit - remaining, 300min window.
    kimi_b = plan_usage.kimi_coding_plan_reading(
        {
            "usage": {"limit": "500", "used": "125", "reset_time": LATER.isoformat()},
            "limits": [
                {
                    "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                    "detail": {"limit": "100", "remaining": "80", "resetTime": SOON.isoformat()},
                }
            ],
        },
        NOW,
    )
    assert kimi_b.seven_day == PlanUse(used=0.25, resets_at=LATER)
    assert kimi_b.five_hour == PlanUse(used=0.2, resets_at=SOON)
    assert kimi_b.limits == []

    for bad in ({}, {"other": 1}, None):
        with pytest.raises(ValueError):
            plan_usage.kimi_coding_plan_reading(bad, NOW)

    # MiniMax: general only, status==2 marks limit held, non-zero status_code raises.
    mm = plan_usage.minimax_coding_plan_reading(
        {
            "model_remains": [
                {
                    "model_name": "general",
                    "end_time": _ms(SOON),
                    "current_interval_status": 1,
                    "current_interval_remaining_percent": 70,
                    "weekly_end_time": _ms(LATER),
                    "current_weekly_status": 2,
                    "current_weekly_remaining_percent": 10,
                },
                {
                    "model_name": "video",
                    "end_time": _ms(SOON),
                    "current_interval_status": 2,
                    "current_interval_remaining_percent": 0,
                },
            ],
            "base_resp": {"status_code": 0},
        },
        NOW,
    )
    assert mm.five_hour is not None and abs(mm.five_hour.used - 0.3) < 1e-9
    assert mm.seven_day is not None and abs(mm.seven_day.used - 0.9) < 1e-9
    assert [(h.window, h.until) for h in mm.limits] == [("seven_day", LATER)]

    with pytest.raises(RuntimeError):
        plan_usage.minimax_coding_plan_reading({"model_remains": [], "base_resp": {"status_code": 1004}}, NOW)
    with pytest.raises(ValueError):
        plan_usage.minimax_coding_plan_reading({"base_resp": {"status_code": 0}}, NOW)


@pytest.mark.asyncio
async def test_read_glm_kimi_minimax_urls_and_auth() -> None:
    seen: list[httpx.Request] = []
    future_ms = _ms(datetime.now(timezone.utc) + timedelta(days=2))
    future_iso = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "quota/limit" in request.url.path:
            return httpx.Response(
                200,
                json={"success": True, "data": {"limits": [{"unit": 6, "number": 1, "percentage": 22, "nextResetTime": future_ms}]}},
            )
        if request.url.path.endswith("/usages"):
            return httpx.Response(200, json={"usages": {"limit_7d": {"used_ratio": 0.4, "reset_time": future_iso}}})
        return httpx.Response(
            200,
            json={
                "model_remains": [
                    {"model_name": "general", "weekly_end_time": future_ms, "current_weekly_status": 1, "current_weekly_remaining_percent": 60}
                ],
                "base_resp": {"status_code": 0},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        glm_cn = await plan_usage.read_glm_coding_usage("glm-key", "https://open.bigmodel.cn/api/anthropic", client=client)
        glm_intl = await plan_usage.read_glm_coding_usage("glm-intl", "https://api.z.ai/api/anthropic", client=client)
        kimi_intl = await plan_usage.read_kimi_coding_usage("kimi-key", "https://api.kimi.ai/coding/v1", client=client)
        kimi_cn = await plan_usage.read_kimi_coding_usage("kimi-cn", "https://api.kimi.com/coding/v1", client=client)
        mm_intl = await plan_usage.read_minimax_coding_usage("mm-key", "https://api.minimax.io/anthropic", client=client)
        mm_cn = await plan_usage.read_minimax_coding_usage("mm-cn", "https://api.minimax.cn/anthropic", client=client)

    assert [str(r.url) for r in seen] == [
        "https://open.bigmodel.cn/api/monitor/usage/quota/limit",
        "https://api.z.ai/api/monitor/usage/quota/limit",
        "https://api.kimi.ai/coding/v1/usages",
        "https://api.kimi.com/coding/v1/usages",
        "https://api.minimax.io/v1/token_plan/remains",
        "https://api.minimax.cn/v1/token_plan/remains",
    ]
    assert seen[0].headers["authorization"] == "glm-key"
    assert seen[1].headers["authorization"] == "glm-intl"
    assert seen[2].headers["authorization"] == "Bearer kimi-key"
    assert seen[3].headers["authorization"] == "Bearer kimi-cn"
    assert seen[4].headers["authorization"] == "Bearer mm-key"
    assert seen[5].headers["authorization"] == "Bearer mm-cn"
    assert glm_cn.seven_day is not None and glm_cn.seven_day.used == 0.22
    assert glm_intl.seven_day is not None and glm_intl.seven_day.used == 0.22
    assert kimi_intl.seven_day is not None and kimi_intl.seven_day.used == 0.4
    assert kimi_cn.seven_day is not None and kimi_cn.seven_day.used == 0.4
    assert mm_intl.seven_day is not None and abs(mm_intl.seven_day.used - 0.4) < 1e-9
    assert mm_cn.seven_day is not None and abs(mm_cn.seven_day.used - 0.4) < 1e-9

    def fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="secret-body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await plan_usage.read_glm_coding_usage("glm-key", MANIFEST_BASE, client=client)

    assert set(plan_usage.KEY_PLAN_READERS) == {
        "z-ai-cn-coding",
        "z-ai-coding",
        "moonshot-coding",
        "moonshot-cn-coding",
        "minimax-coding",
        "minimax-cn-coding",
    }
    assert await plan_usage.key_plan_usage("u-1", "doubao-coding") is None
    assert await plan_usage.key_plan_usage("u-1", "go") is None
    assert await plan_usage.key_plan_usage("u-1", "fireworks-nexus") is None


def _patch_key_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_enabled: bool,
    is_internal: bool,
    byok_active: bool,
    route: OwnKeyRoute | None,
    env_val: str | None,
    reader: Any,
) -> _MemCache:
    cache = _MemCache()
    monkeypatch.setattr(
        _settings_mod,
        "is_dalton_auth_enabled",
        create_autospec(_ORIG_IS_AUTH_ENABLED, return_value=auth_enabled),
    )
    monkeypatch.setattr(
        _access_tiers_mod,
        "is_internal_or_admin",
        create_autospec(_ORIG_IS_INTERNAL_OR_ADMIN, return_value=is_internal),
    )
    monkeypatch.setattr(
        account_mod,
        "own_access",
        create_autospec(
            _ORIG_OWN_ACCESS,
            return_value=SimpleNamespace(api_keys=byok_active),
        ),
    )
    monkeypatch.setattr(
        _personal_credentials_mod,
        "resolve_byok_route_for_client",
        create_autospec(_ORIG_RESOLVE_BYOK_ROUTE, return_value=route),
    )
    monkeypatch.setattr(
        _LLM_cls,
        "get_model_config",
        create_autospec(_ORIG_GET_MODEL_CONFIG, return_value=_FakeMC()),
    )
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(_ORIG_GET_CACHE_CLIENT, return_value=cache),
    )
    monkeypatch.setitem(plan_usage.KEY_PLAN_READERS, "z-ai-cn-coding", reader)
    if env_val is None:
        monkeypatch.delenv("ZAI_CN_CODING_API_KEY", raising=False)
    else:
        monkeypatch.setenv("ZAI_CN_CODING_API_KEY", env_val)
    return cache


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "is_internal", "expected_visible"),
    [
        ("personal", True, True),
        ("personal", False, True),
        ("team", True, True),
        ("team", False, False),
        ("env", True, True),
        ("env", False, False),
    ],
)
async def test_key_plan_usage_scope_matrix(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    is_internal: bool,
    expected_visible: bool,
) -> None:
    """Runs through the real ``resolve_byok_route_for_client`` / ``resolve_credential_owner``."""
    sample = PlanReading(five_hour=PlanUse(used=0.2, resets_at=SOON), observed_at=NOW)
    calls: list[str] = []

    async def fake_reader(api_key: str, base_url: str) -> PlanReading:
        calls.append(api_key)
        assert base_url == MANIFEST_BASE
        return sample

    reader = create_autospec(plan_usage.read_glm_coding_usage, side_effect=fake_reader)
    cache = _MemCache()
    team_uid = _creds_mod.TEAM_CREDENTIAL_OWNER_ID

    stored_by_owner: dict[str, dict[str, dict[str, Any]]] = {}
    if source == "personal":
        stored_by_owner["u-1"] = {
            "z-ai-cn-coding": {"api_key": "personal-secret-key", "base_url": MANIFEST_BASE + "/"}
        }
        byok_active = True
        env_val = "env-fallback-should-not-win"
        expected_key = "personal-secret-key"
    elif source == "team":
        stored_by_owner[team_uid] = {
            "z-ai-cn-coding": {"api_key": "team-secret-key", "base_url": MANIFEST_BASE}
        }
        byok_active = True
        env_val = "env-fallback-should-not-win"
        expected_key = "team-secret-key"
    else:
        byok_active = False
        env_val = "env-secret-key"
        expected_key = env_val

    async def fake_get_byok(
        _actor: str,
        providers: list[str],
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, dict[str, Any]]:
        bucket = stored_by_owner.get(owner_user_id or "", {})
        return {p: bucket[p] for p in providers if p in bucket}

    monkeypatch.setattr(
        _settings_mod,
        "is_dalton_auth_enabled",
        create_autospec(_ORIG_IS_AUTH_ENABLED, return_value=True),
    )
    monkeypatch.setattr(
        _access_tiers_mod,
        "is_internal_or_admin",
        create_autospec(_ORIG_IS_INTERNAL_OR_ADMIN, return_value=is_internal),
    )
    monkeypatch.setattr(
        _personal_credentials_mod,
        "get_team_credential_owner_id",
        create_autospec(_ORIG_GET_TEAM_OWNER, return_value=team_uid),
    )
    monkeypatch.setattr(
        account_mod,
        "own_access",
        create_autospec(_ORIG_OWN_ACCESS, return_value=SimpleNamespace(api_keys=byok_active)),
    )
    monkeypatch.setattr(
        _api_keys_db_mod,
        "get_byok_configs_for_providers",
        create_autospec(_ORIG_GET_BYOK_CONFIGS, side_effect=fake_get_byok),
    )
    monkeypatch.setattr(
        _LLM_cls,
        "get_model_config",
        create_autospec(_ORIG_GET_MODEL_CONFIG, return_value=_FakeMC()),
    )
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(_ORIG_GET_CACHE_CLIENT, return_value=cache),
    )
    monkeypatch.setitem(plan_usage.KEY_PLAN_READERS, "z-ai-cn-coding", reader)
    monkeypatch.setenv("ZAI_CN_CODING_API_KEY", env_val)

    got = await plan_usage.key_plan_usage("u-1", "z-ai-cn-coding")
    if expected_visible:
        assert got == sample
        assert calls == [expected_key]
        digest = hashlib.sha256(expected_key.encode("utf-8")).hexdigest()[:16]
        assert f"key_plan_usage:z-ai-cn-coding:{digest}" in cache.store
        assert all(expected_key not in k for k in cache.store)
    else:
        assert got is None
        assert calls == []

    # Explicit scope separation: personal never falls back to team/env; team never reads personal.
    if source == "personal":
        assert await plan_usage.key_plan_usage("u-1", "z-ai-cn-coding", scope="personal") == sample
        got_team = await plan_usage.key_plan_usage("admin-1", "z-ai-cn-coding", scope="team")
        assert got_team == sample
        assert calls[-1] == "env-fallback-should-not-win"
    elif source == "team":
        assert await plan_usage.key_plan_usage("u-1", "z-ai-cn-coding", scope="personal") is None
        assert await plan_usage.key_plan_usage("admin-1", "z-ai-cn-coding", scope="team") == sample
    else:
        assert await plan_usage.key_plan_usage("u-1", "z-ai-cn-coding", scope="personal") is None
        assert await plan_usage.key_plan_usage("admin-1", "z-ai-cn-coding", scope="team") == sample


@pytest.mark.asyncio
async def test_key_plan_usage_custom_base_url_unregistered_and_failure_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fake_reader(api_key: str, _base_url: str) -> PlanReading:
        calls.append(api_key)
        raise TimeoutError("upstream timeout")

    reader = create_autospec(plan_usage.read_glm_coding_usage, side_effect=fake_reader)

    # Unregistered provider returns None without touching anything.
    assert await plan_usage.key_plan_usage("u-1", "unregistered-provider") is None

    # Custom base_url returns None and does NOT fall through to env key.
    custom_route = OwnKeyRoute(
        key={"api_key": "custom-key", "base_url": "https://proxy.example.com/v1"},
        base_url="https://proxy.example.com/v1",
        provider="z-ai-cn-coding",
        holding="z-ai-cn-coding",
        credential_scope="personal",
        owner_user_id="u-1",
    )
    _patch_key_env(
        monkeypatch,
        auth_enabled=True,
        is_internal=True,
        byok_active=True,
        route=custom_route,
        env_val="env-key-unused",
        reader=reader,
    )
    assert await plan_usage.key_plan_usage("u-1", "z-ai-cn-coding") is None
    assert calls == []

    # Single-user mode bypasses internal check; failed read is cached via _FAILED.
    cache = _patch_key_env(
        monkeypatch,
        auth_enabled=False,
        is_internal=False,
        byok_active=False,
        route=None,
        env_val="solo-env-key",
        reader=reader,
    )
    for _ in range(2):
        with pytest.raises(sub_usage_mod.UsageUnavailable):
            await plan_usage.key_plan_usage("u-solo", "z-ai-cn-coding")
    assert calls == ["solo-env-key"]
    digest = hashlib.sha256(b"solo-env-key").hexdigest()[:16]
    assert cache.store[f"key_plan_usage:z-ai-cn-coding:{digest}"] == sub_usage_mod._FAILED


@pytest.mark.asyncio
async def test_key_plan_usage_route_returns_502_on_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import Request

    req = Request({"type": "http", "method": "GET", "path": "/api/v1/dalton/plan-usage/z-ai-cn-coding", "headers": []})
    sample = PlanReading(seven_day=PlanUse(used=0.5, resets_at=LATER), observed_at=NOW)
    orig = plan_usage.key_plan_usage
    monkeypatch.setattr(
        plan_usage,
        "key_plan_usage",
        create_autospec(orig, return_value=sample),
    )
    assert await dalton_router.get_key_plan_usage_endpoint("z-ai-cn-coding", req, "u-1", scope=None, credentials=None) == sample

    # scope="team" enforces require_deployment_admin_session.
    monkeypatch.setattr(
        dalton_router,
        "require_deployment_admin_session",
        create_autospec(_ORIG_REQUIRE_ADMIN_SESSION, side_effect=HTTPException(status_code=403, detail="forbidden")),
    )
    with pytest.raises(HTTPException) as forbidden:
        await dalton_router.get_key_plan_usage_endpoint("z-ai-cn-coding", req, "u-1", scope="team", credentials=None)
    assert forbidden.value.status_code == 403

    monkeypatch.setattr(
        plan_usage,
        "key_plan_usage",
        create_autospec(orig, side_effect=sub_usage_mod.UsageUnavailable("boom")),
    )
    with pytest.raises(HTTPException) as err:
        await dalton_router.get_key_plan_usage_endpoint("z-ai-cn-coding", req, "u-1", scope=None, credentials=None)
    assert err.value.status_code == 502
    assert err.value.error["code"] == "usage_unavailable"
    assert err.value.error["retryable"] is True
