"""Everflow data-task evaluators.

Core's ``src/dalton/data_jobs/evaluators.py`` loads this file by path when it exists
beside the task manifest and merges ``EVALUATORS`` into its registry. Standalone Core
releases strip ``plugins/dalton_data`` (``scripts/standalone/release_exclusions.py``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import csv
from datetime import date, datetime, timedelta, timezone
import json
from typing import Any
from zoneinfo import ZoneInfo

from src.dalton.data_jobs.evaluators import (
    TaskEvaluationContext,
    TaskEvaluationResult,
    extract_all_json_objects,
    previous_weekday,
    resolve_data_root_path,
)
from src.dalton.data_jobs.runner_wrapper import extract_last_json_object
from src.dalton.market_calendar import previous_market_trading_day

# Market calendar timezone for Everflow's China/HK data-task refresh checks.
_CN_MARKET_TIMEZONE = ZoneInfo("Asia/Shanghai")
_US_MARKET_TIMEZONE = ZoneInfo("America/New_York")

SENTIMENT_DASHBOARD_PANEL_SLUGS: tuple[str, ...] = (
    "market-overview",
    "us-market",
    "cn-market",
    "hk-market",
    "asia-leverage",
    "stocks",
)
SENTIMENT_SIGNALS_MAX_STALE_DAYS = 5

T5_UPDATE_TOP_KEYS: tuple[str, ...] = (
    "core",
    "futures",
    "etf",
    "limit_up",
    "aux",
    "quant_unwind",
)
T5_AUX_SOFT_KEYS: tuple[str, ...] = (
    "northbound",
    "microcap",
    "convertible_bonds",
)
T5_PIPELINE_CORE_STEPS: tuple[str, ...] = (
    "两融核心",
    "股指期货基差",
    "宽基ETF份额",
    "量化中性拥挤/Unwind",
)
T5_PIPELINE_SOFT_STEPS: tuple[str, ...] = (
    "北向资金",
    "微盘股相对强弱",
    "可转债估值",
)
T5_PIPELINE_ALL_STEPS: tuple[str, ...] = T5_PIPELINE_CORE_STEPS + T5_PIPELINE_SOFT_STEPS


def extract_t5_pipeline_steps(pipeline_status: Mapping[str, Any]) -> dict[str, str | None]:
    """Extract top-level pipeline step statuses from T5 ``pipeline_status.json`` (§3.4.3, §6.1)."""
    step_statuses: dict[str, str | None] = {}
    for step_name in T5_PIPELINE_ALL_STEPS:
        step_info = pipeline_status.get(step_name)
        step_st = step_info.get("status") if isinstance(step_info, Mapping) else None
        step_statuses[step_name] = str(step_st) if step_st is not None else None
    for key, val in sorted(pipeline_status.items(), key=lambda item: str(item[0])):
        key_str = str(key)
        if key_str in step_statuses:
            continue
        if isinstance(val, Mapping) and "status" in val:
            raw_st = val.get("status")
            step_statuses[key_str] = str(raw_st) if raw_st is not None else None
    return step_statuses


def evaluate_t1_t29_bbg_data_pull(
    ctx: TaskEvaluationContext,
) -> TaskEvaluationResult:
    """Evaluator ``bbg_data_pull`` for the Bloomberg data pulls (§3.4.3).

    Checks that the last JSON object in ``stdout`` has ``ok == true`` and ``lines >= 252``.
    """
    payload = extract_last_json_object(ctx.stdout)
    if not isinstance(payload, dict):
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="bbg_stdout_missing_json_object",
        )
    if payload.get("ok") is not True:
        reason = payload.get("reason") or payload.get("error")
        if reason == "openclaw_not_updated":
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason="openclaw_not_updated",
            )
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"bbg_json_ok_false:{reason or payload.get('ok')}",
        )

    lines_val = payload.get("lines")
    if isinstance(lines_val, bool) or not isinstance(lines_val, int) or lines_val < 252:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"bbg_insufficient_lines:{lines_val}",
        )

    return TaskEvaluationResult(
        ok=True,
        status="succeeded",
        details={
            "lines": lines_val,
            "source": payload.get("source"),
            "path": payload.get("path"),
            "timestamp": payload.get("timestamp"),
        },
    )


def evaluate_t5_cn_leverage_daily(ctx: TaskEvaluationContext) -> TaskEvaluationResult:
    """Evaluator ``cn_leverage`` for the A-share leverage refresh (§3.4.3).

    Rules:
    1. In `update_all()` output, only fail if any of the 6 top-level keys
       (`core`, `futures`, `etf`, `limit_up`, `aux`, `quant_unwind`) is itself a dict
       containing `"error"` (`isinstance(v, dict) and "error" in v`).
       Errors inside `aux["northbound"]`, `aux["microcap"]`, or `aux["convertible_bonds"]`
       record warnings only and do NOT fail.
    2. In `<data_root>/state/cn-leverage/pipeline_status.json`, the 4 core steps
       (`两融核心`, `股指期货基差`, `宽基ETF份额`, `量化中性拥挤/Unwind`) must have
       `status == "completed"`; `北向资金`, `微盘股相对强弱`, `可转债估值` not completed
       record warnings only and do NOT fail.
    3. `<data_root>/state/cn-leverage/quant_unwind_signals.csv` must be non-empty and its
       latest `date` must be a valid recent trading date.
    4. `<data_root>/research-outputs/cn-leverage/index.html` must exist, be non-empty, and
       have been updated in this run (when `started_at` is provided).
    """
    warnings: list[str] = []
    objects = extract_all_json_objects(ctx.stdout)

    update_dict: dict[str, Any] | None = None
    for obj in objects:
        if obj.get("ok") is False and "error" in obj:
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason=f"t5_cli_error:{obj.get('error')}",
                warnings=warnings,
            )
        candidate = obj.get("result") if isinstance(obj.get("result"), dict) else obj
        if isinstance(candidate, dict) and any(k in candidate for k in T5_UPDATE_TOP_KEYS):
            update_dict = candidate
            break

    if update_dict is None:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t5_missing_update_all_output",
            warnings=warnings,
        )

    for top_key in T5_UPDATE_TOP_KEYS:
        if top_key not in update_dict:
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason=f"t5_missing_top_key:{top_key}",
                warnings=warnings,
            )
        val = update_dict[top_key]
        if isinstance(val, dict) and "error" in val:
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason=f"t5_top_step_error:{top_key}:{val['error']}",
                warnings=warnings,
            )

    aux_val = update_dict.get("aux")
    if isinstance(aux_val, dict):
        for soft_key in T5_AUX_SOFT_KEYS:
            sub_val = aux_val.get(soft_key)
            if isinstance(sub_val, dict) and "error" in sub_val:
                warnings.append(f"aux.{soft_key}:{sub_val['error']}")

    pipeline_path = ctx.data_root / "state" / "cn-leverage" / "pipeline_status.json"
    if not pipeline_path.is_file():
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t5_missing_pipeline_status_json",
            warnings=warnings,
        )
    try:
        pipeline_status = json.loads(pipeline_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"t5_invalid_pipeline_status_json:{exc}",
            warnings=warnings,
        )
    if not isinstance(pipeline_status, dict):
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t5_pipeline_status_not_dict",
            warnings=warnings,
        )

    step_statuses = extract_t5_pipeline_steps(pipeline_status)
    for step_name in T5_PIPELINE_CORE_STEPS:
        step_st = step_statuses.get(step_name)
        if step_st != "completed":
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason=f"t5_core_step_incomplete:{step_name}:{step_st}",
                warnings=warnings,
            )

    for soft_step in T5_PIPELINE_SOFT_STEPS:
        step_st = step_statuses.get(soft_step)
        if step_st != "completed":
            warnings.append(f"pipeline_status.{soft_step}:{step_st or 'missing'}")

    unwind_csv_path = ctx.data_root / "state" / "cn-leverage" / "quant_unwind_signals.csv"
    if not unwind_csv_path.is_file():
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t5_missing_quant_unwind_signals_csv",
            warnings=warnings,
        )
    try:
        with open(unwind_csv_path, "r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            dates = [
                str(row.get("date") or "").strip()
                for row in reader
                if str(row.get("date") or "").strip()
            ]
    except Exception as exc:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"t5_invalid_quant_unwind_signals_csv:{exc}",
            warnings=warnings,
        )
    if not dates:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t5_empty_quant_unwind_signals_csv",
            warnings=warnings,
        )
    latest_date_str = max(dates)
    try:
        latest_date = date.fromisoformat(latest_date_str[:10])
    except ValueError:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"t5_invalid_unwind_date:{latest_date_str}",
            warnings=warnings,
        )
    ref_date = ctx.reference_date
    if ref_date is None:
        base_dt = ctx.started_at or datetime.now(timezone.utc)
        if base_dt.tzinfo is None:
            base_dt = base_dt.replace(tzinfo=timezone.utc)
        ref_date = base_dt.astimezone(_CN_MARKET_TIMEZONE).date()
    min_valid_date = previous_market_trading_day("cn", ref_date) or previous_weekday(ref_date)
    if latest_date < min_valid_date or latest_date > ref_date:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=(
                f"t5_stale_unwind_date:{latest_date_str}:"
                f"ref={ref_date.isoformat()}:min={min_valid_date.isoformat()}"
            ),
            warnings=warnings,
        )

    dashboard_path = ctx.data_root / "research-outputs" / "cn-leverage" / "index.html"
    if not dashboard_path.is_file() or dashboard_path.stat().st_size == 0:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t5_missing_or_empty_dashboard_html",
            warnings=warnings,
        )
    if ctx.started_at is not None:
        started_ts = ctx.started_at.timestamp()
        if dashboard_path.stat().st_mtime < started_ts - 1.0:
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason="t5_dashboard_html_not_updated_in_run",
                warnings=warnings,
            )

    return TaskEvaluationResult(
        ok=True,
        status="succeeded",
        warnings=warnings,
        details={"latest_unwind_date": latest_date_str},
    )


def evaluate_t18_megacap_relative_signal_monitor(
    ctx: TaskEvaluationContext,
) -> TaskEvaluationResult:
    """Evaluator ``megacap_relative_signal`` (§3.4.3).

    Parses ``stdout`` as a whole text to extract the last complete JSON object
    (supporting both single-line and multi-line ``indent=2`` JSON), verifies
    ``"ok": true``, that ``date`` is the last US session before the run, and
    that the output chart PNG exists on disk.
    """
    payload = extract_last_json_object(ctx.stdout)
    if not isinstance(payload, dict):
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t18_stdout_missing_json_object",
        )
    if payload.get("ok") is not True:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"t18_json_ok_false:{payload.get('error') or payload.get('ok')}",
        )

    # Yahoo sometimes publishes a daily bar late; the signal would then be a day old.
    run_day = ctx.reference_date
    if run_day is None:
        base_dt = ctx.started_at or datetime.now(timezone.utc)
        if base_dt.tzinfo is None:
            base_dt = base_dt.replace(tzinfo=timezone.utc)
        run_day = base_dt.astimezone(_US_MARKET_TIMEZONE).date()
    expected = previous_market_trading_day("us", run_day)
    if expected is not None and str(payload.get("date") or "") < expected.isoformat():
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"t18_missing_daily_bar:{expected.isoformat()} (latest {payload.get('date')})",
        )

    chart_raw = payload.get("chart") or payload.get("chart_path")
    if not isinstance(chart_raw, str) or not chart_raw.strip():
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="t18_missing_chart_field",
        )

    chart_path = resolve_data_root_path(chart_raw, ctx.data_root)
    if not chart_path.is_file() or chart_path.stat().st_size == 0:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"t18_chart_file_missing:{chart_raw}",
        )

    return TaskEvaluationResult(
        ok=True,
        status="succeeded",
        details={
            "date": payload.get("date"),
            "chart": str(chart_path),
        },
    )


def evaluate_sentiment_dashboard_refresh(
    ctx: TaskEvaluationContext,
) -> TaskEvaluationResult:
    """Evaluator ``sentiment_dashboard``: output completeness and freshness of the sentiment dashboard."""
    warnings: list[str] = []
    payload = extract_last_json_object(ctx.stdout)
    if isinstance(payload, dict) and payload.get("ok") is False:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"sentiment_cli_error:{payload.get('error') or 'ok_false'}",
            warnings=warnings,
        )

    base_dir = ctx.data_root / "research-outputs" / "sentiment-dashboard"
    panels_dir = base_dir / "panels"
    shared_dir = panels_dir / "_shared"
    for shared_name in ("panel.css", "panel.js"):
        shared_file = shared_dir / shared_name
        if not shared_file.is_file() or shared_file.stat().st_size == 0:
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason=f"sentiment_missing_shared_asset:{shared_name}",
                warnings=warnings,
            )

    started_ts = ctx.started_at.timestamp() if ctx.started_at is not None else None
    for slug in SENTIMENT_DASHBOARD_PANEL_SLUGS:
        panel_html = panels_dir / slug / "index.html"
        if not panel_html.is_file() or panel_html.stat().st_size == 0:
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason=f"sentiment_missing_or_empty_panel:{slug}",
                warnings=warnings,
            )
        if started_ts is not None and panel_html.stat().st_mtime < started_ts - 1.0:
            return TaskEvaluationResult(
                ok=False,
                status="failed",
                failure_reason=f"sentiment_stale_panel_not_updated:{slug}",
                warnings=warnings,
            )

    signals_path = base_dir / "signals.json"
    if not signals_path.is_file() or signals_path.stat().st_size == 0:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="sentiment_missing_signals_json",
            warnings=warnings,
        )
    try:
        signals_doc = json.loads(signals_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"sentiment_invalid_signals_json:{exc}",
            warnings=warnings,
        )
    if not isinstance(signals_doc, dict):
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="sentiment_signals_not_dict",
            warnings=warnings,
        )
    raw_date = str(signals_doc.get("date") or "").strip()
    if not raw_date:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="sentiment_signals_missing_date",
            warnings=warnings,
        )
    try:
        sig_date = date.fromisoformat(raw_date[:10])
    except ValueError:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"sentiment_signals_invalid_date:{raw_date}",
            warnings=warnings,
        )
    ref_date = ctx.reference_date
    if ref_date is None:
        base_dt = ctx.started_at or datetime.now(timezone.utc)
        if base_dt.tzinfo is None:
            base_dt = base_dt.replace(tzinfo=timezone.utc)
        ref_date = base_dt.astimezone(_CN_MARKET_TIMEZONE).date()
    age_days = (ref_date - sig_date).days
    if age_days > SENTIMENT_SIGNALS_MAX_STALE_DAYS or sig_date > ref_date + timedelta(days=1):
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=(
                f"sentiment_signals_stale:{raw_date}:ref={ref_date.isoformat()}:age_days={age_days}"
            ),
            warnings=warnings,
        )

    return TaskEvaluationResult(
        ok=True,
        status="succeeded",
        warnings=warnings,
        details={
            "signals_date": raw_date,
            "panels": list(SENTIMENT_DASHBOARD_PANEL_SLUGS),
        },
    )


EVALUATORS = {
    "bbg_data_pull": evaluate_t1_t29_bbg_data_pull,
    "cn_leverage": evaluate_t5_cn_leverage_daily,
    "megacap_relative_signal": evaluate_t18_megacap_relative_signal_monitor,
    "sentiment_dashboard": evaluate_sentiment_dashboard_refresh,
}

def _extract_t5_pipeline_metrics(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Build freeze metrics from T5 ``pipeline_status.json``."""
    out: dict[str, Any] = {"pipeline_steps": extract_t5_pipeline_steps(raw)}
    if "trade_date" in raw:
        out["trade_date"] = raw.get("trade_date")
    return out


def _extract_t18_signal_metrics(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Build freeze metrics from T18 ``latest.json``."""
    from src.dalton.data_jobs.freeze import _strip_volatile_fields

    out: dict[str, Any] = {"date": raw.get("date")}
    rows = raw.get("rows")
    if isinstance(rows, list):
        out["row_count"] = len(rows)
        signals: dict[str, Any] = {}
        for idx, row_item in enumerate(rows):
            if isinstance(row_item, Mapping):
                key = str(row_item.get("ticker") or row_item.get("symbol") or idx)
                signals[key] = _strip_volatile_fields(row_item)
        out["signals"] = signals
    return out


def _extract_t5_unwind_csv_metrics(csv_meta: Mapping[str, Any]) -> dict[str, Any]:
    """Build freeze metrics from T5 ``quant_unwind_signals.csv`` summary metadata."""
    return {
        "quant_unwind_row_count": csv_meta.get("row_count"),
        "quant_unwind_latest_date": csv_meta.get("latest_date"),
    }


ARTIFACT_METRIC_EXTRACTORS: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    "state/cn-leverage/pipeline_status.json": _extract_t5_pipeline_metrics,
    "temp/megacap-relative-signal-monitor/latest.json": _extract_t18_signal_metrics,
}

CSV_METRIC_EXTRACTORS: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    "state/cn-leverage/quant_unwind_signals.csv": _extract_t5_unwind_csv_metrics,
}
