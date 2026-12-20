"""Dalton data source health check service and startup runner.

Probes each connected data source with a minimal real call:
- Plugin-declared data map sources (`research_host` connectors and built-in stdio MCP servers)
- `web_search` (1 minimal search)
- `x_search` (1 minimal search)
- Market data (`get_quote` snapshot for 1 stock, verifying `quotes` is non-empty and has `price`)
- SEC filings (`dalton_sec.list_filings` minimal call for 1 company)
- `conversation_search` (1 count/date-range query on `dalton_conversation_cards`)

Guarantees:
- Per-item timeout clamped to <= 60s (`MAX_ITEM_TIMEOUT_S = 60.0`)
- Bounded concurrency via `asyncio.Semaphore`
- Fault isolation: a failure on any item never affects other items
- Secret redaction: never logs, prints, or stores tokens/API keys
- Dedicated advisory lock connection (`open_session_connection`) so pool connections are never
  held during external network probes
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo
import json
import logging
import os
import re
import time
from typing import Any
import uuid

import httpx

from src.dalton.data_map.builder import (
    refresh_daily_data_map,
    today_cache_date,
)
from src.dalton.database import data_map as db_data_map
from src.dalton.timeparse import parse_iso_utc
from src.server.database import pool as db_pool

logger = logging.getLogger(__name__)

MAX_ITEM_TIMEOUT_S: float = 60.0
DEFAULT_ITEM_TIMEOUT_S: float = 45.0
DEFAULT_MAX_CONCURRENCY: int = 4
HEALTH_CHECK_LOOP_INTERVAL_S: float = 3600.0
HEALTH_ADVISORY_LOCK_KEY = db_data_map.HEALTH_ADVISORY_LOCK_KEY

_DATE_PREFIX_RE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")

# Data-intrinsic date keys only (never `fetched_at`, `retrieved_at`, or envelope `as_of`).
_DATA_DATE_KEYS: tuple[str, ...] = (
    "date",
    "created_at",
    "filing_date",
    "report_date",
    "observation_date",
    "published_at",
    "publish_time",
    "max_date",
    "latest_date",
    "period_end",
    "trade_date",
    "datetime",
    "timestamp",
)
_EXTRA_PLUGIN_DATA_DATE_KEYS: tuple[str, ...] = ("publish_date",)
_INVALID_PROBE_STATUSES: tuple[str, ...] = (
    "source_missing",
    "invalid_source",
    "unavailable",
    "no_data",
)
_RECORD_SEQUENCE_KEYS: tuple[str, ...] = ("items", "posts", "reviews", "results", "rows")

PROBE_WINDOW_DAYS_EXPANDED = 365

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(
        r"(?i)\b(api[-_]?key|x-api-key|token|secret|password|authorization)\s*[:=]\s*['\"]?[^\s'\",;}{]{4,}"
    ),
    re.compile(
        r"\b(sk-[A-Za-z0-9_-]{10,}|xai-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{15,}|ghp_[0-9A-Za-z]{15,})\b"
    ),
    re.compile(r"(?i)(postgres(?:ql)?://[^:\s/@]+:)[^@\s]+(@)"),
    re.compile(r"(/mcp/)[A-Za-z0-9._~-]{8,}"),
)


def clamp_timeout_s(timeout_s: float) -> float:
    """Clamp per-item probe timeout to `(0.05, MAX_ITEM_TIMEOUT_S]` (<= 60s)."""
    return min(MAX_ITEM_TIMEOUT_S, max(0.05, float(timeout_s)))


def sanitize_health_text(value: Any, *, max_len: int = 120) -> str:
    """Redact credentials/tokens from error messages or metadata before logging or persistence."""
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    return text[:max_len]


def extract_latest_date(
    payload: Any,
    *,
    extra_keys: Sequence[str] = (),
) -> str | None:
    """Extract the most recent data-intrinsic `YYYY-MM-DD` date from a response payload, or None."""
    candidates: list[str] = []
    date_keys = (*_DATA_DATE_KEYS, *extra_keys) if extra_keys else _DATA_DATE_KEYS

    def _visit(obj: Any, depth: int = 0) -> None:
        if depth > 6 or obj is None:
            return
        if isinstance(obj, Mapping):
            for key in date_keys:
                val = obj.get(key)
                if isinstance(val, str):
                    m = _DATE_PREFIX_RE.search(val)
                    if m:
                        candidates.append(m.group(1))
            for k in (
                "_declared_sources",
                "_sources",
                "results",
                "reviews",
                "posts",
                "items",
                "rows",
                "data",
                "quotes",
                "transcripts",
                "structuredContent",
                "content",
            ):
                if k in obj:
                    _visit(obj[k], depth + 1)
        elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray)):
            for item in list(obj)[:15]:
                _visit(item, depth + 1)

    _visit(payload, 0)
    if not candidates:
        return None
    valid = [d for d in candidates if "2000-01-01" <= d <= "2099-12-31"]
    return max(valid) if valid else None


def _unwrap_mcp_proxy_payload(inner: Mapping[str, Any]) -> dict[str, Any]:
    """Unwrap an MCP proxy response (`structuredContent` or `content[0].text`)."""
    sc = inner.get("structuredContent")
    if isinstance(sc, Mapping):
        return dict(sc)
    content = inner.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, Mapping) and isinstance(first.get("text"), str):
            try:
                parsed = json.loads(first["text"])
                if isinstance(parsed, Mapping):
                    return dict(parsed)
            except Exception:
                pass
    return dict(inner)


def _validate_bridge_payload(
    parsed_payload: Mapping[str, Any],
    *,
    result_obj: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate outer and inner proxy fields (`isError`, `ok: false`, `error`) of a bridge payload."""
    inner = (
        parsed_payload.get("data")
        if isinstance(parsed_payload.get("data"), Mapping)
        else parsed_payload
    )
    unwrapped = (
        _unwrap_mcp_proxy_payload(inner)
        if isinstance(inner, Mapping)
        else dict(parsed_payload)
    )
    is_err = (
        bool(isinstance(result_obj, Mapping) and result_obj.get("isError"))
        or parsed_payload.get("ok") is False
        or bool(parsed_payload.get("isError"))
        or bool(parsed_payload.get("error"))
        or (
            isinstance(inner, Mapping)
            and (
                bool(inner.get("isError"))
                or inner.get("ok") is False
                or bool(inner.get("error"))
            )
        )
        or (
            isinstance(unwrapped, Mapping)
            and (
                bool(unwrapped.get("isError"))
                or unwrapped.get("ok") is False
                or bool(unwrapped.get("error"))
            )
        )
    )
    if is_err:
        err_text = str(
            parsed_payload.get("error")
            or parsed_payload.get("reason")
            or (inner.get("error") if isinstance(inner, Mapping) else "")
            or (inner.get("reason") if isinstance(inner, Mapping) else "")
            or (unwrapped.get("error") if isinstance(unwrapped, Mapping) else "")
            or (unwrapped.get("reason") if isinstance(unwrapped, Mapping) else "")
            or ""
        ).strip()
        if not err_text and isinstance(inner, Mapping) and isinstance(inner.get("content"), list):
            c_blocks = inner["content"]
            if c_blocks and isinstance(c_blocks[0], Mapping):
                err_text = str(c_blocks[0].get("text") or "").strip()
        err_reason = sanitize_health_text(
            err_text
            or parsed_payload.get("status")
            or (inner.get("status") if isinstance(inner, Mapping) else "")
            or "ToolError"
        )
        raise RuntimeError(err_reason or "ToolError")
    return dict(parsed_payload)


def _probe_today() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def _payload_has_records(res: Mapping[str, Any]) -> bool:
    """Return True when a probe response contains real records outside synthetic `_sources` envelopes."""
    raw_data = res.get("data")
    if isinstance(raw_data, Sequence) and not isinstance(raw_data, (str, bytes, bytearray)):
        return len(raw_data) > 0
    if isinstance(raw_data, Mapping):
        for key in _RECORD_SEQUENCE_KEYS:
            seq = raw_data.get(key)
            if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)) and len(seq) > 0:
                return True
        count = raw_data.get("count")
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            return True
        return False
    for key in _RECORD_SEQUENCE_KEYS:
        seq = res.get(key)
        if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)) and len(seq) > 0:
            return True
    return False


def _build_probe_window_args(days: int) -> dict[str, str]:
    today = _probe_today()
    span = max(1, int(days))
    return {
        "start": (today - timedelta(days=span)).isoformat(),
        "end": today.isoformat(),
    }


def resolve_route_probe_target(route_id: str) -> str:
    """Return the declared probe backend for `route_id` from `PluginIndex`."""
    from src.dalton.plugin_loader import load_plugin_index

    pair = load_plugin_index().get_data_map_entry(route_id)
    if pair is not None and pair[1].probe is not None and pair[1].probe.target:
        return pair[1].probe.target
    return "research_host"


async def default_call_research_host_connector(
    route_id: str,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    timeout_s: float = DEFAULT_ITEM_TIMEOUT_S,
) -> dict[str, Any]:
    """Invoke a Batch 3 research-host connector at `/mcp/<route_id>` with `DALTON_RESEARCH_HOST_TOKEN`."""
    from src.dalton.settings import get_dalton_research_host_base_url, get_dalton_research_host_token

    base_url = get_dalton_research_host_base_url()
    if not base_url:
        raise RuntimeError("DALTON_RESEARCH_HOST_URL is not configured")
    token = get_dalton_research_host_token()
    url = f"{base_url.rstrip('/')}/mcp/{route_id}"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        from src.dalton.sandbox_caller_identity import sign_caller_token

        caller_tok = sign_caller_token({"user": "system:data-map-probe", "tier": "internal"})
        if caller_tok:
            headers["X-Dalton-Caller-Scope"] = "per-request"
            headers["X-Dalton-Caller-Token"] = caller_tok
    except Exception:
        pass
    rpc_list_body = {
        "jsonrpc": "2.0",
        "id": 0,
        "method": "tools/list",
        "params": {},
    }
    rpc_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": dict(arguments)},
    }
    async with httpx.AsyncClient(timeout=clamp_timeout_s(timeout_s), trust_env=False) as client:
        list_resp = await client.post(url, json=rpc_list_body, headers=headers)
        list_resp.raise_for_status()
        list_body = list_resp.json()
        if isinstance(list_body, Mapping) and list_body.get("error"):
            raise RuntimeError(sanitize_health_text(list_body.get("error")))
        list_result = list_body.get("result") if isinstance(list_body, Mapping) else None
        listed_tools = list_result.get("tools") if isinstance(list_result, Mapping) else None
        if not isinstance(listed_tools, list):
            raise RuntimeError(
                f"Research-host connector {route_id} tools/list response missing 'tools' list"
            )
        tool_names = {str(t.get("name") or "") for t in listed_tools if isinstance(t, Mapping)}
        if tool_name not in tool_names:
            raise RuntimeError(f"Tool '{tool_name}' not advertised by research-host connector {route_id}")
        resp = await client.post(url, json=rpc_body, headers=headers)
    resp.raise_for_status()
    body = resp.json()
    if isinstance(body, Mapping) and body.get("error"):
        raise RuntimeError(sanitize_health_text(body.get("error")))
    result_obj = body.get("result") if isinstance(body, Mapping) else {}
    if isinstance(result_obj, Mapping):
        sc = result_obj.get("structuredContent")
        if isinstance(sc, Mapping):
            return _validate_bridge_payload(sc, result_obj=result_obj)
        content = result_obj.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, Mapping) and isinstance(first.get("text"), str):
                parsed = json.loads(first["text"])
                if isinstance(parsed, Mapping):
                    return _validate_bridge_payload(parsed, result_obj=result_obj)
    raise RuntimeError(f"Unrecognized response from research-host connector {route_id}")


async def default_web_search_probe(*, timeout_s: float = DEFAULT_ITEM_TIMEOUT_S) -> dict[str, Any]:
    """Minimal real probe for `web_search` using the deployment's active search routing."""
    from src.config.tool_settings import get_search_depth
    from src.dalton.web_search.formatting import OpenClawSearchEmptyResultError
    from src.dalton.web_search_spec import (
        resolve_deployment_search_routing,
        resolve_web_search_provider_for_agent,
    )
    from src.tools.web.manifest import CAPABILITY_SEARCH, get_capability
    from src.tools.web.search import _adapter, _level_for
    from src.tools.web.types import SearchRequest

    routing = resolve_deployment_search_routing()
    search_api = (
        routing["primary_provider"]
        or resolve_web_search_provider_for_agent(routing["configured_search_api"])
        or ""
    ).strip().lower()
    cap = get_capability(search_api, CAPABILITY_SEARCH) if search_api else None
    adapter = _adapter(search_api) if cap is not None else None
    if cap is None or adapter is None:
        raise ValueError(
            f"Unsupported search_api for Dalton web_search probe: {search_api or '<unset>'}"
        )

    level = _level_for(cap, get_search_depth())
    topic = "news" if "topic" in adapter.supports else "general"
    req = SearchRequest(query="NVDA stock", max_results=5, topic=topic)
    response = await asyncio.wait_for(
        adapter.search(req, dict(level.native_params)),
        timeout=clamp_timeout_s(timeout_s),
    )
    rows = [r.as_dict() for r in response.results]
    if not rows and not response.extras:
        raise OpenClawSearchEmptyResultError("空结果")
    return {"latest_date": extract_latest_date(rows), "count": len(rows)}


async def default_x_search_probe(*, timeout_s: float = DEFAULT_ITEM_TIMEOUT_S) -> dict[str, Any]:
    """Minimal real probe for `x_search`."""
    from src.dalton.web_search.formatting import map_x_search_response
    from src.dalton.web_search.x_search_direct import DirectXSearchClient

    today = _probe_today()
    from_d = (today - timedelta(days=7)).isoformat()
    to_d = today.isoformat()
    client = DirectXSearchClient(timeout_seconds=clamp_timeout_s(timeout_s))
    raw = await client.raw_results(query="NVDA", from_date=from_d, to_date=to_d)
    cleaned, _artifact = map_x_search_response(raw, query="NVDA", include_favicon=False)
    latest = extract_latest_date(cleaned) or extract_latest_date(raw)
    return {"latest_date": latest, "count": len(cleaned)}


async def default_market_quote_probe(*, timeout_s: float = DEFAULT_ITEM_TIMEOUT_S) -> dict[str, Any]:
    """Minimal real probe for stock quotes (`get_quote`), verifying `quotes` is non-empty and has `price`."""
    from src.tools.market_data.implementations import fetch_quote

    content, artifact = await asyncio.wait_for(
        fetch_quote(["NVDA"], asset_type="stocks", config={}),
        timeout=clamp_timeout_s(timeout_s),
    )
    if isinstance(artifact, Mapping) and artifact.get("error"):
        raise RuntimeError(sanitize_health_text(artifact.get("error")))
    if isinstance(content, str):
        lowered = content.strip().lower()
        if lowered.startswith("error") or "no quote data available" in lowered:
            raise RuntimeError(sanitize_health_text(content))
    quotes = artifact.get("quotes") if isinstance(artifact, Mapping) else None
    if not isinstance(quotes, list) or not quotes:
        raise RuntimeError("No quote data available")
    has_price = any(
        isinstance(q, Mapping) and q.get("price") is not None
        for q in quotes
    )
    if not has_price:
        raise RuntimeError("Quote response missing price")
    latest = extract_latest_date(quotes)
    return {"latest_date": latest}


async def default_sec_filings_probe(*, timeout_s: float = DEFAULT_ITEM_TIMEOUT_S) -> dict[str, Any]:
    """Minimal real probe for `sec_filings` (`dalton_sec.list_filings`)."""
    from plugins.dalton_sec.dalton_sec_mcp_server import list_filings

    res = await asyncio.wait_for(
        asyncio.to_thread(list_filings, "NVDA", "10-K,10-Q", 1),
        timeout=clamp_timeout_s(timeout_s),
    )
    if not isinstance(res, Mapping):
        raise RuntimeError("Invalid response from dalton_sec.list_filings")
    if res.get("error") or res.get("ok") is False:
        raise RuntimeError(sanitize_health_text(res.get("error") or res.get("message") or "SecFilingsError"))
    rows = res.get("data")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("Empty filing list from dalton_sec.list_filings")
    latest = extract_latest_date(rows)
    return {"latest_date": latest}


async def default_conversation_probe(*, conn: Any = None) -> dict[str, Any]:
    """Minimal real probe for `conversation_search` (`dalton_conversation_cards` count & max_date)."""
    stats = await db_data_map.fetch_conversation_archive_stats(conn=conn)
    return {
        "latest_date": stats.get("max_date"),
        "total_cards": int(stats.get("total_cards") or 0),
        "min_date": stats.get("min_date"),
    }


async def check_data_task_runs_health(
    *,
    conn: Any = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Check enabled data tasks for runs in the past 36h with ``status IN ('failed', 'timed_out', 'aborted', 'skipped_low_memory')`` not superseded by a subsequent ``succeeded`` run."""
    from psycopg.rows import dict_row

    ref_now = now_utc or datetime.now(UTC)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)
    cutoff_utc = ref_now - timedelta(hours=36)
    t0 = time.monotonic()

    sql = """
        SELECT
            d.job_key,
            d.task_code,
            d.title,
            r.run_id,
            r.status,
            r.failure_reason,
            r.exit_code,
            COALESCE(r.completed_at, r.started_at, r.created_at) AS run_ts
        FROM dalton_data_task_defs d
        JOIN LATERAL (
            SELECT
                f.run_id,
                f.status,
                f.failure_reason,
                f.exit_code,
                f.completed_at,
                f.started_at,
                f.created_at
            FROM dalton_data_task_runs f
            WHERE f.job_key = d.job_key
              AND f.trigger_source = 'cron'
              AND f.status IN ('failed', 'timed_out', 'aborted', 'skipped_low_memory')
              AND COALESCE(f.completed_at, f.started_at, f.created_at) >= %s
              AND NOT EXISTS (
                  SELECT 1
                  FROM dalton_data_task_runs s
                  WHERE s.job_key = d.job_key
                    AND s.trigger_source = 'cron'
                    AND s.status = 'succeeded'
                    AND COALESCE(s.completed_at, s.started_at, s.created_at)
                        > COALESCE(f.completed_at, f.started_at, f.created_at)
              )
            ORDER BY COALESCE(f.completed_at, f.started_at, f.created_at) DESC
            LIMIT 1
        ) r ON TRUE
        WHERE d.enabled = TRUE
        ORDER BY d.batch_no ASC, d.task_code ASC, d.job_key ASC
    """

    rows: list[dict[str, Any]] = []
    async with db_pool.get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (cutoff_utc,))
            fetched = await cur.fetchall()
            for r in fetched or []:
                if isinstance(r, Mapping):
                    run_ts = r.get("run_ts")
                    rows.append(
                        {
                            "job_key": str(r.get("job_key") or ""),
                            "task_code": str(r.get("task_code") or ""),
                            "title": str(r.get("title") or ""),
                            "run_id": str(r.get("run_id") or ""),
                            "status": str(r.get("status") or ""),
                            "failure_reason": r.get("failure_reason"),
                            "exit_code": r.get("exit_code"),
                            "run_ts": (
                                run_ts.isoformat()
                                if hasattr(run_ts, "isoformat")
                                else str(run_ts or "")
                            ),
                        }
                    )

    latency_ms = int((time.monotonic() - t0) * 1000)
    has_anomalies = bool(rows)
    reason = (
        f"过去 36 小时内有 {len(rows)} 个已启用数据任务运行异常且未恢复："
        + ", ".join(f"{item['job_key']}({item['status']})" for item in rows)
        if has_anomalies
        else "过去 36 小时内无未恢复的数据任务异常"
    )
    return {
        "ok": not has_anomalies,
        "source_id": "data_tasks",
        "category": "data_tasks",
        "status": "unavailable" if has_anomalies else "available",
        "has_anomalies": has_anomalies,
        "failed_count": len(rows),
        "failed_tasks": rows,
        "anomalies": rows,
        "latency_ms": latency_ms,
        "latest_date": None,
        "error_type": "DataTaskRunFailure" if has_anomalies else None,
        "detail": {
            "window_hours": 36,
            "failed_count": len(rows),
            "failed_tasks": rows,
            "reason": reason,
        },
    }


_PROCESS_STDIO_BOOT_ID: str = f"health-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _record_public_stdio_probe_sample(
    stdio_source: str | None,
    *,
    ok: bool,
    timed_out: bool = False,
    error_code: str = "",
) -> None:
    """Best-effort persist data-map probe outcome under `probes` (strictly separate from real tool-call `sources`)."""
    if not stdio_source:
        return
    try:
        from src.dalton.public_stdio_metrics import record_public_stdio_call

        record_public_stdio_call(
            stdio_source,
            ok=ok,
            timed_out=timed_out,
            error_code=error_code,
            kind="probe",
            boot_id=_PROCESS_STDIO_BOOT_ID,
        )
    except Exception:
        return


async def _run_single_probe(
    source_id: str,
    category: str,
    coro_factory: Callable[[], Any],
    *,
    sem: asyncio.Semaphore,
    timeout_s: float,
    stdio_source: str | None = None,
) -> dict[str, Any]:
    """Run one source probe under `sem` and `timeout_s` (<= 60s), isolating any failure."""
    clamped_timeout = clamp_timeout_s(timeout_s)
    async with sem:
        t0 = time.monotonic()
        try:
            outcome = await asyncio.wait_for(coro_factory(), timeout=clamped_timeout)
            latency_ms = int((time.monotonic() - t0) * 1000)
            latest_date: str | None = None
            detail: dict[str, Any] = {}
            if isinstance(outcome, Mapping):
                latest_raw = outcome.get("latest_date")
                if latest_raw is None:
                    latest_raw = extract_latest_date(outcome)
                latest_date = str(latest_raw).strip()[:32] if latest_raw else None
                for k in (
                    "total_cards",
                    "min_date",
                    "count",
                    "window_days",
                    "stale",
                    "stale_days",
                    "warnings",
                ):
                    if k in outcome and outcome[k] is not None:
                        detail[k] = outcome[k]
            _record_public_stdio_probe_sample(stdio_source, ok=True)
            return {
                "source_id": source_id,
                "category": category,
                "status": "available",
                "latency_ms": latency_ms,
                "latest_date": latest_date,
                "error_type": None,
                "detail": detail,
            }
        except asyncio.TimeoutError:
            latency_ms = int((time.monotonic() - t0) * 1000)
            _record_public_stdio_probe_sample(stdio_source, ok=False, timed_out=True, error_code="timeout")
            return {
                "source_id": source_id,
                "category": category,
                "status": "unavailable",
                "latency_ms": latency_ms,
                "latest_date": None,
                "error_type": "TimeoutError",
                "detail": {"reason": f"timed out after {clamped_timeout:.1f}s"},
            }
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            err_cls = type(exc).__name__
            sanitized_msg = sanitize_health_text(str(exc), max_len=80)
            if sanitized_msg == "空结果":
                err_type = "空结果"
            else:
                err_type = (
                    f"{err_cls}:{sanitized_msg}"
                    if sanitized_msg and sanitized_msg != err_cls
                    else err_cls
                )
            _record_public_stdio_probe_sample(stdio_source, ok=False, timed_out=False, error_code=err_cls)
            return {
                "source_id": source_id,
                "category": category,
                "status": "unavailable",
                "latency_ms": latency_ms,
                "latest_date": None,
                "error_type": sanitize_health_text(err_type, max_len=64),
                "detail": {"reason": sanitized_msg or err_cls},
            }


async def _execute_probes(
    *,
    clamped_timeout: float,
    clamped_concurrency: int,
    probe_web: Callable[..., Any],
    probe_x: Callable[..., Any],
    probe_market: Callable[..., Any],
    probe_sec_filings: Callable[..., Any] | None,
    probe_conv: Callable[..., Any],
    research_host_caller: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, set[str]]:
    from src.dalton.capabilities import (
        CapabilityId,
        effective_capabilities,
        is_research_source_enabled,
    )
    from src.dalton.data_map.builder import _configured_x_search_enabled
    from src.dalton.plugin_loader import load_plugin_index
    from src.dalton.profile import is_core_profile
    from src.dalton.settings import get_dalton_research_host_base_url
    from src.dalton.web_search_spec import resolve_web_search_provider_for_agent

    active_caps = effective_capabilities()
    core_profile = is_core_profile()
    sem = asyncio.Semaphore(clamped_concurrency)
    idx = load_plugin_index()
    can_probe_rh = (
        not core_profile
        or research_host_caller is not None
        or bool(get_dalton_research_host_base_url())
    )

    # 1. Discover enabled entries from `PluginIndex` in a single pass.
    catalog_routes: list[dict[str, Any]] | None = None
    handoff_routes: set[str] = set()
    enabled_all_subsources: list[str] = []
    entries_to_schedule: list[tuple[Any, Any]] = []

    for decl, dm in idx.all_data_map_entries():
        if not dm.listed:
            continue
        if core_profile and dm.core_section2 is False:
            continue
        if not is_research_source_enabled(dm.id, capabilities=active_caps, index=idx):
            continue
        entries_to_schedule.append((decl, dm))

    # 2. Schedule plugin-declared probes with bounded concurrency and per-item timeout <= 60s
    tasks: list[asyncio.Task[dict[str, Any]]] = []
    all_route_requested = False

    for decl, dm in entries_to_schedule:
        rid = dm.id
        cat = dm.category
        probe = dm.probe

        if probe is None:
            if rid == "all":
                all_route_requested = True
            continue

        if probe.unprobed_reason:
            unprobed_reason = probe.unprobed_reason

            async def _unprobed_row(
                r_id: str = rid, r_cat: str = cat, reason: str = unprobed_reason
            ) -> dict[str, Any]:
                return {
                    "source_id": r_id,
                    "category": r_cat,
                    "status": "unprobed",
                    "latency_ms": 0,
                    "latest_date": None,
                    "error_type": reason,
                    "detail": {"reason": reason},
                }

            tasks.append(asyncio.create_task(_unprobed_row()))
            continue

        if probe.target == "research_host" and not can_probe_rh:
            continue

        if rid != "all" and dm.include_in_all:
            enabled_all_subsources.append(rid)

        date_extra_keys = (
            _EXTRA_PLUGIN_DATA_DATE_KEYS
            if (not decl.is_builtin and not decl.capability_declared)
            else ()
        )
        stdio_source = probe.target if probe.target != "research_host" else None
        conn_id = (
            decl.research_connector.route_id
            if decl.research_connector is not None and decl.research_connector.route_id
            else rid
        )

        async def _probe_route(
            r_id: str = rid,
            r_probe: Any = probe,
            r_conn_id: str = conn_id,
            r_extra_keys: tuple[str, ...] = date_extra_keys,
        ) -> dict[str, Any]:
            async def _attempt(window_days: int | None) -> Any:
                call_args = dict(r_probe.args)
                if window_days is not None:
                    call_args.update(_build_probe_window_args(window_days))

                if r_probe.target == "research_host":
                    rh_call = research_host_caller or default_call_research_host_connector
                    res = await rh_call(
                        r_conn_id, r_probe.operation, call_args, timeout_s=clamped_timeout
                    )
                elif r_probe.target == "dalton_macro":
                    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod

                    if r_probe.operation == "get_treasury_data":
                        res = await asyncio.to_thread(
                            macro_mod.get_treasury_data,
                            dataset=str(call_args.get("dataset") or "tga"),
                            start=call_args.get("start"),
                            end=call_args.get("end"),
                            limit=int(call_args.get("limit") or 1),
                        )
                    elif r_probe.operation == "get_fred_series":
                        res = await asyncio.to_thread(
                            macro_mod.get_fred_series,
                            series=str(call_args.get("series") or "DGS10"),
                            start=call_args.get("start"),
                            end=call_args.get("end"),
                            limit=int(call_args.get("limit") or 1),
                        )
                    else:
                        raise RuntimeError(
                            f"Unsupported dalton_macro probe operation {r_probe.operation!r} for route {r_id!r}"
                        )
                elif r_probe.target == "dalton_sec":
                    sec_fn = probe_sec_filings or default_sec_filings_probe
                    res = await sec_fn(timeout_s=clamped_timeout)
                else:
                    raise RuntimeError(
                        f"Unsupported probe target for route {r_id!r}: {r_probe.target!r}"
                    )

                if isinstance(res, Mapping):
                    _validate_bridge_payload(res)
                    status_lower = str(res.get("status") or "").strip().lower()
                    if status_lower in _INVALID_PROBE_STATUSES:
                        raw_warnings = res.get("warnings")
                        first_warn = (
                            str(raw_warnings[0]).strip()
                            if isinstance(raw_warnings, list) and raw_warnings
                            else status_lower
                        )
                        raise RuntimeError(first_warn or status_lower)
                    if r_probe.require_non_empty and not _payload_has_records(res):
                        raise RuntimeError("空结果")
                return res

            adopted_expanded = False
            try:
                res = await _attempt(r_probe.window_days)
            except (asyncio.TimeoutError, httpx.TimeoutException):
                # A timeout means the route is slow, not that the window is empty.
                raise
            else:
                if (
                    r_probe.expand_when_undated
                    and r_probe.window_days is not None
                    and extract_latest_date(res, extra_keys=r_extra_keys) is None
                ):
                    widened = await _attempt(PROBE_WINDOW_DAYS_EXPANDED)
                    if extract_latest_date(widened, extra_keys=r_extra_keys) is not None:
                        res = widened
                        adopted_expanded = True

            if isinstance(res, Mapping):
                latest_raw = res.get("latest_date")
                if latest_raw is None:
                    latest_raw = extract_latest_date(res, extra_keys=r_extra_keys)
                outcome: dict[str, Any] = {"latest_date": latest_raw}
                if res.get("stale") is True:
                    outcome["stale"] = True
                    if res.get("stale_days") is not None:
                        outcome["stale_days"] = res.get("stale_days")
                raw_warnings = res.get("warnings")
                if isinstance(raw_warnings, list) and raw_warnings:
                    cleaned_warnings = [str(w) for w in raw_warnings if str(w).strip()]
                    if cleaned_warnings:
                        outcome["warnings"] = cleaned_warnings
            else:
                outcome = {"latest_date": extract_latest_date(res, extra_keys=r_extra_keys)}
            if r_probe.expand_when_undated and adopted_expanded:
                outcome["window_days"] = PROBE_WINDOW_DAYS_EXPANDED
            return outcome

        tasks.append(
            asyncio.create_task(
                _run_single_probe(
                    rid,
                    cat,
                    _probe_route,
                    sem=sem,
                    timeout_s=clamped_timeout,
                    stdio_source=stdio_source,
                )
            )
        )

    if resolve_web_search_provider_for_agent() is not None:
        tasks.append(
            asyncio.create_task(
                _run_single_probe(
                    "web_search",
                    "web",
                    lambda: probe_web(timeout_s=clamped_timeout),
                    sem=sem,
                    timeout_s=clamped_timeout,
                )
            )
        )
    if not core_profile or _configured_x_search_enabled():
        tasks.append(
            asyncio.create_task(
                _run_single_probe(
                    "x_search",
                    "social",
                    lambda: probe_x(timeout_s=clamped_timeout),
                    sem=sem,
                    timeout_s=clamped_timeout,
                )
            )
        )
    tasks.append(
        asyncio.create_task(
            _run_single_probe(
                "market_quotes",
                "market",
                lambda: probe_market(timeout_s=clamped_timeout),
                sem=sem,
                timeout_s=clamped_timeout,
            )
        )
    )
    if probe_sec_filings is not None:
        tasks.append(
            asyncio.create_task(
                _run_single_probe(
                    "sec_filings",
                    "filing",
                    lambda: probe_sec_filings(timeout_s=clamped_timeout),
                    sem=sem,
                    timeout_s=clamped_timeout,
                    stdio_source="dalton_sec",
                )
            )
        )
    if CapabilityId.CONVERSATION_ARCHIVE in active_caps:
        tasks.append(
            asyncio.create_task(
                _run_single_probe(
                    "conversation_search",
                    "memory",
                    probe_conv,
                    sem=sem,
                    timeout_s=clamped_timeout,
                )
            )
        )

    probe_results: list[dict[str, Any]] = list(await asyncio.gather(*tasks))
    if all_route_requested and enabled_all_subsources:
        probe_results.append(
            _aggregate_all_route_row(probe_results, all_subsource_ids=tuple(enabled_all_subsources))
        )
    return probe_results, catalog_routes, handoff_routes


def _aggregate_all_route_row(
    probe_results: list[dict[str, Any]],
    *,
    all_subsource_ids: Sequence[str],
) -> dict[str, Any]:
    """Derive the `all` row from enabled `include_in_all` subsource probes (max `latest_date`).

    `all` aggregates relevance-ranked searches upstream and has no date-sorted operation,
    so its freshness is the newest date across the enabled subsources it fans out to.
    """
    rows_by_id = {
        str(r.get("source_id")): r
        for r in probe_results
        if isinstance(r, Mapping) and r.get("source_id")
    }
    sources = tuple(all_subsource_ids)
    sub_rows = [rows_by_id[sub] for sub in sources if isinstance(rows_by_id.get(sub), Mapping)]
    missing = [sub for sub in sources if not isinstance(rows_by_id.get(sub), Mapping)]
    if not sub_rows:
        return {
            "source_id": "all",
            "category": "research",
            "status": "unprobed",
            "latency_ms": 0,
            "latest_date": None,
            "error_type": "子库探测缺失",
            "detail": {"reason": "all 路线的来源探测结果缺失，无法聚合"},
        }
    latest_dates = [
        str(r.get("latest_date"))
        for r in sub_rows
        if isinstance(r.get("latest_date"), str) and r["latest_date"]
    ]
    latency_ms = max(int(r.get("latency_ms") or 0) for r in sub_rows)
    if any(r.get("status") == "available" for r in sub_rows):
        return {
            "source_id": "all",
            "category": "research",
            "status": "available",
            "latency_ms": latency_ms,
            "latest_date": max(latest_dates) if latest_dates else None,
            "error_type": None,
            "detail": {
                "subroute_latest": {
                    str(r.get("source_id")): r.get("latest_date") for r in sub_rows
                },
                **({"missing_sources": missing} if missing else {}),
            },
        }
    first_failed = next(
        (r for r in sub_rows if r.get("status") == "unavailable"), sub_rows[0]
    )
    return {
        "source_id": "all",
        "category": "research",
        "status": "unavailable",
        "latency_ms": latency_ms,
        "latest_date": None,
        "error_type": first_failed.get("error_type"),
        "detail": {"reason": str((first_failed.get("detail") or {}).get("reason") or "已启用子库均不可用")},
    }


async def run_all_health_checks(
    *,
    item_timeout_s: float = DEFAULT_ITEM_TIMEOUT_S,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    web_search_prober: Callable[..., Any] | None = None,
    x_search_prober: Callable[..., Any] | None = None,
    market_quote_prober: Callable[..., Any] | None = None,
    sec_filings_prober: Callable[..., Any] | None = default_sec_filings_probe,
    conversation_prober: Callable[..., Any] | None = None,
    research_host_caller: Callable[..., Any] | None = None,
    persist: bool = True,
    skip_if_cached: bool = False,
    use_advisory_lock: bool = False,
    open_lock_connection: Callable[[], Any] | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Probe connected Dalton data sources, persist results to Postgres, and refresh the daily data map.

    When `use_advisory_lock=True`, acquires `HEALTH_ADVISORY_LOCK_KEY` on a dedicated
    `open_session_connection()` so no pool connection is held while probing external sources.
    """
    clamped_timeout = clamp_timeout_s(item_timeout_s)
    clamped_concurrency = max(1, min(8, int(max_concurrency)))
    target_date = today_cache_date()

    if skip_if_cached:
        existing = await db_data_map.get_cached_data_map(target_date, conn=conn)
        if existing and existing.get("rendered_markdown"):
            return {
                "ok": True,
                "skipped": "already_cached",
                "checked_count": 0,
                "available_count": 0,
                "unavailable_count": 0,
                "results": [],
                "data_map": existing,
            }

    lock_conn: Any = None
    lock_acquired = False
    try:
        if use_advisory_lock:
            open_sess_fn = open_lock_connection or db_pool.open_session_connection
            lock_conn = await open_sess_fn()
            lock_acquired = await db_data_map.try_acquire_health_run_lock(conn=lock_conn)
            if not lock_acquired:
                return {
                    "ok": True,
                    "skipped": "lock_held",
                    "checked_count": 0,
                    "available_count": 0,
                    "unavailable_count": 0,
                    "results": [],
                    "data_map": None,
                }
            if skip_if_cached:
                existing = await db_data_map.get_cached_data_map(target_date, conn=conn)
                if existing and existing.get("rendered_markdown"):
                    return {
                        "ok": True,
                        "skipped": "already_cached",
                        "checked_count": 0,
                        "available_count": 0,
                        "unavailable_count": 0,
                        "results": [],
                        "data_map": existing,
                    }

        probe_web = web_search_prober or default_web_search_probe
        probe_x = x_search_prober or default_x_search_probe
        probe_market = market_quote_prober or default_market_quote_probe
        probe_conv = conversation_prober or (lambda: default_conversation_probe(conn=conn))

        probe_results, catalog_routes, handoff_routes = await _execute_probes(
            clamped_timeout=clamped_timeout,
            clamped_concurrency=clamped_concurrency,
            probe_web=probe_web,
            probe_x=probe_x,
            probe_market=probe_market,
            probe_sec_filings=sec_filings_prober,
            probe_conv=probe_conv,
            research_host_caller=research_host_caller,
        )

        data_task_health: dict[str, Any] | None = None
        from src.dalton.capabilities import CapabilityId, has_capability

        if has_capability(CapabilityId.DATA_JOBS):
            try:
                data_task_health = await check_data_task_runs_health(conn=conn)
                if isinstance(data_task_health, Mapping):
                    probe_results.append(dict(data_task_health))
            except Exception as exc:
                err_cls = type(exc).__name__
                sanitized_msg = sanitize_health_text(str(exc), max_len=80)
                err_type = (
                    f"{err_cls}:{sanitized_msg}"
                    if sanitized_msg and sanitized_msg != err_cls
                    else err_cls
                )
                data_task_health = {
                    "ok": False,
                    "source_id": "data_tasks",
                    "category": "data_tasks",
                    "status": "unavailable",
                    "has_anomalies": True,
                    "failed_count": 0,
                    "failed_tasks": [],
                    "anomalies": [],
                    "latency_ms": 0,
                    "latest_date": None,
                    "error_type": sanitize_health_text(err_type, max_len=64),
                    "detail": {"reason": sanitized_msg or err_cls},
                }
                probe_results.append(dict(data_task_health))

        refreshed_map: dict[str, Any] | None = None
        if persist:
            await db_data_map.upsert_source_health_batch(probe_results, conn=conn)
            refreshed_map = await refresh_daily_data_map(
                cache_date=target_date,
                catalog_routes=catalog_routes,
                handoff_routes=handoff_routes,
                conn=conn,
            )

        available_count = sum(1 for r in probe_results if r.get("status") == "available")
        unavailable_count = sum(1 for r in probe_results if r.get("status") == "unavailable")

        return {
            "ok": True,
            "checked_count": len(probe_results),
            "available_count": available_count,
            "unavailable_count": unavailable_count,
            "results": probe_results,
            "data_map": refreshed_map,
            "data_task_health": data_task_health,
        }
    finally:
        if lock_conn is not None:
            try:
                if lock_acquired:
                    await db_data_map.release_health_run_lock(conn=lock_conn)
            except Exception:
                pass
            try:
                await lock_conn.close()
            except Exception:
                pass


async def _has_today_scoped_cache(*, conn: Any = None) -> bool:
    """Return True if today's scoped data map cache exists for the active capability fingerprint."""
    now_utc = datetime.now(UTC)
    cutoff = now_utc - timedelta(hours=24)
    target_date = today_cache_date()

    existing = await db_data_map.get_cached_data_map(target_date, conn=conn)
    if existing and existing.get("rendered_markdown"):
        updated_dt = parse_iso_utc(existing.get("updated_at"))
        if updated_dt is None or updated_dt >= cutoff:
            return True
    return False


async def _has_recent_source_health_within_24h(*, conn: Any = None) -> bool:
    """Return True if any persisted data-source health probe row was checked within the last 24 hours."""
    now_utc = datetime.now(UTC)
    cutoff = now_utc - timedelta(hours=24)
    health_rows = await db_data_map.fetch_all_source_health(conn=conn)
    for row in (health_rows or {}).values():
        if not isinstance(row, Mapping):
            continue
        checked_dt = parse_iso_utc(row.get("checked_at"))
        if checked_dt is not None and checked_dt >= cutoff:
            return True
    return False


async def _has_recent_health_check_within_24h(*, conn: Any = None) -> bool:
    """Return True if today's capability-scoped data map cache is already populated."""
    return await _has_today_scoped_cache(conn=conn)


async def _load_saved_route_metadata(
    *, conn: Any = None
) -> tuple[list[dict[str, Any]] | None, set[str] | None]:
    """Load persisted ``catalog_routes`` / ``handoff_routes`` for startup cache backfill."""
    try:
        return await db_data_map.get_latest_cached_route_metadata(conn=conn)
    except asyncio.CancelledError:
        raise
    except Exception:
        return None, None


async def _is_data_health_paused_by_user(*, conn: Any = None) -> bool:
    """Return True when startup health should stay quiet.

    A company-owned ``dalton-data-health`` row decides by itself, including
    when it is soft-deleted. Otherwise any matching PM row does. Deleted
    rows count. An empty PM list still falls back to ``local-dev-user``.
    """
    from psycopg.rows import dict_row

    from src.dalton.access_tiers import list_admin_user_ids
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
    from src.server.database.pool import get_db_connection

    pm_ids = list((await list_admin_user_ids(conn=conn)) or ["local-dev-user"])
    async with get_db_connection(conn) as db:
        async with db.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT user_id, scope, status, deleted_at, metadata
                FROM automations
                WHERE name = 'dalton-data-health'
                  AND (
                        scope = 'company'
                        OR user_id = %s
                        OR user_id = ANY(%s)
                  )
                """,
                (COMPANY_SYSTEM_USER_ID, pm_ids),
            )
            rows = list(await cur.fetchall() or [])
    company_rows = [
        row
        for row in rows
        if str(row.get("scope") or "") == "company"
        or str(row.get("user_id") or "") == COMPANY_SYSTEM_USER_ID
    ]
    chosen = company_rows or [
        row for row in rows if str(row.get("user_id") or "") in set(pm_ids)
    ]
    freeze_stages = {"frozen", "switching", "rollback_frozen"}
    for row in chosen:
        if row.get("deleted_at") is not None:
            return True
        status = str(row.get("status") or "").strip().lower()
        if status not in ("active", "executing"):
            return True
        meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
        if bool(meta.get("paused_by_user")):
            return True
        migration = meta.get("company_migration") if isinstance(meta, Mapping) else None
        stage = migration.get("stage") if isinstance(migration, Mapping) else None
        if stage in freeze_stages:
            return True
    return False


async def run_startup_health_check_once(
    *,
    open_lock_connection: Callable[[], Any] | None = None,
) -> dict[str, Any] | None:
    """Run one background health check after backend startup.

    Runs only when:
    1) ``dalton-data-health`` has not been paused by the user; and
    2) no health check record exists within the last 24 hours.
    Subsequent daily runs are handled by the ``dalton-data-health`` automation.
    """
    try:
        try:
            is_paused = await _is_data_health_paused_by_user()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[DaltonDataMap] Startup data source health check skipped (pause query failed: %s)",
                type(exc).__name__,
            )
            return {
                "ok": False,
                "skipped": "pause_query_failed",
                "checked_count": 0,
                "available_count": 0,
                "unavailable_count": 0,
                "results": [],
                "data_map": None,
            }
        if is_paused:
            # Even when scheduled probing is paused, backfill today's scoped cache row from
            # already-persisted recent health rows (e.g. immediately after d046 upgrade) without
            # probing external data sources.
            try:
                if not await _has_today_scoped_cache() and await _has_recent_source_health_within_24h():
                    saved_catalog, saved_handoff = await _load_saved_route_metadata()
                    refreshed = await refresh_daily_data_map(
                        cache_date=today_cache_date(),
                        catalog_routes=saved_catalog,
                        handoff_routes=saved_handoff,
                    )
                    logger.info(
                        "[DaltonDataMap] Backfilled today's scoped data map cache from existing health rows while paused"
                    )
                    return {
                        "ok": True,
                        "skipped": "paused_by_user",
                        "backfilled": True,
                        "checked_count": 0,
                        "available_count": 0,
                        "unavailable_count": 0,
                        "results": [],
                        "data_map": refreshed,
                    }
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[DaltonDataMap] Startup scoped cache backfill while paused failed (%s)",
                    type(exc).__name__,
                )
            logger.info(
                "[DaltonDataMap] Startup data source health check skipped (paused_by_user)"
            )
            return {
                "ok": True,
                "skipped": "paused_by_user",
                "checked_count": 0,
                "available_count": 0,
                "unavailable_count": 0,
                "results": [],
                "data_map": None,
            }
        try:
            has_scoped_cache = await _has_today_scoped_cache()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[DaltonDataMap] Startup data source health check skipped (cache query failed: %s)",
                type(exc).__name__,
            )
            return {
                "ok": False,
                "skipped": "cache_query_failed",
                "checked_count": 0,
                "available_count": 0,
                "unavailable_count": 0,
                "results": [],
                "data_map": None,
            }
        if has_scoped_cache:
            logger.info(
                "[DaltonDataMap] Startup data source health check skipped (already_cached)"
            )
            return {
                "ok": True,
                "skipped": "already_cached",
                "checked_count": 0,
                "available_count": 0,
                "unavailable_count": 0,
                "results": [],
                "data_map": None,
            }
        try:
            has_recent_health = await _has_recent_source_health_within_24h()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[DaltonDataMap] Startup health row lookup failed (%s); falling back to full check",
                type(exc).__name__,
            )
            has_recent_health = False
        if has_recent_health:
            saved_catalog, saved_handoff = await _load_saved_route_metadata()
            refreshed = await refresh_daily_data_map(
                cache_date=today_cache_date(),
                catalog_routes=saved_catalog,
                handoff_routes=saved_handoff,
            )
            logger.info(
                "[DaltonDataMap] Backfilled today's scoped data map cache from existing health rows without re-probing"
            )
            return {
                "ok": True,
                "skipped": "backfilled_from_health",
                "backfilled": True,
                "checked_count": 0,
                "available_count": 0,
                "unavailable_count": 0,
                "results": [],
                "data_map": refreshed,
            }
        summary = await run_all_health_checks(
            persist=True,
            skip_if_cached=True,
            use_advisory_lock=True,
            open_lock_connection=open_lock_connection,
        )
        if summary.get("skipped"):
            logger.info(
                "[DaltonDataMap] Startup data source health check skipped (%s)",
                summary["skipped"],
            )
        else:
            logger.info(
                "[DaltonDataMap] Startup data source health check completed: %d/%d available",
                summary["available_count"],
                summary["checked_count"],
            )
        return summary
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "[DaltonDataMap] Startup data source health check failed: %s",
            type(exc).__name__,
        )
        return None


async def run_startup_health_check_loop(
    *,
    interval_s: float = HEALTH_CHECK_LOOP_INTERVAL_S,
    open_lock_connection: Callable[[], Any] | None = None,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
) -> dict[str, Any] | None:
    """Run the one-shot startup health check (no periodic loop; daily checks run via ``dalton-data-health``)."""
    _ = (interval_s, sleep_fn)
    return await run_startup_health_check_once(
        open_lock_connection=open_lock_connection,
    )
