"""Shared radar, priced-in, relative 13-week position, and checkpoint logic.

Imported by both ``dalton-china-consumer-weekly`` and
``dalton-global-consumer-weekly`` so peer grouping, suspension handling,
expectation gating, and checkpoint accounting share one source of truth.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import re
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Callable

from market_protocol.symbology import display_spelling, vendor_spelling
from market_reads import (
    MIN_PEERS,
    eps_revision_90d,
    estimates_are_live,
    forward_pe,
    peer_median,
    window_return,
)

RADAR_MIN_SIGMA = 2.0
RADAR_MIN_DIFF_PCT = 10.0
RADAR_MIN_WEEKS = 26
CHECKPOINT_MIN_FOR_CONFIRMED_RATE = 30
DAYS_13W = 91


REQUIRED_HEADINGS = ("一句话定性", "本周看点", "重要事实", "口径说明")


def missing_headings(text: str) -> list[str]:
    """Required second-level headings the draft does not have."""
    return [h for h in REQUIRED_HEADINGS
            if not re.search(rf"^##[ \t]+{re.escape(h)}[ \t]*$", text, re.MULTILINE)]


def same_snapshot(old: dict[str, Any] | None, new: dict[str, Any]) -> bool:
    """Whether two snapshots differ in nothing but when they were written."""
    if old is None:
        return False
    return {**old, "created_at": None} == {**new, "created_at": None}


def to_yahoo_symbol(ticker: str) -> str:
    """Return Yahoo's spelling for ``ticker`` using market-protocol symbology."""
    return vendor_spelling(ticker.strip())


def canonical_display_ticker(ticker: str) -> str:
    """Return the platform's display spelling (``600519.SH`` for ``600519.SS``)."""
    return display_spelling(ticker.strip())


def find_company_by_ticker(companies: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """Match a company by display ticker, Yahoo spelling, or optional vendor symbol."""
    raw = query.strip()
    if not raw:
        return None
    upper = raw.upper()
    try:
        disp = canonical_display_ticker(raw).upper()
    except ValueError:
        disp = upper
    try:
        yfmt = to_yahoo_symbol(raw).upper()
    except ValueError:
        yfmt = upper
    for company in companies:
        t = str(company.get("ticker") or "").upper()
        sym = str(company.get("symbol") or "").upper()
        if t in (upper, disp, yfmt) or (sym and sym == upper):
            return company
    return None


def peer_group_for(
    target: dict[str, Any],
    companies: list[dict[str, Any]],
    subsector_names: dict[str, str],
) -> tuple[list[dict[str, Any]], str, str]:
    """Return ``(peers, scope, label)`` grouped by ``(market, subsector)``.

    When a market+subsector has fewer than ``MIN_PEERS`` companies, fall back to
    that market's consumer pool so small subsectors can still be assessed.
    """
    market = target["market"]
    sub = target["subsector"]
    sub_cn = subsector_names.get(sub, sub)
    same_sub = [c for c in companies if c["market"] == market and c["subsector"] == sub]
    if len(same_sub) >= MIN_PEERS:
        return same_sub, "subsector", f"同市场同细分（{market} · {sub_cn}）"
    same_mkt = [c for c in companies if c["market"] == market]
    return same_mkt, "market_pool", f"本市场消费池（{market}，原细分不足 {MIN_PEERS} 家）"


def _stock_id(company: dict[str, Any]) -> str:
    return str(company.get("symbol") or company["ticker"])


def relative_pos_13w_by_group(
    companies: list[dict[str, Any]],
    load_rows_fn: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
    end_by_market: dict[str, str],
    group_key_fn: Callable[[dict[str, Any]], str],
    days: int = DAYS_13W,
) -> dict[str, float | None]:
    """Compute trailing 13-week range position (0–100) relative to consumer pool.

    Only requires bars covering ``[end - days, end]`` (never 400-day history).
    """
    pool_members: dict[str, list[dict[str, float]]] = {}
    pool_dates_by_mkt: dict[str, set[str]] = {}
    groups: dict[str, list[tuple[str, dict[str, float]]]] = {}

    for company in companies:
        market = company["market"]
        end = end_by_market.get(market)
        if not end:
            continue
        rows = load_rows_fn(company)
        if not rows:
            continue
        start = (date.fromisoformat(end) - timedelta(days=days)).isoformat()
        base = None
        window_map: dict[str, float] = {}
        for row in rows:
            d = row["d"]
            if d > end:
                break
            c = row.get("c")
            if not c or c <= 0:
                continue
            if d <= start:
                base = c
            else:
                window_map[d] = c
        if base is None or not window_map:
            continue
        norm = {d: c / base * 100.0 for d, c in window_map.items()}
        pool_members.setdefault(market, []).append(norm)
        pool_dates_by_mkt.setdefault(market, set()).update(norm.keys())
        groups.setdefault(group_key_fn(company), []).append((market, norm))

    # Build daily normalized pool level per market
    pool_level_by_mkt: dict[str, dict[str, float]] = {}
    for market, member_maps in pool_members.items():
        dates = sorted(pool_dates_by_mkt[market])
        carry: list[float | None] = [None] * len(member_maps)
        levels: dict[str, float] = {}
        for d in dates:
            vals: list[float] = []
            for i, smap in enumerate(member_maps):
                if d in smap:
                    carry[i] = smap[d]
                if carry[i] is not None:
                    vals.append(carry[i])
            if vals:
                levels[d] = statistics.median(vals)
        pool_level_by_mkt[market] = levels

    result: dict[str, float | None] = {}
    for gkey, entries in groups.items():
        if len(entries) < MIN_PEERS:
            result[gkey] = None
            continue
        # Merge member markets (single market for Global, A/HK merged for China index)
        dates = sorted({d for _, smap in entries for d in smap})
        if len(dates) < 5:
            result[gkey] = None
            continue
        carry: list[float | None] = [None] * len(entries)
        rel_series: list[float] = []
        for d in dates:
            vals: list[float] = []
            for i, (mkt, smap) in enumerate(entries):
                if d in smap:
                    pool_v = pool_level_by_mkt.get(mkt, {}).get(d)
                    if pool_v and pool_v > 0:
                        carry[i] = smap[d] / pool_v * 100.0
                if carry[i] is not None:
                    vals.append(carry[i])
            if len(vals) >= MIN_PEERS:
                rel_series.append(statistics.median(vals))
        if len(rel_series) < 5 or max(rel_series) <= min(rel_series):
            result[gkey] = None
        else:
            result[gkey] = round(
                (rel_series[-1] - min(rel_series)) / (max(rel_series) - min(rel_series)) * 100.0,
                1,
            )
    return result


def build_radar(
    companies: list[dict[str, Any]],
    subsector_names: dict[str, str],
    load_rows_fn: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
    end_by_market: dict[str, str],
    as_of_label: str,
    *,
    top: int = 5,
    min_sigma: float = RADAR_MIN_SIGMA,
    min_abs_diff_pct: float = RADAR_MIN_DIFF_PCT,
    min_history_weeks: int = RADAR_MIN_WEEKS,
) -> dict[str, Any]:
    """Identify abnormal weekly moves versus same-market peers or market pool."""
    stock_weeks: dict[str, dict[int, float]] = {}
    for company in companies:
        market = company["market"]
        end_str = end_by_market.get(market)
        if not end_str:
            continue
        rows = load_rows_fn(company)
        if not rows:
            continue
        end_d = date.fromisoformat(end_str)
        wrets: dict[int, float] = {}
        for k in range(53):
            ek = (end_d - timedelta(days=7 * k)).isoformat()
            ret = window_return(rows, ek, 7)
            if ret is not None:
                wrets[k] = ret
        stock_weeks[_stock_id(company)] = wrets

    hits: list[dict[str, Any]] = []
    not_assessed: list[dict[str, Any]] = []
    for company in companies:
        sid = _stock_id(company)
        market = company["market"]
        sub_key = company["subsector"]
        sub_cn = subsector_names.get(sub_key, sub_key)
        wrets = stock_weeks.get(sid)
        if not wrets or 0 not in wrets:
            not_assessed.append({
                "ticker": company["ticker"], "name": company["name"], "market": market,
                "subsector": sub_key, "subsector_cn": sub_cn,
                "reason": "本周无成交或行情缺失（停牌/断更）",
            })
            continue

        peers, scope, scope_label = peer_group_for(company, companies, subsector_names)
        peer_med_by_k: dict[int, float] = {}
        used_scope = scope
        used_label = scope_label
        used_count_0 = 0
        for k in range(53):
            vals = [stock_weeks[_stock_id(p)][k] for p in peers if k in stock_weeks.get(_stock_id(p), {})]
            m = peer_median(vals)
            if m is not None:
                peer_med_by_k[k] = m
                if k == 0:
                    used_count_0 = len(vals)
        if 0 not in peer_med_by_k and scope != "market_pool":
            mkt_peers = [c for c in companies if c["market"] == market]
            peer_med_by_k = {}
            used_scope = "market_pool"
            used_label = f"本市场消费池（{market}，当周同细分有效样本不足 {MIN_PEERS} 家）"
            for k in range(53):
                vals = [stock_weeks[_stock_id(p)][k] for p in mkt_peers if k in stock_weeks.get(_stock_id(p), {})]
                m = peer_median(vals)
                if m is not None:
                    peer_med_by_k[k] = m
                    if k == 0:
                        used_count_0 = len(vals)
        if 0 not in peer_med_by_k:
            not_assessed.append({
                "ticker": company["ticker"], "name": company["name"], "market": market,
                "subsector": sub_key, "subsector_cn": sub_cn,
                "reason": f"本市场有效样本不足 {MIN_PEERS} 家",
            })
            continue

        ret_0 = wrets[0]
        diff_0 = ret_0 - peer_med_by_k[0]
        hist_diffs = [wrets[k] - peer_med_by_k[k] for k in range(1, 53) if k in wrets and k in peer_med_by_k]
        if len(hist_diffs) < min_history_weeks:
            not_assessed.append({
                "ticker": company["ticker"], "name": company["name"], "market": market,
                "subsector": sub_key, "subsector_cn": sub_cn,
                "reason": f"历史不足 {min_history_weeks} 周（有效 {len(hist_diffs)} 周）",
            })
            continue
        vol_52w = statistics.stdev(hist_diffs)
        if vol_52w <= 0:
            not_assessed.append({
                "ticker": company["ticker"], "name": company["name"], "market": market,
                "subsector": sub_key, "subsector_cn": sub_cn,
                "reason": "过去 52 周波动为 0，无法计算倍数",
            })
            continue
        sigma = abs(diff_0) / vol_52w
        if sigma >= min_sigma and abs(diff_0) >= min_abs_diff_pct:
            item: dict[str, Any] = {
                "ticker": company["ticker"],
                "name": company["name"],
                "market": market,
                "subsector": sub_key,
                "subsector_cn": sub_cn,
                "peer_scope": used_scope,
                "peer_scope_label": used_label,
                "peer_count": used_count_0,
                "ret_1w": round(ret_0, 2),
                "peer_median_ret_1w": round(peer_med_by_k[0], 2),
                "diff_1w": round(diff_0, 2),
                "vol_52w": round(vol_52w, 2),
                "sigma": round(sigma, 2),
                "weeks_used": len(hist_diffs),
                "direction": "up" if diff_0 > 0 else "down",
                "reason_status": "待标注：有公告 / 未检索到原因（查了哪里）",
            }
            if company.get("name_zh"):
                item["name_zh"] = company["name_zh"]
            if company.get("symbol"):
                item["symbol"] = company["symbol"]
            hits.append(item)

    hits.sort(key=lambda x: -abs(x["diff_1w"]))
    return {
        "ok": True,
        "as_of": as_of_label,
        "market_as_of": dict(end_by_market),
        "threshold": {
            "min_sigma": min_sigma,
            "min_abs_diff_pct": min_abs_diff_pct,
            "min_peer_count": MIN_PEERS,
            "min_history_weeks": min_history_weeks,
        },
        "total_triggered": len(hits),
        "items": hits[:top],
        "not_assessed_count": len(not_assessed),
        "not_assessed": not_assessed,
    }


def parse_earnings_dates(frame: Any) -> list[dict[str, Any]]:
    """Parse a yfinance ``get_earnings_dates`` frame into sorted date records.

    Without a ``Reported EPS`` column nothing is treated as reported.
    """
    if frame is None or len(frame) == 0:
        return []
    cols = {str(col).lower(): col for col in frame.columns}
    rep_col = cols.get("reported eps")
    rows: list[dict[str, Any]] = []
    for idx, row in frame.iterrows():
        try:
            day = idx.date().isoformat()
        except Exception:  # noqa: BLE001, S112 - skip non-date index entries
            continue
        reported = False
        if rep_col is not None:
            value = row.get(rep_col)
            reported = value is not None and not (isinstance(value, float) and math.isnan(value))
        rows.append({"date": day, "reported": bool(reported)})
    return sorted({row["date"]: row for row in rows}.values(), key=lambda row: row["date"])


def fetch_earnings_dates(yf_ticker: Any, limit: int = 12) -> tuple[list[dict[str, Any]], str]:
    """Fetch and parse Yahoo earnings dates while suppressing stdout noise."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        frame = yf_ticker.get_earnings_dates(limit=limit)
    return parse_earnings_dates(frame), buf.getvalue().strip()[:120]


def _extract_last_earnings_date(
    ticker: str,
    yf_ticker: Any,
    as_of: str,
    cached_date_fn: Callable[[str, str], str | None] | None = None,
) -> str | None:
    if cached_date_fn is not None:
        cached = cached_date_fn(ticker, as_of)
        if cached:
            return cached
    if yf_ticker is None:
        return None
    try:
        rows, _warn = fetch_earnings_dates(yf_ticker, limit=12)
    except Exception:  # noqa: BLE001
        return None
    reported_dates = [row["date"] for row in rows if row.get("reported") and row["date"] <= as_of]
    return max(reported_dates) if reported_dates else None


def _fmt_pct(value: float | None) -> str:
    return "未取到" if value is None else f"{value:+.2f}%"


def build_priced_in(
    target: dict[str, Any],
    companies: list[dict[str, Any]],
    subsector_names: dict[str, str],
    load_rows_fn: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
    as_of: str,
    today: str,
    yf_module: Any,
    *,
    pe_cache: dict[str, float | None] | None = None,
    save_pe_cache_fn: Callable[[dict[str, float | None]], None] | None = None,
    cached_earnings_date_fn: Callable[[str, str], str | None] | None = None,
) -> dict[str, Any]:
    """Assemble the five side-by-side priced-in fields without scores or percentiles."""
    market = target["market"]
    sub = target["subsector"]
    sub_cn = subsector_names.get(sub, sub)

    target_rows = load_rows_fn(target)
    ret_13w = window_return(target_rows, as_of, DAYS_13W) if target_rows else None
    if ret_13w is not None:
        ret_13w = round(ret_13w, 2)

    peers, peer_scope, peer_scope_label = peer_group_for(target, companies, subsector_names)
    peer_rets: list[float | None] = []
    for p in peers:
        pr = load_rows_fn(p)
        peer_rets.append(window_return(pr, as_of, DAYS_13W) if pr else None)
    peer_med_13w = peer_median(peer_rets)
    if peer_med_13w is None and peer_scope != "market_pool":
        mkt_peers = [c for c in companies if c["market"] == market]
        peer_rets = [window_return(load_rows_fn(p) or [], as_of, DAYS_13W) for p in mkt_peers]
        peer_med_13w = peer_median(peer_rets)
        if peer_med_13w is not None:
            peers = mkt_peers
            peer_scope = "market_pool"
            peer_scope_label = f"本市场消费池（{market}，13 周有效同业不足 {MIN_PEERS} 家）"
    if peer_med_13w is not None:
        peer_med_13w = round(peer_med_13w, 2)
    rel_13w = round(ret_13w - peer_med_13w, 2) if (ret_13w is not None and peer_med_13w is not None) else None

    live = estimates_are_live(as_of, today)
    estimates_note = None if live else f"历史日期（{as_of}，距今超过 7 天），不使用当日实时预期与远期市盈率"

    eps_rev = None
    fwd_pe = None
    peer_med_pe = None
    pe_sample_count = 0
    cache = dict(pe_cache) if pe_cache is not None else {}
    cache_dirty = False

    target_yf = None
    if yf_module is not None:
        target_ysym = to_yahoo_symbol(target["ticker"])
        target_yf = yf_module.Ticker(target_ysym)
    last_earn = _extract_last_earnings_date(target["ticker"], target_yf, as_of, cached_earnings_date_fn)

    if live and yf_module is not None and target_yf is not None:
        eps_rev = eps_revision_90d(target_yf)
        target_ysym = to_yahoo_symbol(target["ticker"])
        if target_ysym in cache:
            fwd_pe = cache[target_ysym]
        else:
            fwd_pe = forward_pe(target_yf)
            cache[target_ysym] = fwd_pe
            cache_dirty = True

        symbols = [to_yahoo_symbol(p["ticker"]) for p in peers]
        to_fetch = [sym for sym in dict.fromkeys(symbols) if sym not in cache]
        if to_fetch:  # a market pool is 70+ names; one at a time takes over a minute
            with ThreadPoolExecutor(max_workers=8) as pool:
                cache.update(zip(to_fetch, pool.map(lambda sym: forward_pe(yf_module.Ticker(sym)), to_fetch)))
            cache_dirty = True
        peer_pe_vals = [cache[sym] for sym in symbols]
        pe_sample_count = sum(1 for v in peer_pe_vals if v is not None)
        peer_med_pe = peer_median(peer_pe_vals)
        if peer_med_pe is not None:
            peer_med_pe = round(peer_med_pe, 1)

    if cache_dirty and save_pe_cache_fn is not None:
        save_pe_cache_fn(cache)

    missing: list[str] = []
    if ret_13w is None:
        missing.append("ret_13w")
    if rel_13w is None:
        missing.append("rel_vs_subsector_13w")
    if eps_rev is None:
        missing.append("eps_revision_90d")
    if fwd_pe is None:
        missing.append("forward_pe")
    if peer_med_pe is None:
        missing.append("peer_median_forward_pe")
    if last_earn is None:
        missing.append("last_earnings_date")

    eps_disp = f"{eps_rev['display']}（下一财年）" if eps_rev else "未取到"
    if fwd_pe is not None and peer_med_pe is not None:
        pe_disp = f"{fwd_pe} 倍（同业中位数 {peer_med_pe} 倍）"
    elif fwd_pe is not None:
        pe_disp = f"{fwd_pe} 倍（同业中位数 未取到）"
    else:
        pe_disp = "未取到"

    result: dict[str, Any] = {
        "ok": True,
        "ticker": target["ticker"],
        "name": target["name"],
        "market": market,
        "subsector": sub,
        "subsector_cn": sub_cn,
        "peer_scope": peer_scope,
        "peer_scope_label": peer_scope_label,
        "as_of": as_of,
        "estimates_live": live,
        "estimates_note": estimates_note,
        "ret_13w": ret_13w,
        "rel_vs_subsector_13w": rel_13w,
        "peer_median_ret_13w": peer_med_13w,
        "eps_revision_90d": eps_rev,
        "forward_pe": fwd_pe,
        "peer_median_forward_pe": peer_med_pe,
        "peer_pe_sample_count": pe_sample_count,
        "last_earnings_date": last_earn,
        "display": {
            "近3月绝对涨跌": _fmt_pct(ret_13w),
            "相对同业涨跌": _fmt_pct(rel_13w),
            "近90天EPS修正": eps_disp,
            "远期市盈率": pe_disp,
            "上次财报日期": last_earn or "未取到",
        },
        "missing_fields": missing,
    }
    if target.get("name_zh"):
        result["name_zh"] = target["name_zh"]
    if target.get("symbol"):
        result["symbol"] = target["symbol"]
    return result


def read_checkpoints(read_text_fn: Callable[[], str | None]) -> list[dict[str, Any]]:
    text = read_text_fn()
    if not text:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def write_checkpoints(write_text_fn: Callable[[str], None], rows: list[dict[str, Any]]) -> None:
    body = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    write_text_fn(body)


def add_checkpoint_record(
    rows: list[dict[str, Any]],
    anchor: str,
    *,
    subsector: str,
    company: str,
    market: str,
    claim: str,
    metric: str,
    threshold: str,
    due: str,
    source: str,
) -> dict[str, Any]:
    anchor_d = date.fromisoformat(anchor.strip())
    due_d = date.fromisoformat(due.strip())
    if due_d <= anchor_d:
        raise ValueError(f"到期日 {due_d.isoformat()} 不晚于本期锚定 {anchor_d.isoformat()}")
    anchor_s = anchor_d.isoformat()
    due_s = due_d.isoformat()
    for row in rows:
        if (
            row.get("anchor") == anchor_s
            and row.get("company") == company
            and row.get("metric") == metric
            and row.get("due") == due_s
        ):
            return row
    seq = sum(1 for row in rows if row["anchor"] == anchor_s) + 1
    rec = {
        "id": f"{anchor_s}-{seq:02d}",
        "anchor": anchor_s,
        "status": "open",
        "subsector": subsector,
        "company": company,
        "market": market,
        "claim": claim,
        "metric": metric,
        "threshold": threshold,
        "due": due_s,
        "source": source,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    rows.append(rec)
    return rec


def resolve_checkpoint_record(
    rows: list[dict[str, Any]],
    checkpoint_id: str,
    result: str,
    evidence: str,
    note: str,
    resolved_anchor: str,
) -> dict[str, Any]:
    hit = [row for row in rows if row["id"] == checkpoint_id]
    if not hit:
        raise KeyError(f"没有这条线索记录: {checkpoint_id}")
    rec = hit[0]
    if rec["status"] != "open":
        raise ValueError(f"{checkpoint_id} 已经是 {rec['status']}")
    if result in ("confirmed", "falsified") and not evidence.strip():
        raise ValueError("confirmed / falsified 必须给 --evidence")
    if result == "unresolved" and not note.strip():
        raise ValueError("unresolved 必须给 --note 说明为什么拿不到数据")
    rec["status"] = result
    rec["resolved_anchor"] = resolved_anchor
    rec["resolved_at"] = datetime.now().isoformat(timespec="seconds")
    rec["evidence"] = evidence
    rec["note"] = note
    return rec


def summarize_checkpoints(
    rows: list[dict[str, Any]],
    anchor: str,
    *,
    status: str = "open",
    full: bool = False,
) -> dict[str, Any]:
    """List due, resolved-this-week, and later checkpoints with leak-free stats."""
    selected = rows if status == "all" else [row for row in rows if row["status"] == status]
    due_now = [row for row in rows if row["status"] == "open" and row["due"] <= anchor]
    resolved_this_week = [row for row in rows if row.get("resolved_anchor") == anchor]
    later = [row for row in rows if row["status"] == "open" and row["due"] > anchor]

    # Count only items whose due date has arrived AND that were settled on or before anchor
    counted_resolved = [
        row for row in rows
        if row["status"] != "open"
        and row["due"] <= anchor
        and (row.get("resolved_anchor") or str(row.get("resolved_at") or "")[:10]) <= anchor
    ]
    tally: dict[str, int] = {}
    for row in counted_resolved:
        tally[row["status"]] = tally.get(row["status"], 0) + 1
    judged = tally.get("confirmed", 0) + tally.get("falsified", 0)
    confirmed_rate = (
        round(tally.get("confirmed", 0) / judged * 100, 1)
        if judged >= CHECKPOINT_MIN_FOR_CONFIRMED_RATE
        else None
    )
    return {
        "ok": True,
        "anchor": anchor,
        "due_now_count": len(due_now),
        "resolved_this_week_count": len(resolved_this_week),
        "open_later_count": len(later),
        "due_now": due_now,
        "resolved_this_week": resolved_this_week,
        "open_later": later if full else later[:10],
        "resolved_tally": tally,
        "judged_count": judged,
        "confirmed_rate_pct": confirmed_rate,
        "confirmed_rate_note": (
            f"已判定 {judged} 条，证实比例 {confirmed_rate}%"
            if confirmed_rate is not None
            else f"未满 {CHECKPOINT_MIN_FOR_CONFIRMED_RATE} 条（当前 {judged} 条），暂不计算证实比例"
        ),
        "resolved": counted_resolved if full else counted_resolved[-10:],
        "shown_status": status,
        "shown_count": len(selected),
        "rule": "due_now 里的每一条本期都给结果：resolve-checkpoint 三选一"
                "（confirmed / falsified / unresolved）；重跑时可从 resolved_this_week 读回本周已结案项。",
    }
