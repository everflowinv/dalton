"""Saved AI News Daily, rendered card, degraded news-only flow, and post-send news seen state.

These checks stay on local files and fakes. They do not call a database,
an embedding API, or a delivery service.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import subprocess
import sys
import time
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

from scripts.dalton.research_runtime.host_connectors import ai_finance_internal  # noqa: E402
from scripts.dalton import ai_finance_reports as reports  # noqa: E402
from scripts.dalton import ai_finance_signals as signals  # noqa: E402
from plugins.dalton_data.backend.database import ai_finance as ai_finance_db  # noqa: E402
from plugins.dalton_data.backend.settings import get_ai_finance_owner_user_id  # noqa: E402
from plugins.dalton_data.backend.tools import ai_finance_report_tools as report_tools  # noqa: E402
from src.dalton.access_tiers import is_internal_or_admin  # noqa: E402
from src.dalton.database.automation_execution_lock import lock_report_execution  # noqa: E402
from src.dalton.database.automation_reports import (  # noqa: E402
    automation_report_content_sha256,
    read_automation_report_status,
    report_card_sender,
    submit_automation_report,
)
from src.dalton.notify.dispatch import dispatch_automation_report  # noqa: E402
from src.dalton.settings import resolve_fund_automation_internal_target  # noqa: E402
from src.dalton.tools import automation_report_tools as auto_tools  # noqa: E402
from src.dalton.tools import build_dalton_tools  # noqa: E402

HKT = ZoneInfo("Asia/Hong_Kong")
OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "99999999-9999-4999-8999-999999999999"
WORKSPACE = "22222222-2222-4222-8222-222222222222"
THREAD = "33333333-3333-4333-8333-333333333333"
RUN = "44444444-4444-4444-8444-444444444444"
AUTOMATION = "55555555-5555-4555-8555-555555555555"
EXECUTION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
DATE = "2099-01-15"
NEWS_KEY = "ab" * 32
ANCIENT_KEY = "cd" * 32
ADMIN_TOKEN = "bridge-admin-token-secret"
MARKER = "CRON_RECOVERED_OK"
MARKDOWN = "\n".join([
    "## 📊 AI 新闻日报",
    "",
    "### 今日要闻",
    "1. **标题** — 摘要。（[来源](https://example.com/a)）",
    "",
    "### 来源说明",
    "_由 Eve 自动生成；新闻窗口为发送前 24 小时（香港时间）_",
    "新闻搜索成功 14/14 条 query。",
    "",
])
BUNDLE_KEYS = {
    "ok",
    "batch_id",
    "profile",
    "owner_user_id",
    "manifest_sha256",
    "bundle_hash",
    "generation",
    "outcome_sha256",
    "earnings_scan",
    "earnings_dispositions",
    "signal_records",
    "ingest",
    "stats",
}


@pytest.fixture(autouse=True)
def _clear_report_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", raising=False)


def _canon(document: object) -> bytes:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _started() -> datetime:
    return datetime(2099, 1, 15, 20, 5, tzinfo=HKT)


def _broadcast_at() -> float:
    return _started().timestamp()


def _write_prepared(root: Path, *, earnings_status: str = "complete") -> None:
    root.mkdir(parents=True, exist_ok=True)
    batch = root / "batches" / DATE
    batch.mkdir(parents=True)
    started = _started()
    if earnings_status == "complete":
        scan = {"coverage": {"ai_candidates": 0}, "candidates": []}
        earnings_bytes = _canon(scan)
        (batch / "earnings_scan.json").write_bytes(earnings_bytes)
        earnings_sha = hashlib.sha256(earnings_bytes).hexdigest()
        manifest = {
            "schema": 1,
            "batch_id": DATE,
            "started_at": started.isoformat(),
            "window": {"timezone": "Asia/Hong_Kong", "start": started.isoformat(), "end": started.isoformat(), "hours": 24},
            "artifacts": {
                "earnings_scan": {"path": "earnings_scan.json", "sha256": earnings_sha},
            },
            "candidates": [],
        }
        manifest_bytes = _canon(manifest)
        (batch / "manifest.json").write_bytes(manifest_bytes)
        manifest_sha: str | None = hashlib.sha256(manifest_bytes).hexdigest()
        stage = {"status": "complete", "artifact": "earnings_scan.json", "sha256": earnings_sha}
    else:
        manifest_sha = None
        stage = {"status": "failed", "artifact": "earnings_scan.json", "sha256": None, "error": "RuntimeError"}
    metadata = {
        "schema": 1,
        "batch_id": DATE,
        "manifest_sha256": manifest_sha,
        "stages": {"earnings": stage},
    }
    (batch / "metadata.json").write_bytes(_canon(metadata))
    clock = {
        "schema": 1,
        "batch_id": DATE,
        "started_at": started.isoformat(),
        "scheduled_at": started.replace(minute=0).isoformat(),
        "first_execution_id": EXECUTION,
        "owner_user_id": OWNER,
        "profile": "ai-finance-daily",
    }
    clocks = root / "batch_clocks"
    clocks.mkdir()
    (clocks / f"{DATE}.json").write_text(json.dumps(clock), encoding="utf-8")


def _save_bundle(root: Path) -> dict[str, Any]:
    parsed = signals.parse_signal_request({
        "action": "save",
        "batch_id": DATE,
        "automation_execution_id": EXECUTION,
        "owner_user_id": OWNER,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "thread_id": THREAD,
        "profile": "ai-finance-daily",
        "earnings_dispositions": {"records": []},
        "signal_records": {"records": []},
    })
    saved = signals.execute_signal(
        parsed,
        state_root=root,
        python_executable=None,
        embedding_model="gemini-embedding-2",
        embedding_dim=768,
        child_env=None,
    )
    assert saved["ok"] is True, saved
    return saved


def _freeze(root: Path) -> None:
    path = root / "signals" / DATE / "commit.json"
    commit = json.loads(path.read_text(encoding="utf-8"))
    directory = root / "signals" / DATE / "g" / commit["generation"]
    outcome = {
        "schema": 1,
        "bundle_hash": commit["bundle_hash"],
        "embedding_model": "gemini-embedding-2",
        "embedding_dim": 768,
        "ingest": {"inserted": 0, "updated": 0, "embedding_errors": []},
        "stats": {
            "signals": 0,
            "embedded_signals": 0,
            "embedded_signals_any_model": 0,
            "embedding_status": "empty",
            "embedding_coverage_pct": 0.0,
            "configured_embedding_model": "gemini-embedding-2",
            "configured_embedding_dim": 768,
            "signals_by_source": {},
            "signals_by_direction": {},
        },
    }
    outcome_raw = _canon(outcome)
    (directory / "outcome.json").write_bytes(outcome_raw)
    commit["status"] = "ingested"
    commit["outcome_sha256"] = hashlib.sha256(outcome_raw).hexdigest()
    path.write_bytes(_canon(commit))


def _ingested(tmp_path: Path) -> Path:
    root = tmp_path / "state"
    _write_prepared(root)
    _save_bundle(root)
    _freeze(root)
    return root


def _news(stamp: float = 1) -> dict[str, float]:
    return {NEWS_KEY: stamp}


def _save_daily(root: Path, markdown: str = MARKDOWN, news: dict[str, float] | None = None) -> dict[str, Any]:
    return reports.save_report(
        state_root=root,
        batch_id=DATE,
        owner_user_id=OWNER,
        markdown=markdown,
        news_events=_news() if news is None else news,
    )


def _commit(root: Path, saved: dict[str, Any]) -> dict[str, Any]:
    return reports.commit_report_seen(
        state_root=root,
        batch_id=DATE,
        owner_user_id=OWNER,
        body_sha256=saved["body_sha256"],
        content_sha256=saved["content_sha256"],
    )


def _signal_bytes(root: Path) -> dict[str, bytes]:
    commit = json.loads((root / "signals" / DATE / "commit.json").read_text(encoding="utf-8"))
    directory = root / "signals" / DATE / "g" / commit["generation"]
    names = ("commit.json", "earnings_dispositions.json", "signal_records.json", "outcome.json")
    return {
        name: ((root / "signals" / DATE / name) if name == "commit.json" else directory / name).read_bytes()
        for name in names
    }


def _fixed_time() -> float:
    return 10**12


def test_signatures() -> None:
    for function in (signals.read_report_bundle, reports.save_report, reports.get_report, reports.commit_report_seen):
        for parameter in inspect.signature(function).parameters.values():
            assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    tool = report_tools.create_ai_finance_report_tools()[0]
    signature = inspect.signature(tool.coroutine)
    assert list(signature.parameters) == ["action", "batch_id", "markdown", "news_events", "config"]
    assert signature.parameters["config"].kind is inspect.Parameter.KEYWORD_ONLY
    assert signature.parameters["markdown"].default is None
    assert signature.parameters["news_events"].default is None


def test_read_report_bundle_returns_the_ingested_objects_without_paths(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    commit_path = root / "signals" / DATE / "commit.json"
    before = commit_path.read_bytes()
    bundle = signals.read_report_bundle(state_root=root, batch_id=DATE, owner_user_id=OWNER)
    assert bundle["ok"] is True
    assert BUNDLE_KEYS <= set(bundle)
    assert "github_candidates" not in bundle
    assert "github_decisions" not in bundle
    assert "compare_sha256" not in bundle
    assert "started_at" in bundle
    assert str(root) not in json.dumps(bundle)
    assert "path" not in bundle
    assert commit_path.read_bytes() == before

    open_commit = json.loads(before.decode("utf-8"))
    open_commit["status"] = "open"
    commit_path.write_bytes(_canon(open_commit))
    not_ready = signals.read_report_bundle(state_root=root, batch_id=DATE, owner_user_id=OWNER)
    assert not_ready["ok"] is False
    assert not_ready["code"] == "not_ready"

    commit_path.write_bytes(before)
    outcome = root / "signals" / DATE / "g" / bundle["generation"] / "outcome.json"
    outcome.write_bytes(outcome.read_bytes() + b" ")
    corrupt = signals.read_report_bundle(state_root=root, batch_id=DATE, owner_user_id=OWNER)
    assert corrupt["ok"] is False
    assert corrupt["code"] == "commit_inconsistent"


def test_save_validates_the_daily_and_reuses_the_same_bytes(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    before = _signal_bytes(root)
    saved = _save_daily(root)
    assert saved["ok"] is True, saved
    assert saved["reused"] is False
    assert saved["action"] == "save"
    assert saved["report_run_id"] == f"ai-finance:{DATE}"
    assert saved["news_count"] == 1
    assert "github_count" not in saved
    assert saved["card"]["schema"] == "2.0"
    assert saved["card"]["header"]["title"]["content"] == f"📊 AI 新闻日报 — {DATE}"
    official = automation_report_content_sha256(
        profile="ai-finance-daily",
        content_kind="cards",
        cards=[saved["card"]],
        failure_text=None,
    )
    assert saved["content_sha256"] == official
    assert _signal_bytes(root) == before
    assert not (root / "seen.json").exists()
    assert not (root / "github_seen.json").exists()

    again = _save_daily(root, news={NEWS_KEY: 99})
    assert again["ok"] is True
    assert again["reused"] is True
    assert again["body_sha256"] == saved["body_sha256"]

    changed = MARKDOWN.replace("摘要", "新摘要")
    conflict = _save_daily(root, markdown=changed)
    assert conflict["code"] == "content_conflict"
    assert (root / "reports" / DATE / "body.md").read_text(encoding="utf-8") == MARKDOWN
    assert _signal_bytes(root) == before

    old_md = "\n".join([
        "## 📊 AI + 金融投资日报",
        "",
        "### 今日要闻",
        "1. **标题** — 摘要。",
        "",
        "### GitHub AI 项目动量",
        "",
        "### Earnings Calls：AI 的直接业务影响",
        "",
        "### 来源说明",
        "旧格式",
    ])
    bad = _save_daily(root, markdown=old_md)
    assert bad["code"] == "report_invalid"
    assert bad["violation_count"] >= 1
    assert str(root) not in json.dumps(bad)
    assert "card" not in bad

    extra_heading = MARKDOWN.replace("### 来源说明", "### GitHub AI 项目动量\n\n### 来源说明")
    assert _save_daily(root, markdown=extra_heading)["code"] == "report_invalid"


def test_get_pages_the_saved_body(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    saved = _save_daily(root)
    page = reports.get_report(
        state_root=root,
        batch_id=DATE,
        owner_user_id=OWNER,
        offset=0,
        max_chars=20,
    )
    assert page["ok"] is True
    assert page["text"] == MARKDOWN[:20]
    assert page["next_offset"] == 20
    assert page["complete"] is False
    assert page["card"]["header"]["title"]["content"] == saved["card"]["header"]["title"]["content"]
    assert "state_root" not in page


def test_commit_seen_freezes_the_broadcast_and_prunes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", create_autospec(time.time, side_effect=_fixed_time))
    root = _ingested(tmp_path)
    broadcast_at = _broadcast_at()
    recent = broadcast_at - 2 * 86400
    (root / "seen.json").write_bytes(_canon({
        NEWS_KEY: recent,
        ANCIENT_KEY: broadcast_at - 8 * 86400,
        "note": "keep-me",
    }))
    saved = _save_daily(root)
    committed = _commit(root, saved)
    assert committed["ok"] is True, committed
    assert committed["seen_status"] == "complete"
    assert "github_count" not in committed
    news = json.loads((root / "seen.json").read_text(encoding="utf-8"))
    assert news[NEWS_KEY] == recent
    assert ANCIENT_KEY not in news
    assert news["note"] == "keep-me"
    assert not (root / "github_seen.json").exists()


def test_seen_commit_resumes_after_each_interrupted_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _ingested(tmp_path)
    saved = _save_daily(root)
    real = reports._atomic_write
    fail = {"name": "seen.json"}

    def wrapped(path: Path, data: bytes) -> None:
        if path.name == fail["name"]:
            raise OSError("disk")
        real(path, data)

    monkeypatch.setattr(reports, "_atomic_write", create_autospec(real, side_effect=wrapped))
    first = _commit(root, saved)
    assert first["code"] == "seen_incomplete"
    assert not (root / "seen.json").exists()
    assert not (root / "reports" / DATE / "seen_commit.json").exists()

    fail["name"] = "seen_commit.json"
    second = _commit(root, saved)
    assert second["code"] == "seen_incomplete"
    assert NEWS_KEY in json.loads((root / "seen.json").read_text(encoding="utf-8"))
    assert not (root / "reports" / DATE / "seen_commit.json").exists()

    fail["name"] = ""
    third = _commit(root, saved)
    assert third["ok"] is True
    assert third["reused"] is False
    snapshot = (root / "seen.json").read_bytes()
    fourth = _commit(root, saved)
    assert fourth["reused"] is True
    assert (root / "seen.json").read_bytes() == snapshot


def test_corrupt_seen_and_symlink_are_not_replaced(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    saved = _save_daily(root)
    (root / "seen.json").write_text("{", encoding="utf-8")
    rejected = _commit(root, saved)
    assert rejected["code"] == "commit_inconsistent"
    assert (root / "seen.json").read_text(encoding="utf-8") == "{"
    (root / "seen.json").unlink()
    target = root / "news-target.json"
    target.write_text("{}\n", encoding="utf-8")
    (root / "seen.json").symlink_to(target)
    blocked = _commit(root, saved)
    assert blocked["code"] == "path_escape"
    assert (root / "seen.json").is_symlink()
    assert target.read_text(encoding="utf-8") == "{}\n"


def test_closed_date_does_not_save_or_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _ingested(tmp_path)
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "2099-02-01")
    closed = _save_daily(root)
    assert closed["code"] == "report_date_closed"
    assert not (root / "reports").exists()
    monkeypatch.delenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE")
    saved = _save_daily(root)
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "2099-02-01")
    blocked = _commit(root, saved)
    assert blocked["code"] == "report_date_closed"
    assert not (root / "seen.json").exists()
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "tomorrow")
    invalid = _save_daily(root)
    assert invalid["code"] == "config_invalid"


def test_degraded_earnings_failed_allows_pure_news_report(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_prepared(root, earnings_status="failed")

    saved = _save_daily(root)
    assert saved["ok"] is True, saved
    assert saved["news_only"] is True
    assert saved["manifest_sha256"] is None
    assert saved["card"]["header"]["title"]["content"] == f"📊 AI 新闻日报 — {DATE}"

    committed = _commit(root, saved)
    assert committed["ok"] is True and committed["seen_status"] == "complete"
    assert NEWS_KEY in json.loads((root / "seen.json").read_text(encoding="utf-8"))
    assert not (root / "github_seen.json").exists()


def test_product_sources_do_not_name_the_closed_calendar_day() -> None:
    for relative in (
        "scripts/dalton/ai_finance_reports.py",
        "scripts/dalton/ai_finance_signals.py",
        "plugins/dalton_data/backend/tools/ai_finance_report_tools.py",
    ):
        assert "2026-11-11" not in (REPO_ROOT / relative).read_text(encoding="utf-8")


def test_renderer_imports_from_a_neutral_cwd(tmp_path: Path) -> None:
    script = (
        "import sys\n"
        "root, scripts, markdown = sys.argv[1:]\n"
        "sys.path = [item for item in sys.path if item not in {root, ''}]\n"
        "sys.path.insert(0, scripts)\n"
        "import ai_finance_reports\n"
        "card = ai_finance_reports.render_daily_card(markdown, '2099-01-15')\n"
        "title = card['header']['title']['content']\n"
        "assert title.endswith('2099-01-15'), title\n"
        "assert card['schema'] == '2.0'\n"
        "assert not any(name.startswith(('src.', 'harness', 'ptc_agent', 'structlog')) for name in sys.modules)\n"
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script, str(REPO_ROOT), str(SCRIPTS_DALTON), MARKDOWN],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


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


def _row() -> dict[str, Any]:
    return {
        "automation_execution_id": EXECUTION,
        "automation_id": AUTOMATION,
        "status": "running",
        "conversation_thread_id": THREAD,
        "conversation_response_id": RUN,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "metadata": {"report_profile": {"profile": "ai-finance-daily", "report_targets": ["feishu:chat:oc_test"], "failure_targets": []}},
    }


class _Delivery:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.queue: list[Any] = []

    async def coroutine(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        item = self.queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return str(item)


def _install(monkeypatch: pytest.MonkeyPatch, root: Path, *, through_bridge: bool = False) -> SimpleNamespace:
    clock = {"scheduled_at": _started().replace(minute=0), "started_at": _started()}
    pool = _Pool(clock)
    http_calls: list[dict[str, Any]] = []
    seen: list[dict[str, Any]] = []
    owner_value: list[str | None] = [OWNER]
    internal_open = [True]
    delivery = _Delivery()
    real_auth = ai_finance_db.authorize_ai_finance_execution

    async def _lock(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any]:
        del cur
        assert for_update is False
        assert execution_id == EXECUTION
        return _row()

    async def _auth(
        *,
        user_id: str,
        workspace_id: str,
        thread_id: str,
        run_id: str,
        automation_id: str,
        execution_id: str,
        allowed_profiles: frozenset[str] | None = None,
        conn: Any = None,
    ) -> dict[str, Any]:
        seen.append({"user_id": user_id, "execution_id": execution_id, "allowed_profiles": allowed_profiles})
        return await real_auth(
            user_id=user_id,
            workspace_id=workspace_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=automation_id,
            execution_id=execution_id,
            allowed_profiles=allowed_profiles,
            conn=conn,
        )

    async def _internal(user_id: str | None) -> bool:
        return internal_open[0] and bool(user_id)

    def _get_owner() -> str | None:
        return owner_value[0]

    def _delivery_tools() -> list[Any]:
        return [delivery]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert request.url.path == "/internal/ai-finance/report"
        assert "state_root" not in body
        parsed = reports.parse_report_request(body)
        result = reports.execute_report(parsed, state_root=root)
        if through_bridge:
            status, public = ai_finance_internal._ai_finance_report_response(result, failed_code="report_failed")
            return httpx.Response(status, json=public)
        status = 200 if result.get("ok") is True else 409
        if isinstance(result.get("code"), str) and (result["code"] == "unknown_field" or result["code"].startswith("invalid")):
            status = 400
        return httpx.Response(status, json=result)

    class _Client(REAL_ASYNC_CLIENT):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            http_calls.append({"timeout": kwargs.get("timeout"), "trust_env": kwargs.get("trust_env"), "held": pool.held})
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ai_finance_db, "get_db_connection", pool)
    monkeypatch.setattr(ai_finance_db, "lock_report_execution", create_autospec(lock_report_execution, side_effect=_lock))
    monkeypatch.setattr(report_tools, "authorize_ai_finance_execution", create_autospec(real_auth, side_effect=_auth))
    monkeypatch.setattr(report_tools, "is_internal_or_admin", create_autospec(is_internal_or_admin, side_effect=_internal))
    monkeypatch.setattr(report_tools, "get_ai_finance_owner_user_id", create_autospec(get_ai_finance_owner_user_id, side_effect=_get_owner))
    monkeypatch.setattr(
        report_tools,
        "resolve_fund_automation_internal_target",
        create_autospec(
            resolve_fund_automation_internal_target,
            return_value=("http://bridge.invalid", ADMIN_TOKEN, "X-Dalton-Bridge-Token"),
        ),
    )
    monkeypatch.setattr(report_tools.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(
        report_tools,
        "create_automation_report_tools",
        create_autospec(report_tools.create_automation_report_tools, side_effect=_delivery_tools),
    )
    return SimpleNamespace(
        pool=pool,
        http_calls=http_calls,
        seen=seen,
        owner_value=owner_value,
        internal_open=internal_open,
        delivery=delivery,
        tool=report_tools.create_ai_finance_report_tools()[0],
    )


def _pending() -> str:
    return json.dumps({"ok": True, "found": True, "status": "pending", "delivery_confirmed": False, "profile": "ai-finance-daily"})


def _sent(root: Path) -> str:
    saved = json.loads((root / "reports" / DATE / "report.json").read_text(encoding="utf-8"))
    return json.dumps({
        "ok": True,
        "found": True,
        "profile": "ai-finance-daily",
        "content_kind": "cards",
        "report_run_id": f"ai-finance:{DATE}",
        "content_sha256": saved["content_sha256"],
        "status": "sent",
        "delivery_confirmed": True,
        "execution_id": OTHER,
    })


@pytest.mark.asyncio
async def test_tool_gate_releases_the_database_before_http(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    missing = json.loads(await installed.tool.ainvoke({"action": "status", "batch_id": DATE}, config={"configurable": {}}))
    assert missing["code"] == "not_automation_run"
    installed.owner_value[0] = OTHER
    wrong = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()}, config=_config()))
    assert wrong["code"] == "not_allowed"
    installed.owner_value[0] = OWNER
    installed.internal_open[0] = False
    external = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert external["code"] == "not_allowed"
    installed.internal_open[0] = True
    early = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE, "markdown": "x"}, config=_config()))
    assert early["code"] == "invalid_request"
    assert installed.http_calls == []
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "2099-02-01")
    closed = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()}, config=_config()))
    assert closed["code"] == "report_date_closed"
    assert installed.http_calls == []
    assert not (root / "reports").exists()


@pytest.mark.asyncio
async def test_submit_keeps_the_report_until_exact_delivery_and_finalize(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    installed.delivery.queue.extend([_pending(), _pending(), _pending()])
    pending = json.loads(await installed.tool.ainvoke(
        {"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()},
        config=_config(),
    ))
    assert pending["code"] == "report_unconfirmed"
    assert pending["delivery_confirmed"] is False
    assert pending["status"] == "pending"
    assert "marker" not in pending
    assert "card" not in pending
    assert installed.pool.held == 0
    assert installed.http_calls[0]["held"] == 0
    assert installed.http_calls[0]["trust_env"] is False
    assert installed.http_calls[0]["timeout"] == 30.0
    assert installed.http_calls[1]["timeout"] == 60.0
    submit_call = installed.delivery.calls[1]
    assert submit_call["action"] == "submit"
    assert submit_call["material"] == "yes"
    assert submit_call["report_run_id"] == f"ai-finance:{DATE}"
    assert submit_call["cards"] == [json.loads((root / "reports" / DATE / "card.json").read_text(encoding="utf-8"))]
    assert not (root / "seen.json").exists()
    body = (root / "reports" / DATE / "body.md").read_bytes()

    installed.delivery.queue.append(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await installed.tool.ainvoke({"action": "status", "batch_id": DATE}, config=_config())
    assert (root / "reports" / DATE / "body.md").read_bytes() == body
    assert not (root / "seen.json").exists()

    installed.delivery.queue.extend([
        json.dumps({"ok": True, "status": "unknown", "delivery_confirmed": False}),
        _pending(),
        _pending(),
    ])
    unknown = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE}, config=_config()))
    assert unknown["delivery_confirmed"] is False
    assert (root / "reports" / DATE / "body.md").read_bytes() == body

    hold = json.dumps({
        "ok": True,
        "profile": "other",
        "content_kind": "cards",
        "report_run_id": f"ai-finance:{DATE}",
        "content_sha256": "c" * 64,
        "status": "sent",
        "delivery_confirmed": True,
    })
    calls_before = len(installed.delivery.calls)
    installed.delivery.queue.append(hold)
    unconfirmed = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert unconfirmed["code"] == "report_unconfirmed"
    assert len(installed.delivery.calls) == calls_before + 1
    assert not (root / "github_seen.json").exists()

    installed.delivery.queue.extend([_sent(root), _sent(root), _sent(root)])
    sent = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE}, config=_config()))
    assert sent["code"] == "seen_pending"
    assert sent["delivery_confirmed"] is True
    assert "marker" not in sent
    assert not (root / "seen.json").exists()
    final = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert final["marker"] == MARKER
    assert final["delivery_confirmed"] is True
    assert final["seen_status"] == "complete"
    assert final["status"] == "sent"
    seen = json.loads((root / "seen.json").read_text(encoding="utf-8"))
    assert seen[NEWS_KEY] == _broadcast_at()
    assert not (root / "github_seen.json").exists()
    repeat = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert repeat["marker"] == MARKER
    assert repeat["reused"] is True


@pytest.mark.asyncio
async def test_hash_mismatch_does_not_submit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    monkeypatch.setattr(
        report_tools,
        "automation_report_content_sha256",
        create_autospec(automation_report_content_sha256, return_value="ab" * 32),
    )
    result = json.loads(await installed.tool.ainvoke(
        {"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()},
        config=_config(),
    ))
    assert result["code"] == "state_corrupt"
    assert installed.delivery.calls == []
    assert (root / "reports" / DATE / "body.md").read_text(encoding="utf-8") == MARKDOWN
    assert not (root / "seen.json").exists()


@pytest.mark.parametrize("role", ["analyst", "chief_of_staff"])
@pytest.mark.parametrize("tier", ["internal", "admin", None])
def test_report_tool_mounts_for_internal_admin_and_unresolved_tier(role: str, tier: str | None) -> None:
    auto_names = {
        item.name
        for item in build_dalton_tools(role, user_tier=tier, is_automation_turn=True)
    }
    assert "ai_finance_report" in auto_names
    normal_names = {item.name for item in build_dalton_tools(role, user_tier=tier)}
    assert "ai_finance_report" not in normal_names


@pytest.mark.parametrize("role", ["analyst", "chief_of_staff"])
def test_external_tier_does_not_mount_the_report_tool(role: str) -> None:
    names = {
        item.name
        for item in build_dalton_tools(role, user_tier="external", is_automation_turn=True)
    }
    assert "ai_finance_report" not in names


@pytest.mark.asyncio
async def test_initial_submit_returns_validation_details_without_sending(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    result = json.loads(await installed.tool.ainvoke(
        {"action": "submit", "batch_id": DATE, "markdown": "# Incomplete report", "news_events": _news()},
        config=_config(),
    ))
    assert result["code"] == "report_invalid"
    assert result["ok"] is False
    assert result["violations"]
    assert result["violation_count"] >= len(result["violations"])
    assert all(len(item) <= 180 for item in result["violations"])
    assert installed.delivery.calls == []
    assert not (root / "reports" / DATE / "report.json").exists()
    assert not (root / "seen.json").exists()


def _public_violation_layers(text: str) -> tuple[str, str, str]:
    host = reports._safe_violation(text)
    internal = ai_finance_internal._ai_finance_report_violations({"violations": [text]})
    tool = report_tools._bounded_violations([text])
    return host, internal[0] if internal else "", tool[0] if tool else ""


def test_public_violations_drop_paths_slashes_and_secrets() -> None:
    hostile = (
        "news count mismatch "
        "missing file: /Users/everflow/secret/report.md "
        "also ~/private/token.txt "
        "and /tmp/ai-finance/daily.md "
        r"and C:\Users\everflow\secret\a.json "
        r"and D:/tmp/secret/a "
        r"and \\server\share\secret\x "
        "api_key=sk-live-0123456789abcdef token=supersecretvalue "
        "Bearer deadbeefdeadbeef"
    )
    for layer in _public_violation_layers(hostile):
        assert len(layer) <= 180
        assert "/" not in layer
        assert "\\" not in layer
        for needle in (
            "/Users",
            "/tmp",
            "~/",
            "C:",
            "D:",
            "server",
            "sk-live",
            "api_key=",
            "supersecretvalue",
            "deadbeef",
            "token.txt",
            "secret/report",
        ):
            assert needle not in layer, needle
    assert _public_violation_layers("https://evil.example/tok") == ("", "", "")
    assert _public_violation_layers("see foo/bar and ./secret and ../token") == ("see and and", "see and and", "see and and")
    items = [f"daily structure invalid item {index}" for index in range(9)]
    host_list = reports._invalid(DATE, items)
    internal_list = ai_finance_internal._ai_finance_report_violations({"violations": items})
    tool_list = report_tools._bounded_violations(items)
    assert host_list["violation_count"] == 9
    assert len(host_list["violations"]) == 8
    assert internal_list == tool_list == host_list["violations"]


def test_internal_response_passes_news_only_and_drops_github_count() -> None:
    status, public = ai_finance_internal._ai_finance_report_response(
        {
            "ok": True,
            "action": "save",
            "code": "ok",
            "batch_id": DATE,
            "profile": "ai-finance-daily",
            "news_count": 1,
            "news_only": True,
            "github_count": 3,
        },
        failed_code="report_failed",
    )
    assert status == 200
    assert public["news_only"] is True
    assert "github_count" not in public


@pytest.mark.asyncio
async def test_ai_finance_oversized_report_splits_and_submits_compliant_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.channels.feishu.cards import (
        FEISHU_CARD_MAX_BYTES,
        feishu_card_gateway_utf8_bytes,
    )

    filler_lines = [
        f"{idx}. 补充跟踪条目：AI 新闻与大模型推理成本下降、云厂资本开支上行与风控系统改造分析详情。"
        for idx in range(1, 280)
    ]
    oversized_md = MARKDOWN.replace(
        "### 来源说明",
        "\n".join(filler_lines) + "\n\n### 来源说明",
    )
    cards = reports.render_daily_cards(oversized_md, DATE)
    assert len(cards) >= 2
    for card_item in cards:
        assert feishu_card_gateway_utf8_bytes(card_item) <= FEISHU_CARD_MAX_BYTES

    oversized_single = reports.render_daily_card(oversized_md, DATE)
    assert feishu_card_gateway_utf8_bytes(oversized_single) > FEISHU_CARD_MAX_BYTES
    saved_stub = {
        "batch_id": DATE,
        "report_run_id": f"ai-finance:{DATE}",
        "body_sha256": hashlib.sha256(oversized_md.encode("utf-8")).hexdigest(),
        "content_sha256": reports.card_content_sha256([oversized_single]),
        "seen_status": "pending",
        "reused": False,
        "card": oversized_single,
        "cards": [oversized_single],
    }
    split_for_submit = report_tools._cards_to_submit(saved_stub)
    assert len(split_for_submit) >= 2
    for c in split_for_submit:
        assert feishu_card_gateway_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES

    called_actions: list[dict[str, Any]] = []
    submitted_once = False

    async def fake_call_report(
        *,
        action: str,
        report_run_id: str,
        config: dict[str, Any],
        material: str | None = None,
        cards: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        del config, material
        nonlocal submitted_once
        called_actions.append({"action": action, "cards": cards})
        if action == "submit":
            submitted_once = True
            return {"ok": True, "action": "submit"}
        if not submitted_once:
            return {"ok": True, "found": False, "delivery_confirmed": False}
        expected_sha = report_tools._official_hash(split_for_submit)
        return {
            "ok": True,
            "found": True,
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "report_run_id": report_run_id,
            "content_sha256": expected_sha,
            "status": "sent",
            "delivery_confirmed": True,
        }

    monkeypatch.setattr(report_tools, "_call_report", fake_call_report)
    out = json.loads(await report_tools._finish("submit", _config(), saved_stub))
    assert out["ok"] is True
    assert out["delivery_confirmed"] is True
    submit_calls = [c for c in called_actions if c.get("action") == "submit"]
    assert len(submit_calls) == 1
    assert len(submit_calls[0]["cards"]) == len(split_for_submit)


@pytest.mark.asyncio
async def test_ai_finance_finish_confirms_sent_when_card_contains_inline_code_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    md = MARKDOWN.replace("### 来源说明", "核心指标 `16,956.0`（`+46.7%`）。\n\n### 来源说明")
    cards = reports.render_daily_cards(md, DATE)
    assert "`16,956.0`" in json.dumps(cards, ensure_ascii=False)
    saved_stub = {
        "batch_id": DATE,
        "report_run_id": f"ai-finance:{DATE}",
        "body_sha256": hashlib.sha256(md.encode("utf-8")).hexdigest(),
        "content_sha256": reports.card_content_sha256(cards),
        "seen_status": "pending",
        "reused": False,
        "card": cards[0],
        "cards": cards,
    }
    stored: dict[str, Any] = {}

    async def _fake_submit(
        *,
        user_id: str,
        workspace_id: str,
        thread_id: str,
        run_id: str,
        automation_id: str,
        execution_id: str,
        report_run_id: str,
        material: str,
        cards: list[dict[str, Any]] | None = None,
        failure_text: str | None = None,
        text: str | None = None,
        conn: Any = None,
        continues_run_id: str | None = None,
    ) -> dict[str, Any]:
        del user_id, workspace_id, thread_id, run_id, automation_id, material, failure_text, text, conn, continues_run_id
        digest = automation_report_content_sha256(
            profile=reports.PROFILE,
            content_kind="cards",
            cards=cards or [],
            failure_text=None,
        )
        stored["report_run_id"] = report_run_id
        stored["content_sha256"] = digest
        stored["execution_id"] = execution_id
        return {
            "ok": True,
            "action": "submit",
            "quiet": False,
            "report_run_id": report_run_id,
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "content_sha256": digest,
            "execution_id": execution_id,
            "delivery_confirmed": False,
            "status": "pending",
            "targets": ["feishu:chat:oc_af"],
            "created": True,
        }

    async def _fake_status(
        *,
        user_id: str,
        workspace_id: str,
        thread_id: str,
        run_id: str,
        automation_id: str,
        execution_id: str,
        report_run_id: str,
        conn: Any = None,
        continues_run_id: str | None = None,
    ) -> dict[str, Any]:
        del user_id, workspace_id, thread_id, run_id, automation_id, execution_id, report_run_id, conn, continues_run_id
        if not stored:
            return {"ok": True, "action": "status", "found": False, "delivery_confirmed": False}
        return {
            "ok": True,
            "action": "status",
            "quiet": False,
            "found": True,
            "report_run_id": stored["report_run_id"],
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "content_sha256": stored["content_sha256"],
            "execution_id": stored["execution_id"],
            "delivery_confirmed": True,
            "status": "sent",
            "targets": ["feishu:chat:oc_af"],
        }

    monkeypatch.setattr(auto_tools, "submit_automation_report", create_autospec(submit_automation_report, side_effect=_fake_submit))
    monkeypatch.setattr(auto_tools, "read_automation_report_status", create_autospec(read_automation_report_status, side_effect=_fake_status))
    monkeypatch.setattr(
        auto_tools,
        "dispatch_automation_report",
        create_autospec(dispatch_automation_report, return_value={"ok": True, "delivery_confirmed": True, "status": "sent"}),
    )
    monkeypatch.setattr(
        auto_tools,
        "is_automation_execution_account_allowed",
        create_autospec(auto_tools.is_automation_execution_account_allowed, return_value=True),
    )

    out = json.loads(await report_tools._finish("submit", _config(), saved_stub))
    assert out["ok"] is True
    assert out["status"] == "sent"
    assert out["delivery_confirmed"] is True
    assert out["code"] == "seen_pending"


@pytest.mark.asyncio
async def test_ai_finance_oversized_legacy_card_status_uses_report_card_sender_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.channels.feishu import FeishuCardSender

    filler_lines = [
        f"{idx}. 补充跟踪条目：AI 新闻与大模型推理成本下降、云厂资本开支上行与风控系统改造分析详情。"
        for idx in range(1, 280)
    ]
    oversized_md = MARKDOWN.replace("### 来源说明", "\n".join(filler_lines) + "\n\n### 来源说明")
    oversized_single = reports.render_daily_card(oversized_md, DATE)
    legacy_sha = reports.card_content_sha256([oversized_single])
    saved_stub = {
        "batch_id": DATE,
        "report_run_id": f"ai-finance:{DATE}",
        "body_sha256": hashlib.sha256(oversized_md.encode("utf-8")).hexdigest(),
        "content_sha256": legacy_sha,
        "seen_status": "pending",
        "reused": False,
        "card": oversized_single,
        "cards": [oversized_single],
    }

    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
    split_cards = report_tools._cards_to_submit(saved_stub)
    assert len(split_cards) >= 2
    split_sha = report_tools._official_hash(split_cards)
    assert split_sha is not None and split_sha != legacy_sha

    status_responses: list[dict[str, Any]] = [
        {
            "ok": True,
            "found": True,
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "report_run_id": f"ai-finance:{DATE}",
            "content_sha256": legacy_sha,
            "status": "sent",
            "delivery_confirmed": True,
        },
        {
            "ok": True,
            "found": True,
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "report_run_id": f"ai-finance:{DATE}",
            "content_sha256": split_sha,
            "status": "sent",
            "delivery_confirmed": True,
        },
    ]

    async def _pop_status(
        *,
        action: str,
        report_run_id: str,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        del action, report_run_id, config
        return status_responses.pop(0)

    call_report_mock = create_autospec(report_tools._call_report, side_effect=_pop_status)
    monkeypatch.setattr(report_tools, "_call_report", call_report_mock)

    unmatched = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert unmatched["ok"] is True
    assert unmatched["delivery_confirmed"] is False
    assert unmatched["code"] == "report_unconfirmed"
    assert unmatched["status"] == "sent"
    assert unmatched["content_sha256"] == legacy_sha

    confirmed = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert confirmed["ok"] is True
    assert confirmed["delivery_confirmed"] is True
    assert confirmed["code"] == "seen_pending"
    assert confirmed["status"] == "sent"
    assert confirmed["content_sha256"] == legacy_sha
    assert call_report_mock.await_count == 2

    failing_sender = create_autospec(FeishuCardSender, instance=True)
    failing_sender.fits_one_message.return_value = False
    failing_sender.split_card.return_value = ([], "card_limit_exceeded")
    monkeypatch.setattr(report_tools, "report_card_sender", create_autospec(report_card_sender, return_value=failing_sender))
    split_failed = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert split_failed["ok"] is False
    assert split_failed["delivery_confirmed"] is False
    assert split_failed["code"] == "card_limit_exceeded"
    assert "status" not in split_failed
    assert call_report_mock.await_count == 2

    monkeypatch.setattr(report_tools, "report_card_sender", create_autospec(report_card_sender, return_value=None))
    no_sender = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert no_sender["ok"] is False
    assert no_sender["delivery_confirmed"] is False
    assert no_sender["code"] == "card_limit_exceeded"
    assert "status" not in no_sender
    assert call_report_mock.await_count == 2


def test_ai_finance_mixed_batch_sends_every_card_through_the_splitter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.channels.feishu.cards import split_feishu_card_to_chunks

    filler = "\n".join(
        f"{idx}. 补充跟踪条目：AI 新闻与大模型推理成本下降、云厂资本开支上行与风控系统改造分析详情。"
        for idx in range(1, 280)
    )
    oversized_md = MARKDOWN.replace("### 来源说明", filler + "\n\n### 来源说明")
    small = reports.render_daily_card(MARKDOWN, DATE)
    big = reports.render_daily_card(oversized_md, DATE)
    saved = {"batch_id": DATE, "card": small, "cards": [small, big]}

    sender = report_tools.report_card_sender()
    assert sender is not None
    spy = create_autospec(type(sender).split_card, side_effect=type(sender).split_card)
    monkeypatch.setattr(type(sender), "split_card", spy)

    got = report_tools._cards_to_submit(saved)
    assert [call.args[1] for call in spy.call_args_list] == [small, big]
    expected = [*split_feishu_card_to_chunks(small), *split_feishu_card_to_chunks(big)]
    assert report_tools._official_hash(got) == report_tools._official_hash(expected)
    assert len(got) >= 3
