"""Unit tests for the read-only `market-regime` host connector, data map, skills, and prompts."""

from __future__ import annotations

import asyncio
from datetime import date
import json
import os
from pathlib import Path
import shutil
from typing import Any
from unittest.mock import patch

import pytest

from harness.agent.prompts.loader import PromptLoader
from scripts.dalton.research_runtime.host_connectors.market_regime import MarketRegimeConnector
from src.dalton.capabilities import CapabilityId
from src.dalton.data_map import builder as map_builder
from src.dalton.data_map import health as health_mod

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
_ACTIVE_CAPS = frozenset({CapabilityId.DATA_JOBS})


def _make_fixture_connector(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    ref_date: date = date(2026, 10, 22),
) -> tuple[MarketRegimeConnector, dict[str, Path]]:
    """Build a `MarketRegimeConnector` wired strictly to static test fixtures copied into `tmp_path`."""
    signals_path = tmp_path / "signals.json"
    crowding_path = tmp_path / "official-all.json"
    status_path = tmp_path / "pipeline_status.json"
    unwind_path = tmp_path / "quant_unwind_signals.csv"

    shutil.copyfile(FIXTURES_DIR / "signals.json", signals_path)
    shutil.copyfile(FIXTURES_DIR / "official-all.json", crowding_path)
    shutil.copyfile(FIXTURES_DIR / "pipeline_status.json", status_path)
    shutil.copyfile(FIXTURES_DIR / "quant_unwind_signals.csv", unwind_path)

    monkeypatch.setenv("DALTON_SENTIMENT_SIGNALS_JSON", str(signals_path))
    monkeypatch.setenv("DALTON_INDEX_CROWDING_JSON", str(crowding_path))
    monkeypatch.setenv("DALTON_CN_LEVERAGE_STATUS_JSON", str(status_path))
    monkeypatch.setenv("DALTON_CN_LEVERAGE_UNWIND_CSV", str(unwind_path))

    connector = MarketRegimeConnector(
        data_root=tmp_path,
        reference_date_fn=lambda: ref_date,
    )
    return connector, {
        "signals": signals_path,
        "crowding": crowding_path,
        "status": status_path,
        "unwind": unwind_path,
    }


async def _call_op(
    connector: MarketRegimeConnector,
    op: str = "snapshot",
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return await connector.call_tool(op, dict(arguments or {}), active_caps=_ACTIVE_CAPS)


@pytest.mark.asyncio
async def test_market_regime_snapshot_and_us_topbottom(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`snapshot` (default) returns <2KB digest with `momentum.gscbhmom`, `ndx_spw.rsi14`, stages, put_hedge, CN/HK/Asia readings, `as_of`, and `stale=False`; `us_topbottom` strips large arrays."""
    connector, paths = _make_fixture_connector(monkeypatch, tmp_path, ref_date=date(2026, 10, 22))
    assert connector.sentiment_signals_json == paths["signals"]

    # 1. Default operation is `snapshot`
    payload = await _call_op(connector, "snapshot")
    raw_text = json.dumps(payload, ensure_ascii=False)
    assert len(raw_text.encode("utf-8")) < 2048

    assert payload["ok"] is True
    assert payload["operation"] == "snapshot"
    assert payload["date"] == "2026-10-22"
    assert payload["stale"] is False
    assert payload["as_of"]["us"] == "2026-10-21"
    assert payload["as_of"]["cn_crowding"] == "2026-10-21"
    assert payload["us_topbottom"]["top_framework"]["stage"] == "无信号"
    assert payload["us_topbottom"]["bottom_framework"]["stage"] == "预警"
    assert "RSI14≤32" in payload["us_topbottom"]["bottom_framework"]["summary"]
    assert payload["put_hedge"]["vvix"] == 100.32
    assert payload["momentum"]["reading"] == "GSCBHMOM RSI14 36.4"
    assert payload["momentum"]["gscbhmom"] == 36.43
    assert "rsi14" not in payload["momentum"]
    assert payload["ndx_spw"]["rsi14"] == 51.2
    assert "两融余额 RSI14 13.3" in payload["cn_a"]["reading"]
    assert payload["cn_a"]["stale"] is False
    assert "AH溢价 RSI30 -71.5" in payload["hk"]["reading"]
    assert payload["asia"]["reading"] == "韩国 20 · 日本 54 · 台湾 82"
    assert payload["warnings"] == []
    assert payload["_sources"][0]["route"] == "market-regime"
    assert payload["_sources"][0]["document_id"] == "market-regime:snapshot:2026-10-22"
    assert payload["_sources"][0]["publisher"] == "Dalton Market Regime"
    assert payload["_sources"][0]["as_of"] == "2026-10-22"

    # 2. `us_topbottom` returns full frameworks without large arrays (`cycles`, `signals`)
    tb = await _call_op(connector, "us_topbottom")
    assert tb["ok"] is True
    assert tb["operation"] == "us_topbottom"
    assert "cycles" not in tb["top_framework"]
    assert "cycles" not in tb["bottom_framework"]
    assert "signals" not in tb["bottom_framework"]
    # Nested dict `environment.signals` is preserved
    assert tb["bottom_framework"]["environment"]["signals"] == {"vix_spike": False}
    assert tb["bottom_framework"]["latest_transition"]["date"] == "2026-10-14"
    assert tb["top_framework"]["put_hedge"]["vix"] == 18.23


@pytest.mark.asyncio
async def test_market_regime_crowding_and_cn_leverage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`crowding` supports `top` (clamped <=30), `order` (`high`/`low`), `category`, `query`, and omits `history_1y`; `cn_leverage` (<3KB) returns compact `pipeline_status` + 5-row `latest_unwind` and scrubs `/Users/` paths."""
    connector, _ = _make_fixture_connector(monkeypatch, tmp_path, ref_date=date(2026, 10, 22))

    # 1. Crowding high order, top clamped to 30 when 99 is passed
    high_data = await _call_op(connector, "crowding", {"top": 99, "order": "high"})
    assert high_data["ok"] is True
    assert high_data["stale"] is False
    assert high_data["top"] == 30
    assert high_data["trade_date"] == "2026-10-21"
    rows_high = high_data["rows"]
    assert len(rows_high) == 6
    assert [r["index_name"] for r in rows_high[:2]] == ["人工智能", "中证半导体"]
    assert all("history_1y" not in r for r in rows_high)

    # 2. Crowding low order with `category` and `query` filters
    low_data = await _call_op(
        connector, "crowding", {"top": 2, "order": "low", "category": "宽基"}
    )
    assert [r["index_name"] for r in low_data["rows"]] == ["国证2000", "中证500"]

    q_data = await _call_op(connector, "crowding", {"query": "半导体"})
    assert len(q_data["rows"]) == 1
    assert q_data["rows"][0]["index_code"] == "H30184.CSI"
    assert "history_1y" not in q_data["rows"][0]

    # 3. `cn_leverage`: compact pipeline_status + 5-row `latest_unwind` (<3KB), `completed` is success, `/Users/` scrubbed
    lev_data = await _call_op(connector, "cn_leverage")
    lev_raw_text = json.dumps(lev_data, ensure_ascii=False)
    assert len(lev_raw_text.encode("utf-8")) < 3072
    assert "/Users/" not in lev_raw_text

    assert lev_data["ok"] is True
    assert lev_data["stale"] is False
    assert lev_data["as_of"] == "2026-10-21"
    assert "unwind_signals" not in lev_data
    assert "rows" not in lev_data

    # Pipeline status is 1-line summary per pipeline (name/status/updated)
    pipe_by_name = {p["name"]: p for p in lev_data["pipeline_status"]}
    assert pipe_by_name["两融核心"]["status"] == "completed"
    assert "detail" not in pipe_by_name["两融核心"]
    assert pipe_by_name["北向资金"]["status"] == "failed"

    # Only non-completed/ok/success pipelines enter warnings, with `/Users/...` replaced by `<local>`
    assert len(lev_data["warnings"]) == 1
    assert "北向资金" in lev_data["warnings"][0]
    assert "<local>" in lev_data["warnings"][0]
    assert "/Users/" not in lev_data["warnings"][0]
    assert not any("两融核心" in w for w in lev_data["warnings"])

    unwind_rows = lev_data["latest_unwind"]
    assert len(unwind_rows) == 5
    assert [r["date"] for r in unwind_rows] == [
        "2026-10-15",
        "2026-10-16",
        "2026-10-19",
        "2026-10-20",
        "2026-10-21",
    ]
    latest_row = unwind_rows[-1]
    assert latest_row["date"] == "2026-10-21"
    assert latest_row["unwind_pressure_score"] == 52.14
    assert latest_row["unwind_direction"] == "balanced"
    assert latest_row["regime"] == "normal_or_Expanding"
    assert "extra_ignored_col" not in latest_row


@pytest.mark.asyncio
async def test_market_regime_holidays_and_us_cn_staleness_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verifies NYSE holiday (Thanksgiving), CN fixed holiday (Oct 1), and that A-share staleness does not drag down US `snapshot`/`us_topbottom`."""
    connector, paths = _make_fixture_connector(monkeypatch, tmp_path, ref_date=date(2026, 10, 22))

    # 1. A-share `cn_crowding` is stale (2026-10-15), while US `signals.json` `date` is fresh (2026-10-22):
    #    - `us_topbottom` has `stale=False` and no CN warning
    #    - `snapshot` has top-level `stale=False`, while `cn_a.stale=True`
    sig_obj = json.loads(paths["signals"].read_text(encoding="utf-8"))
    sig_obj["date"] = "2026-10-22"
    sig_obj["as_of"]["cn_crowding"] = "2026-10-15"
    paths["signals"].write_text(json.dumps(sig_obj), encoding="utf-8")
    os.utime(paths["signals"], ns=(paths["signals"].stat().st_mtime_ns + 1_000_000,) * 2)

    tb_res = await _call_op(connector, "us_topbottom")
    assert tb_res["stale"] is False
    assert tb_res["warnings"] == []

    snap_res = await _call_op(connector, "snapshot")
    assert snap_res["stale"] is False
    assert snap_res["cn_a"]["stale"] is True
    assert any("cn_crowding" in w for w in snap_res["warnings"])

    # 2. US NYSE Holiday — Thanksgiving (Thursday 2026-11-26):
    #    Latest US trading day is Wednesday 2026-11-25 -> `date="2026-11-25"` is NOT stale on 2026-11-26!
    conn_tg, paths_tg = _make_fixture_connector(monkeypatch, tmp_path, ref_date=date(2026, 11, 26))
    sig_tg = json.loads(paths_tg["signals"].read_text(encoding="utf-8"))
    sig_tg["date"] = "2026-11-25"
    sig_tg["as_of"]["cn_crowding"] = "2026-11-25"
    sig_tg["as_of"]["cn_margin"] = "2026-11-25"
    paths_tg["signals"].write_text(json.dumps(sig_tg), encoding="utf-8")
    os.utime(paths_tg["signals"], ns=(paths_tg["signals"].stat().st_mtime_ns + 2_000_000,) * 2)

    snap_tg = await _call_op(conn_tg, "snapshot")
    assert snap_tg["stale"] is False
    assert snap_tg["cn_a"]["stale"] is False

    # 3. CN National Day Holiday — October 1 (Thursday 2026-10-01) and October 5 (Monday 2026-10-05):
    #    Both fall in the SSE (XSHG) National Day holiday closure (Oct 1-7).
    #    On 2026-10-01 and 2026-10-05, latest CN trading day is 2026-09-30 and minus 1 is 2026-09-29.
    conn_oct1, paths_oct1 = _make_fixture_connector(monkeypatch, tmp_path, ref_date=date(2026, 10, 1))
    crowd_oct1 = json.loads(paths_oct1["crowding"].read_text(encoding="utf-8"))
    crowd_oct1["trade_date"] = "2026-09-29"
    paths_oct1["crowding"].write_text(json.dumps(crowd_oct1), encoding="utf-8")
    os.utime(paths_oct1["crowding"], ns=(paths_oct1["crowding"].stat().st_mtime_ns + 3_000_000,) * 2)

    res_oct1 = await _call_op(conn_oct1, "crowding")
    assert res_oct1["stale"] is False

    conn_oct5, paths_oct5 = _make_fixture_connector(monkeypatch, tmp_path, ref_date=date(2026, 10, 5))
    crowd_oct5 = json.loads(paths_oct5["crowding"].read_text(encoding="utf-8"))
    crowd_oct5["trade_date"] = "2026-09-30"
    paths_oct5["crowding"].write_text(json.dumps(crowd_oct5), encoding="utf-8")
    os.utime(paths_oct5["crowding"], ns=(paths_oct5["crowding"].stat().st_mtime_ns + 4_000_000,) * 2)

    res_oct5 = await _call_op(conn_oct5, "crowding")
    assert res_oct5["stale"] is False


@pytest.mark.asyncio
async def test_market_regime_staleness_thread_cache_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verifies staleness detection, `asyncio.to_thread` + mtime cache, and `source_missing` / `invalid_source` errors."""
    # Advance reference date to Friday 2026-10-23:
    # - Latest US trading day = 2026-10-23 (signals.json date 2026-10-22 -> stale=True)
    # - Latest A-share trading day minus 1 = 2026-10-22 (crowding trade_date 2026-10-21 -> stale=True)
    connector, paths = _make_fixture_connector(monkeypatch, tmp_path, ref_date=date(2026, 10, 23))

    with patch.object(asyncio, "to_thread", wraps=asyncio.to_thread, autospec=True) as spy_to_thread:
        snap1 = await _call_op(connector, "snapshot")
        assert spy_to_thread.call_count == 1
        assert snap1["stale"] is True
        assert snap1["cn_a"]["stale"] is True
        assert any("2026-10-22" in w and "2026-10-23" in w for w in snap1["warnings"])

        crowd1 = await _call_op(connector, "crowding")
        assert spy_to_thread.call_count == 2
        assert crowd1["stale"] is True
        assert any("2026-10-21" in w and "2026-10-22" in w for w in crowd1["warnings"])

    # Second call with unchanged mtime hits in-process cache without reading `signals.json` again
    orig_read_text = Path.read_text
    with patch.object(Path, "read_text", wraps=orig_read_text, autospec=True) as spy_read_text:
        snap2 = await _call_op(connector, "snapshot")
        assert snap2["ok"] is True
        read_paths = [c.args[0] for c in spy_read_text.call_args_list]
        assert paths["signals"] not in read_paths

    # Updating file mtime/content invalidates cache
    updated_signals = json.loads(paths["signals"].read_text(encoding="utf-8"))
    updated_signals["date"] = "2026-10-23"
    updated_signals["as_of"]["cn_crowding"] = "2026-10-22"
    updated_signals["as_of"]["cn_margin"] = "2026-10-22"
    paths["signals"].write_text(json.dumps(updated_signals), encoding="utf-8")
    os.utime(paths["signals"], ns=(paths["signals"].stat().st_mtime_ns + 1_000_000, paths["signals"].stat().st_mtime_ns + 1_000_000))

    snap3 = await _call_op(connector, "snapshot")
    assert snap3["date"] == "2026-10-23"
    assert snap3["stale"] is False
    assert snap3["cn_a"]["stale"] is False

    # Corrupted JSON -> ok=False, status="invalid_source"
    paths["crowding"].write_text("{not valid json", encoding="utf-8")
    os.utime(paths["crowding"], ns=(paths["crowding"].stat().st_mtime_ns + 2_000_000, paths["crowding"].stat().st_mtime_ns + 2_000_000))
    bad_crowd = await _call_op(connector, "crowding")
    assert bad_crowd["ok"] is False
    assert bad_crowd["status"] == "invalid_source"

    # Missing file -> ok=False, status="source_missing"
    paths["signals"].unlink()
    missing_payload = await _call_op(connector, "snapshot")
    assert missing_payload["ok"] is False
    assert missing_payload["status"] == "source_missing"


@pytest.mark.asyncio
async def test_tools_list_catalog_and_data_map_integration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Connector `list_tools`, `sources.yaml`, `health.py`, skills, and prompt template all include `market-regime`."""
    connector, _ = _make_fixture_connector(monkeypatch, tmp_path)

    # 1. Connector tools list exposes all 4 market-regime operations and crowding params
    tools = {t["name"]: t for t in connector.list_tools()}
    assert set(tools.keys()) == {"snapshot", "us_topbottom", "crowding", "cn_leverage"}
    crowding_props = tools["crowding"]["inputSchema"]["properties"]
    for param_key in ("top", "order", "category", "query"):
        assert param_key in crowding_props

    # 2. Data map PluginIndex declaration and health probe spec + latest_date extraction
    from src.dalton.plugin_loader import load_plugin_index

    plugin_idx = load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": str(REPO_ROOT / "scripts/dalton/research_runtime/extra_plugins")}
    )
    mr_pair = plugin_idx.get_data_map_entry("market-regime")
    assert mr_pair is not None
    _mr_decl, mr_dm = mr_pair
    assert mr_dm.category == "macro"
    assert "大盘过热/超卖、顶部底部阶段、拥挤度、两融杠杆；回答大盘和仓位问题时先读" in mr_dm.description

    probe_tool, probe_args = health_mod.build_route_probe_spec("market-regime", "macro")
    assert probe_tool == "macro"
    assert probe_args == {"route": "market-regime", "operation": "snapshot"}

    snap_payload = await _call_op(connector, "snapshot")
    assert health_mod.extract_latest_date(snap_payload) == "2026-10-22"

    # 3. Prompt routing rule and skill/evidence docs
    loader = PromptLoader()
    map_builder.set_turn_data_map(None)
    analyst_prompt = loader.get_system_prompt(role="analyst")
    assert "若可用服务包含 `dalton_market_regime`，大盘、仓位和超买超卖问题先查 `tools.dalton_market_regime.snapshot()`。" in analyst_prompt

    stock_move_md = (REPO_ROOT / "plugins/dalton/skills/dalton-stock-move/SKILL.md").read_text(encoding="utf-8")
    assert "dalton_market_regime.snapshot()" in stock_move_md
    from src.dalton.content_assembly import assemble_text as _assemble_text

    assert 'macro(route="market-regime"' not in _assemble_text(
        stock_move_md,
        path=REPO_ROOT / "plugins/dalton/skills/dalton-stock-move/SKILL.md",
    )

    weekly_md = (REPO_ROOT / "plugins/dalton/skills/dalton-weekly-review/SKILL.md").read_text(encoding="utf-8")
    assert "市场状态" in weekly_md
    assert "dalton_market_regime.crowding(top=5" in weekly_md

    evidence_md = (
        REPO_ROOT / "plugins/dalton/skills/dalton-conventions/references/evidence-and-sources.md"
    ).read_text(encoding="utf-8")
    assert "regime:<op>:<date>" in evidence_md
    assert 'publisher="OpenClaw"' in evidence_md
    assert "上涨概率" in evidence_md
    assert "probability_pct" in evidence_md
