"""Read-only SQLite query functions and plain-language reading guide for company signals."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from company_signals import db

DEFAULT_TREND_LIMIT = 50
MAX_TREND_LIMIT = 500
DEFAULT_SEARCH_LIMIT = 25
MAX_SEARCH_LIMIT = 200
DEFAULT_VENDOR_WINDOW_DAYS = 91
MAX_VENDOR_WINDOW_DAYS = 730
DEFAULT_VENDOR_LIMIT = 50
MAX_VENDOR_LIMIT = 500
SNIPPET_MAX_CHARS = 200
MAX_COMPANIES_PER_VENDOR = 500

_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ROLE_BUCKETS = ("eng", "gtm", "ops", "other")
GRANULARITIES = ("week", "day")

# Plain-language reading notes following plugins/dalton_dev_ecosystem/reading_guide.py.
READING_GUIDE: dict[str, dict[str, Any]] = {
    "hiring_trend": {
        "reflects": "招聘岗位数反映公司在公开招聘网站上的招聘意向，与实际入职或编制变化是两回事。同一个岗位常会铺到多个地点，判断需求量级优先看去重后的在招岗位数（active_reqs；去重键 req_key 由公司、标题、部门生成）。",
        "value": "适合看公司自身或行业内招聘需求的边际变化、职能扩张方向，以及是否出现扩招加速或冻结；配合 opened_reqs / closed_reqs 与分类在招数区分趋势与噪音。",
        "limits": [
            "换源或首采重置基准（baseline_reset=1）时，新开与关闭数不可与此前连续比较；跨公司排序仅纳入起止两端均完整成功且窗口内未换源、未重置基准的公司。",
            "incomplete 名单里原因为 incomplete_snapshot 的公司只能取到挂牌总数（start/end_total_postings），没有去重，不与排序里的公司直接比较。",
            "抓取失败、限流或触发假零保护的日期数值为 null，不代表 0；搜索模式或未完整分页的来源没有关闭数，在招数也只覆盖搜到的岗位；只记录总数的来源在招数为 null，看 total_postings。",
            "招聘意向领先实际业绩的幅度未经回测，需与财报、业务进展和渠道证据交叉验证。",
        ],
    },
    "search_postings": {
        "reflects": "岗位标题、部门、地点或正文里出现了这个词。它可能表示公司在用、准备迁移，或在对外销售、实施某个产品，需要看岗位类型和原文判断。",
        "value": "用于按产品或技术关键词反查采用公司、核对岗位描述里的技术栈；group_by='company' 按 req_key 去重，避免同一岗位铺多地导致重复计数。",
        "limits": [
            "必须结合岗位类型（role_bucket：eng 工程、gtm 市场与销售、ops 运营、other 其他）判断是自用还是在卖/交付它：工程岗更像内部采用，GTM 或方案岗可能是销售、合作或帮客户实施。",
            "招聘正文提及不代表已大规模付费上线，可能是试水、迁移并存或加分项；公司简介里的套话（创始人来自哪里、客户是谁）也会命中，先看摘要；已关闭岗位仍可检索到，请留意 active_only 与 is_active。",
            "按整词匹配并忽略大小写（查 Arize 不会命中 summarize）；产品名同时是常用词时（如 Ramp、Go）会混入无关岗位，请看摘要确认，或换成更具体的短语。",
        ],
    },
    "domain_vendor_changes": {
        "reflects": "域名 TXT 验证记录说明有人为该域名在对应厂商处做过归属权验证，是试用、概念验证或采购流程的早期线索。",
        "value": "适合发现新兴厂商（尤其是带随机后缀的验证写法）和窗口内新增验证的公司名单，在财报或公开新闻披露前捕捉技术栈变化。",
        "limits": [
            "验证记录与付费规模、合同金额或最终上线没有对应关系，也不能区分单团队试用还是全公司部署。",
            "首次成功扫描记为基准（is_baseline=1），无法得知真实开始日期，因此默认不计入新增；按 vendor 查询返回的 companies 包含这些存量公司；只有成功扫描会更新记录，失败或截断不会删除已有记录。",
            "接口只提取前缀并归并随机后缀，不设厂商白名单或黑名单；前缀具体对应哪家公司或产品需结合原文样例核实。",
        ],
    },
}


def _parse_ymd(raw: str | None, field_name: str) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text:
        return None, None
    if not _YMD_RE.fullmatch(text):
        return None, f"{field_name} 必须是 YYYY-MM-DD 格式"
    try:
        return date.fromisoformat(text).isoformat(), None
    except ValueError:
        return None, f"{field_name} 不是有效日期：{text}"


def _clamp_int(raw: Any, *, default: int, min_val: int, max_val: int) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, val))


def _load_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return dict(val) if isinstance(val, dict) else {}
    except (TypeError, ValueError):
        return {}


def _load_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return [str(x) for x in val] if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ? AND type IN ('table', 'view') LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _meta_value(conn: sqlite3.Connection, key: str) -> str | None:
    if not _table_exists(conn, "meta"):
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None and row["value"] is not None else None


def _missing(reading_key: str, reason: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "status": "missing_data",
        "reason": reason,
        "reading": READING_GUIDE[reading_key],
    }
    payload.update(extra)
    return payload


def _open_readonly(db_path: Path | str, reading_key: str) -> tuple[sqlite3.Connection | None, dict[str, Any] | None]:
    path = Path(db_path).expanduser()
    if not path.is_file():
        return None, _missing(reading_key, "企业信号数据库尚未生成，请先运行数据采集任务。")
    try:
        conn = db.open_signals_db(path, read_only=True)
        # One read snapshot per call: a collection run may commit between our queries.
        conn.execute("BEGIN")
    except sqlite3.Error as exc:
        return None, _missing(reading_key, f"无法以只读方式打开企业信号数据库（{type(exc).__name__}）。")
    return conn, None


def resolve_company(conn: sqlite3.Connection, query: str) -> dict[str, Any] | None:
    needle = query.strip().lower()
    if not needle:
        return None
    rows = conn.execute(
        """
        SELECT company_key, name, aliases_json, ticker, market, domain,
               source_id, source_type, status, status_note,
               baseline_pending, source_baseline_date, last_full_ok_date, last_ok_date
          FROM companies
        """
    ).fetchall()
    by_key = None
    by_ticker = None
    by_name = None
    by_alias = None
    for row in rows:
        ck = str(row["company_key"] or "").strip().lower()
        tk = str(row["ticker"] or "").strip().lower()
        nm = str(row["name"] or "").strip().lower()
        if ck == needle:
            by_key = dict(row)
            break
        if tk and tk == needle and by_ticker is None:
            by_ticker = dict(row)
        elif nm and nm == needle and by_name is None:
            by_name = dict(row)
        elif by_alias is None:
            aliases = [a.strip().lower() for a in _load_json_list(row["aliases_json"])]
            if needle in aliases:
                by_alias = dict(row)
    return by_key or by_ticker or by_name or by_alias


def _row_metric_value(row: sqlite3.Row | None, *, category: str | None, require_complete: bool) -> int | None:
    if row is None:
        return None
    if row["fetch_status"] != "ok":
        return None
    if require_complete and not row["is_complete"]:
        return None
    if category:
        counts = _load_json_dict(row["category_counts_json"])
        val = counts.get(category)
        return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None
    raw = row["active_reqs"]
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else None


def _excluded(entry: dict[str, Any]) -> dict[str, Any]:
    keys = ["company_key", "name", "ticker", "reason"]
    if entry["reason"] == "incomplete_snapshot":
        keys += ["start_total_postings", "end_total_postings"]
    return {k: entry[k] for k in keys}


def _day_point(row: sqlite3.Row, *, category: str | None) -> dict[str, Any]:
    is_ok = row["fetch_status"] == "ok"
    cat_counts = _load_json_dict(row["category_counts_json"]) if is_ok else None
    cat_active = None
    if is_ok and category and cat_counts is not None:
        raw_cat = cat_counts.get(category)
        cat_active = int(raw_cat) if isinstance(raw_cat, (int, float)) and not isinstance(raw_cat, bool) else None
    point: dict[str, Any] = {
        "date": row["poll_date"],
        "total_postings": row["total_postings"] if is_ok else None,
        "active_reqs": row["active_reqs"] if is_ok else None,
        "opened_reqs": row["opened_reqs"] if is_ok else None,
        "closed_reqs": row["closed_reqs"] if is_ok else None,
        "baseline_reset": bool(row["baseline_reset"]),
        "fetch_status": row["fetch_status"],
        "mode": row["mode"],
        "is_complete": bool(row["is_complete"]),
    }
    if category:
        point["category_active"] = cat_active
    else:
        point["category_counts"] = cat_counts
    return point


def _aggregate_weeks(day_points: list[dict[str, Any]], *, category: str | None) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for pt in day_points:
        d = date.fromisoformat(pt["date"])
        monday = (d - timedelta(days=d.weekday())).isoformat()
        buckets.setdefault(monday, []).append(pt)

    out: list[dict[str, Any]] = []
    for monday in sorted(buckets.keys()):
        pts = sorted(buckets[monday], key=lambda item: item["date"])
        ok_pts = [p for p in pts if p["fetch_status"] == "ok"]
        complete_pts = [p for p in ok_pts if p["is_complete"]]
        latest = (ok_pts or pts)[-1]
        # Openings and closings are both measured against the last complete snapshot, so partial days
        # would double count, and a baseline reset makes the week's flows incomparable.
        reset = any(p["baseline_reset"] for p in pts)
        flows = [] if reset else complete_pts
        opened_vals = [p["opened_reqs"] for p in flows if p["opened_reqs"] is not None]
        closed_vals = [p["closed_reqs"] for p in flows if p["closed_reqs"] is not None]
        entry: dict[str, Any] = {
            "week": monday,
            "week_start": pts[0]["date"],
            "week_end": pts[-1]["date"],
            "snapshot_date": latest["date"],
            "total_postings": latest["total_postings"],
            "active_reqs": latest["active_reqs"],
            "opened_reqs": sum(opened_vals) if opened_vals else None,
            "closed_reqs": sum(closed_vals) if closed_vals else None,
            "baseline_reset": reset,
            "fetch_status": latest["fetch_status"],
            "is_complete": latest["is_complete"],
            "ok_days": len(ok_pts),
            "total_days": len(pts),
            "failed_days": len(pts) - len(ok_pts),
        }
        if category:
            entry["category_active"] = latest["category_active"]
        else:
            entry["category_counts"] = latest["category_counts"]
        out.append(entry)
    return out


def hiring_trend(
    db_path: Path | str,
    *,
    company: str | None = None,
    category: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    granularity: str = "week",
    limit: int = DEFAULT_TREND_LIMIT,
) -> dict[str, Any]:
    """Query hiring time series for one company or cross-company net-change rankings."""
    gran = str(granularity or "week").strip().lower()
    if gran not in GRANULARITIES:
        return {
            "ok": False,
            "status": "invalid_arguments",
            "error_code": "invalid_arguments",
            "error": "granularity 仅支持 'week' 或 'day'。",
        }
    eff_start, err_s = _parse_ymd(start_date, "start_date")
    if err_s:
        return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": err_s}
    eff_end, err_e = _parse_ymd(end_date, "end_date")
    if err_e:
        return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": err_e}
    if eff_start and eff_end and eff_start > eff_end:
        return {
            "ok": False,
            "status": "invalid_arguments",
            "error_code": "invalid_arguments",
            "error": "start_date 不能晚于 end_date。",
        }
    cat = str(category).strip() if category is not None and str(category).strip() else None
    eff_limit = _clamp_int(limit, default=DEFAULT_TREND_LIMIT, min_val=1, max_val=MAX_TREND_LIMIT)
    comp_query = str(company).strip() if company is not None and str(company).strip() else None

    conn, missing = _open_readonly(db_path, "hiring_trend")
    if missing is not None or conn is None:
        return missing or _missing("hiring_trend", "企业信号数据库不可用。")
    try:
        if not _table_exists(conn, "companies") or not _table_exists(conn, "company_daily"):
            return _missing("hiring_trend", "数据库缺少招聘趋势所需的数据表。")
        has_comp = conn.execute("SELECT 1 FROM companies LIMIT 1").fetchone()
        has_daily = conn.execute("SELECT 1 FROM company_daily LIMIT 1").fetchone()
        if has_comp is None or has_daily is None:
            return _missing("hiring_trend", "招聘趋势表暂无采集数据。")

        full_start = _meta_value(conn, "full_collection_start_date")

        if comp_query is not None:
            comp_row = resolve_company(conn, comp_query)
            if comp_row is None:
                return _missing("hiring_trend", f"未在跟踪名单中找到公司：{comp_query}")

            sql = "SELECT * FROM company_daily WHERE company_key = ?"
            params: list[Any] = [comp_row["company_key"]]
            if eff_start:
                sql += " AND poll_date >= ?"
                params.append(eff_start)
            if eff_end:
                sql += " AND poll_date <= ?"
                params.append(eff_end)
            sql += " ORDER BY poll_date ASC"
            rows = conn.execute(sql, params).fetchall()

            latest_row = conn.execute(
                "SELECT poll_date, fetch_status FROM company_daily WHERE company_key = ? ORDER BY poll_date DESC LIMIT 1",
                (comp_row["company_key"],),
            ).fetchone()
            as_of = str(latest_row["poll_date"]) if latest_row is not None else None
            latest_fetch_status = str(latest_row["fetch_status"]) if latest_row is not None else None
            comp_meta = {
                "company_key": comp_row["company_key"],
                "name": comp_row["name"],
                "ticker": comp_row["ticker"],
                "market": comp_row["market"],
                "source_type": comp_row["source_type"],
                "coverage_status": comp_row["status"],
                "status_note": comp_row["status_note"],
                "source_baseline_date": comp_row["source_baseline_date"],
                "last_full_ok_date": comp_row["last_full_ok_date"],
                "latest_fetch_status": latest_fetch_status,
            }
            if not rows:
                return _missing(
                    "hiring_trend",
                    "该公司在所选日期范围内暂无采集记录。",
                    as_of_date=as_of,
                    full_collection_start_date=full_start,
                    company=comp_meta,
                    series=[],
                )

            day_points = [_day_point(r, category=cat) for r in rows]
            series = day_points if gran == "day" else _aggregate_weeks(day_points, category=cat)
            if len(series) > eff_limit:
                series = series[-eff_limit:]
            return {
                "ok": True,
                "status": "ok",
                "as_of_date": as_of,
                "full_collection_start_date": full_start,
                "granularity": gran,
                "category": cat,
                "company": comp_meta,
                "series": series,
                "reading": READING_GUIDE["hiring_trend"],
            }

        # Cross-company net-change ranking mode.
        max_date_row = conn.execute("SELECT MAX(poll_date) AS d FROM company_daily").fetchone()
        max_poll_date = str(max_date_row["d"]) if max_date_row and max_date_row["d"] else None
        if not max_poll_date:
            return _missing("hiring_trend", "招聘趋势表暂无采集数据。")

        win_end = eff_end or max_poll_date
        if eff_start:
            win_start = eff_start
        else:
            cutoff = (date.fromisoformat(win_end) - timedelta(days=7)).isoformat()
            cand_row = conn.execute(
                "SELECT MIN(poll_date) AS d FROM company_daily WHERE poll_date >= ? AND poll_date < ?",
                (cutoff, win_end),
            ).fetchone()
            if cand_row and cand_row["d"]:
                win_start = str(cand_row["d"])
            else:
                earlier_row = conn.execute(
                    "SELECT MAX(poll_date) AS d FROM company_daily WHERE poll_date < ?",
                    (win_end,),
                ).fetchone()
                win_start = str(earlier_row["d"]) if earlier_row and earlier_row["d"] else win_end

        companies = conn.execute(
            """
            SELECT company_key, name, ticker, market, source_type, status, status_note,
                   source_baseline_date, last_full_ok_date
              FROM companies
             ORDER BY company_key
            """
        ).fetchall()
        daily_rows = conn.execute(
            """
            SELECT * FROM company_daily
             WHERE poll_date >= ? AND poll_date <= ?
             ORDER BY company_key, poll_date ASC
            """,
            (win_start, win_end),
        ).fetchall()
        rows_by_company: dict[str, list[sqlite3.Row]] = {}
        for r in daily_rows:
            rows_by_company.setdefault(str(r["company_key"]), []).append(r)

        ranked: list[dict[str, Any]] = []
        reset_or_switched: list[dict[str, Any]] = []
        incomplete: list[dict[str, Any]] = []

        for comp in companies:
            ck = str(comp["company_key"])
            c_rows = rows_by_company.get(ck, [])
            by_date = {str(r["poll_date"]): r for r in c_rows}
            start_row = by_date.get(win_start)
            end_row = by_date.get(win_end)
            source_ids = {str(r["source_id"]) for r in c_rows if r["source_id"]}
            switched = len(source_ids) > 1
            baseline_date = comp["source_baseline_date"]
            baseline_in_window = (
                bool(baseline_date and win_start <= str(baseline_date) <= win_end)
                or any(bool(r["baseline_reset"]) for r in c_rows)
            )

            start_val = _row_metric_value(start_row, category=cat, require_complete=True)
            end_val = _row_metric_value(end_row, category=cat, require_complete=True)
            entry = {
                "company_key": ck,
                "name": comp["name"],
                "ticker": comp["ticker"],
                "market": comp["market"],
                "source_type": comp["source_type"],
                "source_status": comp["status"],
                "source_baseline_date": baseline_date,
                "start_date": win_start,
                "end_date": win_end,
                "start_active": start_val,
                "end_active": end_val,
                "delta": None,
                "start_fetch_status": start_row["fetch_status"] if start_row is not None else None,
                "end_fetch_status": end_row["fetch_status"] if end_row is not None else None,
                "start_total_postings": start_row["total_postings"] if start_row is not None else None,
                "end_total_postings": end_row["total_postings"] if end_row is not None else None,
            }

            if switched or baseline_in_window:
                entry["reason"] = "source_switched" if switched else "baseline_reset"
                reset_or_switched.append(entry)
                continue
            if win_start == win_end:
                entry["reason"] = "insufficient_history"
                incomplete.append(entry)
                continue
            if start_val is not None and end_val is not None:
                entry["delta"] = end_val - start_val
                ranked.append(entry)
                continue

            if start_row is None or end_row is None:
                entry["reason"] = "missing_window_endpoint"
            elif start_row["fetch_status"] != "ok" or end_row["fetch_status"] != "ok":
                entry["reason"] = "fetch_not_ok"
            elif not start_row["is_complete"] or not end_row["is_complete"]:
                entry["reason"] = "incomplete_snapshot"
            else:
                entry["reason"] = "missing_metric"
            incomplete.append(entry)

        ranked.sort(key=lambda item: (-item["delta"], -item["end_active"], item["company_key"]))
        return {
            "ok": True,
            "status": "ok",
            "as_of_date": max_poll_date,
            "full_collection_start_date": full_start,
            "window": {"start_date": win_start, "end_date": win_end},
            "category": cat,
            "total_ranked": len(ranked),
            "ranked": ranked[:eff_limit],
            "reset_or_switched_count": len(reset_or_switched),
            "reset_or_switched": [_excluded(e) for e in reset_or_switched[:eff_limit]],
            "incomplete_count": len(incomplete),
            "incomplete": [_excluded(e) for e in incomplete[:eff_limit]],
            "reading": READING_GUIDE["hiring_trend"],
        }
    finally:
        conn.close()


def _query_pattern(raw_query: str) -> tuple[re.Pattern[str], str]:
    """Whole-word, case-insensitive pattern plus its longest word as a cheap prefilter."""
    words = [w for w in re.split(r"[\s\-]+", raw_query) if w] or [raw_query]
    body = r"[\s\-]+".join(re.escape(w) for w in words)
    return (
        re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.IGNORECASE),
        max(words, key=len).lower(),
    )


def _extract_snippet(body_text: str, pattern: re.Pattern[str] | None, *, max_chars: int = SNIPPET_MAX_CHARS) -> str:
    cleaned = " ".join((body_text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    hit = pattern.search(cleaned) if pattern is not None else None
    inner = max_chars - 2
    start = max(0, min(hit.start() - inner // 2, len(cleaned) - inner)) if hit else 0
    end = start + inner
    return f"{'…' if start else ''}{cleaned[start:end]}{'…' if end < len(cleaned) else ''}"


def _load_body(conn: sqlite3.Connection, body_sha: str | None) -> str:
    if not body_sha:
        return ""
    row = conn.execute("SELECT body_zlib FROM job_descriptions WHERE body_sha256 = ?", (body_sha,)).fetchone()
    return db.decompress_body(row["body_zlib"]) if row is not None else ""


def _filter_by_query(
    conn: sqlite3.Connection, rows: list[sqlite3.Row], pattern: re.Pattern[str], needle: str
) -> list[sqlite3.Row]:
    """Keep rows whose title, department, location or body matches; title hits come first."""

    def hit(text: str | None) -> bool:
        return bool(text) and needle in text.lower() and pattern.search(text) is not None

    wanted = {r["body_sha256"] for r in rows if r["body_sha256"]}
    # A full scan of the compressed bodies takes under a second, so no separate text index is kept.
    body_hits = {
        r["body_sha256"]
        for r in conn.execute("SELECT body_sha256, body_zlib FROM job_descriptions")
        if r["body_sha256"] in wanted and hit(db.decompress_body(r["body_zlib"]))
    }
    in_title: list[sqlite3.Row] = []
    elsewhere: list[sqlite3.Row] = []
    for r in rows:
        if hit(r["title"]):
            in_title.append(r)
        elif r["body_sha256"] in body_hits or hit(r["department"]) or hit(r["location"]):
            elsewhere.append(r)
    return in_title + elsewhere


def search_postings(
    db_path: Path | str,
    *,
    query: str | None = None,
    company: str | None = None,
    category: str | None = None,
    role_bucket: str | None = None,
    active_only: bool = True,
    since_date: str | None = None,
    group_by: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> dict[str, Any]:
    """Search collected job postings by whole-word text match, with optional company rollup."""
    raw_q = str(query).strip() if query is not None and str(query).strip() else None
    bucket = str(role_bucket).strip().lower() if role_bucket is not None and str(role_bucket).strip() else None
    if bucket is not None and bucket not in ROLE_BUCKETS:
        return {
            "ok": False,
            "status": "invalid_arguments",
            "error_code": "invalid_arguments",
            "error": f"role_bucket 仅支持 {sorted(ROLE_BUCKETS)}。",
        }

    grp = str(group_by).strip().lower() if group_by is not None and str(group_by).strip() else None
    if grp is not None and grp != "company":
        return {
            "ok": False,
            "status": "invalid_arguments",
            "error_code": "invalid_arguments",
            "error": "group_by 仅支持空值或 'company'。",
        }

    eff_since, err_s = _parse_ymd(since_date, "since_date")
    if err_s:
        return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": err_s}

    cat = str(category).strip() if category is not None and str(category).strip() else None
    comp_query = str(company).strip() if company is not None and str(company).strip() else None
    eff_limit = _clamp_int(limit, default=DEFAULT_SEARCH_LIMIT, min_val=1, max_val=MAX_SEARCH_LIMIT)

    conn, missing = _open_readonly(db_path, "search_postings")
    if missing is not None or conn is None:
        return missing or _missing("search_postings", "企业信号数据库不可用。")
    try:
        if not _table_exists(conn, "postings") or not _table_exists(conn, "companies"):
            return _missing("search_postings", "数据库缺少岗位表。")
        if conn.execute("SELECT 1 FROM postings LIMIT 1").fetchone() is None:
            return _missing("search_postings", "岗位表暂无采集数据。")

        as_of_row = conn.execute("SELECT MAX(last_seen_date) AS d FROM postings").fetchone()
        as_of = str(as_of_row["d"]) if as_of_row and as_of_row["d"] else None

        target_company_key: str | None = None
        if comp_query is not None:
            comp_row = resolve_company(conn, comp_query)
            if comp_row is None:
                return _missing("search_postings", f"未在跟踪名单中找到公司：{comp_query}", as_of_date=as_of)
            target_company_key = str(comp_row["company_key"])

        where: list[str] = []
        params: list[Any] = []
        if target_company_key is not None:
            where.append("p.company_key = ?")
            params.append(target_company_key)
        if bucket is not None:
            where.append("p.role_bucket = ?")
            params.append(bucket)
        if active_only:
            where.append("p.ended_reason IS NULL")
        if eff_since is not None:
            where.append("p.last_seen_date >= ?")
            params.append(eff_since)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        sql = (
            "SELECT p.posting_id, p.company_key, c.name AS company_name, c.ticker, "
            "p.req_key, p.title, p.department, p.location, p.url, p.role_bucket, "
            "p.categories_json, p.first_seen_date, p.last_seen_date, p.ended_reason, "
            "p.body_sha256 "
            "FROM postings p JOIN companies c ON c.company_key = p.company_key "
            f"{where_sql} ORDER BY p.last_seen_date DESC, p.posting_id DESC"
        )
        rows = conn.execute(sql, params).fetchall()

        matched = [r for r in rows if cat is None or cat in _load_json_list(r["categories_json"])]
        pattern: re.Pattern[str] | None = None
        if raw_q is not None:
            pattern, needle = _query_pattern(raw_q)
            matched = _filter_by_query(conn, matched, pattern, needle)

        if grp == "company":
            groups: dict[str, dict[str, Any]] = {}
            for r in matched:
                ck = str(r["company_key"])
                g = groups.get(ck)
                if g is None:
                    g = {
                        "company_key": ck,
                        "company_name": r["company_name"],
                        "ticker": r["ticker"],
                        "req_keys": set(),
                        "posting_count": 0,
                        "first_seen_date": r["first_seen_date"],
                        "last_seen_date": r["last_seen_date"],
                        "sample_row": r,
                    }
                    groups[ck] = g
                g["req_keys"].add(r["req_key"])
                g["posting_count"] += 1
                if r["first_seen_date"] < g["first_seen_date"]:
                    g["first_seen_date"] = r["first_seen_date"]
                if r["last_seen_date"] > g["last_seen_date"]:
                    g["last_seen_date"] = r["last_seen_date"]
                cur_sample = g["sample_row"]
                if (
                    cur_sample["ended_reason"] is not None
                    and r["ended_reason"] is None
                ) or (
                    (cur_sample["ended_reason"] is None) == (r["ended_reason"] is None)
                    and r["last_seen_date"] > cur_sample["last_seen_date"]
                ):
                    g["sample_row"] = r

            ordered = sorted(
                groups.values(),
                key=lambda g: (-len(g["req_keys"]), -int(g["last_seen_date"].replace("-", "")), g["company_key"]),
            )
            companies_out: list[dict[str, Any]] = []
            for g in ordered[:eff_limit]:
                sr = g["sample_row"]
                snippet = _extract_snippet(_load_body(conn, sr["body_sha256"]), pattern)
                companies_out.append(
                    {
                        "company_key": g["company_key"],
                        "company_name": g["company_name"],
                        "ticker": g["ticker"],
                        "req_count": len(g["req_keys"]),
                        "posting_count": g["posting_count"],
                        "first_seen_date": g["first_seen_date"],
                        "last_seen_date": g["last_seen_date"],
                        "sample": {
                            "title": sr["title"],
                            "department": sr["department"],
                            "location": sr["location"],
                            "url": sr["url"],
                            "role_bucket": sr["role_bucket"],
                            "is_active": sr["ended_reason"] is None,
                            "snippet": snippet,
                        },
                    }
                )
            return {
                "ok": True,
                "status": "ok",
                "as_of_date": as_of,
                "query": raw_q,
                "group_by": "company",
                "active_only": bool(active_only),
                "total_matches": len(matched),
                "total_companies": len(groups),
                "companies": companies_out,
                "reading": READING_GUIDE["search_postings"],
            }

        items: list[dict[str, Any]] = []
        for r in matched[:eff_limit]:
            items.append(
                {
                    "posting_id": r["posting_id"],
                    "company_key": r["company_key"],
                    "company_name": r["company_name"],
                    "ticker": r["ticker"],
                    "req_key": r["req_key"],
                    "title": r["title"],
                    "department": r["department"],
                    "location": r["location"],
                    "url": r["url"],
                    "role_bucket": r["role_bucket"],
                    "categories": _load_json_list(r["categories_json"]),
                    "first_seen_date": r["first_seen_date"],
                    "last_seen_date": r["last_seen_date"],
                    "is_active": r["ended_reason"] is None,
                    "ended_reason": r["ended_reason"],
                    "snippet": _extract_snippet(_load_body(conn, r["body_sha256"]), pattern),
                }
            )
        return {
            "ok": True,
            "status": "ok",
            "as_of_date": as_of,
            "query": raw_q,
            "group_by": None,
            "active_only": bool(active_only),
            "total_matches": len(matched),
            "items": items,
            "reading": READING_GUIDE["search_postings"],
        }
    finally:
        conn.close()


_QUOTED_CHUNK_RE = re.compile(r'"([^"]*)"')
_TOKEN_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
_EMAIL_AUTH_RE = re.compile(
    r"^(?:include:|ip[46]:|https?:|v=(?:spf|dkim|dmarc|bimi|sts|tlsrpt)|spf2\.0/|k=[a-z0-9-]+;\s*p=)",
    re.I,
)
_VERIFY_SUFFIX_WITH_RANDOM_RE = re.compile(
    r"^([a-z0-9][a-z0-9._-]*?)[-_]"
    r"(?:sending[-_]domain[-_]verif(?:y|ication)|domain[-_]verif(?:y|ication)|site[-_]verif(?:y|ication)|"
    r"site[-_]validation|domain[-_]validation|domain[-_]ownership|developer[-_]verification|"
    r"idp[-_]site[-_]verification|verif(?:y|ication)|validation|ownership)"
    r"[-_]([a-z0-9]{6})$",
    re.I,
)
_VERIFY_SUFFIX_RE = re.compile(
    r"^([a-z0-9][a-z0-9._-]*?)[-_]"
    r"(?:sending[-_]domain[-_]verif(?:y|ication)|domain[-_]verif(?:y|ication)|site[-_]verif(?:y|ication)|"
    r"site[-_]validation|domain[-_]validation|domain[-_]ownership|developer[-_]verification|"
    r"idp[-_]site[-_]verification|verif(?:y|ication)|validation|ownership)$",
    re.I,
)
_TRAILING_RANDOM_TOKEN_RE = re.compile(r"^([a-z0-9][a-z0-9._-]*)-([a-z0-9]{6})$", re.I)


def _unquote_txt(raw_value: str) -> str:
    text = (raw_value or "").strip()
    if not text:
        return ""
    if '"' in text:
        chunks = _QUOTED_CHUNK_RE.findall(text)
        if chunks:
            return "".join(chunks).strip()
    return text.strip('"').strip()


def extract_vendor_prefix(raw_txt: str) -> tuple[str, bool] | None:
    """Extract ``(vendor_prefix, random_suffix)`` from a raw DNS TXT record without allow/block lists.

    Excludes SPF/DKIM/DMARC/BIMI/MTA-STS/TLS-RPT and plain prose sentences.
    """
    text = _unquote_txt(raw_txt)
    if not text:
        return None
    if _EMAIL_AUTH_RE.match(text):
        return None

    # Split at whichever separator comes first: values may hold the other one (base64 "=", URLs).
    sep = re.search(r"[=:]", text)
    has_sep = sep is not None
    key_part = text[: sep.start()].strip() if sep is not None else text

    key = key_part.lstrip("_").lower()
    if not key or not _TOKEN_KEY_RE.fullmatch(key):
        return None

    if m_rand := _VERIFY_SUFFIX_WITH_RANDOM_RE.match(key):
        prefix = m_rand.group(1).strip("-_.")
        if prefix:
            return prefix, True

    if m_ver := _VERIFY_SUFFIX_RE.match(key):
        prefix = m_ver.group(1).strip("-_.")
        if prefix:
            return prefix, False

    if not has_sep:
        return None

    # Generic key=value / key:value verification records (no whitelist).
    if m_tail := _TRAILING_RANDOM_TOKEN_RE.match(key):
        base, suffix = m_tail.group(1).strip("-_."), m_tail.group(2)
        if base and any(ch.isdigit() for ch in suffix):
            return base, True
    if key.startswith(("v", "p", "k", "t")) and len(key) == 1:
        return None
    cleaned = key.strip("-_.")
    return (cleaned, False) if cleaned else None


def domain_vendor_changes(
    db_path: Path | str,
    *,
    window_days: int = DEFAULT_VENDOR_WINDOW_DAYS,
    min_companies: int = 1,
    pool: str | None = None,
    company: str | None = None,
    vendor: str | None = None,
    include_existing: bool = False,
    limit: int = DEFAULT_VENDOR_LIMIT,
) -> dict[str, Any]:
    """Summarize vendor prefixes in domain TXT records over the trailing window.

    ``vendor`` keeps prefixes starting with it and also lists every company currently carrying them.
    """
    eff_window = _clamp_int(window_days, default=DEFAULT_VENDOR_WINDOW_DAYS, min_val=1, max_val=MAX_VENDOR_WINDOW_DAYS)
    eff_min = _clamp_int(min_companies, default=1, min_val=1, max_val=500)
    eff_limit = _clamp_int(limit, default=DEFAULT_VENDOR_LIMIT, min_val=1, max_val=MAX_VENDOR_LIMIT)
    pool_filter = str(pool).strip() if pool is not None and str(pool).strip() else None
    comp_filter = str(company).strip().lower() if company is not None and str(company).strip() else None

    vendor_filter = str(vendor).strip().lower() if vendor is not None and str(vendor).strip() else None

    conn, missing = _open_readonly(db_path, "domain_vendor_changes")
    if missing is not None or conn is None:
        return missing or _missing("domain_vendor_changes", "企业信号数据库不可用。")
    try:
        for tbl in ("domain_pool", "domain_scans", "domain_txt"):
            if not _table_exists(conn, tbl):
                return _missing("domain_vendor_changes", f"数据库缺少域名扫描表：{tbl}")

        # Every active domain counts towards a company's vendor history; pool/company only narrow the output.
        domain_meta: dict[str, dict[str, Any]] = {}
        matched_entities: set[str] = set()
        in_pool: set[str] = set()
        pool_rows = conn.execute(
            "SELECT domain, pool, name, ticker FROM domain_pool WHERE removed_date IS NULL"
        ).fetchall()
        # The same company may carry a ticker in one pool and none in another.
        ticker_by_name = {
            str(r["name"]).strip().lower(): str(r["ticker"]).strip()
            for r in pool_rows
            if str(r["name"] or "").strip() and str(r["ticker"] or "").strip()
        }
        for r in pool_rows:
            dom = str(r["domain"]).strip().lower()
            name = str(r["name"] or "").strip()
            ticker = str(r["ticker"] or "").strip() or ticker_by_name.get(name.lower())
            entity_key = ticker.upper() if ticker else (name.lower() or dom)
            if pool_filter is None or r["pool"] == pool_filter:
                in_pool.add(dom)
            if comp_filter is None or comp_filter in (dom, (ticker or "").lower(), name.lower()):
                matched_entities.add(entity_key)
            existing = domain_meta.get(dom)
            if existing is None or (existing["ticker"] is None and ticker is not None):
                domain_meta[dom] = {
                    "domain": dom,
                    "entity_key": entity_key,
                    "name": name or dom,
                    "ticker": ticker,
                }
        if not domain_meta:
            return _missing("domain_vendor_changes", "域名池为空。")

        shown = {d for d in in_pool if domain_meta[d]["entity_key"] in matched_entities}
        if not shown:
            return _missing("domain_vendor_changes", "域名池里没有符合 pool / company 条件的域名。")

        target_domains = sorted(shown)
        placeholders = ",".join("?" for _ in target_domains)

        scan_stats = conn.execute(
            f"""
            SELECT
                MIN(CASE WHEN status = 'ok' AND is_baseline = 1 THEN scan_date END) AS baseline_date,
                MAX(scan_date) AS latest_scan_date
              FROM domain_scans
             WHERE domain IN ({placeholders})
            """,
            target_domains,
        ).fetchone()
        baseline_date = str(scan_stats["baseline_date"]) if scan_stats and scan_stats["baseline_date"] else None
        latest_scan_date = str(scan_stats["latest_scan_date"]) if scan_stats and scan_stats["latest_scan_date"] else None
        if not latest_scan_date:
            return _missing("domain_vendor_changes", "域名扫描表暂无扫描记录。")

        status_rows = conn.execute(
            f"""
            SELECT status, COUNT(DISTINCT domain) AS cnt
              FROM domain_scans
             WHERE scan_date = ? AND domain IN ({placeholders})
             GROUP BY status
            """,
            [latest_scan_date, *target_domains],
        ).fetchall()
        status_counts = {str(r["status"]): int(r["cnt"]) for r in status_rows}
        ok_domains = status_counts.get("ok", 0)
        failed_domains = status_counts.get("failed", 0)
        nxdomain_domains = status_counts.get("nxdomain", 0)

        window_start = (date.fromisoformat(latest_scan_date) - timedelta(days=eff_window)).isoformat()

        txt_rows = conn.execute(
            """
            SELECT domain, value, first_seen_date, removed_date, is_baseline
              FROM domain_txt
             ORDER BY first_seen_date ASC, domain ASC
            """
        ).fetchall()

        # (prefix, company) pairs already present before the window, on any domain and including values
        # since replaced: token rotation or a second domain is not a new vendor.
        prior: set[tuple[str, str]] = set()
        vendors: dict[str, dict[str, Any]] = {}
        for r in txt_rows:
            dom = str(r["domain"]).strip().lower()
            meta = domain_meta.get(dom)
            if meta is None:
                continue
            extracted = extract_vendor_prefix(str(r["value"] or ""))
            if extracted is None:
                continue
            prefix, is_rand = extracted
            if vendor_filter is not None and not prefix.startswith(vendor_filter):
                continue
            ek = meta["entity_key"]
            first_seen = str(r["first_seen_date"])
            is_prior = bool(r["is_baseline"]) or first_seen < window_start
            if is_prior:
                prior.add((prefix, ek))
            if dom not in shown or r["removed_date"] is not None:
                continue

            v = vendors.get(prefix)
            if v is None:
                v = {
                    "prefix": prefix,
                    "random_suffix": False,
                    "all_companies": {},
                    "candidate_new": {},
                    "first_seen_date": first_seen,
                    "sample": str(r["value"] or "")[:SNIPPET_MAX_CHARS],
                    "has_new_sample": False,
                }
                vendors[prefix] = v
            if is_rand:
                v["random_suffix"] = True
            if first_seen < v["first_seen_date"]:
                v["first_seen_date"] = first_seen
            v["all_companies"].setdefault(
                ek,
                {
                    "company_key": ek,
                    "name": meta["name"],
                    "ticker": meta["ticker"],
                    "domain": dom,
                },
            )
            if not is_prior:
                prev_new = v["candidate_new"].get(ek)
                if prev_new is None or first_seen < prev_new["first_seen_date"]:
                    v["candidate_new"][ek] = {
                        "company_key": ek,
                        "name": meta["name"],
                        "ticker": meta["ticker"],
                        "domain": dom,
                        "first_seen_date": first_seen,
                    }
                if not v["has_new_sample"]:
                    v["sample"] = str(r["value"] or "")[:SNIPPET_MAX_CHARS]
                    v["has_new_sample"] = True

        out_vendors: list[dict[str, Any]] = []
        for v in vendors.values():
            new_map = {
                ek: info
                for ek, info in v["candidate_new"].items()
                if (v["prefix"], ek) not in prior
            }
            new_count = len(new_map)
            total_count = len(v["all_companies"])
            if include_existing or vendor_filter is not None:
                if total_count < eff_min:
                    continue
            else:
                if new_count == 0 or new_count < eff_min:
                    continue
            new_list = sorted(
                new_map.values(),
                key=lambda item: (item["first_seen_date"], item["company_key"]),
            )
            out_vendors.append(
                {
                    "prefix": v["prefix"],
                    "random_suffix": v["random_suffix"],
                    "new_company_count": new_count,
                    "total_company_count": total_count,
                    "first_seen_date": v["first_seen_date"],
                    "new_companies": new_list[:MAX_COMPANIES_PER_VENDOR],
                    "sample": v["sample"],
                }
            )
            if vendor_filter is not None:
                out_vendors[-1]["companies"] = sorted(
                    v["all_companies"].values(), key=lambda item: item["company_key"]
                )[:MAX_COMPANIES_PER_VENDOR]

        if include_existing:
            out_vendors.sort(
                key=lambda item: (
                    -item["total_company_count"],
                    -item["new_company_count"],
                    item["prefix"],
                )
            )
        else:
            out_vendors.sort(
                key=lambda item: (
                    -item["new_company_count"],
                    -int(item["first_seen_date"].replace("-", "")),
                    -item["total_company_count"],
                    item["prefix"],
                )
            )

        return {
            "ok": True,
            "status": "ok",
            "baseline_date": baseline_date,
            "latest_scan_date": latest_scan_date,
            "window_days": eff_window,
            "window_start": window_start,
            "pool": pool_filter,
            "company": str(company).strip() if company is not None and str(company).strip() else None,
            "vendor": vendor_filter,
            "include_existing": bool(include_existing),
            "ok_domains": ok_domains,
            "failed_domains": failed_domains,
            "nxdomain_domains": nxdomain_domains,
            "total_prefixes": len(out_vendors),
            "vendors": out_vendors[:eff_limit],
            "reading": READING_GUIDE["domain_vendor_changes"],
        }
    finally:
        conn.close()
