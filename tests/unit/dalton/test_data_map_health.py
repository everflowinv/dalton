"""Unit tests for `src/dalton/data_map/health.py` probe specs, unprobed routes, and window expansion."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton import plugin_loader
from src.dalton.data_map import health as health_mod
from src.dalton.plugin_loader import PluginIndex, clear_plugin_index_cache, load_plugin_index

_EXTRA_PLUGINS_DIR = (
    Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
)
_ORIG_LOAD_PLUGIN_INDEX = plugin_loader.load_plugin_index


@pytest.fixture(autouse=True)
def _mount_extra_plugins_for_everflow_health(monkeypatch: pytest.MonkeyPatch) -> None:
    if _EXTRA_PLUGINS_DIR.is_dir():
        monkeypatch.setenv("APP_ENV", "dalton")
        monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(_EXTRA_PLUGINS_DIR))
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "http://127.0.0.1:8952/mcp")
    clear_plugin_index_cache()


def _subset_plugin_index(
    route_ids: set[str],
    *,
    force_listed: set[str] | None = None,
) -> PluginIndex:
    base = _ORIG_LOAD_PLUGIN_INDEX()
    forced = force_listed or set()
    by_dm: dict[str, tuple[Any, Any]] = {}
    for rid in route_ids:
        pair = base.get_data_map_entry(rid)
        if pair is None:
            continue
        decl, dm = pair
        if rid in forced and not dm.listed:
            dm = replace(dm, listed=True)
        by_dm[rid] = (decl, dm)
    return replace(base, by_data_map_id=by_dm)


def test_discord_history_probe_is_declared_unprobed() -> None:
    pair = load_plugin_index().get_data_map_entry("discord-history")
    assert pair is not None
    _decl, dm = pair
    assert dm.listed is False
    assert dm.probe is not None
    assert dm.probe.unprobed_reason == "Discord 历史不探测"


@pytest.mark.asyncio
async def test_health_loop_leaves_discord_history_unprobed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subset_idx = _subset_plugin_index({"discord-history"}, force_listed={"discord-history"})
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")
    monkeypatch.setattr(
        plugin_loader,
        "load_plugin_index",
        create_autospec(_ORIG_LOAD_PLUGIN_INDEX, return_value=subset_idx),
    )
    rh_calls: list[tuple[str, str]] = []

    async def _call_rh(
        route_id: str, tool_name: str, arguments: dict[str, Any], *, timeout_s: float = 0
    ) -> dict[str, Any]:
        del arguments, timeout_s
        rh_calls.append((route_id, tool_name))
        return {"ok": True}

    rows, catalog, _handoff = await health_mod._execute_probes(
        clamped_timeout=5,
        clamped_concurrency=2,
        probe_web=create_autospec(health_mod.default_web_search_probe, return_value={"ok": True}),
        probe_x=create_autospec(health_mod.default_x_search_probe, return_value={"ok": True}),
        probe_market=create_autospec(health_mod.default_market_quote_probe, return_value={"ok": True}),
        probe_sec_filings=None,
        probe_conv=create_autospec(health_mod.default_conversation_probe, return_value={"ok": True}),
        research_host_caller=create_autospec(
            health_mod.default_call_research_host_connector, side_effect=_call_rh
        ),
    )
    assert catalog is None
    row = next(item for item in rows if item.get("source_id") == "discord-history")
    assert row["status"] == "unprobed"
    assert row["detail"]["reason"] == "Discord 历史不探测"
    assert ("discord-history", "list_messages") not in rh_calls


def test_health_probe_uses_auth_status() -> None:
    pair = load_plugin_index().get_data_map_entry("tmeet")
    assert pair is not None
    _decl, dm = pair
    assert dm.category == "research"
    assert dm.probe is not None
    assert dm.probe.target == "research_host"
    assert dm.probe.operation == "tmeet"
    assert dict(dm.probe.args) == {"operation": "auth_status"}
    assert dm.probe.args["operation"] != "search"


class TestHealthProbeWindows:
    @staticmethod
    def _patch_routes(monkeypatch: pytest.MonkeyPatch, routes: dict[str, dict[str, Any]]) -> None:
        subset_idx = _subset_plugin_index(set(routes.keys()))
        monkeypatch.setattr(
            plugin_loader,
            "load_plugin_index",
            create_autospec(_ORIG_LOAD_PLUGIN_INDEX, return_value=subset_idx),
        )

    @staticmethod
    def _autospec_probes() -> dict[str, Any]:
        return {
            "probe_web": create_autospec(
                health_mod.default_web_search_probe, return_value={"latest_date": None}
            ),
            "probe_x": create_autospec(
                health_mod.default_x_search_probe, return_value={"latest_date": None}
            ),
            "probe_market": create_autospec(
                health_mod.default_market_quote_probe, return_value={"latest_date": None}
            ),
            "probe_conv": create_autospec(
                health_mod.default_conversation_probe, return_value={"latest_date": None}
            ),
        }

    def test_probe_specs_windows_and_local_list(self) -> None:
        idx = load_plugin_index()
        expandable_ids = frozenset(
            dm.id
            for _decl, dm in idx.all_data_map_entries()
            if dm.probe is not None and dm.probe.expand_when_undated
        )
        assert expandable_ids == frozenset({"alphaengine", "guidepoint", "transcript", "sales-notes"})
        for rid in expandable_ids:
            pair = idx.get_data_map_entry(rid)
            assert pair is not None and pair[1].probe is not None
            expected_days = 120 if rid == "transcript" else 30
            assert pair[1].probe.window_days == expected_days, rid

        gp_pair = idx.get_data_map_entry("guidepoint")
        assert gp_pair is not None and gp_pair[1].probe is not None
        assert gp_pair[1].probe.operation == "search_library"
        assert gp_pair[1].probe.args["limit"] == 3

        for rid in ("company-wiki", "sales-notes", "tmtb", "funda-ai"):
            pair = idx.get_data_map_entry(rid)
            assert pair is not None and pair[1].probe is not None
            if rid == "sales-notes":
                assert pair[1].probe.operation == "search"
                assert pair[1].probe.window_days == 30
            else:
                assert pair[1].probe.operation == "list"
                assert dict(pair[1].probe.args) == {"limit": 3}

        sec_pair = idx.get_data_map_entry("sec")
        assert sec_pair is not None and sec_pair[1].probe is not None
        assert sec_pair[1].probe.window_days is None

        xtl_pair = idx.get_data_map_entry("x-timeline")
        assert xtl_pair is not None and xtl_pair[1].probe is not None
        assert xtl_pair[1].category == "community"
        assert xtl_pair[1].probe.operation == "x_timeline"
        assert dict(xtl_pair[1].probe.args) == {
            "operation": "tweets",
            "handle": "nvidia",
            "count": 3,
        }

    def test_extract_latest_date_ignores_echoed_window_and_takes_max_item_date(self) -> None:
        payload = {
            "start": "2026-09-23",
            "end": "2026-10-23",
            "results": [
                {"publish_time": "2026-10-19"},
                {"date": "2026-10-01"},
                {"date": "2026-09-30"},
            ],
        }
        assert health_mod.extract_latest_date(payload) == "2026-10-19"
        assert health_mod.extract_latest_date({"start": "2026-09-23", "end": "2026-10-23"}) is None

    @pytest.mark.asyncio
    async def test_window_expansion_when_30d_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch_routes(monkeypatch, {"guidepoint": {"category": "research"}})
        research_calls: list[dict[str, Any]] = []

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del tool_name, timeout_s
            if route_id == "guidepoint":
                research_calls.append(dict(arguments))
                if len(research_calls) == 1:
                    return {"ok": True, "status": "ok", "results": []}
                return {
                    "ok": True,
                    "status": "ok",
                    "results": [{"id": "library_ts:gp-9", "date": "2026-04-15"}],
                }
            return {"ok": True, "status": "ok", "results": []}

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )
        assert len(research_calls) == 2
        today = health_mod._probe_today()
        assert research_calls[0]["start"] == (today - timedelta(days=30)).isoformat()
        assert research_calls[1]["start"] == (today - timedelta(days=365)).isoformat()
        gp_row = next(r for r in results if r["source_id"] == "guidepoint")
        assert gp_row["status"] == "available"
        assert gp_row["latest_date"] == "2026-04-15"
        assert gp_row["detail"]["window_days"] == 365

    @pytest.mark.asyncio
    async def test_no_expansion_when_expand_when_undated_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_routes(monkeypatch, {"cn-hk": {"category": "finance"}})
        calls: list[dict[str, Any]] = []

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del tool_name, timeout_s
            if route_id == "cnhk":
                calls.append(dict(arguments))
            return {"ok": True, "status": "ok", "results": []}

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )
        assert len(calls) == 1
        row = next(r for r in results if r["source_id"] == "cn-hk")
        assert row["status"] == "available"
        assert row["latest_date"] is None
        assert "window_days" not in row["detail"]

    @pytest.mark.asyncio
    async def test_no_expansion_when_30d_has_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch_routes(monkeypatch, {"guidepoint": {"category": "research"}})
        research_calls: list[dict[str, Any]] = []

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del tool_name, timeout_s
            if route_id == "guidepoint":
                research_calls.append(dict(arguments))
            return {
                "ok": True,
                "status": "ok",
                "results": [{"id": "library_ts:gp-9", "date": "2026-10-19"}],
            }

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )
        assert len(research_calls) == 1
        gp_row = next(r for r in results if r["source_id"] == "guidepoint")
        assert gp_row["latest_date"] == "2026-10-19"
        assert "window_days" not in gp_row["detail"]

    @pytest.mark.asyncio
    async def test_timeout_never_expands_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch_routes(monkeypatch, {"guidepoint": {"category": "research"}})
        research_calls: list[dict[str, Any]] = []

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del tool_name, timeout_s
            if route_id == "guidepoint":
                research_calls.append(dict(arguments))
                raise asyncio.TimeoutError("slow upstream")
            return {"ok": True, "status": "ok", "results": []}

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )
        assert len(research_calls) == 1
        gp_row = next(r for r in results if r["source_id"] == "guidepoint")
        assert gp_row["status"] == "unavailable"
        assert gp_row["error_type"] == "TimeoutError"
        assert "window_days" not in gp_row["detail"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", [["guidepoint", "sec"], ["sec", "guidepoint"]])
    async def test_each_route_keeps_its_own_window_and_timeout(
        self, monkeypatch: pytest.MonkeyPatch, order: list[str]
    ) -> None:
        """Loop variables (`window_days`, ...) must bind per route, not to the last iteration."""
        routes_map = {
            r: ({"category": "research"} if r == "guidepoint" else {"category": "finance"})
            for r in order
        }
        self._patch_routes(monkeypatch, routes_map)
        gp_calls: list[dict[str, Any]] = []
        sec_calls: list[float] = []

        async def _rh_side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del tool_name
            if route_id == "guidepoint":
                args = dict(arguments)
                args["_timeout_s"] = timeout_s
                gp_calls.append(args)
                if len(gp_calls) == 1:
                    return {"ok": True, "status": "ok", "results": []}
                return {
                    "ok": True,
                    "status": "ok",
                    "results": [{"id": "library_ts:gp-9", "date": "2026-04-15"}],
                }
            return {"ok": True, "status": "ok", "results": []}

        async def _sec_side_effect(*, timeout_s: float = 45.0) -> dict[str, Any]:
            sec_calls.append(timeout_s)
            return {"ok": True, "status": "ok", "rows": [{"accession_no": "1"}]}

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=create_autospec(
                health_mod.default_sec_filings_probe, side_effect=_sec_side_effect
            ),
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_rh_side_effect
            ),
            **self._autospec_probes(),
        )

        today = health_mod._probe_today()
        assert len(gp_calls) == 2
        assert gp_calls[1]["start"] == (today - timedelta(days=365)).isoformat()
        assert len(sec_calls) >= 1
        assert all(c["_timeout_s"] == 10.0 for c in gp_calls)

        gp_row = next(r for r in results if r["source_id"] == "guidepoint")
        assert gp_row["status"] == "available"
        assert gp_row["latest_date"] == "2026-04-15"
        assert gp_row["detail"]["window_days"] == 365
        sec_row = next(r for r in results if r["source_id"] == "sec")
        assert sec_row["status"] == "available"
        assert sec_row["latest_date"] is None
        assert "window_days" not in sec_row["detail"]

    @pytest.mark.asyncio
    async def test_all_route_aggregates_enabled_sublibraries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sub_dates = {
            "company-wiki": "2026-10-20",
            "sales-notes": "2026-10-22",
            "tmtb": "2026-10-18",
            "funda-ai": "2026-10-15",
        }
        self._patch_routes(
            monkeypatch,
            {"all": {"category": "research"}, **{sub: {"category": "research"} for sub in sub_dates}},
        )
        research_calls: list[tuple[str, str]] = []

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del arguments, timeout_s
            if route_id in sub_dates or route_id == "all":
                research_calls.append((route_id, tool_name))
            if route_id in sub_dates:
                return {
                    "ok": True,
                    "status": "ok",
                    "results": [{"document_id": f"{route_id}:1", "date": sub_dates[route_id]}],
                }
            return {"ok": True, "status": "ok", "results": []}

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )

        assert all(rid != "all" for rid, _ in research_calls)
        assert all(
            op == ("search" if rid == "sales-notes" else "list")
            for rid, op in research_calls
        )
        all_row = next(r for r in results if r["source_id"] == "all")
        assert all_row["status"] == "available"
        assert all_row["latest_date"] == "2026-10-22"
        assert all_row["detail"]["subroute_latest"] == sub_dates
        assert "missing_sources" not in all_row["detail"]
        sn_row = next(r for r in results if r["source_id"] == "sales-notes")
        assert sn_row["latest_date"] == "2026-10-22"
        assert "window_days" not in sn_row["detail"]

    @pytest.mark.asyncio
    async def test_x_timeline_probe_latest_date_from_newest_item(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_routes(monkeypatch, {"x-timeline": {"category": "community"}})

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del timeout_s
            if route_id == "community" and tool_name == "x_timeline":
                assert dict(arguments) == {
                    "operation": "tweets",
                    "handle": "nvidia",
                    "count": 3,
                }
                return {
                    "ok": True,
                    "status": "ok",
                    "data": {
                        "items": [
                            {"id": "1", "created_at": "2026-10-21T14:54:03+00:00"},
                            {"id": "2", "created_at": "2026-10-20T09:00:00+00:00"},
                        ]
                    },
                }
            return {"ok": True, "status": "ok", "results": []}

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )
        xtl_row = next(r for r in results if r["source_id"] == "x-timeline")
        assert xtl_row["status"] == "available"
        assert xtl_row["latest_date"] == "2026-10-21"
        assert "window_days" not in xtl_row["detail"]

    @pytest.mark.asyncio
    async def test_require_non_empty_rejects_synthetic_sources_empty_envelope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_routes(monkeypatch, {"xueqiu": {}, "employee": {}, "x-timeline": {}})

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del route_id, arguments, timeout_s
            return {
                "ok": True,
                "data": {"items": [], "reviews": [], "count": 0},
                "_sources": [{"document_id": f"community:{tool_name}:probe"}],
            }

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )
        for rid in ("xueqiu", "employee", "x-timeline"):
            row = next(r for r in results if r["source_id"] == rid)
            assert row["status"] == "unavailable", rid
            assert row["error_type"] == "空结果", rid

    @pytest.mark.asyncio
    async def test_community_routes_with_records_and_synthetic_sources_stay_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_routes(monkeypatch, {"xueqiu": {}, "employee": {}})

        async def _side_effect(
            route_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            *,
            timeout_s: float = 45.0,
        ) -> dict[str, Any]:
            del route_id, arguments, timeout_s
            if tool_name == "xueqiu":
                return {
                    "ok": True,
                    "status": "ok",
                    "route": "xueqiu",
                    "operation": "posts",
                    "data": {"items": [{"id": "1", "created_at": "2026-10-21T14:54:03+00:00"}], "returned": 1},
                    "_sources": [{"document_id": "community:xueqiu:posts"}],
                }
            return {
                "ok": True,
                "status": "ok",
                "route": "employee",
                "operation": "blind",
                "data": {"reviews": [{"id": "r1", "date": "2026-10-19"}], "count": 1},
                "_sources": [{"document_id": "community:employee:blind"}],
            }

        results, _catalog, _handoff = await health_mod._execute_probes(
            clamped_timeout=10.0,
            clamped_concurrency=2,
            probe_sec_filings=None,
            research_host_caller=create_autospec(
                health_mod.default_call_research_host_connector, side_effect=_side_effect
            ),
            **self._autospec_probes(),
        )
        xq = next(r for r in results if r["source_id"] == "xueqiu")
        emp = next(r for r in results if r["source_id"] == "employee")
        assert xq["status"] == "available" and xq["latest_date"] == "2026-10-21"
        assert emp["status"] == "available" and emp["latest_date"] == "2026-10-19"


def test_invalid_probe_target_isolated_without_disabling_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra_root = tmp_path / "extra"
    bundle = extra_root / "bad-probe-plugin"
    bundle.mkdir(parents=True)
    (bundle / "plugin.json").write_text(
        json.dumps(
            {
                "name": "bad-probe-plugin",
                "extensions": {
                    "ai.langalpha": {"servers": {"bad_srv": {"description": "test"}}},
                    "ai.dalton": {
                        "enabled_env": "DALTON_PLUGIN_BAD_PROBE_ENABLED",
                        "everflow_default": True,
                        "connector_tier": "research_host",
                        "research_connector": {"route_id": "bad-probe"},
                        "data_map": {
                            "id": "bad-probe",
                            "category": "research",
                            "title": "Bad Probe",
                            "description": "Invalid probe target test",
                            "probe": {"target": "bad_srv", "operation": "list"},
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (bundle / "mcp.json").write_text(
        json.dumps({"mcpServers": {"bad_srv": {"type": "stdio", "command": "true"}}}),
        encoding="utf-8",
    )
    (bundle / "connector.py").write_text('"""stub"""\n', encoding="utf-8")

    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
    clear_plugin_index_cache()
    idx = load_plugin_index()
    decl = idx.get_by_bundle_name("bad-probe-plugin")
    assert decl is not None
    assert decl.is_valid is True
    assert decl.data_map[0].probe is not None
    assert decl.data_map[0].probe.unprobed_reason == "探测声明无效"


def test_probe_target_uses_only_mcp_type_not_transport_or_non_object(tmp_path: Path) -> None:
    from src.dalton.plugin_loader import _parse_plugin_declaration

    # 1) Same server entry has type="streamable-http" and transport="stdio" -> NOT stdio.
    http_bundle = tmp_path / "http-mismatch"
    http_bundle.mkdir()
    (http_bundle / "plugin.json").write_text(
        json.dumps(
            {
                "name": "http-mismatch",
                "extensions": {
                    "ai.dalton": {
                        "data_map": {
                            "id": "http-mismatch",
                            "category": "research",
                            "title": "HTTP",
                            "description": "Mismatch test",
                            "probe": {"target": "srv_a", "operation": "list"},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (http_bundle / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "srv_a": {
                        "type": "streamable-http",
                        "transport": "stdio",
                        "url": "http://127.0.0.1:9/mcp",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    decl_http = _parse_plugin_declaration(http_bundle, is_builtin=True, valid_caps=frozenset())
    assert decl_http.data_map[0].probe is not None
    assert decl_http.data_map[0].probe.unprobed_reason == "探测声明无效"

    # 2) Non-object server config is NOT treated as stdio.
    non_obj_bundle = tmp_path / "non-obj"
    non_obj_bundle.mkdir()
    (non_obj_bundle / "plugin.json").write_text(
        json.dumps(
            {
                "name": "non-obj",
                "extensions": {
                    "ai.dalton": {
                        "data_map": {
                            "id": "non-obj",
                            "category": "research",
                            "title": "NonObj",
                            "description": "Non-object server test",
                            "probe": {"target": "srv_b", "operation": "list"},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (non_obj_bundle / "mcp.json").write_text(
        json.dumps({"mcpServers": {"srv_b": "invalid"}}),
        encoding="utf-8",
    )
    decl_non_obj = _parse_plugin_declaration(non_obj_bundle, is_builtin=True, valid_caps=frozenset())
    assert decl_non_obj.data_map[0].probe is not None
    assert decl_non_obj.data_map[0].probe.unprobed_reason == "探测声明无效"


def _write_omitted_type_bundle(root: Path) -> Path:
    bundle = root / "omitted-type"
    bundle.mkdir()
    (bundle / "plugin.json").write_text(
        json.dumps(
            {
                "name": "omitted-type",
                "extensions": {
                    "ai.dalton": {
                        "data_map": {
                            "id": "omitted-type",
                            "category": "research",
                            "title": "Omitted",
                            "description": "Omitted type test",
                            "probe": {"target": "srv_c", "operation": "list"},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (bundle / "mcp.json").write_text(
        json.dumps({"mcpServers": {"srv_c": {"command": "true"}}}), encoding="utf-8"
    )
    return bundle


def test_probe_target_with_omitted_type_counts_as_stdio(tmp_path: Path) -> None:
    from src.dalton.plugin_loader import _parse_plugin_declaration

    decl = _parse_plugin_declaration(
        _write_omitted_type_bundle(tmp_path), is_builtin=True, valid_caps=frozenset()
    )
    assert decl.data_map[0].probe is not None
    assert decl.data_map[0].probe.unprobed_reason is None


def test_probe_target_parses_without_harness_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standalone scripts load the plugin index from a venv without ``harness``."""
    import sys

    from src.dalton.plugin_loader import _parse_plugin_declaration

    monkeypatch.setitem(sys.modules, "harness.config.plugins", None)
    decl = _parse_plugin_declaration(
        _write_omitted_type_bundle(tmp_path), is_builtin=True, valid_caps=frozenset()
    )
    assert decl.data_map[0].probe is not None
    assert decl.data_map[0].probe.unprobed_reason is None
