"""Unit tests for data-task parameter override layer (Step 1: manifest, schema, safe_fs, web-session admin tool)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from starlette.requests import Request

import src.dalton.autonomy.system_jobs as system_jobs_mod
import src.dalton.data_jobs.overrides as overrides_mod
import src.dalton.tools.director_tools as director_tools_mod
from src.dalton.capabilities import CapabilityId
from src.dalton.data_jobs.container_runner import DataTaskPathMap
from src.dalton.data_jobs.manifest import find_manifest_entry
from src.dalton.tools.director_tools import build_director_tools
from src.dalton.turn_origin import (
    TURN_SENDER_TOKEN_KEY,
    WEB_SESSION_TURN_KEY,
    apply_turn_origin_tags,
    is_user_started_turn,
    is_web_session_turn,
)
from src.server.dependencies.principal import Principal

REPO_ROOT = Path(__file__).resolve().parents[3]
PRICE_SCHEMA_PATH = (
    REPO_ROOT
    / "scripts"
    / "dalton"
    / "data_assets"
    / "skills"
    / "model-usage-cost"
    / "scripts"
    / "price_catalog_schema.py"
)


def _load_price_schema():
    spec = importlib.util.spec_from_file_location("_test_price_catalog_schema", PRICE_SCHEMA_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_request(*, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return Request({"type": "http", "method": "POST", "path": "/api/v1/threads/t1/messages", "headers": raw_headers})


def _get_system_jobs_tool(*, role: str = "chief_of_staff"):
    tools = build_director_tools(role=role)
    for t in tools:
        if t.name == "dalton_system_jobs":
            return t
    raise AssertionError("dalton_system_jobs tool not found")


def _web_admin_config(user_id: str = "admin-1", **extra_cfg: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "user_id": user_id,
        "workspace_id": "home",
        WEB_SESSION_TURN_KEY: True,
        **extra_cfg,
    }
    return {
        "configurable": cfg,
        "metadata": {"origin": "user"},
    }


@pytest.fixture()
def isolated_data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_root = tmp_path / "openclaw-data"
    data_root.mkdir(parents=True, exist_ok=True)
    path_map = DataTaskPathMap(host_var_dir=tmp_path, backend_var_dir=tmp_path)
    monkeypatch.setattr(
        overrides_mod,
        "build_path_map",
        create_autospec(overrides_mod.build_path_map, return_value=path_map),
    )
    return data_root


# ---------------------------------------------------------------------------
# 1. Manifest, plugin loader, and container binds
# ---------------------------------------------------------------------------


def test_manifest_declares_overridable_assets_and_single_source_path() -> None:
    schema = _load_price_schema()
    entry = find_manifest_entry("weekly-token-usage")
    assert entry is not None
    assert len(entry.overridable_assets) == 1
    decl = entry.overridable_assets[0]
    assert decl.asset_key == "prices"
    assert decl.validator == "model_usage_prices"

    handler = overrides_mod.OVERRIDE_HANDLER_REGISTRY.get(decl.validator)
    assert handler is not None
    assert handler.override_rel_path == schema.PRICES_OVERRIDE_REL_PATH
    assert handler.max_bytes == schema.MAX_PRICE_OVERRIDE_BYTES

    # Verify container mounts cover plugins/dalton_data/data_jobs and scripts/dalton (rule #28)
    pm = DataTaskPathMap(host_var_dir=Path("/tmp/h/var/dalton"), backend_var_dir=Path("/app/var/dalton"))
    binds = pm.docker_binds("run-1")
    assert any(":/app/plugins/dalton_data/data_jobs:ro" in b for b in binds)
    assert any(":/app/scripts/dalton:ro" in b for b in binds)


# ---------------------------------------------------------------------------
# 2. Turn-origin tagging: web session vs service session / token / background
# ---------------------------------------------------------------------------


def test_apply_turn_origin_tags_distinguishes_web_vs_service_and_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.config.settings.HOST_MODE", "platform", raising=False)

    # Real web login session -> stamped with WEB_SESSION_TURN_KEY (only in extra_cfg, never run_meta)
    web_principal = Principal(user_id="admin-1", auth="session")
    web_req = _make_request()
    run_meta: dict[str, Any] = {}
    extra = apply_turn_origin_tags(run_meta, None, web_principal, None, web_req)
    assert extra == {WEB_SESSION_TURN_KEY: True}
    assert WEB_SESSION_TURN_KEY not in run_meta
    assert is_web_session_turn({"configurable": extra, "metadata": {"origin": "user"}}) is True

    # Service session acting for admin -> user_started_turn may be True, but NOT web_session_turn
    svc_principal = Principal(user_id="admin-1", auth="service")
    svc_req = _make_request(headers={"X-Service-Token": "svc-tok"})
    svc_meta: dict[str, Any] = {}
    svc_extra = apply_turn_origin_tags(svc_meta, None, svc_principal, None, svc_req)
    assert svc_extra is None
    assert TURN_SENDER_TOKEN_KEY not in svc_meta
    svc_cfg = {"configurable": svc_extra or {}, "metadata": {"origin": "user"}}
    assert is_user_started_turn(svc_cfg) is True
    assert is_web_session_turn(svc_cfg) is False

    # Session principal carrying X-Service-Token header -> rejected as non-web-session
    spoof_extra = apply_turn_origin_tags({}, None, web_principal, None, svc_req)
    assert spoof_extra is None
    assert is_web_session_turn({"configurable": spoof_extra or {}, "metadata": {"origin": "user"}}) is False

    # PAT / OAuth / CLI (computer) tokens -> turn_sender_token stamped, NOT web_session_turn
    for tok_auth in ("pat", "oauth", "computer"):
        tok_principal = Principal(user_id="admin-1", auth=tok_auth)
        tok_meta: dict[str, Any] = {}
        tok_extra = apply_turn_origin_tags(tok_meta, None, tok_principal, None, web_req)
        assert tok_meta[TURN_SENDER_TOKEN_KEY] == tok_auth
        assert tok_extra == {TURN_SENDER_TOKEN_KEY: tok_auth}
        assert is_web_session_turn({"configurable": tok_extra, "metadata": {"origin": "user"}}) is False


# ---------------------------------------------------------------------------
# 3. Director tool permissions across all 5 caller / turn categories
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_override_tool_permissions_five_categories(
    isolated_data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        director_tools_mod,
        "has_capability",
        create_autospec(director_tools_mod.has_capability, side_effect=lambda cap: cap == CapabilityId.DATA_JOBS),
    )
    tool = _get_system_jobs_tool(role="chief_of_staff")
    entry_payload = {
        "provider": "openai",
        "model": "test-override-model",
        "input": 3.0,
        "cacheWrite": 0.0,
        "cacheRead": 0.3,
        "output": 15.0,
    }

    real_is_pm_user_async = system_jobs_mod.is_pm_user_async

    # (1) Admin in verifiable web session -> read / upsert / delete all succeed
    monkeypatch.setattr(
        system_jobs_mod,
        "is_pm_user_async",
        create_autospec(real_is_pm_user_async, return_value=True),
    )
    web_cfg = _web_admin_config("admin-1")
    res_read = json.loads(await tool.ainvoke({"action": "read_override", "key": "data:weekly-token-usage"}, config=web_cfg))
    assert res_read["ok"] is True
    assert res_read["override_exists"] is False

    res_up = json.loads(
        await tool.ainvoke(
            {"action": "upsert_override_entry", "key": "data:weekly-token-usage", "override_entry": entry_payload},
            config=web_cfg,
        )
    )
    assert res_up["ok"] is True
    assert res_up["entry_count"] == 1
    assert "schema_version" not in res_up  # summary only, never raw JSON

    # (2) Service session acting for admin -> write & delete MUST be refused (web_session_required)
    monkeypatch.setattr("src.config.settings.HOST_MODE", "platform", raising=False)
    svc_extra = apply_turn_origin_tags(
        {},
        None,
        Principal(user_id="admin-1", auth="service"),
        None,
        _make_request(headers={"X-Service-Token": "tok"}),
    )
    svc_cfg = {
        "configurable": {"user_id": "admin-1", "workspace_id": "home", **(svc_extra or {})},
        "metadata": {"origin": "user"},
    }
    res_svc_up = json.loads(
        await tool.ainvoke(
            {"action": "upsert_override_entry", "key": "data:weekly-token-usage", "override_entry": entry_payload},
            config=svc_cfg,
        )
    )
    assert res_svc_up["ok"] is False
    assert res_svc_up["error"] == "web_session_required"

    res_svc_del = json.loads(
        await tool.ainvoke(
            {
                "action": "delete_override_entry",
                "key": "data:weekly-token-usage",
                "override_entry": {"provider": "openai", "model": "test-override-model"},
            },
            config=svc_cfg,
        )
    )
    assert res_svc_del["ok"] is False
    assert res_svc_del["error"] == "web_session_required"

    # (3) Non-admin (internal or external member) -> read / write / delete all refused (forbidden_admin_only)
    monkeypatch.setattr(
        system_jobs_mod,
        "is_pm_user_async",
        create_autospec(real_is_pm_user_async, return_value=False),
    )
    for act, extra_args in (
        ("read_override", {}),
        ("upsert_override_entry", {"override_entry": entry_payload}),
        ("delete_override_entry", {"override_entry": {"provider": "openai", "model": "test-override-model"}}),
    ):
        res_non_admin = json.loads(
            await tool.ainvoke({"action": act, "key": "data:weekly-token-usage", **extra_args}, config=_web_admin_config("member-1"))
        )
        assert res_non_admin["ok"] is False
        assert res_non_admin["error"] == "forbidden_admin_only"

    # (4) Admin via PAT / OAuth / CLI token -> write & delete refused (web_session_required)
    monkeypatch.setattr(
        system_jobs_mod,
        "is_pm_user_async",
        create_autospec(real_is_pm_user_async, return_value=True),
    )
    for tok_auth in ("pat", "oauth", "computer"):
        tok_cfg = _web_admin_config("admin-1", **{TURN_SENDER_TOKEN_KEY: tok_auth})
        res_tok = json.loads(
            await tool.ainvoke(
                {"action": "upsert_override_entry", "key": "data:weekly-token-usage", "override_entry": entry_payload},
                config=tok_cfg,
            )
        )
        assert res_tok["ok"] is False
        assert res_tok["error"] == "web_session_required"

    # (5) Automation / wakeup / subagent / background retry -> write & delete refused (web_session_required)
    non_interactive_configs = [
        {"configurable": {"user_id": "admin-1", WEB_SESSION_TURN_KEY: True, "automation_execution_id": "exec-1"}, "metadata": {"origin": "user"}},
        {"configurable": {"user_id": "admin-1", WEB_SESSION_TURN_KEY: True, "checkpoint_ns": "task:sub-1"}, "metadata": {"origin": "user"}},
        {"configurable": {"user_id": "admin-1", WEB_SESSION_TURN_KEY: True}, "metadata": {"origin": "wakeup"}},
        {"configurable": {"user_id": "admin-1", WEB_SESSION_TURN_KEY: True, "retried_origin": "automation"}, "metadata": {"origin": "user"}},
    ]
    for bad_cfg in non_interactive_configs:
        res_bg = json.loads(
            await tool.ainvoke(
                {"action": "delete_override_entry", "key": "data:weekly-token-usage", "override_entry": {"provider": "openai", "model": "test-override-model"}},
                config=bad_cfg,
            )
        )
        assert res_bg["ok"] is False
        assert res_bg["error"] == "web_session_required"

    # Clean delete in real web session removes the last entry and deletes the file
    res_del = json.loads(
        await tool.ainvoke(
            {
                "action": "delete_override_entry",
                "key": "data:weekly-token-usage",
                "override_entry": {"provider": "openai", "model": "test-override-model"},
            },
            config=web_cfg,
        )
    )
    assert res_del["ok"] is True
    assert res_del["deleted"] is True
    assert res_del["file_removed"] is True
    schema = _load_price_schema()
    assert not schema.resolve_prices_override_path(isolated_data_root).exists()


@pytest.mark.asyncio
async def test_override_tool_role_and_capability_gates(
    isolated_data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.capabilities import has_capability as real_has_capability

    monkeypatch.setattr(
        system_jobs_mod,
        "is_pm_user_async",
        create_autospec(system_jobs_mod.is_pm_user_async, return_value=True),
    )

    # DATA_JOBS disabled -> capability_disabled & description omits override actions
    monkeypatch.setattr(
        director_tools_mod,
        "has_capability",
        create_autospec(real_has_capability, return_value=False),
    )
    core_tool = _get_system_jobs_tool(role="chief_of_staff")
    assert "read_override" not in (core_tool.description or "")
    res_cap = json.loads(
        await core_tool.ainvoke(
            {"action": "read_override", "key": "data:weekly-token-usage"},
            config=_web_admin_config("admin-1"),
        )
    )
    assert res_cap["ok"] is False
    assert res_cap["error"] == "capability_disabled"

    # Analyst role -> forbidden_role
    monkeypatch.setattr(
        director_tools_mod,
        "has_capability",
        create_autospec(real_has_capability, side_effect=lambda cap: cap == CapabilityId.DATA_JOBS),
    )
    analyst_tool = _get_system_jobs_tool(role="analyst")
    res_role = json.loads(
        await analyst_tool.ainvoke(
            {"action": "read_override", "key": "data:weekly-token-usage"},
            config=_web_admin_config("admin-1"),
        )
    )
    assert res_role["ok"] is False
    assert res_role["error"] == "forbidden_role"


# ---------------------------------------------------------------------------
# 4. Entry-level mutations, corrupt file error hint, validation & safe_fs
# ---------------------------------------------------------------------------


def test_single_entry_upsert_and_delete_preserve_other_entries(isolated_data_root: Path) -> None:
    schema = _load_price_schema()
    override_file = schema.resolve_prices_override_path(isolated_data_root)

    # Insert entry A
    r1 = overrides_mod.upsert_task_override_entry(
        "weekly-token-usage",
        {"provider": "openai", "model": "model-a", "input": 1.0, "output": 5.0},
    )
    assert r1["mutation"] == "inserted"
    assert r1["entry_count"] == 1

    # Insert entry B -> entry A is preserved
    r2 = overrides_mod.upsert_task_override_entry(
        "weekly-token-usage",
        {"provider": "google", "model": "model-b", "effective_from": "2026-12-01", "input": 2.5, "output": 10.0},
    )
    assert r2["mutation"] == "inserted"
    assert r2["entry_count"] == 2
    assert {(e["provider"], e["model"]) for e in r2["entries_summary"]} == {
        ("openai", "model-a"),
        ("google", "model-b"),
    }

    # Update entry A -> entry B is preserved untouched
    r3 = overrides_mod.upsert_task_override_entry(
        "weekly-token-usage",
        {"provider": "openai", "model": "model-a", "input": 1.5, "output": 6.0},
    )
    assert r3["mutation"] == "updated"
    assert r3["entry_count"] == 2
    by_model = {e["model"]: e for e in r3["entries_summary"]}
    assert by_model["model-a"]["input"] == 1.5
    assert by_model["model-b"]["input"] == 2.5
    assert by_model["model-b"]["effective_from"] == "2026-12-01"

    # Delete entry A -> entry B remains on disk
    r4 = overrides_mod.delete_task_override_entry(
        "weekly-token-usage",
        {"provider": "openai", "model": "model-a"},
    )
    assert r4["deleted"] is True
    assert r4["file_removed"] is False
    assert r4["entry_count"] == 1
    assert r4["entries_summary"][0]["model"] == "model-b"
    assert override_file.is_file()

    # Delete entry B -> file is removed cleanly
    r5 = overrides_mod.delete_task_override_entry(
        "weekly-token-usage",
        {"provider": "google", "model": "model-b", "effective_from": "2026-12-01"},
    )
    assert r5["deleted"] is True
    assert r5["file_removed"] is True
    assert r5["entry_count"] == 0
    assert not override_file.exists()


def test_corrupt_override_file_errors_include_manual_delete_location(isolated_data_root: Path) -> None:
    schema = _load_price_schema()
    override_file = schema.resolve_prices_override_path(isolated_data_root)
    override_file.parent.mkdir(parents=True, exist_ok=True)
    override_file.write_text("{broken json", encoding="utf-8")

    # Read reports valid=False with manual recovery location
    read_res = overrides_mod.read_task_override("weekly-token-usage")
    assert read_res["ok"] is True
    assert read_res["override_exists"] is True
    assert read_res["valid"] is False
    assert str(override_file) in read_res["manual_recovery_hint"]

    # Upsert refuses to clobber and names exact file path for manual deletion
    with pytest.raises(overrides_mod.OverrideError) as up_exc:
        overrides_mod.upsert_task_override_entry(
            "weekly-token-usage",
            {"provider": "openai", "model": "model-a", "input": 1.0, "output": 2.0},
        )
    assert up_exc.value.code == "override_file_corrupt"
    assert str(override_file) in str(up_exc.value)
    assert override_file.read_text(encoding="utf-8") == "{broken json"

    # Delete refuses and names exact file path for manual deletion
    with pytest.raises(overrides_mod.OverrideError) as del_exc:
        overrides_mod.delete_task_override_entry(
            "weekly-token-usage",
            {"provider": "openai", "model": "model-a"},
        )
    assert del_exc.value.code == "override_file_corrupt"
    assert str(override_file) in str(del_exc.value)
    assert override_file.read_text(encoding="utf-8") == "{broken json"


def test_invalid_schema_version_treated_as_corrupt_across_read_report_and_mutate(
    isolated_data_root: Path,
) -> None:
    schema = _load_price_schema()
    override_file = schema.resolve_prices_override_path(isolated_data_root)
    override_file.parent.mkdir(parents=True, exist_ok=True)
    bad_payload = json.dumps(
        {
            "schema_version": "v1",
            "prices": [{"provider": "openai", "model": "model-a", "input": 1.0, "output": 2.0}],
        }
    )
    override_file.write_text(bad_payload, encoding="utf-8")

    # Weekly report runtime load falls back with warning
    ov, ov_info = schema.load_prices_override(isolated_data_root)
    assert ov is None
    assert ov_info["override_applied"] is False
    assert "schema_version" in (ov_info["override_warning"] or "")

    # read_override reports valid=False
    read_res = overrides_mod.read_task_override("weekly-token-usage")
    assert read_res["ok"] is True
    assert read_res["override_exists"] is True
    assert read_res["valid"] is False
    assert "schema_version" in (read_res["validation_error"] or "")

    # upsert and delete both report override_file_corrupt (never invalid_override_entry)
    with pytest.raises(overrides_mod.OverrideError) as up_exc:
        overrides_mod.upsert_task_override_entry(
            "weekly-token-usage",
            {"provider": "openai", "model": "model-b", "input": 1.0, "output": 2.0},
        )
    assert up_exc.value.code == "override_file_corrupt"
    assert override_file.read_text(encoding="utf-8") == bad_payload

    with pytest.raises(overrides_mod.OverrideError) as del_exc:
        overrides_mod.delete_task_override_entry(
            "weekly-token-usage",
            {"provider": "openai", "model": "model-a"},
        )
    assert del_exc.value.code == "override_file_corrupt"
    assert override_file.read_text(encoding="utf-8") == bad_payload


def test_validation_rejects_bad_entries_and_leaves_existing_file_untouched(isolated_data_root: Path) -> None:
    schema = _load_price_schema()
    override_file = schema.resolve_prices_override_path(isolated_data_root)

    overrides_mod.upsert_task_override_entry(
        "weekly-token-usage",
        {"provider": "openai", "model": "good-model", "input": 1.0, "output": 2.0},
    )
    before = override_file.read_bytes()

    bad_entries = [
        {"provider": "openai", "model": "missing-input", "output": 2.0},  # missing 'input' key
        {"provider": "openai", "model": "bad-date", "effective_from": "2026-02-30", "input": 1.0, "output": 2.0},
        {"provider": "openai", "model": "bad-date-fmt", "effective_from": "2026-1-1", "input": 1.0, "output": 2.0},
        {"provider": "openai", "model": "bool-rate", "input": True, "output": 2.0},
        {"provider": "openai", "model": "neg-rate", "input": -0.5, "output": 2.0},
        {"provider": "openai", "model": "nan-rate", "input": float("nan"), "output": 2.0},
        {"provider": "openai", "model": "huge-int-rate", "input": 10**400, "output": 2.0},
        {"provider": "openai", "model": "null-neg-tier", "input": None, "tiers": [{"from": -100, "input": 1.0}]},
        # Invalid entry whose model embeds the override file path must still be invalid_override_entry
        {"provider": "openai", "model": str(override_file), "input": -1.0, "output": 2.0},
    ]
    for bad in bad_entries:
        with pytest.raises(overrides_mod.OverrideError) as exc_info:
            overrides_mod.upsert_task_override_entry("weekly-token-usage", bad)
        assert exc_info.value.code == "invalid_override_entry"

    assert override_file.read_bytes() == before


def test_unlink_safe_fs_error_is_wrapped_as_override_error(
    isolated_data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.data_jobs.safe_fs import SafeFsError

    overrides_mod.upsert_task_override_entry(
        "weekly-token-usage",
        {"provider": "openai", "model": "only-model", "input": 1.0, "output": 2.0},
    )
    monkeypatch.setattr(
        overrides_mod,
        "safe_unlink_contained_regular_file",
        create_autospec(
            overrides_mod.safe_unlink_contained_regular_file,
            side_effect=SafeFsError("symlink rejected during unlink", code="symlink_rejected"),
        ),
    )
    with pytest.raises(overrides_mod.OverrideError) as exc_info:
        overrides_mod.delete_task_override_entry(
            "weekly-token-usage",
            {"provider": "openai", "model": "only-model"},
        )
    assert exc_info.value.code == "symlink_rejected"


def test_undeclared_asset_and_symlink_are_rejected(isolated_data_root: Path, tmp_path: Path) -> None:
    # Undeclared asset key
    with pytest.raises(overrides_mod.OverrideError) as exc_key:
        overrides_mod.read_task_override("weekly-token-usage", asset_key="other_asset")
    assert exc_key.value.code == "undeclared_asset"

    # Symlink override file is rejected by safe_fs
    schema = _load_price_schema()
    override_file = schema.resolve_prices_override_path(isolated_data_root)
    override_file.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.json"
    outside.write_text('{"prices": []}', encoding="utf-8")
    override_file.symlink_to(outside)

    with pytest.raises(overrides_mod.OverrideError) as exc_sym:
        overrides_mod.read_task_override("weekly-token-usage")
    assert exc_sym.value.code == "symlink_rejected"

    with pytest.raises(overrides_mod.OverrideError) as exc_sym_w:
        overrides_mod.upsert_task_override_entry(
            "weekly-token-usage",
            {"provider": "openai", "model": "m1", "input": 1.0, "output": 2.0},
        )
    assert exc_sym_w.value.code == "symlink_rejected"
