"""M9 Step 1 baseline snapshots for Dalton Data Map rendering and health checks.

Captures deterministic, byte-identical JSON baselines for two plugin configurations
without modifying any production code under ``src/``:

- ``with_extras``: ``DALTON_EXTRA_PLUGINS_DIR`` points to
  ``scripts/dalton/research_runtime/extra_plugins`` inside the repo (skipped if absent).
- ``without_extras``: ``DALTON_EXTRA_PLUGINS_DIR`` points to an empty directory
  (standalone Core installation shape).

Default runs compare strictly against committed snapshots under
``tests/unit/dalton/snapshots/``. Pass ``--update-m9-data-map-baseline`` to
regenerate snapshots intentionally.
"""

from __future__ import annotations

import asyncio
from datetime import date
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from harness.config import file_utils as harness_file_utils
from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod
from src.config import core as config_core
from src.config import tool_settings
from src.dalton import plugin_loader, web_search_spec
from src.dalton.capabilities import CapabilityId, effective_capabilities
from src.dalton.data_map import builder as data_map_builder
from src.dalton.data_map import health as data_map_health
from src.dalton.database import data_map as db_data_map
from src.dalton.public_stdio_metrics import load_public_stdio_metrics_document
from src.dalton.settings import get_dalton_config
from src.tools.web import manifest as web_manifest
from tests.unit.dalton.unit_fixtures import (
    assert_or_update_json as shared_assert_or_update_json,
    offline_data_map_token_estimate,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
EXTRA_PLUGINS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
SNAPSHOT_DIR = Path(__file__).resolve().parent / "snapshots"
WITH_EXTRAS_SNAPSHOT = SNAPSHOT_DIR / "m9_data_map_baseline_with_extras.json"
WITHOUT_EXTRAS_SNAPSHOT = SNAPSHOT_DIR / "m9_data_map_baseline_without_extras.json"

FIXED_DATE = date(2026, 11, 20)
LOOPBACK_RESEARCH_HOST_URL = "http://127.0.0.1:8951"
LOOPBACK_DISCORD_MCP_URL = "http://127.0.0.1:8952/mcp"

_ORIG_GET_AGENT_CONFIG_DICT = tool_settings._get_agent_config_dict
_ORIG_PROBE_TODAY = data_map_health._probe_today
_ORIG_TODAY_CACHE_DATE = data_map_builder.today_cache_date
_ORIG_ESTIMATE_DATA_MAP_TOKENS = data_map_builder.estimate_data_map_tokens
_ORIG_EXECUTE_PROBES = data_map_health._execute_probes
_ORIG_GET_FRED_SERIES = macro_mod.get_fred_series
_ORIG_GET_TREASURY_DATA = macro_mod.get_treasury_data
_ORIG_CHECK_DATA_TASK_RUNS_HEALTH = data_map_health.check_data_task_runs_health
_ORIG_UPSERT_SOURCE_HEALTH_BATCH = db_data_map.upsert_source_health_batch
_ORIG_UPSERT_CACHED_DATA_MAP = db_data_map.upsert_cached_data_map
_ORIG_FETCH_ALL_SOURCE_HEALTH = db_data_map.fetch_all_source_health
_ORIG_FETCH_CONVERSATION_ARCHIVE_STATS = db_data_map.fetch_conversation_archive_stats
_ORIG_GET_CACHED_DATA_MAP = db_data_map.get_cached_data_map

_FIXED_CONVERSATION_STATS: dict[str, Any] = {
    "total_cards": 120,
    "min_date": "2026-01-10",
    "max_date": "2026-11-19",
    "by_type": {
        "fact": 40,
        "estimate": 15,
        "model_assumption": 10,
        "opinion": 20,
        "question": 12,
        "decision": 13,
        "todo": 10,
    },
    "top_subjects": [
        {"label": "NVDA", "count": 24},
        {"label": "MSFT", "count": 18},
        {"label": "AAPL", "count": 12},
    ],
}

_FIXED_HEALTH_MAP: dict[str, dict[str, Any]] = {
    "web_search": {"status": "available", "latest_date": "2026-11-20"},
    "x_search": {"status": "available", "latest_date": "2026-11-20"},
    "market_quotes": {"status": "available", "latest_date": "2026-11-20"},
    "sec_filings": {"status": "available", "latest_date": "2026-11-15"},
    "conversation_search": {"status": "available", "latest_date": "2026-11-19"},
    "all": {"status": "available", "latest_date": "2026-11-19"},
    "alphaengine": {"status": "available", "latest_date": "2026-03-15"},
    "guidepoint": {"status": "available", "latest_date": "2026-11-18"},
    "transcript": {"status": "unavailable", "error_type": "TimeoutError"},
    "company-wiki": {"status": "available", "latest_date": "2026-11-19"},
    "sales-notes": {"status": "available", "latest_date": "2026-11-17"},
    "tmtb": {"status": "available", "latest_date": "2026-11-18"},
    "funda-ai": {"status": "available", "latest_date": "2026-11-18"},
    "sec": {"status": "available", "latest_date": "2026-11-15"},
    "estimates": {"status": "available", "latest_date": "2026-11-18"},
    "cn-hk": {"status": "available", "latest_date": None},
    "fred": {"status": "available", "latest_date": None},
    "treasury": {"status": "available", "latest_date": None},
    "market-regime": {"status": "available", "latest_date": "2026-11-19"},
    "bbg": {"status": "available", "latest_date": "2026-11-11"},
    "xueqiu": {"status": "unavailable", "error_type": "空结果"},
    "employee": {"status": "unavailable", "error_type": "空结果"},
    "last30days": {"status": "unprobed", "error_type": "成本高跳过探测"},
    "x-timeline": {"status": "unavailable", "error_type": "空结果"},
    "tmeet": {"status": "available", "latest_date": "2026-11-18"},
    "wechat-mp": {"status": "available", "latest_date": "2026-11-19"},
}

def _registered_web_provider_env_keys() -> set[str]:
    keys: set[str] = set()
    for spec in web_manifest._load_base_web_providers().values():
        if spec.env_key:
            keys.add(spec.env_key)
    gemini_spec = web_search_spec._build_gemini_grounding_spec()
    if gemini_spec.env_key:
        keys.add(gemini_spec.env_key)
    return keys


def _clear_all_caches() -> None:
    plugin_loader.clear_plugin_index_cache()
    config_core.clear_config_cache()
    harness_file_utils.clear_config_cache()
    get_dalton_config.cache_clear()
    web_manifest._load_base_web_providers.cache_clear()


def _reset_minimal_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    home_dir: Path,
    extra_plugins_dir: Path,
    app_env: str,
    host_platform: str = "linux",
    extra_env: dict[str, str] | None = None,
    x_search_enabled: bool = True,
) -> None:
    """Apply minimal deterministic environment whitelist and clear config/plugin caches."""
    provider_keys = _registered_web_provider_env_keys()
    for key in list(os.environ.keys()):
        if (
            key.startswith("DALTON_")
            or key in (
                "APP_ENV",
                "SEARCH_API",
                "XAI_API_KEY",
                "CHANNEL_GATEWAY_URL",
                "LANGALPHA_CONFIG_FILE",
                "PTC_CONFIG_FILE",
            )
            or key in provider_keys
        ):
            monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("TMPDIR", str(home_dir))
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("DALTON_HOST_PLATFORM", host_platform)
    monkeypatch.setenv("DALTON_TIMEZONE", "Asia/Shanghai")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_plugins_dir))
    monkeypatch.setenv("SEARCH_API", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "dummy-baseline-tavily-key")
    for key, val in (extra_env or {}).items():
        monkeypatch.setenv(key, val)

    monkeypatch.setattr(
        tool_settings,
        "_get_agent_config_dict",
        create_autospec(
            _ORIG_GET_AGENT_CONFIG_DICT,
            return_value={
                "search_api": "tavily",
                "x_search": {"enabled": x_search_enabled},
            },
        ),
    )
    monkeypatch.setattr(
        data_map_health,
        "_probe_today",
        create_autospec(_ORIG_PROBE_TODAY, return_value=FIXED_DATE),
    )
    monkeypatch.setattr(
        data_map_builder,
        "today_cache_date",
        create_autospec(_ORIG_TODAY_CACHE_DATE, return_value=FIXED_DATE),
    )
    monkeypatch.setattr(
        data_map_builder,
        "estimate_data_map_tokens",
        create_autospec(
            _ORIG_ESTIMATE_DATA_MAP_TOKENS,
            side_effect=offline_data_map_token_estimate,
        ),
    )
    _clear_all_caches()


def _normalize_probe_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for row in results:
        status = str(row.get("status") or "")
        raw_latency = int(row.get("latency_ms") or 0)
        assert raw_latency >= 0
        if status == "unprobed":
            assert raw_latency == 0
            latency = 0
        else:
            latency = 1
        detail = row.get("detail")
        normalized.append(
            {
                "category": row.get("category"),
                "detail": detail if isinstance(detail, dict) else {},
                "error_type": row.get("error_type"),
                "latest_date": row.get("latest_date"),
                "latency_ms": latency,
                "source_id": row.get("source_id"),
                "status": status,
            }
        )
    normalized.sort(key=lambda item: str(item["source_id"] or ""))
    return normalized


def _capture_map_views(
    monkeypatch: pytest.MonkeyPatch,
    *,
    x_search_enabled: bool,
    team_memory_enabled: bool,
    excluded_sources: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    active_caps = effective_capabilities()
    common_kwargs: dict[str, Any] = {
        "health_map": _FIXED_HEALTH_MAP,
        "conversation_stats": _FIXED_CONVERSATION_STATS,
        "x_search_enabled": x_search_enabled,
        "capabilities": active_caps,
        "excluded_sources": excluded_sources,
    }
    dynamic_catalog = [
        {"id": "company-wiki", "category": "research", "title": "公司资料库"},
        {"id": "discord-history", "category": "research", "title": "Discord 频道历史"},
        {"id": "custom-dynamic-feed", "category": "research", "title": "Custom Dynamic Feed", "rules": "limit<=5"},
        {"id": "web-news", "category": "web", "title": "filtered handoff"},
        {"id": "skill-only-route", "category": "research", "kind": "skill", "title": "filtered skill"},
    ]

    full_md = data_map_builder.render_data_map_markdown(
        catalog_routes=None,
        max_tokens=10000,
        **common_kwargs,
    )
    budget_1500 = data_map_builder.render_data_map_markdown(
        catalog_routes=None,
        max_tokens=1500,
        **common_kwargs,
    )
    budget_1200 = data_map_builder.render_data_map_markdown(
        catalog_routes=None,
        max_tokens=1200,
        **common_kwargs,
    )
    budget_900 = data_map_builder.render_data_map_markdown(
        catalog_routes=None,
        max_tokens=900,
        **common_kwargs,
    )
    empty_catalog_md = data_map_builder.render_data_map_markdown(
        catalog_routes=[],
        max_tokens=10000,
        **common_kwargs,
    )
    dynamic_catalog_md = data_map_builder.render_data_map_markdown(
        catalog_routes=dynamic_catalog,
        max_tokens=10000,
        **common_kwargs,
    )

    # Cache row stores the unfiltered, x_search-enabled render so replay truly
    # exercises excluded_sources / x_search / team_memory filtering on read.
    unfiltered_cached_md = data_map_builder.render_data_map_markdown(
        catalog_routes=None,
        health_map=_FIXED_HEALTH_MAP,
        conversation_stats=_FIXED_CONVERSATION_STATS,
        x_search_enabled=True,
        capabilities=active_caps,
        excluded_sources=frozenset(),
    )
    cached_row = {
        "rendered_markdown": unfiltered_cached_md,
        "payload": {
            "health_map": _FIXED_HEALTH_MAP,
            "conversation_stats": _FIXED_CONVERSATION_STATS,
        },
    }
    monkeypatch.setattr(
        db_data_map,
        "get_cached_data_map",
        create_autospec(_ORIG_GET_CACHED_DATA_MAP, return_value=cached_row),
    )

    async def _replay_cache() -> dict[str, str]:
        on_on = await data_map_builder.get_or_build_data_map_markdown(
            cache_date=FIXED_DATE,
            x_search_enabled=True,
            team_memory_enabled=True,
            excluded_sources=frozenset(),
        )
        off_off = await data_map_builder.get_or_build_data_map_markdown(
            cache_date=FIXED_DATE,
            x_search_enabled=False,
            team_memory_enabled=False,
            excluded_sources=frozenset(),
        )
        filtered = await data_map_builder.get_or_build_data_map_markdown(
            cache_date=FIXED_DATE,
            x_search_enabled=False,
            team_memory_enabled=team_memory_enabled,
            excluded_sources=excluded_sources,
        )
        return {
            "tm_on_x_on": on_on,
            "tm_off_x_off": off_off,
            "with_scenario_filters": filtered,
        }

    cache_replay = asyncio.run(_replay_cache())
    static_md = data_map_builder.render_static_data_map_markdown(
        x_search_enabled=x_search_enabled,
        team_memory_enabled=team_memory_enabled,
        capabilities=active_caps,
        excluded_sources=excluded_sources,
    )

    return {
        "budgets": {
            "10000": full_md,
            "1200": budget_1200,
            "1500": budget_1500,
            "900": budget_900,
        },
        "cache_replay": cache_replay,
        "catalog_variants": {
            "dynamic": dynamic_catalog_md,
            "empty": empty_catalog_md,
        },
        "enabled_capabilities": sorted(cap.value for cap in active_caps),
        "static_unprobed": static_md,
    }


def _capture_health_scenario(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tmp_path: Path,
    scenario_slug: str,
    bbg_mode: str = "stale",
    expected_sec_probes: int = 2,
    expected_macro_probes: int = 2,
) -> dict[str, Any]:
    metrics_file = tmp_path / f"metrics_{scenario_slug}.json"
    monkeypatch.setenv("DALTON_PUBLIC_STDIO_METRICS_FILE", str(metrics_file))

    rh_calls: list[list[Any]] = []
    macro_calls: list[list[Any]] = []
    sec_calls: list[float] = []

    async def _fake_research_host(
        route_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float = data_map_health.DEFAULT_ITEM_TIMEOUT_S,
    ) -> dict[str, Any]:
        rh_calls.append([route_id, tool_name, dict(sorted(arguments.items())), float(timeout_s)])
        if route_id == "alphaengine" and tool_name == "search_library":
            start_s = str(arguments.get("start") or "")
            if start_s:
                span_days = (FIXED_DATE - date.fromisoformat(start_s)).days
                if span_days > 200:
                    return {
                        "ok": True,
                        "results": [{"document_id": "ae:1", "date": "2026-03-15"}],
                    }
            return {"ok": True, "results": []}
        if route_id == "alphaengine" and tool_name == "transcript":
            raise httpx.ReadTimeout("simulated transcript timeout")
        if route_id == "cnhk" and tool_name == "filings":
            return {"ok": True, "results": []}
        if route_id == "community" and tool_name == "xueqiu":
            return {
                "ok": True,
                "status": "ok",
                "route": "xueqiu",
                "operation": "posts",
                "data": {"items": [], "returned": 0},
                "_sources": [
                    {
                        "document_id": "community:xueqiu:posts",
                        "identifier": "community:xueqiu:posts",
                        "route": "xueqiu",
                        "source_type": "research_doc",
                        "identity": "news",
                        "detail": "community_xueqiu",
                        "publisher": "xueqiu",
                        "provider": "dalton_community:xueqiu",
                        "title": "xueqiu posts",
                        "private": True,
                    }
                ],
            }
        if route_id == "community" and tool_name == "employee":
            return {
                "ok": True,
                "status": "ok",
                "route": "employee",
                "operation": "blind",
                "data": {"reviews": [], "count": 0},
                "_sources": [
                    {
                        "document_id": "community:employee:blind",
                        "identifier": "community:employee:blind",
                        "route": "employee",
                        "source_type": "research_doc",
                        "identity": "news",
                        "detail": "community_employee",
                        "publisher": "employee",
                        "provider": "dalton_community:employee",
                        "title": "employee blind",
                        "private": True,
                    }
                ],
            }
        if route_id == "community" and tool_name == "x_timeline":
            return {
                "ok": True,
                "data": {"items": [], "returned": 0},
                "_sources": [{"document_id": "community:x-timeline:tweets"}],
            }
        if route_id == "bbg":
            if bbg_mode == "source_missing":
                return {
                    "ok": True,
                    "status": "source_missing",
                    "warnings": ["BBG source directory missing"],
                }
            return {
                "ok": True,
                "status": "ok",
                "as_of": "2026-11-11",
                "latest_date": "2026-11-11",
                "stale": True,
                "stale_days": 9,
                "warnings": ["BBG export is 9 days stale"],
            }
        if route_id == "wechat-mp":
            return {
                "ok": True,
                "results": [{"document_id": "wxmp:1", "publish_date": "2026-11-19"}],
            }
        if route_id == "market-regime":
            return {"ok": True, "date": "2026-11-19"}
        if route_id == "guidepoint":
            return {"ok": True, "results": [{"document_id": "gp:1", "date": "2026-11-18"}]}
        if route_id == "sales-notes":
            return {"ok": True, "results": [{"document_id": "mail:1", "date": "2026-11-17"}]}
        if route_id == "company-wiki":
            return {"ok": True, "results": [{"document_id": "wiki:1", "date": "2026-11-19"}]}
        if route_id == "tmtb":
            return {"ok": True, "results": [{"document_id": "tmtb:1", "date": "2026-11-18"}]}
        if route_id == "funda-ai":
            return {"ok": True, "results": [{"document_id": "funda:1", "date": "2026-11-18"}]}
        if route_id == "estimates":
            return {"ok": True, "results": [{"ticker": "NVDA", "date": "2026-11-18"}]}
        if route_id == "office":
            return {"ok": True, "data": {"logged_in": True, "date": "2026-11-18"}}
        return {"ok": True, "results": [{"date": "2026-11-18"}]}

    def _fake_fred(*args: Any, **kwargs: Any) -> dict[str, Any]:
        macro_calls.append(["get_fred_series", dict(sorted(kwargs.items()))])
        return {
            "ok": True,
            "status": "ok",
            "source": "fred",
            "series": str(kwargs.get("series") or "DGS10"),
            "count": 0,
            "rows": [],
            "data": [],
        }

    def _fake_treasury(*args: Any, **kwargs: Any) -> dict[str, Any]:
        macro_calls.append(["get_treasury_data", dict(sorted(kwargs.items()))])
        return {
            "ok": True,
            "status": "empty",
            "source": "us_treasury_fiscaldata",
            "dataset": str(kwargs.get("dataset") or "tga"),
            "count": 0,
            "rows": [],
            "data": [],
        }

    async def _fake_sec(*, timeout_s: float = data_map_health.DEFAULT_ITEM_TIMEOUT_S) -> dict[str, Any]:
        sec_calls.append(float(timeout_s))
        return {"latest_date": "2026-11-15"}

    monkeypatch.setattr(
        macro_mod,
        "get_fred_series",
        create_autospec(_ORIG_GET_FRED_SERIES, side_effect=_fake_fred),
    )
    monkeypatch.setattr(
        macro_mod,
        "get_treasury_data",
        create_autospec(_ORIG_GET_TREASURY_DATA, side_effect=_fake_treasury),
    )
    monkeypatch.setattr(
        data_map_health,
        "check_data_task_runs_health",
        create_autospec(
            _ORIG_CHECK_DATA_TASK_RUNS_HEALTH,
            return_value={
                "ok": True,
                "source_id": "data_tasks",
                "category": "data_tasks",
                "status": "available",
                "has_anomalies": False,
                "failed_count": 0,
                "failed_tasks": [],
                "anomalies": [],
                "latency_ms": 1,
                "latest_date": None,
                "error_type": None,
                "detail": {
                    "window_hours": 36,
                    "failed_count": 0,
                    "failed_tasks": [],
                    "reason": "过去 36 小时内无未恢复的数据任务异常",
                },
            },
        ),
    )
    monkeypatch.setattr(
        db_data_map,
        "upsert_source_health_batch",
        create_autospec(_ORIG_UPSERT_SOURCE_HEALTH_BATCH, return_value=None),
    )
    monkeypatch.setattr(
        db_data_map,
        "upsert_cached_data_map",
        create_autospec(_ORIG_UPSERT_CACHED_DATA_MAP, return_value=None),
    )
    monkeypatch.setattr(
        db_data_map,
        "fetch_all_source_health",
        create_autospec(_ORIG_FETCH_ALL_SOURCE_HEALTH, return_value={}),
    )
    monkeypatch.setattr(
        db_data_map,
        "fetch_conversation_archive_stats",
        create_autospec(
            _ORIG_FETCH_CONVERSATION_ARCHIVE_STATS,
            return_value=_FIXED_CONVERSATION_STATS,
        ),
    )

    captured_meta: dict[str, Any] = {}

    async def _spy_execute_probes(*args: Any, **kwargs: Any) -> Any:
        res_tuple = await _ORIG_EXECUTE_PROBES(*args, **kwargs)
        _probe_results, catalog_routes, handoff_routes = res_tuple
        captured_meta["catalog_routes"] = catalog_routes
        captured_meta["handoff_routes"] = sorted(handoff_routes)
        return res_tuple

    monkeypatch.setattr(
        data_map_health,
        "_execute_probes",
        create_autospec(_ORIG_EXECUTE_PROBES, side_effect=_spy_execute_probes),
    )

    rh_double = create_autospec(
        data_map_health.default_call_research_host_connector,
        side_effect=_fake_research_host,
    )
    web_double = create_autospec(
        data_map_health.default_web_search_probe,
        return_value={"latest_date": "2026-11-20", "count": 2},
    )
    x_double = create_autospec(
        data_map_health.default_x_search_probe,
        return_value={"latest_date": "2026-11-20", "count": 2},
    )
    market_double = create_autospec(
        data_map_health.default_market_quote_probe,
        return_value={"latest_date": "2026-11-20"},
    )
    sec_double = create_autospec(
        data_map_health.default_sec_filings_probe,
        side_effect=_fake_sec,
    )
    conv_double = create_autospec(
        data_map_health.default_conversation_probe,
        return_value={"latest_date": "2026-11-19", "total_cards": 120, "min_date": "2026-01-10"},
    )

    summary = asyncio.run(
        data_map_health.run_all_health_checks(
            item_timeout_s=10.0,
            max_concurrency=2,
            web_search_prober=web_double,
            x_search_prober=x_double,
            market_quote_prober=market_double,
            sec_filings_prober=sec_double,
            conversation_prober=conv_double,
            research_host_caller=rh_double,
            persist=False,
        )
    )

    sources, probes = load_public_stdio_metrics_document(metrics_file)
    metrics_summary = {
        "probes": {
            src: {
                "failures": int(bucket.get("failures") or 0),
                "ok": int(bucket.get("ok") or 0),
                "requests": int(bucket.get("requests") or 0),
                "timeouts": int(bucket.get("timeouts") or 0),
            }
            for src, bucket in sorted((probes or {}).items())
        },
        "sources_keys": sorted((sources or {}).keys()),
    }

    assert metrics_summary["sources_keys"] == []
    assert metrics_summary["probes"]["dalton_sec"]["requests"] == expected_sec_probes
    if expected_macro_probes > 0:
        assert metrics_summary["probes"]["dalton_macro"]["requests"] == expected_macro_probes
    else:
        assert "dalton_macro" not in metrics_summary["probes"]

    rh_calls.sort(key=lambda item: (item[0], item[1], json.dumps(item[2], sort_keys=True)))
    macro_calls.sort(key=lambda item: (item[0], json.dumps(item[1], sort_keys=True)))

    return {
        "available_count": summary["available_count"],
        "catalog_routes": captured_meta.get("catalog_routes"),
        "checked_count": summary["checked_count"],
        "handoff_routes": captured_meta.get("handoff_routes"),
        "outbound_macro_calls": macro_calls,
        "outbound_research_host_calls": rh_calls,
        "outbound_sec_call_count": len(sec_calls),
        "public_stdio_metrics": metrics_summary,
        "results": _normalize_probe_results(summary["results"]),
        "unavailable_count": summary["unavailable_count"],
    }


def _assert_or_update_json(path: Path, payload: dict[str, Any], *, update: bool) -> None:
    shared_assert_or_update_json(
        path,
        payload,
        update=update,
        update_flag="--update-m9-data-map-baseline",
        snapshot_root=SNAPSHOT_DIR,
        repo_root=REPO_ROOT,
        label="M9 baseline snapshot",
        max_diff_chars=8000,
    )


def test_m9_data_map_baseline_with_extras(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Capture baseline with repo ``scripts/dalton/research_runtime/extra_plugins`` mounted (A1/A2/A3)."""
    if not EXTRA_PLUGINS_DIR.is_dir():
        pytest.skip("commercial extra_plugins not present")
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    extra_dir = EXTRA_PLUGINS_DIR

    # A1: Everflow full (macOS host platform enables alphaengine/transcript; also capture linux caps + wechat-mp OFF)
    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=extra_dir,
        app_env="dalton",
        host_platform="macos",
        extra_env={
            "DALTON_RESEARCH_HOST_URL": LOOPBACK_RESEARCH_HOST_URL,
            "DALTON_DISCORD_HISTORY_MCP_URL": LOOPBACK_DISCORD_MCP_URL,
        },
        x_search_enabled=True,
    )
    a1_map_wechat_on = _capture_map_views(
        monkeypatch, x_search_enabled=True, team_memory_enabled=True
    )
    a1_health = _capture_health_scenario(
        monkeypatch,
        tmp_path=tmp_path,
        scenario_slug="a1",
        bbg_mode="stale",
        expected_sec_probes=2,
        expected_macro_probes=2,
    )
    # Verify non-expanding routes only issued 1 call and transcript did not expand on timeout.
    assert [c for c in a1_health["outbound_research_host_calls"] if c[0] == "cnhk"] == [
        ["cnhk", "filings", {"end": "2026-11-20", "limit": 1, "start": "2026-10-21", "ticker": "300750"}, 10.0]
    ]
    assert [c for c in a1_health["outbound_research_host_calls"] if c[1] == "transcript"] == [
        ["alphaengine", "transcript", {"end": "2026-11-20", "limit": 3, "start": "2026-07-23", "ticker": "NVDA"}, 10.0]
    ]
    assert len(a1_health["outbound_macro_calls"]) == 2
    assert (
        sum(1 for c in a1_health["outbound_research_host_calls"] if c[0] == "alphaengine" and c[1] == "search_library")
        == 2
    )

    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=extra_dir,
        app_env="dalton",
        host_platform="macos",
        extra_env={
            "DALTON_RESEARCH_HOST_URL": LOOPBACK_RESEARCH_HOST_URL,
            "DALTON_DISCORD_HISTORY_MCP_URL": LOOPBACK_DISCORD_MCP_URL,
            "DALTON_PLUGIN_WECHAT_MP_ENABLED": "false",
        },
        x_search_enabled=True,
    )
    a1_map_wechat_off = _capture_map_views(
        monkeypatch, x_search_enabled=True, team_memory_enabled=True
    )
    a1_health_wechat_off = _capture_health_scenario(
        monkeypatch,
        tmp_path=tmp_path,
        scenario_slug="a1_wechat_off",
        bbg_mode="stale",
        expected_sec_probes=2,
        expected_macro_probes=2,
    )
    assert all(r["source_id"] != "wechat-mp" for r in a1_health_wechat_off["results"])
    a1_all_off = next(r for r in a1_health_wechat_off["results"] if r["source_id"] == "all")
    assert "wechat-mp" not in a1_all_off["detail"].get("subroute_latest", {})

    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=extra_dir,
        app_env="dalton",
        host_platform="linux",
        extra_env={
            "DALTON_RESEARCH_HOST_URL": LOOPBACK_RESEARCH_HOST_URL,
            "DALTON_DISCORD_HISTORY_MCP_URL": LOOPBACK_DISCORD_MCP_URL,
        },
        x_search_enabled=True,
    )
    a1_linux_caps = sorted(cap.value for cap in effective_capabilities())

    # A2: Core default with extra plugins mounted (extras remain disabled and do not leak)
    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=extra_dir,
        app_env="core",
        host_platform="linux",
        x_search_enabled=False,
    )
    a2_map = _capture_map_views(
        monkeypatch, x_search_enabled=False, team_memory_enabled=False
    )
    a2_health = _capture_health_scenario(
        monkeypatch,
        tmp_path=tmp_path,
        scenario_slug="a2",
        bbg_mode="stale",
        expected_sec_probes=1,
        expected_macro_probes=0,
    )

    # A3: Everflow external caller filtering + BBG source_missing check
    a3_excluded = frozenset({"alphaengine", "funda-ai", "community", "office"})
    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=extra_dir,
        app_env="dalton",
        host_platform="macos",
        extra_env={
            "DALTON_RESEARCH_HOST_URL": LOOPBACK_RESEARCH_HOST_URL,
            "DALTON_DISCORD_HISTORY_MCP_URL": LOOPBACK_DISCORD_MCP_URL,
        },
        x_search_enabled=False,
    )
    a3_map = _capture_map_views(
        monkeypatch,
        x_search_enabled=False,
        team_memory_enabled=False,
        excluded_sources=a3_excluded,
    )
    assert "仅从guidepoint查二手引述" in a3_map["budgets"]["1500"]
    a3_health = _capture_health_scenario(
        monkeypatch,
        tmp_path=tmp_path,
        scenario_slug="a3",
        bbg_mode="source_missing",
        expected_sec_probes=2,
        expected_macro_probes=2,
    )

    payload = {
        "fixed_date": FIXED_DATE.isoformat(),
        "scenarios": {
            "A1_everflow_full": {
                "health": a1_health,
                "health_wechat_off": a1_health_wechat_off,
                "linux_enabled_capabilities": a1_linux_caps,
                "map_wechat_off": a1_map_wechat_off,
                "map_wechat_on": a1_map_wechat_on,
            },
            "A2_core_with_extras_mounted": {
                "health": a2_health,
                "map": a2_map,
            },
            "A3_everflow_external_filtered": {
                "excluded_sources": sorted(a3_excluded),
                "health": a3_health,
                "map": a3_map,
            },
        },
        "suite": "with_extras",
    }
    update = bool(request.config.getoption("--update-m9-data-map-baseline"))
    _assert_or_update_json(WITH_EXTRAS_SNAPSHOT, payload, update=update)


def test_m9_data_map_baseline_without_extras(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Capture baseline with empty extra plugins directory (B1/B2/B3)."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    empty_extra_dir = tmp_path / "empty_extra_plugins"
    empty_extra_dir.mkdir()

    # B1: Core default
    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=empty_extra_dir,
        app_env="core",
        host_platform="linux",
        x_search_enabled=False,
    )
    b1_map = _capture_map_views(
        monkeypatch, x_search_enabled=False, team_memory_enabled=False
    )
    b1_health = _capture_health_scenario(
        monkeypatch,
        tmp_path=tmp_path,
        scenario_slug="b1",
        expected_sec_probes=1,
        expected_macro_probes=0,
    )

    # B2: Core with company_wiki disabled (orphan `all` disappears)
    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=empty_extra_dir,
        app_env="core",
        host_platform="linux",
        extra_env={"DALTON_CAP_COMPANY_WIKI": "false"},
        x_search_enabled=False,
    )
    assert CapabilityId.COMPANY_WIKI not in effective_capabilities()
    b2_map = _capture_map_views(
        monkeypatch, x_search_enabled=False, team_memory_enabled=False
    )
    b2_health = _capture_health_scenario(
        monkeypatch,
        tmp_path=tmp_path,
        scenario_slug="b2",
        expected_sec_probes=1,
        expected_macro_probes=0,
    )

    # B3: Everflow profile with no extra plugins directory mounted
    _reset_minimal_env(
        monkeypatch,
        home_dir=home_dir,
        extra_plugins_dir=empty_extra_dir,
        app_env="dalton",
        host_platform="macos",
        extra_env={"DALTON_RESEARCH_HOST_URL": LOOPBACK_RESEARCH_HOST_URL},
        x_search_enabled=True,
    )
    b3_map = _capture_map_views(
        monkeypatch, x_search_enabled=True, team_memory_enabled=True
    )
    b3_health = _capture_health_scenario(
        monkeypatch,
        tmp_path=tmp_path,
        scenario_slug="b3",
        expected_sec_probes=2,
        expected_macro_probes=2,
    )

    payload = {
        "fixed_date": FIXED_DATE.isoformat(),
        "scenarios": {
            "B1_core_default": {
                "health": b1_health,
                "map": b1_map,
            },
            "B2_core_company_wiki_off": {
                "health": b2_health,
                "map": b2_map,
            },
            "B3_everflow_without_extras": {
                "health": b3_health,
                "map": b3_map,
            },
        },
        "suite": "without_extras",
    }
    update = bool(request.config.getoption("--update-m9-data-map-baseline"))
    _assert_or_update_json(WITHOUT_EXTRAS_SNAPSHOT, payload, update=update)
