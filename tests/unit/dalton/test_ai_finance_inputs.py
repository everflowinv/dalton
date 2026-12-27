"""Tool refusal and admin prepare/read wiring for one AI-finance batch."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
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

from scripts.dalton import ai_finance_access as access  # noqa: E402
from plugins.dalton_data.backend.database import ai_finance as ai_finance_db  # noqa: E402
from plugins.dalton_data.backend.settings import get_ai_finance_owner_user_id  # noqa: E402
from plugins.dalton_data.backend.tools import ai_finance_inputs_tools as tools  # noqa: E402
from scripts.dalton.research_runtime.host_connectors import ai_finance_internal  # noqa: E402
from src.dalton.access_tiers import is_internal_or_admin  # noqa: E402
from src.dalton.database.automation_execution_lock import lock_report_execution  # noqa: E402
from src.dalton.settings import resolve_fund_automation_internal_target  # noqa: E402

HKT = ZoneInfo("Asia/Hong_Kong")
BRIDGE_TOKEN = "bridge-mcp-token-secret"
ADMIN_TOKEN = "bridge-admin-token-secret"
OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "99999999-9999-4999-8999-999999999999"
WORKSPACE = "22222222-2222-4222-8222-222222222222"
THREAD = "33333333-3333-4333-8333-333333333333"
RUN = "44444444-4444-4444-8444-444444444444"
OTHER_RUN = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
AUTOMATION = "55555555-5555-4555-8555-555555555555"
EXECUTION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
EXECUTION_2 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
SCHEDULED = datetime(2026, 11, 11, 20, 0, tzinfo=HKT)
STARTED = datetime(2026, 11, 11, 20, 5, tzinfo=HKT)
LATER = datetime(2026, 11, 11, 22, 30, tzinfo=HKT)
DATE = "2026-11-11"
DOCUMENT = "AI revenue grew"
DOCUMENT_SHA = hashlib.sha256(DOCUMENT.encode("utf-8")).hexdigest()


class _NullCM:
    async def __aenter__(self) -> _NullCM:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _Cursor:
    def __init__(self, clock: dict[str, Any], calls: list[tuple[Any, Any]]) -> None:
        self.clock = clock
        self.calls = calls

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append((sql, params))

    async def fetchone(self) -> dict[str, Any]:
        return dict(self.clock)


class _Conn:
    def __init__(self, clock: dict[str, Any], calls: list[tuple[Any, Any]]) -> None:
        self.clock = clock
        self.calls = calls

    def transaction(self) -> _NullCM:
        return _NullCM()

    def cursor(self, row_factory: Any = None) -> _Cursor:
        del row_factory
        return _Cursor(self.clock, self.calls)


class _Pool:
    def __init__(self, clock: dict[str, Any], calls: list[tuple[Any, Any]]) -> None:
        self.clock = clock
        self.calls = calls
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
                return _Conn(pool.clock, pool.calls)

            async def __aexit__(self, *_args: object) -> bool:
                pool.held -= 1
                return False

        return _CM()


def _config(**overrides: Any) -> dict[str, Any]:
    configurable = {
        "user_id": OWNER.upper(),
        "workspace_id": WORKSPACE.upper(),
        "thread_id": THREAD.upper(),
        "run_id": RUN.upper(),
        "turn_origin_automation_id": AUTOMATION.upper(),
        "automation_execution_id": EXECUTION.upper(),
    }
    configurable.update(overrides)
    return {"configurable": configurable}


def _row(profile: str, *, run_id: str = RUN) -> dict[str, Any]:
    return {
        "automation_execution_id": EXECUTION,
        "automation_id": AUTOMATION,
        "status": "running",
        "conversation_thread_id": THREAD,
        "conversation_response_id": run_id,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "metadata": {
            "report_profile": {
                "profile": profile,
                "report_targets": ["feishu:chat:oc_marketdigest"],
                "failure_targets": [],
            }
        },
    }


def _install(monkeypatch: pytest.MonkeyPatch, handler: Any) -> SimpleNamespace:
    clock = {"scheduled_at": SCHEDULED, "started_at": STARTED}
    sql_calls: list[tuple[Any, Any]] = []
    pool = _Pool(clock, sql_calls)
    http_calls: list[dict[str, Any]] = []
    seen: list[dict[str, Any]] = []
    profile = ["ai-finance-daily"]
    run_ids = [RUN]
    owner_value: list[str | None] = [OWNER]
    internal_open = [True]
    real_auth = ai_finance_db.authorize_ai_finance_execution

    async def _lock(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any]:
        del cur
        assert for_update is False
        assert execution_id == EXECUTION
        return _row(profile[0], run_id=run_ids[0])

    async def _auth(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        return await real_auth(**kwargs)

    async def _internal(user_id: str | None) -> bool:
        return internal_open[0] and bool(user_id)

    def _owner() -> str | None:
        return owner_value[0]

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        http_calls.append({
            "timeout": kwargs.get("timeout"),
            "trust_env": kwargs.get("trust_env"),
            "held": pool.held,
        })
        kwargs["transport"] = httpx.MockTransport(handler)
        return REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(ai_finance_db, "get_db_connection", pool)
    monkeypatch.setattr(
        ai_finance_db,
        "lock_report_execution",
        create_autospec(lock_report_execution, side_effect=_lock),
    )
    monkeypatch.setattr(
        tools,
        "authorize_ai_finance_execution",
        create_autospec(real_auth, side_effect=_auth),
    )
    monkeypatch.setattr(
        tools,
        "is_internal_or_admin",
        create_autospec(is_internal_or_admin, side_effect=_internal),
    )
    monkeypatch.setattr(
        tools,
        "get_ai_finance_owner_user_id",
        create_autospec(get_ai_finance_owner_user_id, side_effect=_owner),
    )
    monkeypatch.setattr(
        tools,
        "resolve_fund_automation_internal_target",
        create_autospec(
            resolve_fund_automation_internal_target,
            return_value=("http://bridge.invalid", ADMIN_TOKEN, "X-Dalton-Bridge-Token"),
        ),
    )
    monkeypatch.setattr(tools.httpx, "AsyncClient", factory)
    prepare_tool, read_tool = tools.create_ai_finance_inputs_tools()
    return SimpleNamespace(
        pool=pool,
        http_calls=http_calls,
        seen=seen,
        sql_calls=sql_calls,
        profile=profile,
        run_ids=run_ids,
        owner_value=owner_value,
        internal_open=internal_open,
        prepare=prepare_tool,
        read=read_tool,
    )


def _host_prepare() -> dict[str, Any]:
    return {
        "ok": True,
        "code": "ok",
        "profile": "ai-finance-daily",
        "batch_id": DATE,
        "started_at": STARTED.isoformat(),
        "window": {
            "timezone": "Asia/Hong_Kong",
            "start": datetime(2026, 11, 10, 20, 5, tzinfo=HKT).isoformat(),
            "end": STARTED.isoformat(),
            "hours": 24,
        },
        "stages": {"earnings": "complete"},
        "reused": [],
        "errors": [],
        "inconsistent": False,
        "recovered": False,
        "manifest_ready": True,
        "candidate_doc_ids": ["doc1"],
        "resources": ["manifest", "earnings", "candidate", "news_seen"],
    }


def test_tool_signatures_have_no_path_or_clock() -> None:
    prepare_tool, read_tool = tools.create_ai_finance_inputs_tools()
    prepare_signature = inspect.signature(prepare_tool.coroutine)
    read_signature = inspect.signature(read_tool.coroutine)
    assert list(prepare_signature.parameters) == ["config"]
    assert prepare_signature.parameters["config"].kind is inspect.Parameter.KEYWORD_ONLY
    assert list(read_signature.parameters) == [
        "batch_id",
        "resource",
        "doc_id",
        "offset",
        "max_chars",
        "config",
    ]
    assert read_signature.parameters["config"].kind is inspect.Parameter.KEYWORD_ONLY
    assert "state_root" not in prepare_signature.parameters
    assert "period" not in inspect.signature(ai_finance_db.authorize_ai_finance_execution).parameters
    assert "state_root" not in (prepare_tool.description or "")
    assert "ai_finance_read" in (prepare_tool.description or "")
    assert "news_seen" in (prepare_tool.description or "")
    assert "news_seen" in (read_tool.description or "")
    assert tools.ResourceName.__args__ == access._RESOURCE_ORDER
    assert tools._RESOURCE_ORDER == access._RESOURCE_ORDER
    assert tools._RESOURCES == access._RESOURCES
    parsed, refused = tools._parse_read(DATE, "news_seen", None, 0, 16)
    assert refused is None
    assert parsed is not None and parsed["resource"] == "news_seen"
    doc_refusal = json.loads(tools._parse_read(DATE, "news_seen", "doc1", 0, 16)[1] or "")
    assert doc_refusal["code"] == "invalid_doc_id"
    from plugins.dalton_data.backend.tools import ai_finance_common

    assert tools._PREPARE_HTTP_TIMEOUT_S == 7260.0
    assert tools._HTTP_TIMEOUT_S == 30.0
    assert ai_finance_common._MAX_HOST_RESPONSE_BYTES_128K == 128 * 1024


@pytest.mark.asyncio
async def test_gate_refusals_make_no_http_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("http")

    installed = _install(monkeypatch, handler)
    chat = json.loads(await installed.prepare.ainvoke({}, config={"configurable": {}}))
    assert chat["code"] == "not_automation_run"
    assert installed.seen == []
    installed.owner_value[0] = OTHER
    wrong_owner = json.loads(await installed.prepare.ainvoke({}, config=_config()))
    assert wrong_owner["code"] == "not_allowed"
    installed.owner_value[0] = OWNER
    installed.internal_open[0] = False
    external = json.loads(await installed.read.ainvoke(
        {"batch_id": DATE, "resource": "manifest"},
        config=_config(),
    ))
    assert external["code"] == "not_allowed"
    installed.internal_open[0] = True
    installed.profile[0] = "market-digest-am"
    wrong_profile = json.loads(await installed.prepare.ainvoke({}, config=_config()))
    assert wrong_profile["code"] == "profile_mismatch"
    installed.profile[0] = "ai-finance-daily"
    installed.run_ids[0] = OTHER_RUN
    wrong_run = json.loads(await installed.prepare.ainvoke({}, config=_config()))
    assert wrong_run["code"] == "run_mismatch"
    bad_batch = json.loads(await installed.read.ainvoke(
        {"batch_id": "/tmp/secret", "resource": "manifest"},
        config=_config(),
    ))
    assert bad_batch["code"] == "invalid_batch"
    bad_doc = json.loads(await installed.read.ainvoke(
        {"batch_id": DATE, "resource": "candidate", "doc_id": "a/../../x"},
        config=_config(),
    ))
    assert bad_doc["code"] == "invalid_doc_id"
    assert installed.http_calls == []
    assert installed.pool.held == 0


@pytest.mark.asyncio
async def test_prepare_uses_real_authorization_before_http(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_host_prepare())

    installed = _install(monkeypatch, handler)
    result = json.loads(await installed.prepare.ainvoke({}, config=_config()))
    assert result["ok"] is True
    assert result["batch_id"] == DATE
    assert result["candidate_doc_ids"] == ["doc1"]
    assert "text" not in result
    assert installed.pool.held == 0
    assert installed.pool.max_held == 1
    assert installed.http_calls[0]["held"] == 0
    assert installed.http_calls[0]["trust_env"] is False
    assert installed.http_calls[0]["timeout"] == 7260.0
    assert installed.seen == [{
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "thread_id": THREAD,
        "run_id": RUN,
        "automation_id": AUTOMATION,
        "execution_id": EXECUTION,
    }]
    sql, params = installed.sql_calls[0]
    assert "scheduled_at" in sql and "started_at" in sql
    assert params == (EXECUTION, AUTOMATION)
    request = captured[0]
    body = json.loads(request.content.decode("utf-8"))
    assert set(body) == {
        "automation_execution_id",
        "scheduled_at",
        "started_at",
        "owner_user_id",
        "user_id",
        "workspace_id",
        "thread_id",
        "profile",
    }
    assert datetime.fromisoformat(body["scheduled_at"]) == SCHEDULED
    assert datetime.fromisoformat(body["started_at"]) == STARTED
    assert body["user_id"] == OWNER
    assert "period" not in body
    assert "state_root" not in body
    headers = {key.lower(): value for key, value in request.headers.items()}
    assert headers["authorization"] == f"Bearer {ADMIN_TOKEN}"
    assert headers["x-dalton-bridge-token"] == ADMIN_TOKEN
    assert str(request.url).endswith("/internal/ai-finance/prepare")


@pytest.mark.asyncio
async def test_prepare_timeout_and_host_text_are_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("late")

    installed = _install(monkeypatch, timeout)
    timed = json.loads(await installed.prepare.ainvoke({}, config=_config()))
    assert timed["ok"] is False
    assert timed["code"] == "prepare_unconfirmed"
    assert "late" not in json.dumps(timed)

    def leaked(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={
            "ok": False,
            "code": "hash_mismatch",
            "error": "The prepared batch failed the hash check.",
            "text": "SECRET-RESEARCH",
            "path": "/tmp/state",
            "batch_id": DATE,
        })

    installed = _install(monkeypatch, leaked)
    failure = json.loads(await installed.read.ainvoke(
        {"batch_id": DATE, "resource": "earnings"},
        config=_config(),
    ))
    blob = json.dumps(failure)
    assert failure["ok"] is False
    assert failure["code"] == "hash_mismatch"
    assert failure["batch_id"] == DATE
    assert "SECRET-RESEARCH" not in blob
    assert "/tmp/state" not in blob


def test_ai_finance_response_enforces_size_bound() -> None:
    huge_status, huge = ai_finance_internal._ai_finance_response(
        {"ok": True, "text": "密" * 80000},
        failed_code="read_failed",
    )
    assert huge_status == 409
    assert huge["code"] == "response_exceeds_bound"
    assert "text" not in huge


def test_earnings_scan_runs_as_a_plain_file(tmp_path: Path) -> None:
    """Host jobs start this script by its path, without the repo on PYTHONPATH."""
    script = Path(__file__).resolve().parents[3] / "scripts/dalton/ai_finance/alphaengine_earnings_ai_scan.py"
    proc = subprocess.run(
        [sys.executable, str(script), "self-test"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
