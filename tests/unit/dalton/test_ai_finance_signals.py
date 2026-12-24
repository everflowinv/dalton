"""Earnings-only signal bundle save/ingest/stats, security/recovery, and weekly timestamp window reads."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import httpx
import pytest

REAL_ASYNC_CLIENT = httpx.AsyncClient

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

from scripts.dalton import ai_finance_signals as signals  # noqa: E402
from scripts.dalton.ai_finance.ai_finance_signal_memory import (  # noqa: E402
    connect_db,
    ingest_records,
    stats,
)
from scripts.dalton.market_digest_inputs import ChildResult, run_json_command  # noqa: E402
from scripts.dalton.research_runtime.host_connectors import ai_finance_internal  # noqa: E402
from plugins.dalton_data.backend.database import ai_finance as ai_finance_db  # noqa: E402
from plugins.dalton_data.backend.settings import get_ai_finance_owner_user_id  # noqa: E402
from plugins.dalton_data.backend.tools import ai_finance_signals_tools as signal_tools  # noqa: E402
from src.dalton.access_tiers import is_internal_or_admin  # noqa: E402
from src.dalton.database.automation_execution_lock import lock_report_execution  # noqa: E402
from src.dalton.report_skills import report_profiles_with_grant  # noqa: E402
from src.dalton.settings import resolve_fund_automation_internal_target  # noqa: E402

HKT = ZoneInfo("Asia/Hong_Kong")
BRIDGE_TOKEN = "bridge-mcp-token-secret"
ADMIN_TOKEN = "bridge-admin-token-secret"
OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "99999999-9999-4999-8999-999999999999"
WORKSPACE = "22222222-2222-4222-8222-222222222222"
THREAD = "33333333-3333-4333-8333-333333333333"
RUN = "44444444-4444-4444-8444-444444444444"
AUTOMATION = "55555555-5555-4555-8555-555555555555"
EXECUTION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
DATE = "2026-11-11"
EVENT = "2026-11-11T12:00:00+08:00"
API_KEY = "gemini-test-key-value"
MARKER = "TRANSCRIPT-BODY-DO-NOT-STORE"
_LEGAL_EMBEDDING_ERRORS = ("earnings:api-key-doc: RuntimeError", "earnings:secret-doc: TimeoutError")
_SECRET_EMBEDDING_ERROR = "earnings:doc-signal: token sk-live-secret-value"


def _child(**overrides: Any) -> ChildResult:
    fields: dict[str, Any] = {
        "returncode": 0,
        "stdout": "",
        "stdout_truncated": False,
        "stderr_byte_count": 0,
        "stderr_truncated": False,
        "timed_out": False,
        "pid": 41,
        "still_running": False,
    }
    fields.update(overrides)
    return ChildResult(**fields)


def _earnings(
    doc_id: str = "doc-signal",
    event_time: str = EVENT,
    summary: str = "AI revenue grew 中文",
    metrics: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "record_key": f"earnings:{doc_id}",
        "source_type": "earnings",
        "external_id": doc_id,
        "event_time": event_time,
        "title": "Earnings",
        "entity": "Acme",
        "industry": "software",
        "summary": summary,
        "evidence": "call commentary",
        "metrics": [] if metrics is None else metrics,
        "signal_direction": "positive",
        "evidence_status": "actual",
        "qa_concern": "margin",
        "management_response": "we are investing",
        "management_response_status": "direct",
        "tam_mapping": "automation software",
        "investment_implication": "supports the thesis",
        "tags": ["ai"],
        "signal_types": ["cost_productivity"],
    }


def _scan(
    doc_ids: tuple[str, ...] = ("doc-signal", "doc-watch"),
    *,
    search_query_count: int = 13,
    search_query_errors: int = 0,
    fetch_errors: int = 0,
    include_coverage: bool = True,
    window: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "candidates": [
            {"doc_id": doc_id, "context": "ctx", "full_text_path": f"candidates/{doc_id}.txt"}
            for doc_id in doc_ids
        ],
    }
    if window is not None:
        payload["window"] = window
    if include_coverage:
        payload["coverage"] = {
            "ai_candidates": len(doc_ids),
            "search_query_count": search_query_count,
            "search_query_errors": search_query_errors,
            "fetch_errors": fetch_errors,
            "skipped_due_to_budget": 0,
        }
    return payload


def _daily_window(day_str: str) -> dict[str, Any]:
    end = datetime(int(day_str[0:4]), int(day_str[5:7]), int(day_str[8:10]), 20, 0, tzinfo=HKT)
    start = end - timedelta(hours=24)
    return {"timezone": "Asia/Hong_Kong", "start": start.isoformat(), "end": end.isoformat(), "hours": 24}


def _write_prepared(
    root: Path,
    batch_id: str = DATE,
    owner: str = OWNER,
    *,
    profile: str = "ai-finance-daily",
    scan: dict[str, Any] | None = None,
    legacy_github: bool = False,
    earnings_status: str = "complete",
    window: dict[str, Any] | None = None,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    batch = root / "batches" / batch_id
    batch.mkdir(parents=True, exist_ok=True)
    batch_window = window or _daily_window(batch_id)
    scan_doc = scan if scan is not None else _scan(window=batch_window)
    earnings_bytes = (json.dumps(scan_doc, ensure_ascii=False) + "\n").encode()
    earnings_sha = hashlib.sha256(earnings_bytes).hexdigest()
    started = datetime.fromisoformat(str(batch_window["end"]))
    scheduled = started.replace(minute=0)
    stages: dict[str, Any] = {}
    artifacts: dict[str, Any] = {}
    if legacy_github:
        stages["github"] = {"status": "complete", "artifact": "github_candidates.json", "sha256": "a" * 64}
        artifacts["github_candidates"] = {"path": "github_candidates.json", "sha256": "a" * 64}
    if earnings_status == "complete":
        (batch / "earnings_scan.json").write_bytes(earnings_bytes)
        stages["earnings"] = {"status": "complete", "artifact": "earnings_scan.json", "sha256": earnings_sha}
        artifacts["earnings_scan"] = {"path": "earnings_scan.json", "sha256": earnings_sha}
        manifest = {
            "schema": 1,
            "batch_id": batch_id,
            "started_at": started.isoformat(),
            "window": batch_window,
            "artifacts": artifacts,
            "candidates": [],
        }
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n").encode()
        (batch / "manifest.json").write_bytes(manifest_bytes)
        manifest_sha: str | None = hashlib.sha256(manifest_bytes).hexdigest()
    else:
        stages["earnings"] = {"status": earnings_status, "artifact": "earnings_scan.json", "sha256": None}
        manifest_sha = None
    metadata = {
        "schema": 1,
        "batch_id": batch_id,
        "window": batch_window,
        "manifest_sha256": manifest_sha,
        "stages": stages,
    }
    (batch / "metadata.json").write_bytes(json.dumps(metadata).encode())
    clock = {
        "schema": 1,
        "batch_id": batch_id,
        "started_at": started.isoformat(),
        "scheduled_at": scheduled.isoformat(),
        "first_execution_id": EXECUTION,
        "owner_user_id": owner,
        "profile": profile,
    }
    clocks = root / "batch_clocks"
    clocks.mkdir(exist_ok=True)
    (clocks / f"{batch_id}.json").write_text(json.dumps(clock), encoding="utf-8")


def _body(action: str, batch_id: str | None = DATE, profile: str = "ai-finance-daily", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action,
        "automation_execution_id": EXECUTION,
        "owner_user_id": OWNER,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "thread_id": THREAD,
        "profile": profile,
    }
    if batch_id is not None:
        payload["batch_id"] = batch_id
    payload.update(extra)
    return payload


def _env(home: Path, api_key: str | None = None) -> dict[str, str]:
    return signals.build_signal_subprocess_env(
        {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "OPENAI_API_KEY": "sk-test-openai",
            "DALTON_RESEARCH_ADMIN_TOKEN": ADMIN_TOKEN,
            "GEMINI_API_KEY": "base-key-must-not-pass",
        },
        api_key=api_key,
        embedding_model="gemini-embedding-2",
        embedding_dim=768,
        repo_root=REPO_ROOT,
    )


def _python_link(directory: Path) -> Path:
    bin_dir = directory / "venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / "python"
    link.symlink_to(sys.executable)
    return link


def _generation(root: Path, batch_id: str) -> Path:
    commit = json.loads((root / "signals" / batch_id / "commit.json").read_text(encoding="utf-8"))
    return root / "signals" / batch_id / "g" / commit["generation"]


def _commit(root: Path, batch_id: str) -> dict[str, Any]:
    return json.loads((root / "signals" / batch_id / "commit.json").read_text(encoding="utf-8"))


def _run(
    root: Path,
    parsed: dict[str, Any],
    *,
    python: Path | None = None,
    env: dict[str, str] | None = None,
    command: Any = run_json_command,
) -> dict[str, Any]:
    return signals.execute_signal(
        parsed,
        state_root=root,
        python_executable=python,
        embedding_model="gemini-embedding-2",
        embedding_dim=768,
        child_env=env,
        command=command,
    )


def _bundle(summary: str = "AI revenue grew 中文") -> tuple[dict[str, Any], dict[str, Any]]:
    dispositions = {
        "records": [
            {"doc_id": "doc-signal", "disposition": "signal", "reason": "material"},
            {"doc_id": "doc-watch", "disposition": "watchlist", "reason": "not yet"},
        ]
    }
    records = {"records": [_earnings(summary=summary)]}
    return dispositions, records


def _stats_stdout(signals_count: int = 1, embedded: int = 0) -> str:
    return json.dumps({
        "signals": signals_count,
        "embedded_signals": embedded,
        "embedded_signals_any_model": embedded,
        "embedding_status": "complete" if embedded == signals_count and signals_count else ("none" if not embedded else "partial"),
        "embedding_coverage_pct": (100.0 * embedded / signals_count) if signals_count else 0.0,
        "configured_embedding_model": "gemini-embedding-2",
        "configured_embedding_dim": 768,
        "signals_by_source": {"earnings": signals_count},
        "signals_by_direction": {"positive": signals_count},
    })


def test_public_signatures_and_shared_constants() -> None:
    tool = signal_tools.create_ai_finance_signals_tools()[0]
    sig = inspect.signature(tool.coroutine)
    assert list(sig.parameters) == [
        "action",
        "batch_id",
        "earnings_dispositions",
        "signal_records",
        "start_at",
        "end_at",
        "offset",
        "limit",
        "config",
    ]
    assert sig.parameters["limit"].default == signals.DEFAULT_WINDOW_LIMIT
    assert signal_tools.DEFAULT_WINDOW_LIMIT == signals.DEFAULT_WINDOW_LIMIT
    assert signal_tools.MAX_WINDOW_LIMIT == signals.MAX_WINDOW_LIMIT
    assert signal_tools.MAX_WINDOW_DAYS == signals.MAX_WINDOW_DAYS
    assert "github_decisions" not in sig.parameters
    assert "ai-app-weekly" in report_profiles_with_grant("ai_finance_signals.window")
    assert "china-consumer-weekly" not in report_profiles_with_grant("ai_finance_signals.window")
    assert "ai-finance-daily" not in report_profiles_with_grant("ai_finance_signals.window")


def test_operator_extension_and_path_owner_profile_stop_before_signal_io(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_prepared(root, DATE, OWNER)
    dispositions, records = _bundle()

    # Unknown field / removed actions rejected
    assert signals.parse_signal_request(_body("save", github_decisions={"records": []}, earnings_dispositions=dispositions, signal_records=records))["code"] == "unknown_field"
    assert signals.parse_signal_request(_body("compare"))["code"] == "invalid_action"
    assert signals.parse_signal_request(_body("read"))["code"] == "invalid_action"

    # Wrong owner / profile rejected before touching signals dir
    wrong_owner = _run(root, signals.parse_signal_request(_body("save", owner_user_id=OTHER, earnings_dispositions=dispositions, signal_records=records)))
    assert wrong_owner["code"] == "owner_mismatch"
    assert not (root / "signals").exists()

    wrong_profile = signals.parse_signal_request(_body("stats", profile="ai-app-weekly"))
    assert wrong_profile["code"] == "profile_mismatch"

    # Transcript leak / path keys rejected
    leaked = {"records": [_earnings() | {"full_text": MARKER}]}
    refused = _run(root, signals.parse_signal_request(_body("save", earnings_dispositions=dispositions, signal_records=leaked)))
    assert refused["code"] == "bundle_invalid"
    assert MARKER not in json.dumps(refused)

    # Blocked host assistant state dir rejected
    blocked = tmp_path / ".openclaw" / "state"
    blocked.mkdir(parents=True)
    assert _run(blocked, signals.parse_signal_request(_body("stats")))["code"] == "config_invalid"


def test_save_and_direct_ingest_without_compare_or_github(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_prepared(root)
    dispositions, records = _bundle()
    saved = _run(root, signals.parse_signal_request(_body("save", earnings_dispositions=dispositions, signal_records=records)))
    assert saved["ok"] is True, saved
    assert saved["record_counts"] == {"earnings_dispositions": 2, "signal_records": 1}

    gen_dir = _generation(root, DATE)
    assert not (gen_dir / "github_decisions.json").exists()

    def fake_cmd(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        del env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes
        if "ingest" in argv:
            return _child(stdout=json.dumps({"inserted": 1, "updated": 0, "embedding_errors": []}))
        return _child(stdout=_stats_stdout(1, 1))

    ingested = _run(
        root,
        signals.parse_signal_request(_body("ingest")),
        python=_python_link(tmp_path / "py"),
        env=_env(tmp_path / "home", API_KEY),
        command=fake_cmd,
    )
    assert ingested["ok"] is True, ingested
    assert ingested["status"] == "ingested"
    assert ingested["inserted"] == 1
    assert not (root / "locks" / "github-observation.lock").exists()

    bundle = signals.read_report_bundle(state_root=root, batch_id=DATE, owner_user_id=OWNER)
    assert bundle["ok"] is True
    assert "github_candidates" not in bundle
    assert "github_decisions" not in bundle
    assert "compare_sha256" not in bundle


def test_public_ingest_retries_its_own_embedding_errors(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_prepared(root, DATE, OWNER)
    python = Path(sys.executable)
    env = _env(tmp_path)
    dispositions, records = _bundle()
    saved = _run(root, signals.parse_signal_request(_body("save", earnings_dispositions=dispositions, signal_records=records)), python=python, env=env)
    assert saved["ok"] is True
    generation = _generation(root, DATE)

    failed = _run(root, signals.parse_signal_request(_body("ingest")), python=python, env=env)
    assert failed["ok"] is True and failed["reused"] is False
    assert failed["status"] == "ingested"
    assert failed["signals"] == 1 and failed["embedded_signals"] == 0
    assert failed["embedding_errors"]
    outcome = generation / "outcome.json"
    failed_outcome = outcome.read_bytes()
    db_path = root / "ai_signal_memory.sqlite"
    conn = connect_db(db_path)
    assert conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM signals WHERE embedding IS NULL").fetchone()[0] == 1
    hashes = {row["record_key"]: row["content_hash"] for row in conn.execute("SELECT record_key, content_hash FROM signals")}
    conn.close()

    blob = struct.pack("<768f", *([0.25] * 768))
    seen: list[list[str]] = []

    def fill(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        del env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes
        seen.append(list(argv))
        action = argv[4]
        db = Path(argv[3])
        if action == "ingest":
            conn = connect_db(db)
            try:
                for row in conn.execute("SELECT record_key, content_hash FROM signals WHERE embedding IS NULL").fetchall():
                    conn.execute(
                        "UPDATE signals SET embedding = ?, embedding_dim = 768, embedding_model = ? WHERE record_key = ? AND content_hash = ?",
                        (blob, "gemini-embedding-2", row["record_key"], row["content_hash"]),
                    )
            finally:
                conn.close()
            return _child(stdout=json.dumps({"inserted": 0, "updated": 1, "embedding_errors": []}))
        conn = connect_db(db)
        try:
            return _child(stdout=json.dumps(stats(conn)))
        finally:
            conn.close()

    filled = _run(root, signals.parse_signal_request(_body("ingest")), python=python, env=env, command=fill)
    assert [item[4] for item in seen] == ["ingest", "stats"]
    assert filled["ok"] is True and filled["reused"] is False
    assert filled["embedding_errors"] == []
    assert filled["embedded_signals"] == 1
    assert filled["embedding_status"] == "complete"
    assert outcome.read_bytes() != failed_outcome
    conn = connect_db(db_path)
    for rk, digest in hashes.items():
        row = conn.execute("SELECT content_hash, embedding FROM signals WHERE record_key = ?", (rk,)).fetchone()
        assert row["content_hash"] == digest and bytes(row["embedding"]) == blob
    conn.close()

    again: list[str] = []

    def boom(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        del env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes
        again.append(argv[4])
        return _child(returncode=1)

    repeated = _run(root, signals.parse_signal_request(_body("ingest")), python=python, env=env, command=boom)
    assert again == []
    assert repeated["reused"] is True


def test_retry_adopts_outcome_written_before_the_final_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    _write_prepared(root, DATE, OWNER)
    python = Path(sys.executable)
    env = _env(tmp_path)
    dispositions, records = _bundle()
    assert _run(root, signals.parse_signal_request(_body("save", earnings_dispositions=dispositions, signal_records=records)), python=python, env=env)["ok"] is True
    generation = _generation(root, DATE)
    failed = _run(root, signals.parse_signal_request(_body("ingest")), python=python, env=env)
    assert failed["ok"] is True and failed["embedding_errors"] and failed["embedded_signals"] == 0

    blob = struct.pack("<768f", *([0.5] * 768))

    def fill(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        del env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes
        action = argv[4]
        db = Path(argv[3])
        if action == "ingest":
            conn = connect_db(db)
            try:
                for row in conn.execute("SELECT record_key, content_hash FROM signals").fetchall():
                    conn.execute(
                        "UPDATE signals SET embedding = ?, embedding_dim = 768, embedding_model = ? WHERE record_key = ? AND content_hash = ?",
                        (blob, "gemini-embedding-2", row["record_key"], row["content_hash"]),
                    )
            finally:
                conn.close()
            return _child(stdout=json.dumps({"inserted": 0, "updated": 1, "embedding_errors": []}))
        conn = connect_db(db)
        try:
            return _child(stdout=json.dumps(stats(conn)))
        finally:
            conn.close()

    real_replace = signals._replace_commit

    def fail_final(root_path: Path, current: dict[str, Any], updated: dict[str, Any]) -> bool:
        if updated.get("status") == "ingested":
            return False
        return real_replace(root_path, current, updated)

    monkeypatch.setattr(signals, "_replace_commit", fail_final)
    interrupted = _run(root, signals.parse_signal_request(_body("ingest")), python=python, env=env, command=fill)
    monkeypatch.setattr(signals, "_replace_commit", real_replace)
    assert interrupted["code"] == "commit_inconsistent"
    mid = _commit(root, DATE)
    assert mid["status"] == "ingesting" and mid["outcome_sha256"] is None
    assert (generation / "outcome.json").is_file()

    calls: list[str] = []

    def boom(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        del env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes
        calls.append(argv[4])
        return _child(returncode=1)

    recovered = _run(root, signals.parse_signal_request(_body("ingest")), python=python, env=env, command=boom)
    assert calls == []
    assert recovered["ok"] is True and recovered["reused"] is True
    assert recovered["status"] == "ingested" and recovered["embedded_signals"] == 1
    assert _commit(root, DATE)["status"] == "ingested"


def test_child_argv_keeps_the_interpreter_and_strips_secrets(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_prepared(root, DATE, OWNER)
    link = _python_link(tmp_path)
    captured: list[dict[str, Any]] = []

    def command(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        captured.append({"argv": list(argv), "env": dict(env), "timeout_seconds": timeout_seconds, "input_bytes": input_bytes})
        if argv[4] == "ingest":
            return _child(stdout=json.dumps({"inserted": 1, "updated": 0, "embedding_errors": []}))
        return _child(stdout=_stats_stdout(1, 1))

    dispositions, records = _bundle("argv summary should stay in the file")
    _run(root, signals.parse_signal_request(_body("save", earnings_dispositions=dispositions, signal_records=records)), python=link)
    result = _run(root, signals.parse_signal_request(_body("ingest")), python=link, env=_env(tmp_path, api_key=API_KEY), command=command)
    assert result["ok"] is True
    argv = captured[0]["argv"]
    assert argv[0] == str(link)
    assert argv[1].endswith("ai_finance_signal_memory.py")
    assert argv[4] == "ingest"
    joined = "\n".join(argv)
    assert "argv summary should stay in the file" not in joined
    assert API_KEY not in joined
    child_env = captured[0]["env"]
    assert child_env["AI_SIGNAL_EMBEDDING_MODEL"] == "gemini-embedding-2"
    assert child_env["AI_SIGNAL_EMBEDDING_DIM"] == "768"
    assert child_env["GEMINI_API_KEY"] == API_KEY
    assert "OPENAI_API_KEY" not in child_env
    assert "DALTON_RESEARCH_ADMIN_TOKEN" not in child_env
    assert "base-key-must-not-pass" not in child_env.values()


def test_public_ingest_keeps_legal_embedding_identifiers_and_rejects_secrets(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_prepared(root, DATE, OWNER)
    dispositions, records = _bundle()
    assert _run(root, signals.parse_signal_request(_body("save", earnings_dispositions=dispositions, signal_records=records)))["ok"] is True

    def command(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        del env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes
        if argv[4] == "ingest":
            return _child(stdout=json.dumps({"inserted": 1, "updated": 0, "embedding_errors": list(_LEGAL_EMBEDDING_ERRORS)}))
        return _child(stdout=_stats_stdout(1, 0))

    ingested = _run(root, signals.parse_signal_request(_body("ingest")), python=Path(sys.executable), env=_env(root), command=command)
    assert ingested["ok"] is True
    assert ingested["embedding_errors"] == list(_LEGAL_EMBEDDING_ERRORS)

    secret_root = tmp_path / "secret-state"
    _write_prepared(secret_root, DATE, OWNER)
    assert _run(secret_root, signals.parse_signal_request(_body("save", earnings_dispositions=dispositions, signal_records=records)))["ok"] is True

    def reject(
        argv: list[str],
        *,
        env: dict[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any,
        input_bytes: bytes | None,
    ) -> ChildResult:
        del env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes
        if argv[4] == "ingest":
            return _child(stdout=json.dumps({"inserted": 0, "updated": 1, "embedding_errors": [_SECRET_EMBEDDING_ERROR]}))
        return _child(returncode=1)

    rejected = _run(secret_root, signals.parse_signal_request(_body("ingest")), python=Path(sys.executable), env=_env(secret_root), command=reject)
    assert rejected["code"] == "signal_failed"
    assert "sk-live-secret-value" not in json.dumps(rejected)
    assert not (_generation(secret_root, DATE) / "outcome.json").exists()
    for bad in (_SECRET_EMBEDDING_ERROR, "/Users/everflow/.ssh/id_secret: RuntimeError", "earnings:../../secret: RuntimeError"):
        assert signals._safe_embedding_error(bad) is False


def test_kill_owned_group_reaps_the_sleeper() -> None:
    started = threading.Event()

    def on_spawn(pid: int) -> None:
        started.set()
        signals.kill_owned_group(pid)

    result = run_json_command(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
        timeout_seconds=5,
        stdout_limit_bytes=1024,
        stderr_limit_bytes=1024,
        on_spawn=on_spawn,
        input_bytes=None,
    )
    assert started.is_set()
    assert result.still_running is False
    assert result.timed_out is False


def test_legacy_batch_returns_clear_error(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_prepared(root, legacy_github=True)
    res = _run(root, signals.parse_signal_request(_body("stats")))
    assert res["ok"] is False and res["code"] == "legacy_batch_format"


def test_window_realistic_week_gaps_date_precision_and_symlink_guards(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    conn = connect_db(root / "ai_signal_memory.sqlite")
    # Weekly window: Fri 2026-12-11 15:00 HKT -> Fri 2026-12-18 15:00 HKT
    ingest_records(
        conn,
        [
            # Thu 20:00-23:59 (before Fri 15:00) -> OUTSIDE
            _earnings("doc-prev-fri-early", "2026-12-11T14:59:00+08:00", "Before window"),
            # Exact start boundary -> INSIDE [start_at, end_at)
            _earnings("doc-start-edge", "2026-12-11T15:00:00+08:00", "Exact start"),
            # Date-only precision on start day (00:00:00) -> INCLUDED
            _earnings("doc-date-start", "2026-12-11T00:00:00+08:00", "Date-only start", metrics=["source_time_precision=date"]),
            # Thu 21:00 HKT (2026-12-17) -> INSIDE
            _earnings("doc-thu-night", "2026-12-17T21:00:00+08:00", "Thursday night call"),
            # Date-only precision on end day (00:00:00) -> next window
            _earnings("doc-date-end", "2026-12-18T00:00:00+08:00", "Date-only end", metrics=["source_time_precision=date"]),
            # Exact end boundary -> OUTSIDE [start_at, end_at)
            _earnings("doc-end-edge", "2026-12-18T15:00:00+08:00", "Exact end"),
            # Historical GitHub row untouched in DB
            {
                "record_key": "github:acme/old:2026-12-15",
                "source_type": "github",
                "external_id": "acme/old",
                "event_time": "2026-12-15T12:00:00+08:00",
                "summary": "Legacy GitHub row stays untouched",
                "signal_direction": "positive",
            },
        ],
        no_embeddings=True,
    )
    conn.close()

    # Realistic 20:00 -> 20:00 daily batches:
    # 12-11: [12-10 20:00, 12-11 20:00) ok (covers 12-11 15:00 -> 12-11 20:00)
    _write_prepared(root, "2026-12-11", scan=_scan((), window=_daily_window("2026-12-11")))
    # 12-12 & 12-13: weekend missing -> merged into one [12-11 20:00, 12-13 20:00) not_prepared!
    # 12-14: partial full-text fetch failure -> [12-13 20:00, 12-14 20:00) fetch_errors!
    _write_prepared(root, "2026-12-14", scan=_scan(("doc-x",), fetch_errors=2, window=_daily_window("2026-12-14")))
    # 12-15: coverage missing -> [12-14 20:00, 12-15 20:00) coverage_missing!
    _write_prepared(root, "2026-12-15", scan=_scan((), include_coverage=False, window=_daily_window("2026-12-15")))
    # 12-16: legacy pre-cutover batch complete & ingested -> COVERED!
    _write_prepared(root, "2026-12-16", legacy_github=True, scan=_scan(("doc-a",), window=_daily_window("2026-12-16")))
    (root / "signals" / "2026-12-16").mkdir(parents=True)
    (root / "signals" / "2026-12-16" / "commit.json").write_text(json.dumps({"status": "ingested"}), encoding="utf-8")
    # 12-17: complete & ingested, started 5 seconds late -> COVERED, no gap!
    late = {**_daily_window("2026-12-17"), "start": "2026-12-16T20:00:05+08:00", "end": "2026-12-17T20:00:05+08:00"}
    _write_prepared(root, "2026-12-17", scan=_scan(("doc-thu-night",), window=late), window=late)
    (root / "signals" / "2026-12-17").mkdir(parents=True)
    (root / "signals" / "2026-12-17" / "commit.json").write_text(json.dumps({"status": "ingested"}), encoding="utf-8")
    # 12-18 (20:00) hasn't run yet -> [12-17 20:00, 12-18 15:00) not_prepared!

    parsed = signals.parse_signal_request(_body(
        "window",
        batch_id=None,
        profile="ai-app-weekly",
        start_at="2026-12-11T15:00:00",  # naive -> HKT
        end_at="2026-12-18T15:00:00+08:00",
        offset=0,
        limit=2,
    ))
    assert parsed["ok"] is True, parsed
    page1 = _run(root, parsed)
    assert page1["ok"] is True, page1
    assert page1["total"] == 3
    assert page1["next_offset"] == 2
    assert page1["complete"] is False
    assert page1["missing_windows"] == [
        {
            "start_at": "2026-12-11T20:00:00+08:00",
            "end_at": "2026-12-13T20:00:00+08:00",
            "reason": "not_prepared",
        },
        {
            "start_at": "2026-12-13T20:00:00+08:00",
            "end_at": "2026-12-14T20:00:00+08:00",
            "reason": "fetch_errors",
        },
        {
            "start_at": "2026-12-14T20:00:00+08:00",
            "end_at": "2026-12-15T20:00:00+08:00",
            "reason": "coverage_missing",
        },
        {
            "start_at": "2026-12-17T20:00:05+08:00",
            "end_at": "2026-12-18T15:00:00+08:00",
            "reason": "not_prepared",
        },
    ]

    page2 = _run(root, signals.parse_signal_request(_body(
        "window",
        batch_id=None,
        profile="ai-app-weekly",
        start_at="2026-12-11T15:00:00+08:00",
        end_at="2026-12-18T15:00:00+08:00",
        offset=2,
        limit=2,
    )))
    assert page2["ok"] is True and page2["complete"] is True and page2["next_offset"] is None
    doc_ids = {r["doc_id"] for r in page1["records"] + page2["records"]}
    assert doc_ids == {"doc-date-start", "doc-start-edge", "doc-thu-night"}

    # The following week picks up exactly what this week left at its end boundary.
    next_week = _run(root, signals.parse_signal_request(_body(
        "window",
        batch_id=None,
        profile="ai-app-weekly",
        start_at="2026-12-18T15:00:00+08:00",
        end_at="2026-12-25T15:00:00+08:00",
        offset=0,
        limit=10,
    )))
    assert {r["doc_id"] for r in next_week["records"]} == {"doc-date-end", "doc-end-edge"}

    # Historical GitHub row remained untouched in SQLite
    conn = connect_db(root / "ai_signal_memory.sqlite")
    assert conn.execute("SELECT COUNT(*) FROM signals WHERE source_type = 'github'").fetchone()[0] == 1
    conn.close()

    # Symlink batches dir rejected with path_escape
    bad_root = tmp_path / "sym-state"
    bad_root.mkdir()
    outside = tmp_path / "outside-batches"
    outside.mkdir()
    (bad_root / "batches").symlink_to(outside)
    escaped = _run(bad_root, parsed)
    assert escaped["ok"] is False and escaped["code"] == "path_escape"


@pytest.mark.parametrize(
    ("coverage", "reason"),
    [
        ({}, None),
        ({"skipped_due_to_budget": 1}, "budget_skipped"),
        ({"ai_candidates": None}, "coverage_missing"),
        ({"search_query_count": 0}, "search_all_failed"),
    ],
)
def test_batch_window_reports_unread_transcripts(tmp_path: Path, coverage: dict[str, Any], reason: str | None) -> None:
    root = tmp_path / "state"
    _write_prepared(root, "2026-12-11", scan={"window": _daily_window("2026-12-11"), "candidates": [], "coverage": {**_scan(())["coverage"], **coverage}})
    outcome = signals._inspect_batch_window(root, root / "batches" / "2026-12-11", "2026-12-11")
    assert isinstance(outcome, tuple) and outcome[2] == reason


class _NullCM:
    async def __aenter__(self) -> _NullCM:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _Cursor:
    def __init__(self, clock: dict[str, Any]) -> None:
        self.clock = clock

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        del sql, params

    async def fetchone(self) -> dict[str, Any]:
        return dict(self.clock)


class _Conn:
    def __init__(self, clock: dict[str, Any]) -> None:
        self.clock = clock

    def transaction(self) -> _NullCM:
        return _NullCM()

    def cursor(self, row_factory: Any = None) -> _Cursor:
        del row_factory
        return _Cursor(self.clock)


class _Pool:
    def __init__(self, clock: dict[str, Any]) -> None:
        self.clock = clock
        self.held = 0
        self.max_held = 0

    def __call__(self, conn: Any = None) -> Any:
        del conn
        pool = self

        class _CM:
            async def __aenter__(self) -> _Conn:
                if pool.held != 0:
                    raise RuntimeError("max_size=1 exhausted")
                pool.held += 1
                pool.max_held = max(pool.max_held, pool.held)
                return _Conn(pool.clock)

            async def __aexit__(self, *_args: object) -> bool:
                pool.held -= 1
                return False

        return _CM()


def _config() -> dict[str, Any]:
    return {
        "configurable": {
            "user_id": OWNER.upper(),
            "workspace_id": WORKSPACE.upper(),
            "thread_id": THREAD.upper(),
            "run_id": RUN.upper(),
            "turn_origin_automation_id": AUTOMATION.upper(),
            "automation_execution_id": EXECUTION.upper(),
        }
    }


@pytest.mark.asyncio
async def test_tool_gate_releases_db_before_http_and_checks_real_auth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "state"
    root.mkdir()
    clock = {
        "scheduled_at": datetime(2026, 12, 18, 15, 0, tzinfo=HKT),
        "started_at": datetime(2026, 12, 18, 15, 1, tzinfo=HKT),
    }
    pool = _Pool(clock)
    db_row = {
        "automation_execution_id": EXECUTION,
        "automation_id": AUTOMATION,
        "status": "running",
        "conversation_thread_id": THREAD,
        "conversation_response_id": RUN,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "metadata": {"report_profile": {"profile": "ai-app-weekly", "report_targets": ["feishu:chat:oc_test"], "failure_targets": []}},
    }
    http_calls: list[dict[str, Any]] = []
    real_auth = ai_finance_db.authorize_ai_finance_execution

    async def _lock(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any]:
        del cur
        assert for_update is False
        assert execution_id == EXECUTION
        return dict(db_row)

    async def _internal(user_id: str | None) -> bool:
        return bool(user_id)

    def _get_owner() -> str | None:
        return OWNER

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        res = _run(root, signals.parse_signal_request(body))
        status, public = ai_finance_internal._ai_finance_signals_response(res, failed_code="signal_failed")
        return httpx.Response(status, json=public)

    class _Client(REAL_ASYNC_CLIENT):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            http_calls.append({"timeout": kwargs.get("timeout"), "trust_env": kwargs.get("trust_env"), "held": pool.held})
            kwargs["transport"] = httpx.MockTransport(_handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ai_finance_db, "get_db_connection", pool)
    monkeypatch.setattr(ai_finance_db, "lock_report_execution", create_autospec(lock_report_execution, side_effect=_lock))
    monkeypatch.setattr(signal_tools, "authorize_ai_finance_execution", real_auth)
    monkeypatch.setattr(signal_tools, "is_internal_or_admin", create_autospec(is_internal_or_admin, side_effect=_internal))
    monkeypatch.setattr(signal_tools, "get_ai_finance_owner_user_id", create_autospec(get_ai_finance_owner_user_id, side_effect=_get_owner))
    monkeypatch.setattr(
        signal_tools,
        "resolve_fund_automation_internal_target",
        create_autospec(
            resolve_fund_automation_internal_target,
            return_value=("http://bridge.invalid", ADMIN_TOKEN, "X-Dalton-Bridge-Token"),
        ),
    )
    monkeypatch.setattr(signal_tools.httpx, "AsyncClient", _Client)

    tool = signal_tools.create_ai_finance_signals_tools()[0]

    # 1. Granted running automation succeeds and DB lock is released before HTTP.
    ok_res = json.loads(await tool.ainvoke(
        {"action": "window", "start_at": "2026-12-11T15:00:00+08:00", "end_at": "2026-12-18T15:00:00+08:00"},
        config=_config(),
    ))
    assert ok_res["ok"] is True and ok_res["profile"] == "ai-app-weekly"
    assert pool.held == 0 and pool.max_held == 1
    assert http_calls[0]["held"] == 0 and http_calls[0]["trust_env"] is False

    # 2. Same granted profile refused for write actions (save/ingest/stats).
    save_denied = json.loads(await tool.ainvoke(
        {"action": "save", "batch_id": DATE, "earnings_dispositions": {"records": []}, "signal_records": {"records": []}},
        config=_config(),
    ))
    assert save_denied["ok"] is False and save_denied["code"] == "profile_mismatch"

    # 3. Undeclared profile refused for window via REAL authorize_ai_finance_execution.
    db_row["metadata"] = {"report_profile": {"profile": "china-consumer-weekly", "report_targets": ["feishu:chat:oc_test"], "failure_targets": []}}
    undeclared_denied = json.loads(await tool.ainvoke(
        {"action": "window", "start_at": "2026-12-11T15:00:00+08:00", "end_at": "2026-12-18T15:00:00+08:00"},
        config=_config(),
    ))
    assert undeclared_denied["ok"] is False and undeclared_denied["code"] == "profile_mismatch"

    # 4. Finished execution refused for window via REAL authorize_ai_finance_execution.
    db_row["metadata"] = {"report_profile": {"profile": "ai-app-weekly", "report_targets": ["feishu:chat:oc_test"], "failure_targets": []}}
    db_row["status"] = "completed"
    finished_denied = json.loads(await tool.ainvoke(
        {"action": "window", "start_at": "2026-12-11T15:00:00+08:00", "end_at": "2026-12-18T15:00:00+08:00"},
        config=_config(),
    ))
    assert finished_denied["ok"] is False and finished_denied["code"] == "execution_not_running"
    assert len(http_calls) == 1


@pytest.mark.asyncio
async def test_research_host_signals_route_timeout_and_cancel_reap_child_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.dalton.capabilities import CapabilityId
    from src.dalton.profile import DeploymentProfile
    from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime, create_app

    root = tmp_path / "state"
    root.mkdir()
    config = tmp_path / "operator.json"
    config.write_text(json.dumps({"state_root": str(root), "python_executable": sys.executable}), encoding="utf-8")
    host_env = tmp_path / "research-host.env"
    host_env.write_text("", encoding="utf-8")

    monkeypatch.setenv("DALTON_AI_FINANCE_OWNER_USER_ID", OWNER)
    monkeypatch.setenv("DALTON_AI_FINANCE_CONFIG", str(config))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    cfg = ResearchHostConfig(
        data_root=tmp_path / "host-root",
        mcp_token=BRIDGE_TOKEN,
        admin_token=ADMIN_TOKEN,
        profile=DeploymentProfile.EVERFLOW,
    )

    def _caps() -> frozenset[CapabilityId]:
        return frozenset({CapabilityId.FUND_AUTOMATIONS})

    runtime = ResearchHostRuntime(cfg, capabilities_provider=_caps)
    handler = ai_finance_internal.AiFinanceInternalRoutes(registry=runtime.registry, admin_token=ADMIN_TOKEN, host_env_file=host_env)
    handler.register_internal_routes(runtime.registry)
    app = create_app(cfg, runtime=runtime)

    signals_mod = ai_finance_internal._ai_finance_signals()
    orig_execute_signal = signals_mod.execute_signal
    orig_op_timeout = signals_mod.operation_timeout_seconds
    reaper_spy = create_autospec(signals_mod.kill_owned_group, wraps=signals_mod.kill_owned_group)
    monkeypatch.setattr(signals_mod, "kill_owned_group", reaper_spy)

    # 1. Timeout -> 503 signal_timeout + reaps process group
    timeout_children: list[subprocess.Popen[bytes]] = []
    timeout_cancelled_seen = threading.Event()
    timeout_spawned = threading.Event()

    def _exec_for_timeout(
        parsed: dict[str, Any],
        *,
        state_root: Path,
        python_executable: Path | None,
        embedding_model: str,
        embedding_dim: int,
        child_env: Any,
        command: Any = run_json_command,
        on_spawn: Any = None,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        del parsed, state_root, python_executable, embedding_model, embedding_dim, child_env, command
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        timeout_children.append(proc)
        try:
            on_spawn(proc.pid)
            timeout_spawned.set()
            if cancelled is not None and cancelled.wait(5):
                timeout_cancelled_seen.set()
            return {"ok": False, "code": "signal_timeout", "error": "timed out"}
        finally:
            deadline = time.monotonic() + 2
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if proc.poll() is not None:
                proc.wait(timeout=1)

    monkeypatch.setattr(signals_mod, "execute_signal", create_autospec(orig_execute_signal, side_effect=_exec_for_timeout))
    monkeypatch.setattr(signals_mod, "operation_timeout_seconds", create_autospec(orig_op_timeout, return_value=0.15))

    timeout_owned: subprocess.Popen[bytes] | None = None
    try:
        async with REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8951") as client:
            resp = await client.post(
                "/internal/ai-finance/signals",
                headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                json=_body("stats"),
            )
        assert resp.status_code == 503
        assert resp.json()["code"] == "signal_timeout"
        assert timeout_spawned.wait(2)
        assert timeout_cancelled_seen.wait(2)
        timeout_owned = timeout_children[0]
        reaper_spy.assert_any_call(timeout_owned.pid)
        deadline = time.monotonic() + 2
        while timeout_owned.poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        rc = timeout_owned.poll()
        assert rc in {-signal.SIGTERM, -signal.SIGKILL}
        assert timeout_owned.wait(timeout=1) == rc
        with pytest.raises(ProcessLookupError):
            os.kill(timeout_owned.pid, 0)
    finally:
        if timeout_owned is not None and timeout_owned.poll() is None:
            signals_mod.kill_owned_group(timeout_owned.pid)
            timeout_owned.wait(timeout=2)

    # 2. Cancellation -> CancelledError + reaps process group
    reaper_spy.reset_mock()
    cancel_children: list[subprocess.Popen[bytes]] = []
    cancel_spawned = threading.Event()
    cancel_seen = threading.Event()

    def _exec_for_cancel(
        parsed: dict[str, Any],
        *,
        state_root: Path,
        python_executable: Path | None,
        embedding_model: str,
        embedding_dim: int,
        child_env: Any,
        command: Any = run_json_command,
        on_spawn: Any = None,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        del parsed, state_root, python_executable, embedding_model, embedding_dim, child_env, command
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cancel_children.append(proc)
        try:
            on_spawn(proc.pid)
            cancel_spawned.set()
            if cancelled is not None and cancelled.wait(5):
                cancel_seen.set()
            return {"ok": False, "code": "signal_timeout", "error": "cancelled"}
        finally:
            deadline = time.monotonic() + 2
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if proc.poll() is not None:
                proc.wait(timeout=1)

    monkeypatch.setattr(signals_mod, "execute_signal", create_autospec(orig_execute_signal, side_effect=_exec_for_cancel))
    monkeypatch.setattr(signals_mod, "operation_timeout_seconds", create_autospec(orig_op_timeout, return_value=5.0))
    cancel_owned: subprocess.Popen[bytes] | None = None
    try:
        task = asyncio.create_task(handler.handle_signals(_body("stats")))
        assert await asyncio.to_thread(cancel_spawned.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(cancel_seen.wait, 2)
        cancel_owned = cancel_children[0]
        reaper_spy.assert_any_call(cancel_owned.pid)
        deadline = time.monotonic() + 2
        while cancel_owned.poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        rc = cancel_owned.poll()
        assert rc in {-signal.SIGTERM, -signal.SIGKILL}
        assert cancel_owned.wait(timeout=1) == rc
        with pytest.raises(ProcessLookupError):
            os.kill(cancel_owned.pid, 0)
    finally:
        if cancel_owned is not None and cancel_owned.poll() is None:
            signals_mod.kill_owned_group(cancel_owned.pid)
            cancel_owned.wait(timeout=2)
