"""Save one reviewed AI-finance earnings signal bundle, ingest it, or read a window.

The model supplies business JSON only. Paths, the interpreter, the embedding
settings, and the API key come from the operator config and the bridge child
environment. The ``window`` action opens the SQLite memory read-only so weekly
reports can consume ingested earnings signals without write locks or keys.
This module does not send a report, write broadcast seen, or schedule a job.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import stat
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

try:
    from scripts.dalton.ai_finance.ai_finance_daily_validate import validate_records
    from scripts.dalton.ai_finance.ai_finance_signal_memory import (
        EMBEDDING_DIM,
        EMBEDDING_MODEL,
        canonical_record,
    )
    from scripts.dalton.ai_finance.alphaengine_earnings_ai_scan import parse_hkt
    from scripts.dalton.bridge_subprocess_env import build_nonarchive_subprocess_env
    from scripts.dalton.market_digest_inputs import ChildResult, run_json_command
except ImportError:
    from ai_finance.ai_finance_daily_validate import validate_records
    from ai_finance.ai_finance_signal_memory import EMBEDDING_DIM, EMBEDDING_MODEL, canonical_record
    from ai_finance.alphaengine_earnings_ai_scan import parse_hkt
    from bridge_subprocess_env import build_nonarchive_subprocess_env
    from market_digest_inputs import ChildResult, run_json_command

PROFILE = "ai-finance-daily"
HKT = ZoneInfo("Asia/Hong_Kong")
SIGNAL_SUBPROCESS_TIMEOUT_SECONDS = 900.0
STATS_SUBPROCESS_TIMEOUT_SECONDS = 60.0
MAX_RESPONSE_BYTES = 128 * 1024
DEFAULT_WINDOW_LIMIT = 50
MAX_WINDOW_LIMIT = 100
MAX_WINDOW_DAYS = 92
_OBJECT_MAX_BYTES = 256 * 1024
# A prepared earnings scan holds at most 80 transcripts.
_EARNINGS_SCAN_MAX = 80
_MAX_RECORDS = 80
_MAX_STRING = 4000
_MAX_DEPTH = 8
_SOURCE_MAX_BYTES = 32 * 1024 * 1024
_STDOUT_LIMIT = 256 * 1024
_STDERR_LIMIT = 64 * 1024
_EMBEDDING_EXCEPTIONS = frozenset({
    "RuntimeError",
    "HTTPError",
    "URLError",
    "TimeoutError",
    "JSONDecodeError",
})
_ACTIONS = frozenset({"save", "ingest", "stats", "window"})
_COMMON_KEYS = frozenset({
    "action",
    "automation_execution_id",
    "owner_user_id",
    "user_id",
    "workspace_id",
    "thread_id",
    "profile",
})
_BATCH_KEYS = _COMMON_KEYS | {"batch_id"}
_SAVE_KEYS = _BATCH_KEYS | {
    "earnings_dispositions",
    "signal_records",
}
# Each daily scan starts a few seconds earlier or later; that is not an uncovered gap.
_START_JITTER = timedelta(minutes=10)
_WINDOW_KEYS = _COMMON_KEYS | {"start_at", "end_at", "offset", "limit"}
_HISTORY_STATUS = frozenset({"empty", "complete", "partial", "none"})
_DIRECTIONS = frozenset({"positive", "negative", "mixed"})
_RESPONSE_STATUS = frozenset({"direct", "partial", "evasive_or_unanswered"})
_SIGNAL_KEYS = frozenset({
    "record_key",
    "source_type",
    "external_id",
    "event_time",
    "title",
    "entity",
    "industry",
    "url",
    "summary",
    "evidence",
    "metrics",
    "signal_types",
    "signal_direction",
    "evidence_status",
    "qa_concern",
    "management_response",
    "management_response_status",
    "tam_mapping",
    "investment_implication",
    "tags",
})
_DISPOSITION_KEYS = frozenset({
    "doc_id",
    "entity",
    "disposition",
    "signal_direction",
    "evidence_status",
    "reason",
    "key_evidence",
    "qa_checked",
})
_FORBIDDEN_KEYS = frozenset({
    "full_text",
    "transcript",
    "content",
    "body",
    "text",
    "document",
    "raw_text",
    "path",
    "state_root",
    "file",
    "db",
    "api_key",
})
_PROFILE_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_GENERATION = re.compile(r"^[a-f0-9]{32}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_DB_THREAD = threading.Lock()
_BATCH_GUARD = threading.Lock()
_BATCH_THREADS: dict[str, threading.Lock] = {}
_MESSAGES = {
    "not_configured": "AI-finance signals are not configured.",
    "config_invalid": "AI-finance config is invalid.",
    "interpreter_not_configured": "AI-finance signal interpreter is not configured.",
    "invalid_request": "The request is not valid.",
    "unknown_field": "Request keys are not allowed.",
    "invalid_action": "action must be save, ingest, stats, or window.",
    "invalid_batch": "batch_id must be a real YYYY-MM-DD business date.",
    "invalid_window": "start_at and end_at must be ISO timestamps with start_at < end_at and span <= 92 days.",
    "invalid_offset": "offset must be a nonnegative integer.",
    "invalid_limit": "limit must be an integer from 1 to 100.",
    "invalid_owner": "owner_user_id must be a canonical UUID.",
    "invalid_identity": "Server run identity is not a canonical UUID.",
    "invalid_automation_execution": "automation_execution_id must be a canonical UUID.",
    "profile_mismatch": "This automation profile is not allowed for this action.",
    "owner_mismatch": "This batch belongs to another owner.",
    "not_found": "The prepared batch is not available.",
    "batch_not_ready": "The prepared batch is not complete.",
    "earnings_failed": "The earnings scan failed for this batch.",
    "legacy_batch_format": "This batch was created before the daily news-only change.",
    "hash_mismatch": "The prepared batch failed the hash check.",
    "clock_inconsistent": "The saved batch clock could not be read.",
    "bundle_invalid": "The signal bundle does not match the prepared batch.",
    "bundle_frozen": "This bundle is frozen because ingest has started.",
    "bundle_missing": "Save a signal bundle before this action.",
    "commit_inconsistent": "The saved signal bundle could not be read.",
    "signal_failed": "The signal operation did not finish.",
    "signal_timeout": "The signal operation did not finish before the timeout.",
    "response_exceeds_bound": "The page does not fit in the response bound.",
    "path_escape": "The signal path is not inside this state root.",
    "not_ready": "The ingested signal bundle is not ready for a report.",
}


def operation_timeout_seconds(action: str) -> float:
    """Outer wait. It is longer than the child timeout so the child is reaped first."""
    if action == "ingest":
        return SIGNAL_SUBPROCESS_TIMEOUT_SECONDS + 15.0
    if action == "stats":
        return STATS_SUBPROCESS_TIMEOUT_SECONDS + 15.0
    return 60.0


def signal_script_path() -> Path:
    """Absolute path of the signal-memory CLI next to this file."""
    return Path(__file__).resolve().parent / "ai_finance" / "ai_finance_signal_memory.py"


def build_signal_subprocess_env(
    base_env: Mapping[str, str],
    *,
    api_key: str | None,
    embedding_model: str,
    embedding_dim: int,
    repo_root: Path,
) -> dict[str, str]:
    """Child environment for the signal CLI.

    The model and dimension are the operator pair. ``GEMINI_API_KEY`` is the
    only secret copied, and only when the bridge already resolved it.
    """
    if embedding_model != EMBEDDING_MODEL or embedding_dim != EMBEDDING_DIM:
        raise ValueError("embedding settings are not the configured pair")
    if not isinstance(repo_root, Path):
        raise ValueError("repo_root is not a path")
    extra = {
        "AI_SIGNAL_EMBEDDING_MODEL": embedding_model,
        "AI_SIGNAL_EMBEDDING_DIM": str(embedding_dim),
    }
    allow: tuple[str, ...] = ()
    if api_key is not None:
        if not isinstance(api_key, str) or not api_key.strip() or "\n" in api_key or "\r" in api_key:
            raise ValueError("api key is not usable")
        extra["GEMINI_API_KEY"] = api_key.strip()
        allow = ("GEMINI_API_KEY",)
    env = build_nonarchive_subprocess_env(
        base_env,
        extra_env=extra,
        allow_keys=allow,
        repo_root=repo_root,
    )
    if env.get("AI_SIGNAL_EMBEDDING_MODEL") != embedding_model:
        raise ValueError("embedding model was not kept")
    if env.get("AI_SIGNAL_EMBEDDING_DIM") != str(embedding_dim):
        raise ValueError("embedding dimension was not kept")
    return env


def kill_owned_group(pid: int | None) -> None:
    """Stop a process group this module started. Other groups are left alone."""
    if not isinstance(pid, int) or pid <= 1:
        return
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, OSError):
        return
    if pgid != pid or pgid <= 1 or pgid == os.getpgrp() or pgid == os.getpid():
        return
    for signum in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, signum)
        except OSError:
            return


def parse_signal_request(body: object) -> dict[str, Any]:
    """Validate one internal signals body."""
    if not isinstance(body, Mapping):
        return _error("invalid_request")
    action = body.get("action")
    if action not in _ACTIONS:
        if set(body) - (_SAVE_KEYS | _WINDOW_KEYS):
            return _error("unknown_field")
        return _error("invalid_action")
    if action == "save":
        allowed = _SAVE_KEYS
    elif action == "window":
        allowed = _WINDOW_KEYS
    else:
        allowed = _BATCH_KEYS
    if set(body) - allowed:
        return _error("unknown_field")
    if action == "save" and set(body) != _SAVE_KEYS:
        return _error("invalid_request")
    if not _COMMON_KEYS <= set(body):
        return _error("invalid_request")
    execution_id = _canonical_uuid(body.get("automation_execution_id"))
    owner = _canonical_uuid(body.get("owner_user_id"))
    user_id = _canonical_uuid(body.get("user_id"))
    workspace_id = _canonical_uuid(body.get("workspace_id"))
    thread_id = _canonical_uuid(body.get("thread_id"))
    if execution_id is None:
        return _error("invalid_automation_execution")
    if owner is None:
        return _error("invalid_owner")
    if user_id is None or workspace_id is None or thread_id is None:
        return _error("invalid_identity")
    profile = body.get("profile")
    if action == "window":
        if not isinstance(profile, str) or _PROFILE_SLUG.fullmatch(profile) is None:
            return _error("profile_mismatch")
        start_dt = parse_window_bound(body.get("start_at"))
        end_dt = parse_window_bound(body.get("end_at"))
        if start_dt is None or end_dt is None or start_dt >= end_dt:
            return _error("invalid_window")
        if end_dt - start_dt > timedelta(days=MAX_WINDOW_DAYS):
            return _error("invalid_window")
        offset = body.get("offset", 0)
        limit = body.get("limit", DEFAULT_WINDOW_LIMIT)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return _error("invalid_offset")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_WINDOW_LIMIT:
            return _error("invalid_limit")
        return {
            "ok": True,
            "action": "window",
            "start_at": start_dt.isoformat(),
            "end_at": end_dt.isoformat(),
            "offset": offset,
            "limit": limit,
            "execution_id": execution_id,
            "owner_user_id": owner,
            "user_id": user_id,
            "workspace_id": workspace_id,
            "thread_id": thread_id,
            "profile": profile,
        }
    if profile != PROFILE:
        return _error("profile_mismatch")
    batch_id = _iso_date(body.get("batch_id"))
    if batch_id is None:
        return _error("invalid_batch")
    parsed: dict[str, Any] = {
        "ok": True,
        "action": action,
        "batch_id": batch_id,
        "execution_id": execution_id,
        "owner_user_id": owner,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "thread_id": thread_id,
        "profile": PROFILE,
    }
    if action == "save":
        for key in ("earnings_dispositions", "signal_records"):
            value = body.get(key)
            if not isinstance(value, dict):
                return _error("bundle_invalid", reason="bundle_invalid")
            parsed[key] = value
    return parsed


def execute_signal(
    parsed: Mapping[str, Any],
    *,
    state_root: Path,
    python_executable: Path | None,
    embedding_model: str,
    embedding_dim: int,
    child_env: Mapping[str, str] | None,
    command: Callable[..., ChildResult] = run_json_command,
    on_spawn: Callable[[int], None] | None = None,
    cancelled: threading.Event | None = None,
) -> dict[str, Any]:
    """Run one signal action.

    ``window`` reads SQLite in read-only mode without holding any write lock
    or requiring an interpreter or embedding key. ``save`` holds the per-date
    signal lock. ``ingest`` and ``stats`` hold the per-date lock, then
    ``ai-signal-memory.lock``.
    """
    if parsed.get("ok") is not True or parsed.get("action") not in _ACTIONS:
        return _error("invalid_request")
    if embedding_model != EMBEDDING_MODEL or embedding_dim != EMBEDDING_DIM:
        return _error("config_invalid")
    root = _require_root(state_root)
    if isinstance(root, dict):
        return root
    action = str(parsed["action"])
    if action == "window":
        return _window_read(root, parsed)
    batch_id = str(parsed["batch_id"])
    locks = root / "locks"
    if locks.exists() and _real_dir(locks) is not True:
        return _error("path_escape")
    preview = _load_prepared(root, batch_id, str(parsed["owner_user_id"]))
    if preview.get("ok") is not True:
        return preview
    if action in {"ingest", "stats"}:
        if not isinstance(python_executable, Path) or not python_executable.is_absolute():
            return _error("interpreter_not_configured")
        if not isinstance(child_env, Mapping):
            return _error("config_invalid")
        if child_env.get("AI_SIGNAL_EMBEDDING_MODEL") != embedding_model:
            return _error("config_invalid")
        if child_env.get("AI_SIGNAL_EMBEDDING_DIM") != str(embedding_dim):
            return _error("config_invalid")
    with _batch_lock(root, batch_id):
        if _cancelled(cancelled):
            return _error("signal_timeout")
        prepared = _load_prepared(root, batch_id, str(parsed["owner_user_id"]))
        if prepared.get("ok") is not True:
            return prepared
        if action == "save":
            return _save(root, parsed, embedding_model, embedding_dim, cancelled, prepared)
        with _db_lock(root):
            if _cancelled(cancelled):
                return _error("signal_timeout")
            if action == "ingest":
                return _ingest(
                    root, parsed, prepared, python_executable, embedding_model,
                    embedding_dim, child_env or {}, command, on_spawn, cancelled,
                )
            return _stats(
                root, parsed, prepared, python_executable, embedding_model,
                embedding_dim, child_env or {}, command, on_spawn, cancelled,
            )


def _window_read(root: Path, parsed: Mapping[str, Any]) -> dict[str, Any]:
    start_dt = parse_hkt(str(parsed["start_at"]))
    end_dt = parse_hkt(str(parsed["end_at"]))
    if start_dt is None or end_dt is None or start_dt >= end_dt:
        return _error("invalid_window")
    offset = int(parsed["offset"])
    limit = int(parsed["limit"])
    missing_windows = _window_missing_spans(root, start_dt, end_dt)
    if isinstance(missing_windows, dict):
        return missing_windows
    db_path = _db_path(root)
    records: list[dict[str, Any]] = []
    try:
        info = db_path.lstat()
    except FileNotFoundError:
        info = None
    except OSError:
        return _error("signal_failed")
    if info is not None:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return _error("path_escape")
        try:
            records = _query_earnings_window_ro(db_path, start_dt, end_dt)
        except sqlite3.Error:
            return _error("signal_failed")
    total = len(records)
    if offset >= total:
        slice_rows: list[dict[str, Any]] = []
        next_offset: int | None = None
    else:
        window_rows = records[offset: offset + limit]
        slice_rows = _fit_window_rows(
            parsed=parsed,
            window_rows=window_rows,
            total=total,
            offset=offset,
            limit=limit,
            missing_windows=missing_windows,
        )
        if slice_rows is None:
            return _error("response_exceeds_bound")
        end_idx = offset + len(slice_rows)
        next_offset = None if end_idx >= total else end_idx
    return {
        "ok": True,
        "action": "window",
        "code": "ok",
        "profile": str(parsed["profile"]),
        "start_at": start_dt.isoformat(),
        "end_at": end_dt.isoformat(),
        "total": total,
        "offset": offset,
        "limit": limit,
        "next_offset": next_offset,
        "complete": next_offset is None,
        "records": slice_rows,
        "missing_windows": missing_windows,
    }


def parse_window_bound(value: object) -> datetime | None:
    """Parse a window timestamp; date-only values are rejected."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 64 or "/" in text:
        return None
    if len(text) == 10:
        return None
    return parse_hkt(text)


def _is_date_only_record(raw_time: str, metrics_json: object) -> bool:
    if isinstance(metrics_json, str) and metrics_json:
        try:
            metrics = json.loads(metrics_json)
        except (TypeError, json.JSONDecodeError):
            metrics = []
        if isinstance(metrics, list) and any(
            (isinstance(item, str) and "source_time_precision=date" in item)
            or (isinstance(item, dict) and item.get("source_time_precision") == "date")
            for item in metrics
        ):
            return True
    return len(raw_time.strip()) == 10


def _query_earnings_window_ro(
    db_path: Path,
    start_dt: datetime,
    end_dt: datetime,
) -> list[dict[str, Any]]:
    uri = f"file:{quote(str(db_path), safe='/')}?mode=ro"
    sql_start = (start_dt.date() - timedelta(days=1)).isoformat()
    sql_end = (end_dt.date() + timedelta(days=2)).isoformat()
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT external_id, entity, industry, event_time, metrics_json,
                      signal_direction, evidence_status, summary, evidence,
                      qa_concern, management_response, management_response_status
               FROM signals
               WHERE source_type = 'earnings'
                 AND event_time >= ?
                 AND event_time < ?
               ORDER BY event_time ASC, external_id ASC""",
            (sql_start, sql_end),
        ).fetchall()
    finally:
        conn.close()
    matched: list[dict[str, Any]] = []
    for row in rows:
        raw_time = str(row["event_time"] or "")
        event_dt = parse_hkt(raw_time)
        if event_dt is None:
            continue
        if _is_date_only_record(raw_time, row["metrics_json"]):
            # Counted at the end of its day, so back-to-back windows neither repeat nor drop it.
            event_dt = event_dt.replace(hour=23, minute=59, second=59)
        if not (start_dt <= event_dt < end_dt):
            continue
        matched.append({
            "doc_id": str(row["external_id"] or ""),
            "company": str(row["entity"] or ""),
            "industry": str(row["industry"] or ""),
            "event_time": raw_time,
            "signal_direction": str(row["signal_direction"] or ""),
            "evidence_status": str(row["evidence_status"] or ""),
            "summary": str(row["summary"] or ""),
            "evidence": str(row["evidence"] or ""),
            "qa_concern": str(row["qa_concern"] or ""),
            "management_response": str(row["management_response"] or ""),
            "management_response_status": str(row["management_response_status"] or ""),
        })
    return matched


def _window_missing_spans(
    root: Path,
    start_dt: datetime,
    end_dt: datetime,
) -> list[dict[str, str]] | dict[str, Any]:
    batches_dir = root / "batches"
    batches_state = _real_dir(batches_dir)
    if batches_state is False:
        return _error("path_escape")
    signals_dir = root / "signals"
    signals_state = _real_dir(signals_dir)
    if signals_state is False:
        return _error("path_escape")
    covered: list[tuple[datetime, datetime]] = []
    failed_spans: list[tuple[datetime, datetime, str]] = []
    if batches_state is True:
        current = start_dt.date() - timedelta(days=1)
        last = end_dt.date() + timedelta(days=1)
        while current <= last:
            day_str = current.isoformat()
            batch_dir = batches_dir / day_str
            dir_state = _real_dir(batch_dir)
            if dir_state is False:
                return _error("path_escape")
            if dir_state is True:
                outcome = _inspect_batch_window(root, batch_dir, day_str)
                if isinstance(outcome, dict) and outcome.get("ok") is False:
                    return outcome
                if outcome is not None:
                    b_start, b_end, reason = outcome
                    c_start = max(b_start, start_dt)
                    c_end = min(b_end, end_dt)
                    if c_start < c_end:
                        if reason is None:
                            covered.append((c_start, c_end))
                        else:
                            failed_spans.append((c_start, c_end, reason))
            current += timedelta(days=1)
    uncovered = _subtract_intervals((start_dt, end_dt), _merge_intervals(covered))
    labeled: list[dict[str, str]] = []
    for u_start, u_end in uncovered:
        labeled.extend(_label_uncovered_span(u_start, u_end, failed_spans))
    return _merge_missing_windows(labeled)


def _inspect_batch_window(
    root: Path,
    batch_dir: Path,
    day_str: str,
) -> tuple[datetime, datetime, str | None] | dict[str, Any] | None:
    metadata = _read_json(batch_dir / "metadata.json")
    if metadata is None:
        return None
    scan = _read_json(batch_dir / "earnings_scan.json")
    window = _extract_batch_window(metadata, scan)
    if window is None:
        return None
    b_start, b_end = window
    stages = metadata.get("stages")
    earnings = stages.get("earnings") if isinstance(stages, dict) else None
    if not isinstance(earnings, dict):
        return (b_start, b_end, "scan_missing")
    status = earnings.get("status")
    if status != "complete":
        reason = f"scan_{status}" if isinstance(status, str) and _TOKEN.fullmatch(status) else "scan_failed"
        return (b_start, b_end, reason)
    if scan is None:
        return (b_start, b_end, "scan_missing")
    coverage = scan.get("coverage")
    if not isinstance(coverage, dict):
        return (b_start, b_end, "coverage_missing")
    counts = [
        coverage.get(key)
        for key in ("search_query_count", "search_query_errors", "fetch_errors", "skipped_due_to_budget", "ai_candidates")
    ]
    if any(isinstance(value, bool) or not isinstance(value, int) for value in counts):
        return (b_start, b_end, "coverage_missing")
    q_count, q_errors, fetch_errors, skipped, ai_candidates = counts
    if q_errors > 0 or q_count == 0:
        return (b_start, b_end, "search_all_failed" if q_errors >= q_count else "search_partial_failed")
    if fetch_errors > 0:
        return (b_start, b_end, "fetch_errors")
    if skipped > 0:
        return (b_start, b_end, "budget_skipped")
    if ai_candidates > 0:
        signal_batch_dir = root / "signals" / day_str
        if _real_dir(signal_batch_dir) is False:
            return _error("path_escape")
        commit = _read_json(_commit_path(root, day_str)) if _real_dir(signal_batch_dir) is True else None
        if not isinstance(commit, dict) or commit.get("status") != "ingested":
            return (b_start, b_end, "not_ingested")
    return (b_start, b_end, None)


def _extract_batch_window(
    metadata: Mapping[str, Any],
    scan: Mapping[str, Any] | None,
) -> tuple[datetime, datetime] | None:
    for source in (metadata.get("window"), scan.get("window") if isinstance(scan, Mapping) else None):
        if not isinstance(source, Mapping):
            continue
        start_dt = parse_hkt(source.get("start"))
        end_dt = parse_hkt(source.get("end"))
        if start_dt is not None and end_dt is not None and start_dt < end_dt:
            return (start_dt, end_dt)
    return None


def _merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + _START_JITTER:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _subtract_intervals(
    base: tuple[datetime, datetime],
    covered: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    remaining: list[tuple[datetime, datetime]] = []
    cursor, end = base
    for c_start, c_end in covered:
        if c_end <= cursor:
            continue
        if c_start >= end:
            break
        if c_start > cursor:
            remaining.append((cursor, c_start))
        cursor = max(cursor, c_end)
    if cursor < end:
        remaining.append((cursor, end))
    return remaining


def _label_uncovered_span(
    u_start: datetime,
    u_end: datetime,
    failed_spans: list[tuple[datetime, datetime, str]],
) -> list[dict[str, str]]:
    relevant = sorted(
        (
            (max(f_start, u_start), min(f_end, u_end), reason)
            for f_start, f_end, reason in failed_spans
            if f_end > u_start and f_start < u_end
        ),
        key=lambda item: (item[0], item[1]),
    )
    out: list[dict[str, str]] = []
    cursor = u_start
    for f_start, f_end, reason in relevant:
        if f_end <= cursor:
            continue
        if f_start > cursor:
            out.append({"start_at": cursor.isoformat(), "end_at": f_start.isoformat(), "reason": "not_prepared"})
        out.append({"start_at": max(cursor, f_start).isoformat(), "end_at": f_end.isoformat(), "reason": reason})
        cursor = max(cursor, f_end)
    if cursor < u_end:
        out.append({"start_at": cursor.isoformat(), "end_at": u_end.isoformat(), "reason": "not_prepared"})
    return out


def _merge_missing_windows(items: list[dict[str, str]]) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    for item in items:
        if (
            merged
            and merged[-1]["end_at"] == item["start_at"]
            and merged[-1]["reason"] == item["reason"]
        ):
            merged[-1]["end_at"] = item["end_at"]
        else:
            merged.append(dict(item))
    return merged


def _fit_window_rows(
    *,
    parsed: Mapping[str, Any],
    window_rows: list[dict[str, Any]],
    total: int,
    offset: int,
    limit: int,
    missing_windows: list[dict[str, str]],
) -> list[dict[str, Any]] | None:
    def _build(count: int) -> dict[str, Any]:
        end_idx = offset + count
        nxt = None if end_idx >= total else end_idx
        return {
            "ok": True,
            "action": "window",
            "code": "ok",
            "profile": str(parsed["profile"]),
            "start_at": str(parsed["start_at"]),
            "end_at": str(parsed["end_at"]),
            "total": total,
            "offset": offset,
            "limit": limit,
            "next_offset": nxt,
            "complete": nxt is None,
            "records": window_rows[:count],
            "missing_windows": missing_windows,
        }

    lo = 0
    hi = len(window_rows)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(_encode(_build(mid))) <= MAX_RESPONSE_BYTES:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if window_rows and best == 0:
        return None
    return window_rows[:best]


def _save(
    root: Path,
    parsed: Mapping[str, Any],
    embedding_model: str,
    embedding_dim: int,
    cancelled: threading.Event | None,
    prepared: Mapping[str, Any],
) -> dict[str, Any]:
    checked = _check_bundle(
        parsed["earnings_dispositions"],
        parsed["signal_records"],
        prepared,
    )
    if checked.get("ok") is not True:
        return checked
    digest = str(checked["bundle_hash"])
    current = _read_commit(root, str(parsed["batch_id"]))
    if isinstance(current, dict) and current.get("ok") is False:
        return current
    if isinstance(current, dict):
        if current["manifest_sha256"] != prepared["manifest_sha256"]:
            return _error("hash_mismatch", batch_id=parsed["batch_id"])
        if current["owner_user_id"] != parsed["owner_user_id"] or current["profile"] != PROFILE:
            return _error("owner_mismatch", batch_id=parsed["batch_id"])
        if current["status"] in {"ingesting", "ingested"} and current["bundle_hash"] != digest:
            return _error("bundle_frozen", batch_id=parsed["batch_id"], status=current["status"])
        if current["bundle_hash"] == digest and _files_match(root, current):
            return _save_summary(parsed, current, reused=True)
        if current["status"] != "open":
            return _error("commit_inconsistent", batch_id=parsed["batch_id"], status=current["status"])
    if _cancelled(cancelled):
        return _error("signal_timeout")
    generation = uuid.uuid4().hex
    directory = _generation_dir(root, str(parsed["batch_id"]), generation)
    if isinstance(directory, dict):
        return directory
    _atomic_write(directory / "earnings_dispositions.json", checked["earnings_bytes"])
    _atomic_write(directory / "signal_records.json", checked["signal_bytes"])
    document = {
        "schema": 1,
        "batch_id": parsed["batch_id"],
        "owner_user_id": parsed["owner_user_id"],
        "profile": PROFILE,
        "manifest_sha256": prepared["manifest_sha256"],
        "bundle_hash": digest,
        "generation": generation,
        "status": "open",
        "embedding_model": embedding_model,
        "embedding_dim": embedding_dim,
        "outcome_sha256": None,
    }
    _atomic_write(_commit_path(root, str(parsed["batch_id"])), _canonical(document))
    return _save_summary(parsed, document, reused=False, counts=checked["counts"])


def _ingest(
    root: Path,
    parsed: Mapping[str, Any],
    prepared: Mapping[str, Any],
    python_executable: Path | None,
    embedding_model: str,
    embedding_dim: int,
    child_env: Mapping[str, str],
    command: Callable[..., ChildResult],
    on_spawn: Callable[[int], None] | None,
    cancelled: threading.Event | None,
) -> dict[str, Any]:
    current = _require_bundle(root, parsed, prepared)
    if current.get("ok") is False:
        return current
    saved = _load_outcome(root, current)
    if (
        current["status"] == "ingested"
        and saved is not None
        and not _outcome_has_embedding_errors(saved)
    ):
        return _ingest_summary(parsed, current, saved, reused=True)
    if (
        current["status"] == "ingesting"
        and saved is not None
        and _adopt_written_outcome(current, saved)
    ):
        updated = dict(current)
        updated["status"] = "ingested"
        updated["outcome_sha256"] = saved["file_sha256"]
        if not _replace_commit(root, current, updated):
            return _error("commit_inconsistent", batch_id=parsed["batch_id"])
        return _ingest_summary(parsed, updated, saved, reused=True)
    if (
        current["status"] == "ingested"
        and saved is not None
        and _outcome_has_embedding_errors(saved)
    ):
        if _cancelled(cancelled):
            return _error("signal_timeout")
        cleared = dict(current)
        cleared["status"] = "ingesting"
        cleared["outcome_sha256"] = None
        if not _replace_commit(root, current, cleared):
            return _error("commit_inconsistent", batch_id=parsed["batch_id"])
        reread = _read_commit(root, str(parsed["batch_id"]))
        if (
            not isinstance(reread, dict)
            or reread.get("status") != "ingesting"
            or reread.get("outcome_sha256") is not None
            or reread.get("bundle_hash") != current["bundle_hash"]
            or reread.get("generation") != current["generation"]
        ):
            return _error("commit_inconsistent", batch_id=parsed["batch_id"])
        current = reread
    elif current["status"] == "open":
        frozen = dict(current)
        frozen["status"] = "ingesting"
        if _cancelled(cancelled):
            return _error("signal_timeout")
        if not _replace_commit(root, current, frozen):
            return _error("commit_inconsistent", batch_id=parsed["batch_id"])
        reread = _read_commit(root, str(parsed["batch_id"]))
        if not isinstance(reread, dict) or reread.get("status") != "ingesting":
            return _error("commit_inconsistent", batch_id=parsed["batch_id"])
        current = reread
    if current["status"] != "ingesting":
        return _error("commit_inconsistent", batch_id=parsed["batch_id"], status=current["status"])
    if _cancelled(cancelled):
        return _error("signal_timeout")
    directory = _existing_generation(root, current)
    if isinstance(directory, dict):
        return directory
    signal_input = str(directory / "signal_records.json")
    db_path = str(_db_path(root))
    ingest_argv = _argv(python_executable, "--db", db_path, "ingest", "--input", signal_input)
    if isinstance(ingest_argv, dict):
        return ingest_argv
    ingest_child = _run_child(
        command, ingest_argv, child_env, SIGNAL_SUBPROCESS_TIMEOUT_SECONDS, on_spawn,
    )
    if ingest_child.get("ok") is not True:
        return ingest_child
    ingest_body = _parse_ingest(ingest_child.get("stdout"))
    if ingest_body.get("ok") is not True:
        return ingest_body
    if _cancelled(cancelled):
        return _error("signal_timeout")
    stats_argv = _argv(python_executable, "--db", db_path, "stats")
    if isinstance(stats_argv, dict):
        return stats_argv
    stats_child = _run_child(
        command, stats_argv, child_env, STATS_SUBPROCESS_TIMEOUT_SECONDS, on_spawn,
    )
    if stats_child.get("ok") is not True:
        return stats_child
    stats_body = _parse_stats(stats_child.get("stdout"))
    if stats_body.get("ok") is not True:
        return stats_body
    if _cancelled(cancelled):
        return _error("signal_timeout")
    outcome = {
        "schema": 1,
        "bundle_hash": current["bundle_hash"],
        "embedding_model": embedding_model,
        "embedding_dim": embedding_dim,
        "ingest": ingest_body["ingest"],
        "stats": stats_body["stats"],
    }
    raw = _canonical(outcome)
    _atomic_write(directory / "outcome.json", raw)
    updated = dict(current)
    updated["status"] = "ingested"
    updated["outcome_sha256"] = hashlib.sha256(raw).hexdigest()
    if not _replace_commit(root, current, updated):
        return _error("commit_inconsistent", batch_id=parsed["batch_id"])
    return _ingest_summary(parsed, updated, outcome, reused=False)


def _stats(
    root: Path,
    parsed: Mapping[str, Any],
    prepared: Mapping[str, Any],
    python_executable: Path | None,
    embedding_model: str,
    embedding_dim: int,
    child_env: Mapping[str, str],
    command: Callable[..., ChildResult],
    on_spawn: Callable[[int], None] | None,
    cancelled: threading.Event | None,
) -> dict[str, Any]:
    del embedding_model, embedding_dim
    current = _require_bundle(root, parsed, prepared)
    if current.get("ok") is False:
        return current
    saved = _load_outcome(root, current)
    if current["status"] == "ingested" and saved is not None:
        return _stats_summary(parsed, current, saved["stats"], reused=True)
    if _cancelled(cancelled):
        return _error("signal_timeout")
    argv = _argv(python_executable, "--db", str(_db_path(root)), "stats")
    if isinstance(argv, dict):
        return argv
    child = _run_child(command, argv, child_env, STATS_SUBPROCESS_TIMEOUT_SECONDS, on_spawn)
    if child.get("ok") is not True:
        return child
    stats_body = _parse_stats(child.get("stdout"))
    if stats_body.get("ok") is not True:
        return stats_body
    return _stats_summary(parsed, current, stats_body["stats"], reused=False)


def _check_bundle(
    earnings: Mapping[str, Any],
    signals: Mapping[str, Any],
    prepared: Mapping[str, Any],
) -> dict[str, Any]:
    earnings_records = _records(earnings)
    signal_records = _records(signals)
    if isinstance(earnings_records, dict):
        return earnings_records
    if isinstance(signal_records, dict):
        return signal_records
    disposition_error = _check_dispositions(earnings_records)
    if disposition_error is not None:
        return disposition_error
    field_error = _check_signal_fields(signal_records)
    if field_error is not None:
        return field_error
    earnings_bytes = _canonical({"records": earnings_records})
    signal_bytes = _canonical({"records": signal_records})
    for blob in (earnings_bytes, signal_bytes):
        if len(blob) > _OBJECT_MAX_BYTES:
            return _error("bundle_invalid", reason="bundle_oversize")
    with tempfile.TemporaryDirectory(prefix="ai-finance-signals-") as temporary:
        root = Path(temporary)
        scan = root / "earnings_scan.json"
        dispositions = root / "earnings_dispositions.json"
        signal_path = root / "signal_records.json"
        scan.write_bytes(prepared["earnings_bytes"])
        dispositions.write_bytes(earnings_bytes)
        signal_path.write_bytes(signal_bytes)
        violations: list[str] = []
        validate_records(scan, dispositions, signal_path, violations)
    if violations:
        return _error("bundle_invalid", reason=_reason(violations))
    return {
        "ok": True,
        "bundle_hash": _bundle_hash(earnings_bytes, signal_bytes),
        "earnings_bytes": earnings_bytes,
        "signal_bytes": signal_bytes,
        "counts": {
            "earnings_dispositions": len(earnings_records),
            "signal_records": len(signal_records),
        },
    }


def _check_dispositions(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Validate one disposition and its structured metadata per scanned transcript."""
    if len(records) > _EARNINGS_SCAN_MAX:
        return _error("bundle_invalid", reason="bundle_oversize")
    for record in records:
        if _contains_forbidden_key(record):
            return _error("bundle_invalid", reason="transcript_rejected")
        if set(record) - _DISPOSITION_KEYS or not {"doc_id", "disposition"} <= set(record):
            return _error("bundle_invalid", reason="bundle_invalid")
        doc_id = record.get("doc_id")
        if (
            not isinstance(doc_id, str)
            or not doc_id.strip()
            or len(doc_id) > 128
            or doc_id != doc_id.strip()
            or ".." in doc_id
            or "/" in doc_id
            or "\\" in doc_id
            or "\x00" in doc_id
        ):
            return _error("bundle_invalid", reason="bundle_invalid")
        if record.get("disposition") not in {"signal", "watchlist", "reject"}:
            return _error("bundle_invalid", reason="bundle_invalid")
        if "signal_direction" in record and record.get("signal_direction") not in _DIRECTIONS:
            return _error("bundle_invalid", reason="bundle_invalid")
        if "qa_checked" in record and type(record.get("qa_checked")) is not bool:
            return _error("bundle_invalid", reason="bundle_invalid")
        for key in ("entity", "evidence_status", "reason", "key_evidence"):
            if key not in record:
                continue
            value = record.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > _MAX_STRING or "\x00" in value:
                return _error("bundle_invalid", reason="bundle_invalid")
    return None


def _check_signal_fields(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    if len(records) > _EARNINGS_SCAN_MAX:
        return _error("bundle_invalid", reason="bundle_oversize")
    for record in records:
        if _contains_forbidden_key(record):
            return _error("bundle_invalid", reason="transcript_rejected")
        if set(record) - _SIGNAL_KEYS:
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if record.get("source_type") != "earnings":
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if record.get("signal_direction") not in _DIRECTIONS:
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if not isinstance(record.get("investment_implication"), str) or not record["investment_implication"].strip():
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if not isinstance(record.get("tam_mapping"), str) or not record["tam_mapping"].strip():
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if not isinstance(record.get("summary"), str) or not record["summary"].strip():
            return _error("bundle_invalid", reason="signal_fields_invalid")
        external_id = record.get("external_id")
        if (
            not isinstance(external_id, str)
            or not external_id
            or external_id != external_id.strip()
            or len(external_id) > 128
            or ".." in external_id
            or "/" in external_id
            or "\\" in external_id
            or "\x00" in external_id
        ):
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if _parse_instant(record.get("event_time")) is None:
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if "url" in record and record["url"] not in ("", None) and not _https_url(record.get("url")):
            return _error("bundle_invalid", reason="signal_fields_invalid")
        concern = record.get("qa_concern")
        response = record.get("management_response")
        status = record.get("management_response_status")
        if not isinstance(concern, str) or not isinstance(response, str) or not isinstance(status, str):
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if (
            len(concern) > _MAX_STRING
            or len(response) > _MAX_STRING
            or "\x00" in concern
            or "\x00" in response
        ):
            return _error("bundle_invalid", reason="signal_fields_invalid")
        if status == "":
            if concern != "" or response != "":
                return _error("bundle_invalid", reason="signal_fields_invalid")
        elif status not in _RESPONSE_STATUS or not concern.strip():
            return _error("bundle_invalid", reason="signal_fields_invalid")
        elif status != "evasive_or_unanswered" and not response.strip():
            return _error("bundle_invalid", reason="signal_fields_invalid")
        try:
            canonical = canonical_record(dict(record))
        except (TypeError, ValueError):
            return _error("bundle_invalid", reason="signal_fields_invalid")
        expected = f"earnings:{external_id}"
        if record.get("record_key") != expected or canonical["record_key"] != expected:
            return _error("bundle_invalid", reason="record_key_invalid")
        if canonical["signal_direction"] not in _DIRECTIONS:
            return _error("bundle_invalid", reason="signal_fields_invalid")
    return None


def _records(value: Mapping[str, Any]) -> list[dict[str, Any]] | dict[str, Any]:
    if set(value) != {"records"} or not isinstance(value.get("records"), list):
        return _error("bundle_invalid", reason="bundle_invalid")
    rows = value["records"]
    if len(rows) > _MAX_RECORDS:
        return _error("bundle_invalid", reason="bundle_oversize")
    cleaned: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or not _json_safe(row):
            return _error("bundle_invalid", reason="bundle_invalid")
        if _contains_forbidden_key(row):
            return _error("bundle_invalid", reason="transcript_rejected")
        cleaned.append(row)
    return cleaned


def _load_prepared(root: Path, batch_id: str, owner_user_id: str) -> dict[str, Any]:
    clock = _read_clock(root / "batch_clocks" / f"{batch_id}.json", batch_id)
    if clock.get("ok") is not True:
        return clock
    if clock["owner_user_id"] != owner_user_id:
        return _error("owner_mismatch", batch_id=batch_id)
    if clock["profile"] != PROFILE:
        return _error("profile_mismatch", batch_id=batch_id)
    batch_dir = root / "batches" / batch_id
    if _real_dir(batch_dir) is False:
        return _error("not_found", batch_id=batch_id)
    metadata = _read_json(batch_dir / "metadata.json")
    if metadata is None or metadata.get("schema") != 1 or metadata.get("batch_id") != batch_id:
        return _error("hash_mismatch", batch_id=batch_id)
    stages = metadata.get("stages")
    if isinstance(stages, dict) and "github" in stages:
        return _error("legacy_batch_format", batch_id=batch_id)
    if not isinstance(stages, dict):
        return _error("hash_mismatch", batch_id=batch_id)
    earnings_stage = stages.get("earnings")
    if isinstance(earnings_stage, dict) and earnings_stage.get("status") == "failed":
        return _error("earnings_failed", batch_id=batch_id, started_at=clock["started_at"].isoformat())
    manifest_sha = metadata.get("manifest_sha256")
    manifest_raw = _read_named(batch_dir, "manifest.json")
    if not isinstance(manifest_sha, str) or _HEX64.fullmatch(manifest_sha) is None or manifest_raw is None:
        return _error("hash_mismatch", batch_id=batch_id)
    if hashlib.sha256(manifest_raw).hexdigest() != manifest_sha:
        return _error("hash_mismatch", batch_id=batch_id)
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return _error("hash_mismatch", batch_id=batch_id)
    if not isinstance(manifest, dict) or manifest.get("batch_id") != batch_id:
        return _error("hash_mismatch", batch_id=batch_id)
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        return _error("hash_mismatch", batch_id=batch_id)
    earnings_raw = _hashed_artifact(
        batch_dir, earnings_stage, artifacts.get("earnings_scan"), "earnings_scan.json",
    )
    if isinstance(earnings_raw, dict):
        return earnings_raw
    try:
        earnings = json.loads(earnings_raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return _error("hash_mismatch", batch_id=batch_id)
    if not isinstance(earnings, dict):
        return _error("hash_mismatch", batch_id=batch_id)
    return {
        "ok": True,
        "manifest_sha256": manifest_sha,
        "earnings_bytes": earnings_raw,
        "started_at": clock["started_at"].isoformat(),
    }


def _hashed_artifact(
    directory: Path,
    stage: object,
    artifact: object,
    filename: str,
) -> bytes | dict[str, Any]:
    if not isinstance(stage, dict) or not isinstance(artifact, dict):
        return _error("hash_mismatch")
    if stage.get("status") != "complete" or stage.get("artifact") != filename:
        return _error("batch_not_ready")
    if artifact.get("path") != filename or artifact.get("sha256") != stage.get("sha256"):
        return _error("hash_mismatch")
    raw = _read_named(directory, filename)
    digest = stage.get("sha256")
    if raw is None or not isinstance(digest, str) or hashlib.sha256(raw).hexdigest() != digest:
        return _error("hash_mismatch")
    return raw


def _read_clock(path: Path, batch_id: str) -> dict[str, Any]:
    raw = _read_file(path, max_bytes=64 * 1024)
    if raw is None:
        return _error("not_found", batch_id=batch_id)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return _error("clock_inconsistent", batch_id=batch_id)
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("batch_id") != batch_id:
        return _error("clock_inconsistent", batch_id=batch_id)
    if data.get("profile") != PROFILE:
        return _error("clock_inconsistent", batch_id=batch_id)
    started = _parse_instant(data.get("started_at"))
    scheduled = _parse_instant(data.get("scheduled_at"))
    owner = _canonical_uuid(data.get("owner_user_id"))
    execution_id = _canonical_uuid(data.get("first_execution_id"))
    if started is None or scheduled is None or owner is None or execution_id is None:
        return _error("clock_inconsistent", batch_id=batch_id)
    if started.astimezone(HKT).date() != scheduled.astimezone(HKT).date():
        return _error("clock_inconsistent", batch_id=batch_id)
    if started.astimezone(HKT).date().isoformat() != batch_id:
        return _error("clock_inconsistent", batch_id=batch_id)
    return {"ok": True, "owner_user_id": owner, "profile": PROFILE, "started_at": started}


def _require_bundle(
    root: Path,
    parsed: Mapping[str, Any],
    prepared: Mapping[str, Any],
) -> dict[str, Any]:
    current = _read_commit(root, str(parsed["batch_id"]))
    if current is None:
        return _error("bundle_missing", batch_id=parsed["batch_id"])
    if current.get("ok") is False:
        return current
    if current["manifest_sha256"] != prepared["manifest_sha256"]:
        return _error("hash_mismatch", batch_id=parsed["batch_id"])
    if current["owner_user_id"] != parsed["owner_user_id"] or current["profile"] != PROFILE:
        return _error("owner_mismatch", batch_id=parsed["batch_id"])
    if current["embedding_model"] != EMBEDDING_MODEL or current["embedding_dim"] != EMBEDDING_DIM:
        return _error("config_invalid", batch_id=parsed["batch_id"])
    return current


def _read_commit(root: Path, batch_id: str) -> dict[str, Any] | None:
    path = _commit_path(root, batch_id)
    raw = _read_file(path, max_bytes=64 * 1024)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return _error("commit_inconsistent", batch_id=batch_id)
    if not _commit_shape(data, batch_id):
        return _error("commit_inconsistent", batch_id=batch_id)
    data["_sha256"] = hashlib.sha256(raw).hexdigest()
    return data


def _commit_shape(data: object, batch_id: str) -> bool:
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("batch_id") != batch_id:
        return False
    if data.get("profile") != PROFILE or data.get("status") not in {"open", "ingesting", "ingested"}:
        return False
    if _canonical_uuid(data.get("owner_user_id")) is None:
        return False
    if not isinstance(data.get("generation"), str) or _GENERATION.fullmatch(data["generation"]) is None:
        return False
    for key in ("manifest_sha256", "bundle_hash"):
        if not isinstance(data.get(key), str) or _HEX64.fullmatch(data[key]) is None:
            return False
    outcome_sha = data.get("outcome_sha256")
    if outcome_sha is not None and (not isinstance(outcome_sha, str) or _HEX64.fullmatch(outcome_sha) is None):
        return False
    if data.get("embedding_model") != EMBEDDING_MODEL or data.get("embedding_dim") != EMBEDDING_DIM:
        return False
    return True


def _replace_commit(root: Path, current: Mapping[str, Any], updated: Mapping[str, Any]) -> bool:
    path = _commit_path(root, str(current["batch_id"]))
    raw = _read_file(path, max_bytes=64 * 1024)
    if raw is None or hashlib.sha256(raw).hexdigest() != current.get("_sha256"):
        return False
    document = {key: value for key, value in updated.items() if key != "_sha256"}
    _atomic_write(path, _canonical(document))
    refreshed = _read_commit(root, str(current["batch_id"]))
    if not isinstance(refreshed, dict) or refreshed.get("ok") is False:
        return False
    return refreshed["generation"] == document["generation"] and refreshed["status"] == document["status"]


def _files_match(root: Path, current: Mapping[str, Any]) -> bool:
    directory = _existing_generation(root, current)
    if isinstance(directory, dict):
        return False
    earnings = _read_file(directory / "earnings_dispositions.json", max_bytes=_OBJECT_MAX_BYTES)
    signals = _read_file(directory / "signal_records.json", max_bytes=_OBJECT_MAX_BYTES)
    if earnings is None or signals is None:
        return False
    return _bundle_hash(earnings, signals) == current["bundle_hash"]


def _outcome_has_embedding_errors(outcome: Mapping[str, Any]) -> bool:
    ingest = outcome.get("ingest")
    if not isinstance(ingest, dict):
        return False
    errors = ingest.get("embedding_errors")
    return isinstance(errors, list) and bool(errors)


def _adopt_written_outcome(current: Mapping[str, Any], outcome: Mapping[str, Any]) -> bool:
    if current.get("outcome_sha256") == outcome.get("file_sha256"):
        return True
    return not _outcome_has_embedding_errors(outcome)


def _load_outcome(root: Path, current: Mapping[str, Any]) -> dict[str, Any] | None:
    digest = current.get("outcome_sha256")
    directory = _existing_generation(root, current)
    if isinstance(directory, dict):
        return None
    raw = _read_file(directory / "outcome.json", max_bytes=_OBJECT_MAX_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema") != 1:
        return None
    if data.get("bundle_hash") != current["bundle_hash"]:
        return None
    if data.get("embedding_model") != EMBEDDING_MODEL or data.get("embedding_dim") != EMBEDDING_DIM:
        return None
    ingest = data.get("ingest")
    stats = data.get("stats")
    if not isinstance(ingest, dict) or not isinstance(stats, dict):
        return None
    if _public_ingest(ingest) is None or _public_stats(stats) is None:
        return None
    file_sha = hashlib.sha256(raw).hexdigest()
    if isinstance(digest, str) and file_sha != digest:
        return None
    data["ingest"] = _public_ingest(ingest)
    data["stats"] = _public_stats(stats)
    data["file_sha256"] = file_sha
    return data


def _run_child(
    command: Callable[..., ChildResult],
    argv: list[str],
    child_env: Mapping[str, str],
    timeout: float,
    on_spawn: Callable[[int], None] | None,
) -> dict[str, Any]:
    try:
        result = command(
            argv,
            env={str(key): str(value) for key, value in child_env.items()},
            timeout_seconds=timeout,
            stdout_limit_bytes=_STDOUT_LIMIT,
            stderr_limit_bytes=_STDERR_LIMIT,
            on_spawn=on_spawn,
            input_bytes=None,
        )
    except Exception:
        return _error("signal_failed")
    if not isinstance(result, ChildResult):
        return _error("signal_failed")
    if result.timed_out:
        return _error("signal_timeout")
    if result.returncode != 0 or result.still_running or result.stdout_truncated or result.stderr_truncated:
        return _error("signal_failed")
    return {"ok": True, "stdout": result.stdout}


def _argv(python_executable: Path | None, *parts: str) -> list[str] | dict[str, Any]:
    script = signal_script_path()
    if (
        not isinstance(python_executable, Path)
        or not python_executable.is_absolute()
        or not python_executable.is_file()
        or not script.is_file()
        or script.is_symlink()
    ):
        return _error("interpreter_not_configured")
    argv = [str(python_executable), str(script), *parts]
    if any(not isinstance(item, str) or not item or "\x00" in item for item in argv):
        return _error("signal_failed")
    return argv


def _parse_ingest(raw: object) -> dict[str, Any]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except json.JSONDecodeError:
        return _error("signal_failed")
    public = _public_ingest(data)
    if public is None:
        return _error("signal_failed")
    return {"ok": True, "ingest": public}


def _parse_stats(raw: object) -> dict[str, Any]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except json.JSONDecodeError:
        return _error("signal_failed")
    public = _public_stats(data)
    if public is None:
        return _error("signal_failed")
    return {"ok": True, "stats": public}


def _public_ingest(data: object) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    inserted = data.get("inserted")
    updated = data.get("updated")
    errors = data.get("embedding_errors")
    if isinstance(inserted, bool) or not isinstance(inserted, int) or inserted < 0:
        return None
    if isinstance(updated, bool) or not isinstance(updated, int) or updated < 0:
        return None
    if not isinstance(errors, list) or any(not _safe_embedding_error(item) for item in errors):
        return None
    return {"inserted": inserted, "updated": updated, "embedding_errors": list(errors)}


def _public_stats(data: object) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    if data.get("configured_embedding_model") != EMBEDDING_MODEL:
        return None
    if data.get("configured_embedding_dim") != EMBEDDING_DIM:
        return None
    if data.get("embedding_status") not in _HISTORY_STATUS:
        return None
    signals = data.get("signals")
    embedded = data.get("embedded_signals")
    any_embedded = data.get("embedded_signals_any_model")
    coverage = data.get("embedding_coverage_pct")
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (signals, embedded, any_embedded)):
        return None
    if isinstance(coverage, bool) or not isinstance(coverage, (int, float)) or not math.isfinite(float(coverage)):
        return None
    by_source = _count_map(data.get("signals_by_source"))
    by_direction = _count_map(data.get("signals_by_direction"))
    if by_source is None or by_direction is None:
        return None
    return {
        "signals": signals,
        "embedded_signals": embedded,
        "embedded_signals_any_model": any_embedded,
        "embedding_status": data["embedding_status"],
        "embedding_coverage_pct": float(coverage),
        "configured_embedding_model": EMBEDDING_MODEL,
        "configured_embedding_dim": EMBEDDING_DIM,
        "signals_by_source": by_source,
        "signals_by_direction": by_direction,
    }


def _count_map(value: object) -> dict[str, int] | None:
    if not isinstance(value, dict) or len(value) > 16:
        return None
    cleaned: dict[str, int] = {}
    for key, count in value.items():
        if not isinstance(key, str) or _TOKEN.fullmatch(key) is None:
            return None
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        cleaned[key] = count
    return cleaned


def _embedding_record_key(record: str) -> bool:
    """Earnings key prefixed onto an exception class by the signal CLI."""
    if len(record) > 4000 or "\x00" in record or "\\" in record or "\n" in record or "\r" in record:
        return False
    if record.startswith("earnings:"):
        external_id = record[len("earnings:"):]
        return (
            bool(external_id)
            and external_id == external_id.strip()
            and len(external_id) <= 128
            and ".." not in external_id
            and "/" not in external_id
            and "\\" not in external_id
        )
    return False


def _safe_embedding_error(value: object) -> bool:
    """Accept only ``{record_key}: {ExceptionClass}`` from the signal CLI."""
    if not isinstance(value, str) or "\n" in value or "\r" in value or "\\" in value or "\x00" in value:
        return False
    record, separator, kind = value.rpartition(": ")
    if separator != ": " or kind not in _EMBEDDING_EXCEPTIONS:
        return False
    return _embedding_record_key(record)


def _save_summary(
    parsed: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    reused: bool,
    counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "ok": True,
        "action": "save",
        "code": "ok",
        "batch_id": parsed["batch_id"],
        "profile": PROFILE,
        "bundle_hash": current["bundle_hash"],
        "manifest_sha256": current["manifest_sha256"],
        "status": current["status"],
        "embedding_model": EMBEDDING_MODEL,
        "embedding_dim": EMBEDDING_DIM,
        "reused": reused,
    }
    if counts is not None:
        summary["record_counts"] = dict(counts)
    return summary


def _ingest_summary(
    parsed: Mapping[str, Any],
    current: Mapping[str, Any],
    outcome: Mapping[str, Any],
    *,
    reused: bool,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "ok": True,
        "action": "ingest",
        "code": "ok",
        "batch_id": parsed["batch_id"],
        "profile": PROFILE,
        "bundle_hash": current["bundle_hash"],
        "manifest_sha256": current["manifest_sha256"],
        "status": current["status"],
        "embedding_model": EMBEDDING_MODEL,
        "embedding_dim": EMBEDDING_DIM,
        "reused": reused,
    }
    summary.update(outcome["ingest"])
    summary.update({
        "signals": outcome["stats"]["signals"],
        "embedded_signals": outcome["stats"]["embedded_signals"],
        "embedding_status": outcome["stats"]["embedding_status"],
        "embedding_coverage_pct": outcome["stats"]["embedding_coverage_pct"],
        "configured_embedding_model": EMBEDDING_MODEL,
        "configured_embedding_dim": EMBEDDING_DIM,
    })
    return summary


def _stats_summary(
    parsed: Mapping[str, Any],
    current: Mapping[str, Any],
    stats: Mapping[str, Any],
    *,
    reused: bool,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "ok": True,
        "action": "stats",
        "code": "ok",
        "batch_id": parsed["batch_id"],
        "profile": PROFILE,
        "bundle_hash": current["bundle_hash"],
        "status": current["status"],
        "reused": reused,
    }
    summary.update(dict(stats))
    return summary


def _reason(violations: list[str]) -> str:
    text = "\n".join(violations)
    if "one-to-one" in text or "disposition count" in text or "ai_candidates" in text:
        return "disposition_mismatch"
    if "watchlist or reject" in text:
        return "blocked_signal"
    if "duplicate" in text:
        return "duplicate_record"
    if "source_type" in text or "signal record" in text:
        return "signal_fields_invalid"
    return "bundle_invalid"


def _bundle_hash(earnings: bytes, signals: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(b"earnings_dispositions\n")
    digest.update(earnings)
    digest.update(b"\nsignal_records\n")
    digest.update(signals)
    return digest.hexdigest()


def _contains_forbidden_key(value: object) -> bool:
    """Reject a transcript or path hiding under any nested field name."""
    if isinstance(value, dict):
        if _FORBIDDEN_KEYS & set(value):
            return True
        return any(_contains_forbidden_key(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_forbidden_key(item) for item in value)
    return False


def _https_url(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("https://") or len(value) > 500:
        return False
    return not any(mark in value for mark in ("\n", "\r", "\x00", "@", "\\"))


def _json_safe(value: object, depth: int = 0) -> bool:
    if depth > _MAX_DEPTH:
        return False
    if value is None or type(value) is bool:
        return True
    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= _MAX_STRING and "\x00" not in value
    if isinstance(value, list):
        return len(value) <= _MAX_RECORDS and all(_json_safe(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return (
            len(value) <= 40
            and all(isinstance(key, str) and len(key) <= 80 and _json_safe(item, depth + 1) for key, item in value.items())
        )
    return False


def _generation_dir(root: Path, batch_id: str, generation: str) -> Path | dict[str, Any]:
    base = root / "signals" / batch_id
    if not _ensure_real_dir(base):
        return _error("path_escape", batch_id=batch_id)
    parent = base / "g"
    if not _ensure_real_dir(parent):
        return _error("path_escape", batch_id=batch_id)
    directory = parent / generation
    if directory.exists():
        return _error("signal_failed", batch_id=batch_id)
    directory.mkdir()
    return directory


def _existing_generation(root: Path, current: Mapping[str, Any]) -> Path | dict[str, Any]:
    directory = root / "signals" / str(current["batch_id"]) / "g" / str(current["generation"])
    if _real_dir(directory) is not True or directory.parent.parent.name != str(current["batch_id"]):
        return _error("commit_inconsistent", batch_id=current["batch_id"])
    return directory


def _commit_path(root: Path, batch_id: str) -> Path:
    return root / "signals" / batch_id / "commit.json"


def _db_path(root: Path) -> Path:
    return root / "ai_signal_memory.sqlite"


def _ensure_real_dir(path: Path) -> bool:
    if path.exists():
        return _real_dir(path) is True
    if path.parent.exists() and _real_dir(path.parent) is not True:
        return False
    path.mkdir(parents=True)
    return _real_dir(path) is True


def _real_dir(path: Path) -> bool | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    return True


def _read_named(directory: Path, name: str) -> bytes | None:
    if name != Path(name).name or name in {".", ".."}:
        return None
    return _read_file(directory / name, max_bytes=_SOURCE_MAX_BYTES)


def _read_json(path: Path) -> dict[str, Any] | None:
    raw = _read_file(path, max_bytes=_SOURCE_MAX_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _read_file(path: Path, *, max_bytes: int) -> bytes | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > max_bytes:
                return None
            chunks.append(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.write(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(temporary, path)
        temporary = ""
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary:
            with contextlib.suppress(OSError):
                os.unlink(temporary)


def _canonical(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"


def _encode(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _error(code: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "code": code,
        "error": _MESSAGES.get(code, "The signal operation did not finish."),
    }
    for key, value in extra.items():
        if key in {"text", "content", "body", "path", "state_root", "stdout", "stderr"}:
            continue
        payload[key] = value
    return payload


def _cancelled(cancelled: threading.Event | None) -> bool:
    return cancelled is not None and cancelled.is_set()


def _canonical_uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 36:
        return None
    try:
        parsed = uuid.UUID(text)
    except (TypeError, ValueError, AttributeError):
        return None
    canonical = str(parsed)
    if canonical != text.lower():
        return None
    return canonical


def _iso_date(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    if parsed.strftime("%Y-%m-%d") != value:
        return None
    return value


def _parse_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 64 or "/" in value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return None
    return parsed


def _require_root(state_root: Path) -> Path | dict[str, Any]:
    if not isinstance(state_root, Path) or not state_root.is_absolute():
        return _error("config_invalid")
    if any(part in {".openclaw", ".feishu-daily-ai-finance"} for part in state_root.parts):
        return _error("config_invalid")
    try:
        if state_root.is_symlink() or not state_root.is_dir():
            return _error("config_invalid")
    except OSError:
        return _error("config_invalid")
    return state_root


def _batch_thread_lock(batch_id: str) -> threading.Lock:
    with _BATCH_GUARD:
        lock = _BATCH_THREADS.get(batch_id)
        if lock is None:
            lock = threading.Lock()
            _BATCH_THREADS[batch_id] = lock
        return lock


@contextlib.contextmanager
def _flock(path: Path, thread_lock: threading.Lock) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with thread_lock:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _batch_lock(root: Path, batch_id: str) -> Iterator[None]:
    with _flock(root / "locks" / f"signals-{batch_id}.lock", _batch_thread_lock(batch_id)):
        yield


@contextlib.contextmanager
def _db_lock(root: Path) -> Iterator[None]:
    with _flock(root / "locks" / "ai-signal-memory.lock", _DB_THREAD):
        yield


def _report_object(directory: Path, name: str) -> dict[str, Any] | None:
    raw = _read_file(directory / name, max_bytes=_OBJECT_MAX_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def read_report_bundle(*, state_root: Path, batch_id: str, owner_user_id: str) -> dict[str, Any]:
    """Return one frozen ingested bundle for the report host.

    When the earnings stage failed for this batch, returns ``code="earnings_failed"``
    together with ``started_at`` so the report host can still save a pure-news daily.
    """
    root = _require_root(state_root)
    if isinstance(root, dict):
        return root
    if _iso_date(batch_id) is None:
        return _error("invalid_batch")
    owner = _canonical_uuid(owner_user_id)
    if owner is None:
        return _error("invalid_owner")
    with _batch_lock(root, batch_id):
        return _read_report_bundle_locked(root, batch_id, owner)


def _read_report_bundle_locked(root: Path, batch_id: str, owner: str) -> dict[str, Any]:
    prepared = _load_prepared(root, batch_id, owner)
    if prepared.get("ok") is not True:
        return prepared
    current = _require_bundle(
        root,
        {"batch_id": batch_id, "owner_user_id": owner},
        prepared,
    )
    if current.get("ok") is False:
        return current
    if current.get("status") != "ingested":
        return _error("not_ready", batch_id=batch_id, status=current.get("status"))
    if not isinstance(current.get("outcome_sha256"), str):
        return _error("not_ready", batch_id=batch_id, status="ingested")
    if not _files_match(root, current):
        return _error("commit_inconsistent", batch_id=batch_id)
    outcome = _load_outcome(root, current)
    if outcome is None or outcome.get("file_sha256") != current["outcome_sha256"]:
        return _error("commit_inconsistent", batch_id=batch_id)
    directory = _existing_generation(root, current)
    if isinstance(directory, dict):
        return directory
    dispositions = _report_object(directory, "earnings_dispositions.json")
    records = _report_object(directory, "signal_records.json")
    if dispositions is None or records is None:
        return _error("commit_inconsistent", batch_id=batch_id)
    try:
        earnings = json.loads(prepared["earnings_bytes"].decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, AttributeError):
        return _error("hash_mismatch", batch_id=batch_id)
    if not isinstance(earnings, dict):
        return _error("hash_mismatch", batch_id=batch_id)
    return {
        "ok": True,
        "batch_id": batch_id,
        "profile": PROFILE,
        "owner_user_id": owner,
        "manifest_sha256": current["manifest_sha256"],
        "bundle_hash": current["bundle_hash"],
        "generation": current["generation"],
        "outcome_sha256": current["outcome_sha256"],
        "earnings_scan": earnings,
        "earnings_dispositions": dispositions,
        "signal_records": records,
        "ingest": outcome["ingest"],
        "stats": outcome["stats"],
        "started_at": prepared["started_at"],
    }
