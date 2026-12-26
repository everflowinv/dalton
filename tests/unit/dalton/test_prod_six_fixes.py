"""Targeted tests for the six production fixes."""

from __future__ import annotations

import contextlib
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_IMAGES_PATH = (
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts" / "research_images.py"
)
COMMUNITY_PATH = (
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "host_connectors" / "community.py"
)


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. research_images.py: clean sys.path includes wechat-mp + drain exit_code
# ---------------------------------------------------------------------------


def test_research_images_allowed_sources_clean_sys_path() -> None:
    """Running allowed_sources() in a fresh subprocess with no repo/src on sys.path finds harness & wechat-mp."""
    code_root = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
    script = f"""
import importlib.util, json, os, sys
repo = {str(REPO_ROOT)!r}
repo_src = {str(REPO_ROOT / 'src')!r}
code_root = {str(code_root)!r}
os.environ['DALTON_EXTRA_PLUGINS_DIR'] = os.path.join(code_root, 'extra_plugins')
os.environ['DALTON_RESEARCH_CODE'] = code_root
os.environ['APP_ENV'] = 'everflow'
os.environ['DALTON_RESEARCH_HOST_URL'] = 'http://127.0.0.1:8951'
os.environ['DALTON_CAP_TRANSCRIPTION'] = '1'
sys.path = [p for p in sys.path if p not in ('', repo, repo_src)]
sys.modules['dotenv'] = None  # the wiki venv has no python-dotenv
spec = importlib.util.spec_from_file_location('ri_clean', {str(RESEARCH_IMAGES_PATH)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
sources = mod.allowed_sources()
idx = mod._load_plugin_index_for_images()
print(json.dumps({{"sources": list(sources), "has_idx": idx is not None}}))
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    import json

    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert "wechat-mp" in payload["sources"]
    assert payload["has_idx"] is True


def test_research_images_drain_includes_exit_code_and_truncated_stderr_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_module("test_ri_drain_err", RESEARCH_IMAGES_PATH)
    long_last = "ModuleNotFoundError: No module named 'harness' " + ("x" * 400)
    stderr_text = "Traceback (most recent call last):\n  line 1\n" + long_last + "\n"

    def fake_run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args,
            returncode=1,
            stdout="",
            stderr=stderr_text,
        )

    monkeypatch.setattr(subprocess, "run", create_autospec(subprocess.run, side_effect=fake_run))
    env = {"GEMINI_API_KEY": "super-secret-env-val"}
    res = mod.drain("wechat-mp", env=env)

    assert res["ok"] is False
    assert res["error"] == "JSONDecodeError"
    assert res["exit_code"] == 1
    assert res["stderr_tail"] == long_last[:300]
    assert len(res["stderr_tail"]) <= 300
    assert "super-secret-env-val" not in str(res)


# ---------------------------------------------------------------------------
# 2. heap_settle.py: routine interval 1800s, full unfreeze interval 21600s
# ---------------------------------------------------------------------------


def test_heap_settle_intervals() -> None:
    from src.server.services import heap_settle

    assert heap_settle._INTERVAL_S == 1800.0
    assert heap_settle._FULL_INTERVAL_S == 21600.0


# ---------------------------------------------------------------------------
# 4. research_host pool min_size=1 and checkout timeout=3.0
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_caller_identity_waits_3s_for_pool_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.access_tiers as access_tiers
    from src.dalton import sandbox_caller_identity as sci

    seen_timeouts: list[float] = []

    class _FakePool:
        closed = False

        @contextlib.asynccontextmanager
        async def connection(self, timeout: float = 0.0):
            seen_timeouts.append(timeout)
            yield object()

    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    tier = await sci._clamp_live_tier_for_user("alice", "internal", pool=_FakePool())
    assert tier == "internal"
    assert seen_timeouts == [3.0]


# ---------------------------------------------------------------------------
# 5. community.py: xueqiu description + sanitized script error hint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_community_xueqiu_description_and_sanitized_script_error(tmp_path: Path) -> None:
    from src.dalton.capabilities import CapabilityId

    comm_mod = _load_module("test_community_fix5", COMMUNITY_PATH)

    async def fake_runner(cmd: list[str], timeout_s: float, route: str, env: dict[str, str]):
        return (
            1,
            b"",
            b"HTTP 400 invalid token Cookie: xq_a_token=SUPERSECRET123 Authorization: Bearer abc",
        )

    conn = comm_mod.CommunityConnector(
        data_root=tmp_path,
        code_root=tmp_path,
        environ={},
        runner=fake_runner,
    )
    tools = {t["name"]: t for t in conn.list_tools()}
    desc = tools["xueqiu"]["description"]
    assert "`post`" in desc and "`url`" in desc
    assert "`comments`" in desc and "`post_id`" in desc
    assert "`pages`" in desc
    old_len = len("Xueqiu investor community (`posts`, `post`, `comments`, `search`, `user`).")
    assert len(desc) - old_len < 200

    res = await conn.call_tool(
        "xueqiu",
        {"operation": "post", "url": "https://xueqiu.com/123/456"},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert res["ok"] is False
    assert res["exit_code"] == 1
    assert res["error_detail"] == "HTTP 400"
    assert "HTTP 400" in res["error"]
    assert "SUPERSECRET123" not in str(res)
    assert "Bearer" not in str(res)
    assert "Cookie" not in str(res)


# ---------------------------------------------------------------------------
# 6. T18 result check: the signal must be dated the last US session before the run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("started_at", "signal_date", "ok"),
    [
        ("2026-12-23T13:30:00+00:00", "2026-12-21", False),
        ("2026-12-23T13:30:00+00:00", "2026-12-22", True),
        # Monday after Christmas: the last session is Thursday 12-24.
        ("2026-12-28T13:30:00+00:00", "2026-12-24", True),
        ("2026-12-28T13:30:00+00:00", "2026-12-23", False),
    ],
)
def test_megacap_signal_dated_before_the_last_session_fails(
    tmp_path: Path, started_at: str, signal_date: str, ok: bool
) -> None:
    from src.dalton.data_jobs.evaluators import EVALUATOR_REGISTRY, TaskEvaluationContext

    chart = tmp_path / "chart.png"
    chart.write_bytes(b"png")
    result = EVALUATOR_REGISTRY["megacap_relative_signal"](
        TaskEvaluationContext(
            job_key="megacap-relative-signal-monitor",
            exit_code=0,
            stdout=json.dumps({"ok": True, "date": signal_date, "chart": str(chart)}),
            data_root=tmp_path,
            started_at=datetime.fromisoformat(started_at),
        )
    )
    assert result.ok is ok
    if not ok:
        assert "t18_missing_daily_bar" in str(result.failure_reason)
