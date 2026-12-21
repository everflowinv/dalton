"""Tests for plugin backend extension discovery, Everflow tool order, and Core isolation."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.dalton import plugin_loader
from src.dalton.capabilities import CAPABILITY_SPECS
from src.dalton.plugin_loader import BackendExtensions, load_backend_extensions
from src.dalton.tools import build_dalton_tools

REPO_ROOT = Path(__file__).resolve().parents[3]

# Exact ordered lists captured from `build_dalton_tools` on Everflow (`APP_ENV=dalton`,
# internal tier, default capabilities) prior to migrating Everflow-only backend modules.
_EXPECTED_EVERFLOW_TOOL_ORDER: dict[tuple[str, bool], list[str]] = {
    ("analyst", False): [
        "dalton_notify_settings",
        "dalton_report_delivery",
        "dalton_card_push",
        "podcast_weekly_read",
        "podcast_weekly_write",
        "feishu_read",
        "feishu_list_wiki",
        "feishu_create_doc",
        "feishu_append",
        "feishu_grant_access",
        "report_issue",
        "switch_thread_model",
        "dalton_calendar",
        "watchlist_query_metrics",
        "watchlist_manage_columns",
        "watchlist_apply_table_state",
        "colleague_workspace",
        "knowledge_update",
        "knowledge_append_verdict",
        "knowledge_read",
        "dalton_check_done",
        "check_draft",
        "check_language",
        "publish_report",
        "check_model_numbers",
        "dalton_schedule_automation",
        "dalton_coverage_tracking",
        "dalton_system_jobs",
        "conversation_search",
        "ingest_company_wiki",
        "ingest_sales_note",
        "ingest_research",
        "set_workspace_auto_ingest",
        "dalton_mail",
    ],
    ("analyst", True): [
        "dalton_notify_settings",
        "automation_report",
        "report_data_gaps",
        "dalton_report_delivery",
        "dalton_card_push",
        "market_digest_inputs",
        "market_digest_output",
        "ai_finance_prepare",
        "ai_finance_read",
        "ai_finance_signals",
        "ai_finance_report",
        "podcast_weekly_read",
        "podcast_weekly_write",
        "feishu_read",
        "feishu_list_wiki",
        "feishu_create_doc",
        "feishu_append",
        "feishu_grant_access",
        "report_issue",
        "switch_thread_model",
        "dalton_calendar",
        "watchlist_query_metrics",
        "watchlist_manage_columns",
        "watchlist_apply_table_state",
        "colleague_workspace",
        "knowledge_update",
        "knowledge_append_verdict",
        "knowledge_read",
        "dalton_check_done",
        "check_draft",
        "check_language",
        "publish_report",
        "check_model_numbers",
        "dalton_schedule_automation",
        "dalton_coverage_tracking",
        "dalton_system_jobs",
        "conversation_search",
        "ingest_company_wiki",
        "ingest_sales_note",
        "ingest_research",
        "set_workspace_auto_ingest",
        "dalton_mail",
    ],
    ("chief_of_staff", False): [
        "dalton_notify_settings",
        "dalton_report_delivery",
        "dalton_card_push",
        "podcast_weekly_read",
        "podcast_weekly_write",
        "feishu_read",
        "feishu_list_wiki",
        "feishu_create_doc",
        "feishu_append",
        "feishu_grant_access",
        "report_issue",
        "switch_thread_model",
        "dalton_calendar",
        "watchlist_query_metrics",
        "watchlist_manage_columns",
        "watchlist_apply_table_state",
        "knowledge_update",
        "knowledge_append_verdict",
        "knowledge_read",
        "dalton_coverage_board",
        "dalton_record_plan",
        "dalton_cross_unit_request",
        "dalton_coverage_unit",
        "dalton_agenda_note",
        "dalton_watch_event",
        "dalton_resolve_signals",
        "dalton_publish_earnings_calendar",
        "dalton_schedule_automation",
        "dalton_coverage_tracking",
        "dalton_system_jobs",
        "dalton_coverage",
        "dalton_mandate",
        "dalton_company_tasks",
        "conversation_search",
        "check_language",
        "dalton_check_done",
        "ingest_company_wiki",
        "ingest_sales_note",
        "ingest_research",
        "dalton_mail",
    ],
    ("chief_of_staff", True): [
        "dalton_notify_settings",
        "automation_report",
        "report_data_gaps",
        "dalton_report_delivery",
        "dalton_card_push",
        "market_digest_inputs",
        "market_digest_output",
        "ai_finance_prepare",
        "ai_finance_read",
        "ai_finance_signals",
        "ai_finance_report",
        "podcast_weekly_read",
        "podcast_weekly_write",
        "feishu_read",
        "feishu_list_wiki",
        "feishu_create_doc",
        "feishu_append",
        "feishu_grant_access",
        "report_issue",
        "switch_thread_model",
        "dalton_calendar",
        "watchlist_query_metrics",
        "watchlist_manage_columns",
        "watchlist_apply_table_state",
        "knowledge_update",
        "knowledge_append_verdict",
        "knowledge_read",
        "dalton_coverage_board",
        "dalton_record_plan",
        "dalton_cross_unit_request",
        "dalton_coverage_unit",
        "dalton_agenda_note",
        "dalton_watch_event",
        "dalton_resolve_signals",
        "dalton_publish_earnings_calendar",
        "dalton_schedule_automation",
        "dalton_coverage_tracking",
        "dalton_system_jobs",
        "dalton_coverage",
        "dalton_mandate",
        "dalton_company_tasks",
        "conversation_search",
        "check_language",
        "dalton_check_done",
        "ingest_company_wiki",
        "ingest_sales_note",
        "ingest_research",
        "dalton_mail",
    ],
}


@pytest.mark.usefixtures("coverage_units_enabled")
@pytest.mark.parametrize("role", ["analyst", "chief_of_staff"])
@pytest.mark.parametrize("is_automation_turn", [False, True])
def test_everflow_ordered_tool_list_matches_pre_migration_order(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    is_automation_turn: bool,
) -> None:
    """Lock the exact unsorted Everflow tool order across normal and automation turns."""
    for spec in CAPABILITY_SPECS.values():
        monkeypatch.delenv(spec.env_var, raising=False)
    for var in (
        "DALTON_PROFILE",
        "DALTON_ARTIFACT_PUBLISHING_ENABLED",
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_TRACING",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APP_ENV", "dalton")

    actual = [
        tool.name
        for tool in build_dalton_tools(
            role,
            None,
            user_tier="internal",
            is_automation_turn=is_automation_turn,
        )
    ]
    assert actual == _EXPECTED_EVERFLOW_TOOL_ORDER[(role, is_automation_turn)]


def test_core_profile_with_fund_automations_omits_extension_tools_in_subprocess() -> None:
    """In an isolated Core process with FUND_AUTOMATIONS=true, Everflow extension tools stay unmounted."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": f"{REPO_ROOT}{os.pathsep}{REPO_ROOT / 'src'}",
        "APP_ENV": "core",
        "DALTON_PROFILE": "core",
        "DALTON_CAP_FUND_AUTOMATIONS": "true",
        "PYTHON_DOTENV_DISABLED": "1",
    }
    script = (
        "import json\n"
        "from fastapi.routing import APIRoute\n"
        "from src.dalton.app import dalton_router\n"
        "from src.dalton.plugin_loader import load_backend_extensions\n"
        "from src.dalton.tools import build_dalton_tools\n"
        "ext = load_backend_extensions()\n"
        "out = {\n"
        "    'ext_tools': len(ext.tools),\n"
        "    'ext_routers': len(ext.routers),\n"
        "    'route_paths': sorted(\n"
        "        r.path for r in dalton_router.routes if isinstance(r, APIRoute)\n"
        "    ),\n"
        "    'tools': {},\n"
        "}\n"
        "for role in ('analyst', 'chief_of_staff'):\n"
        "    for auto in (False, True):\n"
        "        names = [t.name for t in build_dalton_tools(role, None, user_tier='internal', is_automation_turn=auto)]\n"
        "        out['tools'][f'{role}:{auto}'] = names\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ext_tools"] == 0
    assert payload["ext_routers"] == 0
    assert "/api/v1/dalton/internal/market-digest/mail-token" not in payload["route_paths"]
    for key, names in payload["tools"].items():
        for ext_tool in (
            "market_digest_inputs",
            "market_digest_output",
            "podcast_weekly_read",
            "podcast_weekly_write",
            "ai_finance_prepare",
            "ai_finance_read",
            "ai_finance_signals",
            "ai_finance_report",
        ):
            assert ext_tool not in names, f"{ext_tool} leaked in {key}"
        if key.endswith(":True"):
            assert "automation_report" in names


def test_load_backend_extensions_discovery_missing_error_and_cwd_independence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing files return empty; broken or incomplete files propagate; discovery is CWD-independent."""
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)

    def _use_plugins_dir(base: Path) -> Path:
        plugins_dir = base / "plugins"
        monkeypatch.setattr(plugin_loader, "_BUILTIN_PLUGINS_DIR", plugins_dir)
        plugin_loader._load_backend_extensions_cached.cache_clear()
        for key in list(sys.modules):
            if key == "plugins" or key.startswith("plugins."):
                monkeypatch.delitem(sys.modules, key, raising=False)
        monkeypatch.syspath_prepend(str(base))
        importlib.invalidate_caches()
        return plugins_dir

    try:
        # Built-in discovery works even when CWD is outside repo root
        monkeypatch.chdir(tmp_path)
        plugin_loader._load_backend_extensions_cached.cache_clear()
        builtin = load_backend_extensions()
        assert any(reg.id == "podcast_weekly_tools" for reg in builtin.tools)

        # Absent or empty plugins root -> empty result
        _use_plugins_dir(tmp_path / "absent_case")
        assert load_backend_extensions() == BackendExtensions()
        empty_plugins = _use_plugins_dir(tmp_path / "empty_case")
        empty_plugins.mkdir(parents=True)
        assert load_backend_extensions() == BackendExtensions()

        # Valid extension module loaded through the single production import path
        valid_plugins = _use_plugins_dir(tmp_path / "valid_case")
        valid_dir = valid_plugins / "sample_ok" / "backend"
        valid_dir.mkdir(parents=True)
        (valid_dir / "extensions.py").write_text(
            "TOOL_REGISTRATIONS = ('dummy_tool_reg',)\nROUTERS = ('dummy_router',)\n",
            encoding="utf-8",
        )
        assert load_backend_extensions() == BackendExtensions(
            tools=("dummy_tool_reg",),
            routers=("dummy_router",),
        )

        # Broken extensions.py -> propagates immediately through the production import path
        broken_plugins = _use_plugins_dir(tmp_path / "broken_case")
        broken_dir = broken_plugins / "sample_broken" / "backend"
        broken_dir.mkdir(parents=True)
        (broken_dir / "extensions.py").write_text("raise RuntimeError('boom_ext_import')\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="boom_ext_import"):
            load_backend_extensions()

        # Missing required export (e.g. typo in ROUTERS) -> raises AttributeError immediately
        typo_plugins = _use_plugins_dir(tmp_path / "typo_case")
        typo_dir = typo_plugins / "sample_typo" / "backend"
        typo_dir.mkdir(parents=True)
        (typo_dir / "extensions.py").write_text("TOOL_REGISTRATIONS = ()\n", encoding="utf-8")
        with pytest.raises(AttributeError, match="ROUTERS"):
            load_backend_extensions()

        # Core profile returns empty without importing the broken module
        _use_plugins_dir(tmp_path / "broken_case")
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_PROFILE", "core")
        assert load_backend_extensions() == BackendExtensions()
    finally:
        plugin_loader._load_backend_extensions_cached.cache_clear()
