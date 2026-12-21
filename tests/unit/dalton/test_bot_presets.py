"""Unit tests for plugin-declared bot presets (sync22 step 3)."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import jsonschema
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from harness.config import plugins as plugins_mod
from src.config import features as features_mod
from src.config.core import clear_config_cache
from src.config.features import FeatureGate, SystemFlag
from src.dalton.app import dalton_router
from src.dalton.capabilities import (
    CAPABILITY_SPECS,
    get_capabilities_payload,
    is_bundled_plugin_enabled_by_capability,
)
from src.dalton.plugin_loader import load_declared_bot_presets
from src.dalton.settings import get_dalton_config
from src.server.models.bot import BotCreateIn, BotSettings
from src.server.utils.api import get_current_user_id

REPO_ROOT = Path(__file__).resolve().parents[3]

_CLEAR_ENV_VARS: tuple[str, ...] = (
    "APP_ENV",
    "DALTON_PROFILE",
    "DALTON_EXTRA_PLUGINS_DIR",
    *(spec.env_var for spec in CAPABILITY_SPECS.values()),
)


def _clean_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    app_env: str | None = None,
    dalton_profile: str | None = None,
) -> None:
    for var in _CLEAR_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    if app_env is not None:
        monkeypatch.setenv("APP_ENV", app_env)
    if dalton_profile is not None:
        monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    clear_config_cache()
    get_dalton_config.cache_clear()


def _make_capabilities_client() -> TestClient:
    app = FastAPI()
    app.include_router(dalton_router)
    app.dependency_overrides[get_current_user_id] = create_autospec(
        get_current_user_id, return_value="user-preset-test"
    )
    return TestClient(app)


def _write_bundle(root: Path, dir_name: str, manifest: dict[str, Any]) -> Path:
    bundle_dir = root / dir_name
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "plugin.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return bundle_dir


def _valid_preset(**overrides: Any) -> dict[str, Any]:
    preset: dict[str, Any] = {
        "id": "custom-brief",
        "handle": "morning-brief",
        "name": {
            "zh-CN": "早报助手",
            "en-US": "Morning Brief",
        },
        "summary": {
            "zh-CN": "每天汇总关注标的的隔夜变化。",
            "en-US": "Summarizes overnight moves across tracked names.",
        },
        "description": {
            "zh-CN": "每天开盘前汇总重点跟踪公司的公告、价格异动与待办。",
            "en-US": "Before market open, summarize filings, price moves, and follow-ups for tracked companies.",
        },
        "work_style": "auto",
        "reply_style": "one_answer",
    }
    preset.update(overrides)
    return preset


def test_everflow_loads_bilingual_research_director_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    assert is_bundled_plugin_enabled_by_capability("dalton-presets") is True

    presets = load_declared_bot_presets()
    assert len(presets) == 1
    preset = presets[0]
    assert preset["id"] == "research-director"
    assert preset["handle"] == "director"
    assert preset["name"] == {"zh-CN": "研究总监", "en-US": "Chief of Staff"}
    assert set(preset["summary"].keys()) == {"zh-CN", "en-US"}
    assert preset["summary"]["zh-CN"]
    assert preset["summary"]["en-US"]
    assert set(preset["description"].keys()) == {"zh-CN", "en-US"}
    assert preset["description"]["zh-CN"]
    assert preset["description"]["en-US"]
    assert "reach" not in preset
    assert preset["work_style"] == "auto"
    assert preset["reply_style"] == "one_answer"

    payload = get_capabilities_payload()
    assert payload["bot_presets"] == presets

    resp = _make_capabilities_client().get("/api/v1/dalton/capabilities")
    assert resp.status_code == 200
    assert resp.json()["bot_presets"] == presets

    # Turning colleague_sharing off does not hide personal bot presets when bots is enabled.
    monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "false")
    assert get_capabilities_payload()["bot_presets"] == presets


def test_bots_feature_disabled_returns_empty_presets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")

    real_system_flag = features_mod.system_flag

    def _flag_without_bots(key: str) -> SystemFlag:
        if key == "bots":
            return SystemFlag(enabled=False, gate=FeatureGate.NONE, min_tier=None)
        return real_system_flag(key)

    stub_flag = create_autospec(features_mod.system_flag, side_effect=_flag_without_bots)
    monkeypatch.setattr(features_mod, "system_flag", stub_flag)

    assert get_capabilities_payload()["bot_presets"] == []

    resp = _make_capabilities_client().get("/api/v1/dalton/capabilities")
    assert resp.status_code == 200
    assert resp.json()["bot_presets"] == []


def test_malformed_preset_is_skipped_without_failing_capabilities(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")

    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()
    monkeypatch.setattr(plugins_mod, "BUNDLES_DIR", plugins_root)

    valid_entry = _valid_preset()
    _write_bundle(
        plugins_root,
        "mixed_presets",
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "mixed-presets",
            "extensions": {
                "ai.dalton": {
                    "bot_presets": [
                        # Invalid handle (fails HANDLE_PATTERN)
                        _valid_preset(id="bad-handle", handle="INVALID HANDLE!"),
                        # Invalid work_style enum
                        _valid_preset(id="bad-style", handle="bad-style", work_style="magic"),
                        # Missing en-US translation
                        _valid_preset(id="missing-en", handle="missing-en", name={"zh-CN": "缺少英文"}),
                        # Empty description and keeps_description are disallowed (description is required)
                        _valid_preset(
                            id="empty-desc",
                            handle="empty-desc",
                            description={"zh-CN": "", "en-US": ""},
                        ),
                        _valid_preset(
                            id="keeps-desc",
                            handle="keeps-desc",
                            keeps_description=True,
                        ),
                        # reach and workspace_id are disallowed (presets are always all-workspace)
                        _valid_preset(id="has-reach", handle="has-reach", reach="workspace"),
                        _valid_preset(id="has-reach-all", handle="has-reach-all", reach="all"),
                        _valid_preset(id="has-workspace", handle="has-workspace", workspace_id="ws-1"),
                        # Nested settings not allowed in flat declaration
                        _valid_preset(
                            id="nested-settings",
                            handle="nested-settings",
                            settings={"work_style": "auto"},
                        ),
                        # Unknown extra field rejected by BotCreateIn(extra="forbid")
                        _valid_preset(id="extra-field", handle="extra-field", surprise=True),
                        # Non-object entry
                        "not-an-object",
                        # Valid sibling preset with extra locale key (ignored, not rejected)
                        _valid_preset(
                            summary={
                                **valid_entry["summary"],
                                "fr-FR": "Résumé matinal.",
                            },
                        ),
                        # Duplicate id must be skipped
                        _valid_preset(id="custom-brief", handle="duplicate-brief"),
                    ]
                }
            },
        },
    )
    _write_bundle(
        plugins_root,
        "non_list_presets",
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "non-list-presets",
            "extensions": {"ai.dalton": {"bot_presets": {"not": "a-list"}}},
        },
    )

    with caplog.at_level(logging.WARNING, logger="src.dalton.plugin_loader"):
        loaded = load_declared_bot_presets()

    assert len(loaded) == 1
    assert loaded[0]["id"] == "custom-brief"
    assert loaded[0]["handle"] == "morning-brief"
    assert set(loaded[0]["summary"].keys()) == {"zh-CN", "en-US"}
    assert any("Skipping invalid bot preset" in rec.message for rec in caplog.records)
    assert any("Skipping duplicate bot preset id" in rec.message for rec in caplog.records)
    assert any("expected list" in rec.message for rec in caplog.records)

    resp = _make_capabilities_client().get("/api/v1/dalton/capabilities")
    assert resp.status_code == 200
    assert resp.json()["bot_presets"] == loaded


def test_extra_plugin_uses_single_bundles_on_disk_pass_and_respects_dedup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    builtin_root = tmp_path / "builtin_plugins"
    _write_bundle(
        builtin_root,
        "dalton_presets",
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "dalton-presets",
            "extensions": {
                "ai.dalton": {
                    "bot_presets": [_valid_preset(id="builtin-bot", handle="builtin-bot")],
                }
            },
        },
    )
    monkeypatch.setattr(plugins_mod, "BUNDLES_DIR", builtin_root)

    extra_root = tmp_path / "extra_plugins"
    # Same dir name as built-in: bundles_on_disk() keeps built-in and skips shadowed extra dir.
    _write_bundle(
        extra_root,
        "dalton_presets",
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "shadow-presets",
            "extensions": {
                "ai.dalton": {
                    "enabled_env": "DALTON_TEST_SHADOW_PRESETS_ENABLED",
                    "everflow_default": True,
                    "bot_presets": [_valid_preset(id="shadow-bot", handle="shadow-bot")],
                }
            },
        },
    )
    # Distinct dir name: included via bundles_on_disk() when enabled.
    _write_bundle(
        extra_root,
        "extra_presets",
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "extra-presets",
            "extensions": {
                "ai.dalton": {
                    "enabled_env": "DALTON_TEST_EXTRA_PRESETS_ENABLED",
                    "everflow_default": True,
                    "bot_presets": [_valid_preset(id="extra-bot", handle="extra-bot")],
                }
            },
        },
    )

    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
    everflow_loaded = load_declared_bot_presets()
    assert [p["id"] for p in everflow_loaded] == ["builtin-bot", "extra-bot"]

    # In Core, extra plugin with everflow_default=True is filtered out by bundles_on_disk().
    _clean_env(monkeypatch, dalton_profile="core")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
    core_loaded = load_declared_bot_presets()
    assert [p["id"] for p in core_loaded] == ["builtin-bot"]


@pytest.mark.parametrize(
    ("app_env", "dalton_profile"),
    [("core", None), (None, "core")],
)
def test_core_profile_capabilities_follows_bots_default_in_full_repo(
    monkeypatch: pytest.MonkeyPatch,
    app_env: str | None,
    dalton_profile: str | None,
) -> None:
    _clean_env(monkeypatch, app_env=app_env, dalton_profile=dalton_profile)

    assert is_bundled_plugin_enabled_by_capability("dalton-presets") is True
    # Upstream defaults bots to enabled (OPT_OUT), so Core follows and exposes declared presets in the full repo.
    assert get_capabilities_payload()["bot_presets"] == load_declared_bot_presets()


def test_core_release_allowlist_excludes_dalton_presets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    script = (REPO_ROOT / "scripts" / "standalone" / "package_release.sh").read_text(
        encoding="utf-8"
    )
    for array_name in ("ALLOWLIST_REQUIRED", "ALLOWLIST_OPTIONAL"):
        match = re.search(rf"{array_name}=\((.*?)\)", script, re.DOTALL)
        assert match is not None, f"{array_name} not found in package_release.sh"
        entries = re.findall(r'"([^"]+)"', match.group(1))
        assert "plugins/dalton_presets" not in entries

    # Simulating a packaged core release where plugins/dalton_presets does not exist on disk:
    # empty even if bots is enabled.
    _clean_env(monkeypatch, dalton_profile="core")
    packaged_plugins = tmp_path / "plugins"
    packaged_plugins.mkdir()
    monkeypatch.setattr(plugins_mod, "BUNDLES_DIR", packaged_plugins)

    real_system_flag = features_mod.system_flag

    def _flag_with_bots_on(key: str) -> SystemFlag:
        if key == "bots":
            return SystemFlag(enabled=True, gate=FeatureGate.NONE, min_tier=None)
        return real_system_flag(key)

    monkeypatch.setattr(
        features_mod,
        "system_flag",
        create_autospec(features_mod.system_flag, side_effect=_flag_with_bots_on),
    )
    assert load_declared_bot_presets() == []
    assert get_capabilities_payload()["bot_presets"] == []


def test_preset_request_body_places_style_fields_inside_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")

    (preset,) = load_declared_bot_presets()

    # Flat style fields cannot be sent at the top level of BotCreateIn.
    with pytest.raises(ValidationError):
        BotCreateIn.model_validate(
            {
                "name": preset["name"]["en-US"],
                "handle": preset["handle"],
                "description": preset["description"]["en-US"],
                "work_style": preset["work_style"],
                "reply_style": preset["reply_style"],
            }
        )

    for locale in ("zh-CN", "en-US"):
        body = BotCreateIn(
            name=preset["name"][locale],
            handle=preset["handle"],
            description=preset["description"][locale],
            settings=BotSettings(
                work_style=preset["work_style"],
                reply_style=preset["reply_style"],
            ),
        )
        dumped = body.model_dump(exclude_none=True)
        assert dumped["reach"] == "all"
        assert "work_style" not in dumped
        assert "reply_style" not in dumped
        assert dumped["settings"]["work_style"] == "auto"
        assert dumped["settings"]["reply_style"] == "one_answer"


def test_plugin_manifest_conforms_to_schema_and_locales_stay_generic() -> None:
    schema = json.loads(
        (
            REPO_ROOT
            / "src"
            / "server"
            / "services"
            / "plugins"
            / "schemas"
            / "plugin.schema.1.0.0.json"
        ).read_text(encoding="utf-8")
    )
    manifest = json.loads(
        (REPO_ROOT / "plugins" / "dalton_presets" / "plugin.json").read_text(encoding="utf-8")
    )
    jsonschema.validate(instance=manifest, schema=schema)
    for entry in manifest["extensions"]["ai.dalton"]["bot_presets"]:
        assert "reach" not in entry
        assert "workspace_id" not in entry

    for locale_file in ("zh-CN.json", "en-US.json"):
        raw = (REPO_ROOT / "web" / "src" / "locales" / "bots" / locale_file).read_text(
            encoding="utf-8"
        )
        data = json.loads(raw)
        assert data["create"]["presetsLabel"]
        assert "研究总监" not in raw
        assert "director" not in raw.lower()
