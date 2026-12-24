"""collect.py 一致预期跨快照比较的期间对齐（复审 #10）。

同名相对键 0q/+1q/0y/+1y 在两份快照里可能指向不同真实季度（0q 从 3Q26 滚到
4Q26）：同名直减把期间滚动误报成预期上修/下修。这里锁定：
1. 快照行带上 Yahoo earningsTrend 的真实 endDate（yfinance 公开 DataFrame 丢弃
   了它，collect 从 Analysis 缓存的原始列表读回——用真实 Analysis 对象 + 真实
   trend 载荷锁定数据形状）；
2. 跨快照比较按 period_end 匹配：同一真实期间挂在别的键下也算修正；期间滚动与
   任一侧无期间信息都不算修正、不触发阈值，只在 period_alignment 里标注；
3. packet.md 把滚动与"无期间信息"披露给分析师。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
COLLECT_SCRIPT_PATH = (
    REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-thesis-delta" / "scripts" / "collect.py"
)


def _load_collect_module():
    spec = importlib.util.spec_from_file_location("dalton_thesis_delta_collect", COLLECT_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


collect_mod = _load_collect_module()

# 与 config/default-thresholds.json 一致的最小阈值组（self-test 同款）。
THR = {
    "eps_fy1_vs_last_pct": 1.0,
    "eps_fy1_vs_7d_pct": 2.0,
    "rev_fy1_or_q1_vs_last_pct": 0.7,
    "target_price_vs_last_pct": 2.0,
    "down_revisions_7d_min": 5,
    "price_1d_pct": 4.0,
    "price_5d_pct": 8.0,
    "any_new_sec_filing": True,
}


def _ee(avg: float, end: str | None, ccy: str = "USD") -> dict[str, Any]:
    row: dict[str, Any] = {"avg": avg, "currency": ccy}
    if end is not None:
        row["period_end"] = end
    return row


# --------------------------------------------------------------- 快照采集


def _real_analysis_with_trend() -> Any:
    """真实 yfinance Analysis 对象，注入 Yahoo earningsTrend 的原始载荷（与
    _fetch_earnings_trend 落盘的缓存同构）：每个期间带 endDate。"""
    from yfinance.scrapers.analysis import Analysis

    def _period(per: str, end: str, eps_avg: float, rev_avg: float) -> dict[str, Any]:
        return {
            "period": per,
            "endDate": end,
            "earningsEstimate": {
                "avg": {"raw": eps_avg},
                "low": {"raw": eps_avg - 0.1},
                "high": {"raw": eps_avg + 0.1},
                "numberOfAnalysts": {"raw": 12},
                "yearAgoEps": {"raw": eps_avg - 0.2},
                "growth": {"raw": 0.08},
                "earningsCurrency": "USD",
            },
            "revenueEstimate": {
                "avg": {"raw": rev_avg},
                "low": {"raw": rev_avg * 0.95},
                "high": {"raw": rev_avg * 1.05},
                "numberOfAnalysts": {"raw": 12},
                "yearAgoRevenue": {"raw": rev_avg * 0.9},
                "growth": {"raw": 0.1},
                "revenueCurrency": "USD",
            },
            "epsTrend": {
                "current": {"raw": eps_avg},
                "7daysAgo": {"raw": eps_avg * 0.99},
                "30daysAgo": {"raw": eps_avg * 0.98},
                "epsTrendCurrency": "USD",
            },
            "epsRevisions": {
                "upLast7days": {"raw": 3},
                "downLast7Days": {"raw": 1},
                "upLast30Days": {"raw": 6},
                "downLast30Days": {"raw": 2},
                "epsRevisionsCurrency": "USD",
            },
        }

    analysis = Analysis(None, "TEST")
    # yfinance 1.8.0 caches the whole earningsTrend module per EPS methodology
    # (None is the default the public tables read), not the bare 1.7 list.
    analysis._earnings_trend = {
        None: {
            "trend": [
                _period("0q", "2026-12-31", 1.03, 2.07e9),
                _period("+1q", "2027-03-31", 1.11, 2.2e9),
                _period("0y", "2026-12-31", 4.3, 9.1e9),
                _period("+1y", "2027-12-31", 4.49, 10.1e9),
            ],
            "defaultMethodology": "normalized",
        }
    }
    return analysis


def test_snapshot_carries_period_end_from_yahoo_trend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fetch_consensus_snapshot 把 Yahoo 原始 trend 的 endDate 盖进两张预期表；
    yfinance 公开 DataFrame 丢了它，所以走 Analysis 缓存的原始列表。"""
    import yfinance as yf

    analysis = _real_analysis_with_trend()
    ticker_stub = type("TickerStub", (), {})()
    ticker_stub._analysis = analysis
    # fetch_consensus_snapshot 经 getattr(t, field) 读四个表属性——用真实
    # Analysis 的属性结果，锁定 yfinance 1.8.0 的真实数据形状。
    for field in ("earnings_estimate", "revenue_estimate", "eps_trend", "eps_revisions"):
        setattr(ticker_stub, field, getattr(analysis, field))
    ticker_stub.analyst_price_targets = {
        "mean": 257.37,
        "median": 260.0,
        "low": 200.0,
        "high": 300.0,
    }
    ticker_factory = create_autospec(yf.Ticker)
    ticker_factory.side_effect = lambda _symbol: ticker_stub
    monkeypatch.setattr(yf, "Ticker", ticker_factory)
    monkeypatch.setattr(
        yf,
        "download",
        create_autospec(yf.download, side_effect=RuntimeError("no network in unit test")),
    )

    snapshot = collect_mod.fetch_consensus_snapshot("TEST", benchmark="QQQ")

    ee = snapshot["earnings_estimate"]
    assert ee["0q"]["avg"] == 1.03
    assert ee["0q"]["period_end"] == "2026-12-31"
    assert ee["+1y"]["period_end"] == "2027-12-31"
    re_ = snapshot["revenue_estimate"]
    assert re_["0q"]["period_end"] == "2026-12-31"
    assert re_["+1y"]["avg"] == 10.1e9
    # price 字段失败只记 error，不影响期间盖章。
    assert snapshot["price"].get("error")


# --------------------------------------------------------------- 跨快照比较


def test_q4_and_fy_same_end_date_do_not_cross_match() -> None:
    """codex r1 #1：Q4 与财年共用结束日（12-31）。两份四期间快照数值完全相同——
    只按结束日配对时 0y 会配到旧 0q（季度 EPS 1.03 配全年 4.3，+317% 假修正）；
    按（粒度, 结束日）配对后所有 vs_last 为 0.0，且不出现跨粒度 / 跨键配对。"""
    def snap(fetched: str) -> dict[str, Any]:
        return {
            "fetched_at": fetched,
            "earnings_estimate": {
                "0q": _ee(1.03, "2026-12-31"),
                "+1q": _ee(1.11, "2027-03-31"),
                "0y": _ee(4.3, "2026-12-31"),
                "+1y": _ee(4.49, "2027-12-31"),
            },
            "revenue_estimate": {
                "0q": _ee(2.07e9, "2026-12-31"),
                "+1q": _ee(2.2e9, "2027-03-31"),
                "0y": _ee(9.1e9, "2026-12-31"),
                "+1y": _ee(10.1e9, "2027-12-31"),
            },
        }

    cur = snap("2026-10-30T23:00:00-04:00")
    prev = snap("2026-10-29T23:00:00-04:00")
    deltas, flags = collect_mod.compute_consensus_deltas(cur, prev, THR)
    for key in (
        "eps_0q_vs_last_pct", "eps_+1q_vs_last_pct", "eps_0y_vs_last_pct", "eps_+1y_vs_last_pct",
        "rev_0q_vs_last_pct", "rev_+1q_vs_last_pct", "rev_0y_vs_last_pct", "rev_+1y_vs_last_pct",
    ):
        assert deltas[key] == 0.0, key
    pa = deltas["period_alignment"]
    for table in ("earnings_estimate", "revenue_estimate"):
        for per in ("0q", "+1q", "0y", "+1y"):
            assert pa[table][per]["compare"] == "matched", (table, per)
            assert "prev_key" not in pa[table][per], (table, per)
    assert not any("较上次运行" in f for f in flags), flags


def test_period_roll_is_not_a_revision() -> None:
    """复审 #10 的原始形态：DASH 的 0q 从 3Q26（截至 09-30）滚到 4Q26（截至
    12-31），同名直减会得到 +3.39% 的假收入上修——必须拒绝并标注滚动。"""
    prev = {
        "fetched_at": "2026-10-29T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(0.996, "2026-09-30")},
        "revenue_estimate": {"0q": _ee(2.002e9, "2026-09-30")},
    }
    cur = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.03, "2026-12-31")},
        "revenue_estimate": {"0q": _ee(2.07e9, "2026-12-31")},
    }
    deltas, flags = collect_mod.compute_consensus_deltas(cur, prev, THR)
    assert deltas["eps_0q_vs_last_pct"] is None
    assert deltas["rev_0q_vs_last_pct"] is None
    alignment = deltas["period_alignment"]["earnings_estimate"]["0q"]
    assert alignment["compare"] == "rolled"
    assert alignment["cur_period_end"] == "2026-12-31"
    assert alignment["prev_same_key_period_end"] == "2026-09-30"
    # 假上修 +3.39% 远超 rev 阈值 0.7%，但不得出现任何修正类提示。
    assert not any("较上次运行" in f for f in flags), flags


def test_same_real_period_under_different_key_is_a_revision() -> None:
    """本次滚动后的 0q（截至 12-31）就是上一份的 +1q：同一真实期间挂在别的
    相对键下，对齐后比较才是真正的预期修正。"""
    prev = {
        "fetched_at": "2026-10-29T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(0.996, "2026-09-30"), "+1q": _ee(1.0, "2026-12-31")},
        "revenue_estimate": {"0q": _ee(2.002e9, "2026-09-30"), "+1q": _ee(2.0e9, "2026-12-31")},
    }
    cur = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.03, "2026-12-31")},
        "revenue_estimate": {"0q": _ee(2.07e9, "2026-12-31")},
    }
    deltas, flags = collect_mod.compute_consensus_deltas(cur, prev, THR)
    assert deltas["eps_0q_vs_last_pct"] == 3.0  # 1.03 / 1.0 - 1
    assert deltas["rev_0q_vs_last_pct"] == 3.5  # 2.07 / 2.0 - 1
    alignment = deltas["period_alignment"]["earnings_estimate"]["0q"]
    assert alignment["compare"] == "matched"
    assert alignment["prev_key"] == "+1q"
    # 0q 不在阈值检查列表（只有 +1y/0y/+1q 出提示），但真修正不会像滚动那样
    # 被压成 None——上面的两个非 None 断言就是"匹配即计算"的锁定。


def test_old_snapshot_without_period_info_refuses_comparison() -> None:
    """旧快照（改造前的存量文件）没有 period_end：不算 revision、不猜，标注
    "旧快照无期间信息，无法比较"。"""
    prev = {
        "fetched_at": "2026-10-29T23:00:00-04:00",
        "earnings_estimate": {"0q": {"avg": 0.996, "currency": "USD"}},
        "revenue_estimate": {"0q": {"avg": 2.002e9, "currency": "USD"}},
    }
    cur = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.03, "2026-12-31")},
        "revenue_estimate": {"0q": _ee(2.07e9, "2026-12-31")},
    }
    deltas, flags = collect_mod.compute_consensus_deltas(cur, prev, THR)
    assert deltas["eps_0q_vs_last_pct"] is None
    assert deltas["rev_0q_vs_last_pct"] is None
    for table in ("earnings_estimate", "revenue_estimate"):
        assert deltas["period_alignment"][table]["0q"] == {
            "compare": "no_period_info",
            "side": "previous",
        }
    assert not any("较上次运行" in f for f in flags), flags


def test_current_snapshot_without_period_info_refuses_comparison() -> None:
    """本次快照取不到 endDate（yfinance 结构漂移）同样拒绝比较——"不要猜"
    对两侧成立，避免回到同名直减。"""
    prev = {
        "fetched_at": "2026-10-29T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(0.996, "2026-09-30")},
    }
    cur = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": {"avg": 1.03, "currency": "USD"}},
    }
    deltas, _flags = collect_mod.compute_consensus_deltas(cur, prev, THR)
    assert deltas["eps_0q_vs_last_pct"] is None
    assert deltas["period_alignment"]["earnings_estimate"]["0q"] == {
        "compare": "no_period_info",
        "side": "current",
    }


def test_matched_period_currency_mismatch_still_refused() -> None:
    """按期间对齐后，币种不一致仍拒绝计算（原有币种防护保留）。"""
    prev = {
        "fetched_at": "2026-10-29T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.0, "2026-12-31", ccy="USD")},
    }
    cur = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.03, "2026-12-31", ccy="CNY")},
    }
    deltas, _flags = collect_mod.compute_consensus_deltas(cur, prev, THR)
    assert deltas["eps_0q_vs_last_pct"] is None
    assert deltas["currency_mismatch"] is True


def test_same_fetched_at_skips_comparison_entirely() -> None:
    """周末/节假日快照未更新（fetched_at 相同）仍整体跳过，不产生对齐标注。"""
    snap = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.03, "2026-12-31")},
    }
    deltas, _flags = collect_mod.compute_consensus_deltas(snap, dict(snap), THR)
    assert deltas.get("skipped_same_fetched_at") is True
    assert "period_alignment" not in deltas


# --------------------------------------------------------------- packet 披露


def test_packet_md_discloses_period_alignment() -> None:
    cur = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.03, "2026-12-31")},
        "revenue_estimate": {"0q": _ee(2.07e9, "2026-12-31")},
    }
    prev = {
        "fetched_at": "2026-10-29T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(0.996, "2026-09-30"), "+1q": _ee(1.0, "2026-12-31")},
        "revenue_estimate": {"0q": _ee(2.002e9, "2026-09-30"), "+1q": _ee(2.0e9, "2026-12-31")},
    }
    deltas, _flags = collect_mod.compute_consensus_deltas(cur, prev, THR)
    packet = {
        "ticker": "DASH",
        "run_id": "20261030-2300",
        "since": "2026-10-29",
        "until": "2026-10-30",
        "consensus": cur,
        "deltas": deltas,
        "auto_flags": [],
        "internal": {"status": {}, "new": {}},
        "alphaengine": {"status": [], "new": {}},
        "sec": {"status": [], "new": {}},
    }
    md = collect_mod.render_packet_md(packet)
    assert "0q 与上一份快照的 +1q 是同一期间（截至 2026-12-31）" in md
    assert "较上次变化即对该期间计算" in md

    # 纯滚动（上一份任何键下都没有本次 0q 的真实期间）要有滚动披露。
    rolled_cur = {
        "fetched_at": "2026-10-30T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(1.03, "2026-12-31")},
        "revenue_estimate": {"0q": _ee(2.07e9, "2026-12-31")},
    }
    rolled_prev = {
        "fetched_at": "2026-10-29T23:00:00-04:00",
        "earnings_estimate": {"0q": _ee(0.996, "2026-09-30")},
        "revenue_estimate": {"0q": _ee(2.002e9, "2026-09-30")},
    }
    deltas_roll, _ = collect_mod.compute_consensus_deltas(rolled_cur, rolled_prev, THR)
    md_roll = collect_mod.render_packet_md({**packet, "deltas": deltas_roll})
    assert "期间滚动：earnings_estimate 0q 由截至 2026-09-30 滚动到截至 2026-12-31" in md_roll
    assert "不算预期修正" in md_roll

    # 旧快照无期间信息的披露。
    deltas_old, _ = collect_mod.compute_consensus_deltas(
        rolled_cur,
        {
            "fetched_at": "2026-10-28T23:00:00-04:00",
            "earnings_estimate": {"0q": {"avg": 0.99}},
            "revenue_estimate": {},
        },
        THR,
    )
    md_old = collect_mod.render_packet_md({**packet, "deltas": deltas_old})
    assert "旧快照无期间信息" in md_old
    assert "未计算较上次变化" in md_old
    # deltas 原文保留结构化对齐结果（代理读 packet.json 用）。
    assert "period_alignment" in json.dumps(deltas, ensure_ascii=False)


def test_collect_company_wiki_truncation_marks_incomplete_and_blocks_short_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_bridge(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        del arguments, timeout
        if tool_name == "dalton_company_wiki.list":
            return {
                "ok": True,
                "status": "partial",
                "data": {
                    "ok": True,
                    "status": "partial",
                    "results": [{"document_id": "wiki:1", "company": "META", "title": "Old doc"}],
                    "warnings": ["列表有更多文档，请缩小筛选或提高 limit"],
                },
            }
        return {"ok": True, "status": "ok", "data": {"ok": True, "status": "ok", "results": []}}

    bridge_double = create_autospec(collect_mod.call_bridge_jsonrpc, side_effect=_fake_bridge)
    monkeypatch.setattr(collect_mod, "call_bridge_jsonrpc", bridge_double)

    meta = {"ticker": "META", "name": "Meta", "aliases": ["META"], "sec_forms": ["8-K"]}
    internal_data, ae_data = collect_mod.collect_internal_and_ae(
        meta=meta,
        since="2026-10-20",
        until="2026-10-28",
        seen={"wiki:1"},
        skip_ae=True,
    )
    assert internal_data["new"] == {}
    wiki_st = internal_data["status"]["company-wiki"]
    assert wiki_st["incomplete"] is True
    assert wiki_st["completed"] is False
    assert wiki_st["status"] == "incomplete"
    assert internal_data["status"]["guidepoint"]["scope"] == "摘录检索，非全量"

    failures = collect_mod.summarize_source_failures(
        internal_data, ae_data, {"status": [{"form": "8-K", "ok": True, "count": 0}], "new": {}}
    )
    assert any(f["source"] == "company-wiki" and "未完成" in f["error"] for f in failures)
    assert (
        collect_mod.can_short_circuit(
            auto_flags=[],
            internal_data=internal_data,
            ae_data=ae_data,
            sec_data={"status": [{"form": "8-K", "ok": True, "count": 0}], "new": {}},
        )
        is False
    )


def test_collect_estimates_completeness_currency_and_zero_eps() -> None:
    thr = collect_mod.load_thresholds(Path("."))

    # 1. All-empty estimates -> status="error", ok=False -> blocks short-circuit
    empty_cons = collect_mod._compute_consensus_status(
        {
            "ticker": "META",
            "fetched_at": "2026-10-28T21:00:00-04:00",
            "earnings_estimate": {},
            "revenue_estimate": {},
            "eps_trend": {},
            "eps_revisions": {},
            "price_targets": {},
            "price": {},
        }
    )
    assert empty_cons["ok"] is False
    assert empty_cons["status"] == "error"
    assert (
        collect_mod.can_short_circuit(
            auto_flags=[],
            internal_data={"status": {}, "new": {}},
            ae_data={"status": [], "new": {}},
            sec_data={"status": [], "new": {}},
            consensus_data=empty_cons,
        )
        is False
    )

    # 2. Valid original-currency (CNY) partial estimates
    cny_partial_cons = collect_mod._compute_consensus_status(
        {
            "ticker": "BABA",
            "fetched_at": "2026-10-28T21:00:00-04:00",
            "earnings_estimate": {
                "0y": {"avg": 0.0, "low": -1.0, "high": 1.0, "numberOfAnalysts": 15, "currency": "CNY", "period_end": "2027-03-31"},
                "+1y": {"avg": 65.0, "low": 60.0, "high": 70.0, "numberOfAnalysts": 20, "currency": "CNY", "period_end": "2028-03-31"},
            },
            "revenue_estimate": {
                "0y": {"avg": 1000e9, "currency": "CNY", "period_end": "2027-03-31"},
                "+1y": {"avg": 1100e9, "currency": "CNY", "period_end": "2028-03-31"},
            },
            "eps_trend": {
                "0y": {"current": 0.0, "7daysAgo": 0.5},
                "+1y": {"current": 65.0, "7daysAgo": 64.0},
            },
            "eps_revisions": {
                "+1y": {"upLast7days": 3, "downLast7Days": 1},
            },
            "price_targets": {"mean": 120.0, "median": 118.0, "low": 95.0, "high": 150.0},
            "price": {"as_of": "2026-10-28", "close": 100.0, "chg_1d_pct": 0.5, "chg_5d_pct": 1.2},
            "implied_model": {
                "warnings": ["+1y EPS/收入币种为 ['CNY', 'CNY']，未确认同为 USD，跳过美元隐含模型"]
            },
        }
    )
    assert cny_partial_cons["ok"] is True
    assert cny_partial_cons["status"] == "partial"
    assert cny_partial_cons["currency"] == "CNY"

    prev_cny_cons = {
        "ticker": "BABA",
        "fetched_at": "2026-10-27T21:00:00-04:00",
        "currency": "CNY",
        "earnings_estimate": {
            "0y": {"avg": 0.5, "currency": "CNY", "period_end": "2027-03-31"},
            "+1y": {"avg": 64.0, "currency": "CNY", "period_end": "2028-03-31"},
        },
        "revenue_estimate": {
            "+1y": {"avg": 1095e9, "currency": "CNY", "period_end": "2028-03-31"},
        },
        "price_targets": {"mean": 119.5},
    }
    deltas, _flags = collect_mod.compute_consensus_deltas(cny_partial_cons, prev_cny_cons, thr)
    assert deltas["eps_0y_vs_last_pct"] == -100.0
    assert deltas["eps_0y_vs_7d_pct"] == -100.0
    assert deltas["eps_+1y_vs_last_pct"] == 1.56

    prev_usd_cons = {
        "ticker": "BABA",
        "fetched_at": "2026-10-27T21:00:00-04:00",
        "currency": "USD",
        "earnings_estimate": {"+1y": {"avg": 9.0, "currency": "USD", "period_end": "2028-03-31"}},
        "revenue_estimate": {"+1y": {"avg": 150e9, "currency": "USD", "period_end": "2028-03-31"}},
    }
    mismatch_deltas, _ = collect_mod.compute_consensus_deltas(cny_partial_cons, prev_usd_cons, thr)
    assert mismatch_deltas["currency_mismatch"] is True
    assert mismatch_deltas["eps_+1y_vs_last_pct"] is None
    assert mismatch_deltas["rev_+1y_vs_last_pct"] is None

    failures = collect_mod.summarize_source_failures(
        {"status": {}, "new": {}},
        {"status": [], "new": {}},
        {"status": [], "new": {}},
        cny_partial_cons,
    )
    assert any(f["source"] == "estimates" and "partial" in f["error"] for f in failures)
    assert (
        collect_mod.can_short_circuit(
            auto_flags=[],
            internal_data={"status": {}, "new": {}},
            ae_data={"status": [], "new": {}},
            sec_data={"status": [], "new": {}},
            consensus_data=cny_partial_cons,
        )
        is False
    )

    usd_complete_cons = collect_mod._compute_consensus_status(
        {
            "ticker": "META",
            "fetched_at": "2026-10-28T21:00:00-04:00",
            "earnings_estimate": {"+1y": {"avg": 30.0, "currency": "USD"}},
            "revenue_estimate": {"+1y": {"avg": 200e9, "currency": "USD"}},
            "eps_trend": {"+1y": {"current": 30.0, "7daysAgo": 29.9}},
            "eps_revisions": {"+1y": {"upLast7days": 2, "downLast7Days": 0}},
            "price_targets": {"mean": 620.0},
            "price": {"as_of": "2026-10-28", "close": 590.0},
        }
    )
    assert usd_complete_cons["ok"] is True
    assert usd_complete_cons["status"] == "ok"
    assert usd_complete_cons["currency"] == "USD"
    assert (
        collect_mod.can_short_circuit(
            auto_flags=[],
            internal_data={"status": {}, "new": {}},
            ae_data={"status": [], "new": {}},
            sec_data={"status": [], "new": {}},
            consensus_data=usd_complete_cons,
        )
        is True
    )


# ------------------------------------------------ 备用一致预期与本地 7 天去重


def _stub_empty_yfinance(monkeypatch: pytest.MonkeyPatch, *, error: Exception | None = None) -> None:
    import yfinance as yf

    if error is not None:
        ticker_factory = create_autospec(yf.Ticker, side_effect=error)
    else:
        empty_stub = create_autospec(yf.Ticker, instance=True)
        empty_stub._analysis = None
        for field in ("earnings_estimate", "revenue_estimate", "eps_trend", "eps_revisions"):
            setattr(empty_stub, field, None)
        empty_stub.analyst_price_targets = {}
        ticker_factory = create_autospec(yf.Ticker, side_effect=lambda _sym: empty_stub)
    monkeypatch.setattr(yf, "Ticker", ticker_factory)
    monkeypatch.setattr(
        yf,
        "download",
        create_autospec(yf.download, side_effect=RuntimeError("rate limited")),
    )


def _load_connector_transport_module():
    ct_path = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-conventions"
        / "scripts"
        / "connector_transport.py"
    )
    spec = importlib.util.spec_from_file_location("_test_connector_transport", ct_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_consensus_snapshot_falls_back_to_dalton_estimates_when_core_tables_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主源四张核心表全空/全错时，按真实两层结构解包 estimates 路由快照并保留主源 source。"""
    _stub_empty_yfinance(monkeypatch)
    ct_mod = _load_connector_transport_module()
    host_snapshot = {
        "ok": True,
        "status": "partial",
        "source": "Yahoo Finance via yfinance",
        "earnings_estimate": {
            "+1y": {"avg": 2.05205, "currency": "CNY"},
        },
        "revenue_estimate": {
            "+1y": {"avg": 30e9, "currency": "CNY"},
        },
        "eps_trend": {"+1y": {"current": 2.05205, "7daysAgo": 2.11246}},
        "eps_revisions": {"+1y": {"upLast7days": 1, "downLast7Days": 0}},
        "price_targets": {"mean": 3.5, "median": 3.4},
        "price": {
            "as_of": "2026-12-23",
            "close": 2.8,
            "chg_1d_pct": 1.2,
            "chg_5d_pct": -0.5,
            "qqq_chg_1d_pct": 0.4,
            "qqq_chg_5d_pct": 1.1,
            "high_3m": 3.1,
            "drawdown_from_3m_high_pct": -9.68,
        },
        # 以下字段不在 collect.py 快照结构内，不应填入
        "recommendations": [{"strongBuy": 2}],
        "earnings_dates": [{"date": "2027-03-01"}],
        "implied_model": {"error": "non-USD"},
    }
    # 真实两层返回：_normalize_wrapper_output 外层 + legacy_shared.normalize_financial_script_output 宿主层
    call_spy = create_autospec(
        ct_mod.call_finance_route,
        return_value={
            "ok": True,
            "status": "partial",
            "error": None,
            "data": {
                "ok": True,
                "status": "partial",
                "ticker": "1133.HK",
                "data": host_snapshot,
            },
        },
    )
    monkeypatch.setattr(ct_mod, "call_finance_route", call_spy)
    monkeypatch.setattr(
        collect_mod,
        "_load_connector_transport_helper",
        create_autospec(collect_mod._load_connector_transport_helper, return_value=ct_mod),
    )

    snap = collect_mod.fetch_consensus_snapshot("1133.HK", benchmark="QQQ")

    call_spy.assert_called_once_with("estimates", "consensus", {"ticker": "1133.HK"})
    assert snap["ok"] is True
    assert snap["source"] == "Yahoo Finance via yfinance"
    assert snap["_meta"]["source"] == "Yahoo Finance via yfinance"
    assert snap["_meta"]["fallback_used"] is True
    assert snap["earnings_estimate"]["+1y"]["avg"] == 2.05205
    assert snap["revenue_estimate"]["+1y"]["avg"] == 30e9
    assert snap["price_targets"] == {"mean": 3.5, "median": 3.4}
    assert snap["price"]["close"] == 2.8
    assert "recommendations" not in snap
    assert "earnings_dates" not in snap
    assert "implied_model" not in snap


def test_consensus_snapshot_keeps_missing_state_when_fallback_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主源与备用均失败（含宿主内层 ok=False）时，维持原有缺失/error 状态。"""
    _stub_empty_yfinance(monkeypatch, error=RuntimeError("429 Too Many Requests"))
    ct_mod = _load_connector_transport_module()
    call_spy = create_autospec(
        ct_mod.call_finance_route,
        return_value={
            "ok": True,
            "status": "ok",
            "error": None,
            "data": {
                "ok": False,
                "status": "upstream_error",
                "error": "estimates upstream failed",
            },
        },
    )
    monkeypatch.setattr(ct_mod, "call_finance_route", call_spy)
    monkeypatch.setattr(
        collect_mod,
        "_load_connector_transport_helper",
        create_autospec(collect_mod._load_connector_transport_helper, return_value=ct_mod),
    )

    snap = collect_mod.fetch_consensus_snapshot("1133.HK", benchmark="QQQ")

    call_spy.assert_called_once_with("estimates", "consensus", {"ticker": "1133.HK"})
    assert snap["ok"] is False
    assert snap["status"] == "error"
    assert snap["source"] == "Yahoo Finance via yfinance"
    assert snap["earnings_estimate"] == {}
    assert snap["revenue_estimate"] == {}
    assert "fallback_used" not in snap["_meta"]
    assert "429 Too Many Requests" in snap.get("error", "")


def test_eps_fy1_vs_7d_suppressed_only_when_prev_already_flagged_same_direction() -> None:
    """哈尔滨电气场景：上一份同财年同币种、当前值未变且自身 7 天变化已达阈值同向时不再重复提示。"""
    prev = {
        "fetched_at": "2026-12-23T09:00:00-05:00",
        "source": "Yahoo Finance via yfinance",
        "currency": "CNY",
        "earnings_estimate": {"+1y": _ee(2.05205, "2027-12-31", ccy="CNY")},
        "eps_trend": {"+1y": {"current": 2.05205, "7daysAgo": 2.11246}},  # -2.86%
    }
    cur = {
        "fetched_at": "2026-12-24T09:00:00-05:00",
        "source": "Yahoo Finance via yfinance",
        "currency": "CNY",
        "earnings_estimate": {"+1y": _ee(2.05205, "2027-12-31", ccy="CNY")},
        "eps_trend": {"+1y": {"current": 2.05205, "7daysAgo": 2.11246}},  # -2.86%
    }
    deltas, flags = collect_mod.compute_consensus_deltas(cur, prev, THR)

    assert deltas["eps_+1y_vs_7d_pct"] == -2.86
    assert deltas["eps_+1y_vs_7d_local_unchanged"] is True
    assert not any("较 7 天前" in f for f in flags), flags

    md = collect_mod.render_packet_md(
        {
            "ticker": "1133.HK",
            "run_id": "20261224-0900",
            "since": "2026-12-23",
            "until": "2026-12-24",
            "consensus": cur,
            "deltas": deltas,
            "auto_flags": flags,
            "internal": {"status": {}, "new": {}},
            "alphaengine": {"status": [], "new": {}},
            "sec": {"status": [], "new": {}},
        }
    )
    assert "提示抑制" in md
    assert "未再次触发自动提示" in md


@pytest.mark.parametrize(
    ("prev_eps", "prev_7d", "prev_end", "prev_ccy"),
    [
        (2.11246, 2.11246, "2027-12-31", "CNY"),  # 本地数值有变化（首次下修）
        (2.05205, 2.08000, "2027-12-31", "CNY"),  # 上一份未达 2% 阈值（-1.34%）
        (2.05205, 1.99000, "2027-12-31", "CNY"),  # 上一份反向超阈值（+3.12%）
        (2.07000, 2.11246, "2027-12-31", "CNY"),  # 上一份已达阈值，之后又下修
        (2.05205, 2.11246, "2026-12-31", "CNY"),  # 不同财年
        (2.05205, 2.11246, "2027-12-31", "USD"),  # 不同币种
        (2.05205, None, "2027-12-31", "CNY"),     # 上一份无 7daysAgo（首次出现）
    ],
)
def test_eps_fy1_vs_7d_still_flags_when_not_duplicate_same_direction(
    prev_eps: float,
    prev_7d: float | None,
    prev_end: str,
    prev_ccy: str,
) -> None:
    """首次下修、上一份未达阈值、方向相反、不同财年或不同币种时照常触发自动提示。"""
    prev_trend: dict[str, Any] = {"current": prev_eps}
    if prev_7d is not None:
        prev_trend["7daysAgo"] = prev_7d
    prev = {
        "fetched_at": "2026-12-23T09:00:00-05:00",
        "source": "Yahoo Finance via yfinance",
        "currency": prev_ccy,
        "earnings_estimate": {"+1y": _ee(2.05205, prev_end, ccy=prev_ccy)},
        "eps_trend": {"+1y": prev_trend},
    }
    cur = {
        "fetched_at": "2026-12-24T09:00:00-05:00",
        "source": "Yahoo Finance via yfinance",
        "currency": "CNY",
        "earnings_estimate": {"+1y": _ee(2.05205, "2027-12-31", ccy="CNY")},
        "eps_trend": {"+1y": {"current": 2.05205, "7daysAgo": 2.11246}},  # -2.86%
    }
    deltas, flags = collect_mod.compute_consensus_deltas(cur, prev, THR)

    assert deltas["eps_+1y_vs_7d_pct"] == -2.86
    assert "eps_+1y_vs_7d_local_unchanged" not in deltas
    assert any("下一财年(+1y) EPS 较 7 天前 -2.86%" in f for f in flags), flags


def test_eps_fy1_vs_7d_below_threshold_sets_no_suppression_marker() -> None:
    """未达阈值时，即使两份快照完全相同，也不写 eps_+1y_vs_7d_local_unchanged 标记。"""
    prev = {
        "fetched_at": "2026-12-23T09:00:00-05:00",
        "source": "Yahoo Finance via yfinance",
        "currency": "CNY",
        "earnings_estimate": {"+1y": _ee(2.05, "2027-12-31", ccy="CNY")},
        "eps_trend": {"+1y": {"current": 2.05, "7daysAgo": 2.06}},  # -0.49%
    }
    cur = {
        "fetched_at": "2026-12-24T09:00:00-05:00",
        "source": "Yahoo Finance via yfinance",
        "currency": "CNY",
        "earnings_estimate": {"+1y": _ee(2.05, "2027-12-31", ccy="CNY")},
        "eps_trend": {"+1y": {"current": 2.05, "7daysAgo": 2.06}},  # -0.49%
    }
    deltas, flags = collect_mod.compute_consensus_deltas(cur, prev, THR)

    assert deltas["eps_+1y_vs_7d_pct"] == -0.49
    assert "eps_+1y_vs_7d_local_unchanged" not in deltas
    assert not any("较 7 天前" in f for f in flags), flags
