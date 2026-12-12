"""Unit tests for `src/dalton/data_map/health.py` probe specs, unprobed routes, and window expansion."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.data_map import health as health_mod
from src.dalton.data_map.health import build_route_probe_spec


def test_health_probe_is_a_short_list_messages_call() -> None:
    tool_name, args = build_route_probe_spec("discord-history", "research")
    assert tool_name == "research"
    assert args["route"] == "discord-history"
    assert args["operation"] == "list_messages"
    assert args["channel_id"] == "0"
    assert args["limit"] == 1


@pytest.mark.asyncio
async def test_health_loop_leaves_discord_history_unprobed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health_mod,
        "load_sources_spec",
        create_autospec(
            health_mod.load_sources_spec,
            return_value={
                "handoff_filtered_routes": [],
                "catalog_routes": {"discord-history": {"category": "research"}},
            },
        ),
    )
    rh_calls: list[tuple[str, str]] = []

    async def _call_rh(
        route_id: str, tool_name: str, arguments: dict[str, Any], *, timeout_s: float = 0
    ) -> dict[str, Any]:
        del arguments, timeout_s
        rh_calls.append((route_id, tool_name))
        return {"ok": True}

    rows, _catalog, _handoff = await health_mod._execute_probes(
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
    row = next(item for item in rows if item.get("source_id") == "discord-history")
    assert row["status"] == "unprobed"
    assert row["detail"]["reason"] == "Discord 历史不探测"
    assert ("discord-history", "list_messages") not in rh_calls


def test_health_probe_is_a_short_list_events_call() -> None:
    tool_name, args = build_route_probe_spec("gcal", "research")
    assert tool_name == "research"
    assert args == {"route": "gcal", "operation": "health_check"}


@pytest.mark.asyncio
async def test_health_loop_leaves_private_calendar_unprobed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health_mod,
        "load_sources_spec",
        create_autospec(
            health_mod.load_sources_spec,
            return_value={
                "handoff_filtered_routes": [],
                "catalog_routes": {"gcal": {"category": "research"}},
            },
        ),
    )
    rh_calls: list[tuple[str, str]] = []

    async def _call_rh(
        route_id: str, tool_name: str, arguments: dict[str, Any], *, timeout_s: float = 0
    ) -> dict[str, Any]:
        del arguments, timeout_s
        rh_calls.append((route_id, tool_name))
        return {"ok": True}

    rows, _catalog, _handoff = await health_mod._execute_probes(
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
    gcal_row = next(row for row in rows if row.get("source_id") == "gcal")
    assert gcal_row["status"] == "unprobed"
    assert gcal_row["detail"]["reason"] == "私有日历不探测"
    assert ("office", "gcal") not in rh_calls


def test_health_probe_uses_auth_status() -> None:
    tool_name, args = build_route_probe_spec("tmeet", "research")
    assert tool_name == "research"
    assert args == {"route": "tmeet", "operation": "auth_status"}
    assert args["operation"] != "search"


class TestHealthProbeWindows:
    @staticmethod
    def _patch_routes(monkeypatch: pytest.MonkeyPatch, routes: dict[str, dict[str, Any]]) -> None:
        monkeypatch.setattr(
            health_mod,
            "load_sources_spec",
            create_autospec(
                health_mod.load_sources_spec,
                return_value={"handoff_filtered_routes": ["agent-reach"], "catalog_routes": routes},
            ),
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
        today = health_mod._probe_today()
        assert health_mod.WINDOWED_PROBE_ROUTE_IDS == frozenset(
            {"alphaengine", "guidepoint", "transcript", "sales-notes"}
        )
        for rid in health_mod.WINDOWED_PROBE_ROUTE_IDS:
            _tool, args = health_mod.build_route_probe_spec(rid, "research")
            assert "start" in args, f"{rid} missing start"
            assert "end" in args, f"{rid} missing end"
            expected_days = 120 if rid == "transcript" else 30
            assert args["start"] == (today - timedelta(days=expected_days)).isoformat()
            assert args["end"] == today.isoformat()

        _t, gp = health_mod.build_route_probe_spec("guidepoint", "research")
        assert gp["operation"] == "search_library"
        assert gp["limit"] == 3
        _t, gp_365 = health_mod.build_route_probe_spec("guidepoint", "research", window_days=365)
        assert gp_365["start"] == (today - timedelta(days=365)).isoformat()

        # Local libraries: upstream `list` is ORDER BY date DESC — newest rows first, no window.
        # sales-notes `list` does not return within the probe budget, so it keeps a windowed search.
        for rid in health_mod.LOCAL_LIBRARY_SUBROUTES:
            tool, args = health_mod.build_route_probe_spec(rid, "research")
            if rid == "sales-notes":
                assert args["operation"] == "search" and args["start"] and args["end"]
            else:
                assert (tool, args) == ("research", {"route": rid, "operation": "list", "limit": 3})

        _t, sec = health_mod.build_route_probe_spec("sec", "finance")
        assert "start" not in sec

        tool, xtl = health_mod.build_route_probe_spec("x-timeline", "community")
        assert tool == "community"
        assert xtl == {"route": "x-timeline", "operation": "tweets", "handle": "nvidia", "count": 3}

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
        """Loop variables (`windowed`, …) must bind per route, not to the last iteration."""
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
    async def test_all_route_aggregates_local_sublibraries(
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
        assert all_row["detail"]["missing_sources"] == ["alphaengine", "guidepoint"]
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
