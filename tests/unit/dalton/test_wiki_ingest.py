"""Unit tests for company-wiki ingestion across the host bridge (`POST /wiki/ingest`) and Dalton tool (`ingest_company_wiki`)."""

from __future__ import annotations

import base64
import json
import sys
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
import redis.asyncio as aioredis
from deepagents.backends.protocol import FileDownloadResponse

from harness.agent.backends.sandbox import SandboxBackend
from harness.core.sandbox.jobs.runner import Ended, Failed, JobHandle, JobRef, Running
from src.dalton.database import wiki_ingests as db_wiki_ingests
from src.dalton.tools import build_dalton_tools
from src.dalton.tools import wiki_tools
from src.utils.cache.redis_cache import RedisCacheClient

REPO_ROOT = Path(__file__).resolve().parents[3]
BRIDGE_DIR = REPO_ROOT / "scripts" / "dalton"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))



@pytest.fixture(autouse=True)
def _wiki_caller_is_internal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every tool-level test here is an internal team member ingesting wiki docs."""
    monkeypatch.setattr(
        wiki_tools,
        "get_user_tier",
        create_autospec(wiki_tools.get_user_tier, return_value="internal"),
    )








# ---------------------------------------------------------------------------
# 1. Bridge Authentication & Read-Only MCP Route Tests
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# 2. Bridge Validation Tests (slug, alias, content_type, size, ext, full-byte secrets)
# ---------------------------------------------------------------------------










# ---------------------------------------------------------------------------
# 3. Bridge Security Fix 1: `--content @path` Host File Read Prevention
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# 4. Bridge Execution, Dry-Run, Audit Log, Concurrency, Request-ID Replay & Cancellation
# ---------------------------------------------------------------------------












# ---------------------------------------------------------------------------
# 5. Dalton Tool (`ingest_company_wiki`) Tests
# ---------------------------------------------------------------------------


def test_ingest_company_wiki_bound_to_both_chief_of_staff_and_analyst() -> None:
    cos_tools = {t.name for t in build_dalton_tools("chief_of_staff")}
    analyst_tools = {t.name for t in build_dalton_tools("analyst")}
    assert "ingest_company_wiki" in cos_tools
    assert "ingest_company_wiki" in analyst_tools


@pytest.mark.asyncio
async def test_ingest_company_wiki_two_step_flow_pending_to_done_and_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_verify_access = create_autospec(
        wiki_tools.verify_workspace_access, return_value={"workspace_id": "ws-nvda"}
    )
    mock_resolve_home = create_autospec(
        wiki_tools.resolve_caller_home_workspace_id, return_value="ws-home-u1"
    )
    mock_resolve_email = create_autospec(
        wiki_tools.resolve_user_email, return_value="alice@dalton.test"
    )
    mock_create_pending = create_autospec(
        db_wiki_ingests.create_pending_wiki_ingest,
        return_value={"ingest_id": "req-fixed-uuid", "status": "pending"},
    )
    mock_update_status = create_autospec(
        db_wiki_ingests.update_wiki_ingest_status,
        return_value={"ingest_id": "req-fixed-uuid", "status": "done", "doc_id": "2048"},
    )
    mock_call_bridge = create_autospec(wiki_tools.call_bridge_wiki_ingest)

    monkeypatch.setattr(wiki_tools, "verify_workspace_access", mock_verify_access)
    monkeypatch.setattr(wiki_tools, "resolve_caller_home_workspace_id", mock_resolve_home)
    monkeypatch.setattr(wiki_tools, "resolve_user_email", mock_resolve_email)
    monkeypatch.setattr(wiki_tools, "create_pending_wiki_ingest", mock_create_pending)
    monkeypatch.setattr(wiki_tools, "update_wiki_ingest_status", mock_update_status)
    monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", mock_call_bridge)

    async def _eval_1(script: str, numkeys: int, *keys_and_args: Any) -> int:
        return 1

    mock_redis = create_autospec(aioredis.Redis, instance=True)
    mock_redis.eval.side_effect = _eval_1

    mock_cache = create_autospec(RedisCacheClient, instance=True)
    mock_cache.enabled = True
    mock_cache.client = mock_redis
    monkeypatch.setattr(wiki_tools, "get_cache_client", lambda: mock_cache)

    tool_fn = wiki_tools.build_ingest_company_wiki_tool(allow_home_workspace=True)
    run_config = {
        "configurable": {
            "user_id": "user-alice",
            "workspace_id": "home",
            "thread_id": "thread-cos-1",
        }
    }

    # Step 1: confirm=False -> dry_run=True preview, no DB write, no Redis rate-limit increment
    mock_call_bridge.return_value = (
        200,
        {
            "ok": True,
            "status": "dry_run",
            "dry_run": True,
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "date": "2026-10-25",
            "filename": "2026-10-25-专家访谈.md",
            "filepath": "wiki/companies/NVDA/2026-10-25-专家访谈.md",
            "size_bytes": 120,
            "char_count": 60,
            "sha256": "abc123sha",
            "suspected_sell_side": False,
            "duplicate": False,
        },
    )
    preview_raw = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "date": "2026-10-25",
            "content": "Expert call notes on NVDA networking.",
            "confirm": False,
        },
        config=run_config,
    )
    preview = json.loads(preview_raw)
    assert preview["ok"] is True
    assert preview["status"] == "dry_run"
    assert preview["dry_run"] is True
    mock_create_pending.assert_not_called()
    mock_update_status.assert_not_called()
    mock_redis.eval.assert_not_called()

    sent_preview_req = mock_call_bridge.call_args.args[0]
    assert sent_preview_req["dry_run"] is True
    assert "request_id" not in sent_preview_req
    assert sent_preview_req["ingested_by"] == {
        "user_id": "user-alice",
        "email": "alice@dalton.test",
    }
    assert sent_preview_req["ingested_via"] == {
        "workspace_id": "ws-home-u1",
        "thread_id": "thread-cos-1",
    }

    # Step 2: confirm=True -> creates `pending` row first, passes stable `request_id` to bridge, updates row to `done`
    mock_call_bridge.return_value = (
        200,
        {
            "ok": True,
            "status": "ingested",
            "dry_run": False,
            "doc_id": 2048,
            "document_id": "wiki:2048",
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "date": "2026-10-25",
            "filename": "2026-10-25-专家访谈.md",
            "filepath": "wiki/companies/NVDA/2026-10-25-专家访谈.md",
            "sha256": "abc123sha",
            "tags": ["#NVDA"],
        },
    )
    ingest_raw = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "date": "2026-10-25",
            "content": "Expert call notes on NVDA networking.",
            "confirm": True,
        },
        config=run_config,
    )
    ingest_res = json.loads(ingest_raw)
    assert ingest_res["ok"] is True
    assert ingest_res["status"] == "ingested"
    assert ingest_res["document_id"] == "wiki:2048"
    assert ingest_res["db_status"] == "done"

    mock_create_pending.assert_called_once()
    pending_kwargs = mock_create_pending.call_args.kwargs
    generated_req_id = pending_kwargs["request_id"]
    assert isinstance(generated_req_id, str) and len(generated_req_id) == 36

    sent_commit_req = mock_call_bridge.call_args.args[0]
    assert sent_commit_req["request_id"] == generated_req_id
    assert sent_commit_req["dry_run"] is False

    mock_update_status.assert_called_once_with(
        generated_req_id,
        status="done",
        doc_id=2048,
        filepath="wiki/companies/NVDA/2026-10-25-专家访谈.md",
        sha256="abc123sha",
        target_type="company",
        target="NVDA",
        content_type="专家访谈",
        doc_date="2026-10-25",
    )


@pytest.mark.asyncio
async def test_ingest_company_wiki_remote_sandbox_realpath_symlinks_shell_chars_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2 Fix 2: Simulated remote sandbox (`workspace_dir` not on local host), shell chars, symlinks to sibling workspace, and check failures."""
    remote_ws_dir = "/remote/nonexistent_host_path/workspaces/nvda"
    assert not Path(remote_ws_dir).exists()

    backend = create_autospec(SandboxBackend, instance=True)
    backend.workspace_dir = remote_ws_dir
    backend.root_dir = remote_ws_dir

    monkeypatch.setattr(
        wiki_tools,
        "verify_workspace_access",
        create_autospec(wiki_tools.verify_workspace_access, return_value={"workspace_id": "ws-nvda"}),
    )
    mock_call_bridge = create_autospec(
        wiki_tools.call_bridge_wiki_ingest,
        return_value=(200, {"ok": True, "status": "dry_run", "dry_run": True}),
    )
    monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", mock_call_bridge)
    monkeypatch.setattr(
        wiki_tools,
        "resolve_user_email",
        create_autospec(wiki_tools.resolve_user_email, return_value="u@dalton.test"),
    )

    tool_fn = wiki_tools.build_ingest_company_wiki_tool(
        filesystem_backend=backend, allow_home_workspace=False
    )
    cfg = {"configurable": {"user_id": "u-1", "workspace_id": "ws-nvda", "thread_id": "th-1"}}

    # 1. Filenames with `;`, `$(...)`, backticks, quotes, traversal, or `.agents` -> rejected before any sandbox call
    for bad_path in (
        "notes/bad;rm -rf.md",
        "notes/$(id).md",
        "notes/`whoami`.md",
        "notes/'quote'.md",
        "../amd/secret.md",
        "/remote/nonexistent_host_path/workspaces/amd/note.md",
        ".agents/memory/x.md",
    ):
        res = await tool_fn.ainvoke(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "研究笔记",
                "date": "2026-10-25",
                "file_path": bad_path,
                "confirm": False,
            },
            config=cfg,
        )
        assert res.startswith("ERROR:"), f"Expected rejection for {bad_path!r}, got {res!r}"
    backend.start_code_job.assert_not_called()
    mock_call_bridge.assert_not_called()

    def _handle(cid: str = "bg-1") -> JobHandle:
        return JobHandle(
            JobRef(
                command_id=cid,
                state_dir=f"/.system/jobs/{cid}",
                log_path=f"/tmp/{cid}.log",
                trace_path=f"/tmp/{cid}.jsonl",
                log_relpath=f"{cid}.log",
            ),
            datetime.now(tz=timezone.utc),
        )

    def _make_ended(exit_code: int, stdout_text: str, *, job_exit_code: int = 0) -> Ended:
        output = json.dumps({"exit_code": exit_code, "stdout": stdout_text, "stderr": ""})
        return Ended(_handle(), exit_code=job_exit_code, output=output)

    # 2. Metadata check job failure (`Failed` outcome) -> fail closed (rejected)
    backend.start_code_job.side_effect = None
    backend.start_code_job.return_value = Failed(
        _handle("bg-fail"), reason="transport", message="sandbox error"
    )
    res_cmd_fail = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "file_path": "notes/call.md",
            "confirm": False,
        },
        config=cfg,
    )
    assert res_cmd_fail.startswith("ERROR:")
    backend.adownload_files.assert_not_called()

    # 2b. One-shot python itself exited non-zero (even with valid JSON stdout) -> fail closed
    backend.start_code_job.return_value = _make_ended(
        0, "directory\ndirectory\nregular file\n", job_exit_code=1
    )
    res_py_fail = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "file_path": "notes/call.md",
            "confirm": False,
        },
        config=cfg,
    )
    assert res_py_fail.startswith("ERROR:")
    assert "Sandbox metadata inspection job failed (exit=1)" in res_py_fail
    backend.adownload_files.assert_not_called()

    # 2c. Job outlived its wait (Running) -> stopped, never read as success,
    # and no dangling job is left behind.
    backend.start_code_job.side_effect = None
    backend.start_code_job.return_value = Running(_handle("bg-stuck"))
    res_stuck = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "file_path": "notes/call.md",
            "confirm": False,
        },
        config=cfg,
    )
    assert res_stuck.startswith("ERROR:")
    backend.stop_job.assert_called_once()
    _, stop_kwargs = backend.stop_job.call_args
    assert stop_kwargs.get("discard") is True
    backend.adownload_files.assert_not_called()

    # 3. Symlink on intermediate directory or leaf file -> rejected
    backend.start_code_job.side_effect = [
        _make_ended(0, "directory\nsymbolic link\nregular file\n"),
    ]
    res_sym_dir = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "file_path": "notes/call.md",
            "confirm": False,
        },
        config=cfg,
    )
    assert res_sym_dir.startswith("ERROR:")
    assert "Symlink" in res_sym_dir
    backend.adownload_files.assert_not_called()

    # 4. Realpath resolving to a sibling workspace (`/remote/.../workspaces/amd/notes/call.md`) -> rejected
    backend.start_code_job.side_effect = [
        _make_ended(0, "directory\ndirectory\nregular file\n"),
        _make_ended(
            0,
            f"{remote_ws_dir}\n/remote/nonexistent_host_path/workspaces/amd/notes/call.md\n",
        ),
    ]
    res_sibling = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "file_path": "notes/call.md",
            "confirm": False,
        },
        config=cfg,
    )
    assert res_sibling.startswith("ERROR:")
    assert "escapes caller workspace" in res_sibling
    backend.adownload_files.assert_not_called()

    # 5. Valid remote sandbox file -> stat and realpath pass, and `adownload_files` is called with the resolved realpath
    expected_resolved = f"{remote_ws_dir}/notes/call.md"
    backend.start_code_job.side_effect = [
        _make_ended(0, "directory\ndirectory\nregular file\n"),
        _make_ended(0, f"{remote_ws_dir}\n{expected_resolved}\n"),
    ]
    backend.adownload_files.return_value = [
        FileDownloadResponse(path=expected_resolved, content=b"# Valid remote workspace note")
    ]
    res_ok = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "file_path": "notes/call.md",
            "confirm": False,
        },
        config=cfg,
    )
    assert json.loads(res_ok)["ok"] is True
    # Confirm check and read used the exact same resolved realpath
    backend.adownload_files.assert_called_once_with([expected_resolved])
    sent_file = mock_call_bridge.call_args.args[0]["file"]
    assert sent_file["filename"] == "call.md"
    assert base64.b64decode(sent_file["content_b64"]) == b"# Valid remote workspace note"


@pytest.mark.asyncio
async def test_ingest_company_wiki_redis_atomic_rate_limit_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2 Fix 4 & 10 + Round 3 Fix 4: Atomic single-step Lua `eval` in Redis and fail-closed on `confirm=True` when Redis errors."""
    monkeypatch.setattr(
        wiki_tools,
        "verify_workspace_access",
        create_autospec(wiki_tools.verify_workspace_access, return_value={"workspace_id": "ws-nvda"}),
    )
    mock_call_bridge = create_autospec(
        wiki_tools.call_bridge_wiki_ingest,
        return_value=(200, {"ok": True, "status": "dry_run", "dry_run": True}),
    )
    monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", mock_call_bridge)
    monkeypatch.setattr(
        wiki_tools,
        "resolve_user_email",
        create_autospec(wiki_tools.resolve_user_email, return_value="u@dalton.test"),
    )

    eval_calls: list[tuple[str, int, tuple[Any, ...]]] = []
    mock_redis = create_autospec(aioredis.Redis, instance=True)

    async def _on_eval(script: str, numkeys: int, *keys_and_args: Any) -> int:
        eval_calls.append((script, numkeys, keys_and_args))
        return len(eval_calls)

    mock_redis.eval.side_effect = _on_eval

    mock_cache = create_autospec(RedisCacheClient, instance=True)
    mock_cache.enabled = True
    mock_cache.client = mock_redis
    monkeypatch.setattr(wiki_tools, "get_cache_client", lambda: mock_cache)

    # 1. First atomic increment (count=1) executes single Lua EVAL (INCR + EXPIRE in one step)
    allowed_1, count_1 = await wiki_tools.check_and_increment_wiki_ingest_rate_limit("u-atomic")
    assert allowed_1 is True
    assert count_1 == 1
    assert len(eval_calls) == 1
    assert "redis.call('INCR', KEYS[1])" in eval_calls[0][0]
    assert "redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))" in eval_calls[0][0]
    assert eval_calls[0][1] == 1
    assert eval_calls[0][2] == ("dalton:wiki_ingest:rate:u-atomic", 3600)

    # 2. Second atomic increment (count=2) also executes single Lua EVAL
    allowed_2, count_2 = await wiki_tools.check_and_increment_wiki_ingest_rate_limit("u-atomic")
    assert allowed_2 is True
    assert count_2 == 2
    assert len(eval_calls) == 2

    # 3. Over limit (count = 31) -> rejected with `rate_limited`
    async def _eval_over_limit(script: str, numkeys: int, *keys_and_args: Any) -> int:
        return wiki_tools.WIKI_INGEST_RATE_LIMIT_PER_HOUR + 1

    mock_redis.eval.side_effect = _eval_over_limit

    tool_fn = wiki_tools.build_ingest_company_wiki_tool(allow_home_workspace=False)
    cfg = {"configurable": {"user_id": "u-burst", "workspace_id": "ws-nvda", "thread_id": "th-1"}}

    res_burst = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "content": "Burst note.",
            "confirm": True,
        },
        config=cfg,
    )
    parsed_burst = json.loads(res_burst)
    assert parsed_burst["ok"] is False
    assert parsed_burst["status"] == "rate_limited"
    mock_call_bridge.assert_not_called()

    # 4. Redis failure / unavailable: `confirm=True` MUST fail closed, while `confirm=False` preview succeeds
    mock_redis.eval.side_effect = RuntimeError("Redis connection refused")

    res_preview_redis_down = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "content": "Preview while Redis is down.",
            "confirm": False,
        },
        config=cfg,
    )
    assert json.loads(res_preview_redis_down)["ok"] is True
    assert mock_call_bridge.call_count == 1

    mock_call_bridge.reset_mock()
    res_commit_redis_down = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "content": "Commit while Redis is down.",
            "confirm": True,
        },
        config=cfg,
    )
    parsed_down = json.loads(res_commit_redis_down)
    assert parsed_down["ok"] is False
    assert parsed_down["status"] == "rate_limit_unavailable"
    mock_call_bridge.assert_not_called()


@pytest.mark.asyncio
async def test_pending_and_update_wiki_ingest_db_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_cur = create_autospec(psycopg.AsyncCursor, instance=True)
    mock_cur.fetchone.side_effect = [
        {
            "ingest_id": "00000000-0000-0000-0000-000000000001",
            "user_id": "u-1",
            "workspace_id": "ws-nvda",
            "thread_id": "th-1",
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "doc_date": "2026-10-25",
            "sha256": "deadbeef",
            "doc_id": None,
            "filepath": None,
            "status": "pending",
        },
        {
            "ingest_id": "00000000-0000-0000-0000-000000000001",
            "user_id": "u-1",
            "workspace_id": "ws-nvda",
            "thread_id": "th-1",
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "doc_date": "2026-10-25",
            "sha256": "deadbeef",
            "doc_id": "2048",
            "filepath": "wiki/companies/NVDA/2026-10-25-专家访谈.md",
            "status": "done",
        },
        # Third fetchone: UPDATE ... WHERE status IS DISTINCT FROM 'done' returns None when row is already 'done'
        None,
        # Fourth fetchone: fallback SELECT returns the existing 'done' row intact
        {
            "ingest_id": "00000000-0000-0000-0000-000000000001",
            "user_id": "u-1",
            "workspace_id": "ws-nvda",
            "thread_id": "th-1",
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "doc_date": "2026-10-25",
            "sha256": "deadbeef",
            "doc_id": "2048",
            "filepath": "wiki/companies/NVDA/2026-10-25-专家访谈.md",
            "status": "done",
        },
    ]

    @asynccontextmanager
    async def _cursor_ctx(*args: Any, **kwargs: Any):
        yield mock_cur

    mock_conn = create_autospec(psycopg.AsyncConnection, instance=True)
    mock_conn.cursor.side_effect = _cursor_ctx

    @asynccontextmanager
    async def _conn_ctx():
        yield mock_conn

    monkeypatch.setattr(db_wiki_ingests, "get_db_connection", _conn_ctx)

    pending_row = await db_wiki_ingests.create_pending_wiki_ingest(
        request_id="00000000-0000-0000-0000-000000000001",
        user_id="u-1",
        workspace_id="ws-nvda",
        thread_id="th-1",
        target_type="company",
        target="NVDA",
        content_type="专家访谈",
        doc_date="2026-10-25",
        sha256="deadbeef",
    )
    assert pending_row["status"] == "pending"
    assert pending_row["doc_id"] is None

    done_row = await db_wiki_ingests.update_wiki_ingest_status(
        "00000000-0000-0000-0000-000000000001",
        status="done",
        doc_id=2048,
        filepath="wiki/companies/NVDA/2026-10-25-专家访谈.md",
    )
    assert done_row["status"] == "done"
    assert done_row["doc_id"] == "2048"

    # Round 3 Fix 1: Attempting `done -> failed` must be blocked by `WHERE status IS DISTINCT FROM 'done'`
    after_failed_attempt = await db_wiki_ingests.update_wiki_ingest_status(
        "00000000-0000-0000-0000-000000000001",
        status="failed",
    )
    assert after_failed_attempt["status"] == "done"
    assert after_failed_attempt["doc_id"] == "2048"

    assert mock_cur.execute.call_count == 4
    insert_sql, _ = mock_cur.execute.call_args_list[0].args
    update_sql, _ = mock_cur.execute.call_args_list[1].args
    assert "INSERT INTO dalton_wiki_ingests" in insert_sql
    assert "UPDATE dalton_wiki_ingests" in update_sql
    assert "status IS DISTINCT FROM 'done'" in update_sql


@pytest.mark.asyncio
async def test_concurrent_same_request_id_in_progress_keeps_pending_in_dalton(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 Fix 1: When bridge reports same `request_id` is in-flight (`status='in_progress'`), Dalton keeps DB row `pending` instead of marking `failed`."""
    monkeypatch.setattr(
        wiki_tools,
        "verify_workspace_access",
        create_autospec(wiki_tools.verify_workspace_access, return_value={"workspace_id": "ws-nvda"}),
    )
    monkeypatch.setattr(
        wiki_tools,
        "resolve_user_email",
        create_autospec(wiki_tools.resolve_user_email, return_value="u@dalton.test"),
    )
    mock_create_pending = create_autospec(
        db_wiki_ingests.create_pending_wiki_ingest,
        return_value={"ingest_id": "req-same-1", "status": "pending"},
    )
    mock_update_status = create_autospec(db_wiki_ingests.update_wiki_ingest_status)
    mock_call_bridge = create_autospec(
        wiki_tools.call_bridge_wiki_ingest,
        return_value=(
            409,
            {
                "ok": False,
                "status": "in_progress",
                "error_code": "request_in_progress",
                "request_id": "req-same-1",
                "error": "同一请求正在处理，稍后重试",
            },
        ),
    )
    monkeypatch.setattr(wiki_tools, "create_pending_wiki_ingest", mock_create_pending)
    monkeypatch.setattr(wiki_tools, "update_wiki_ingest_status", mock_update_status)
    monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", mock_call_bridge)

    async def _eval_1(script: str, numkeys: int, *keys_and_args: Any) -> int:
        return 1

    mock_redis = create_autospec(aioredis.Redis, instance=True)
    mock_redis.eval.side_effect = _eval_1
    mock_cache = create_autospec(RedisCacheClient, instance=True)
    mock_cache.enabled = True
    mock_cache.client = mock_redis
    monkeypatch.setattr(wiki_tools, "get_cache_client", lambda: mock_cache)

    tool_fn = wiki_tools.build_ingest_company_wiki_tool(allow_home_workspace=False)
    raw = await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "研究笔记",
            "date": "2026-10-25",
            "content": "Concurrent same request note.",
            "confirm": True,
        },
        config={"configurable": {"user_id": "u-1", "workspace_id": "ws-nvda", "thread_id": "th-1"}},
    )
    parsed = json.loads(raw)
    assert parsed["ok"] is False
    assert parsed["status"] == "in_progress"
    assert parsed["db_status"] == "pending"
    assert "同一请求正在处理，稍后重试" in parsed["error"]
    mock_update_status.assert_not_called()








