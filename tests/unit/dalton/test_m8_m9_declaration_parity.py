"""M8/M9 Batch 2 declaration, cutover, and unit tests for unified ``PluginIndex``.

Verifies:
1. Built-in & commercial declarations parse cleanly and remain in parity with
   ``sources.yaml``, ``builder._ROUTE_ID_TO_SOURCE_ID``, ``health.py`` probe specs,
   and ``capabilities.enabled_trusted_provenance_servers``.
2. Batch 2 M8 cutover contracts:
   - Unmounted ``DALTON_EXTRA_PLUGINS_DIR`` causes ``is_research_source_enabled(<commercial>)``
     to return ``False`` (intentional behavior change).
   - Mounted ``DALTON_EXTRA_PLUGINS_DIR`` loads all 11 commercial connectors via thin
     ``connector.py`` entrypoints, aggregates ``sales_mail`` alias, and preserves
     ``AlphaEngineConnector`` governance metadata and ``dalton-mcp-gateway`` single-layer switch.
   - ``capabilities_fingerprint()`` updates when built-in or extra declarations change.
3. Unit contracts for single-layer switch, extra-plugin ``capability: null`` rejection,
   ownership conflict disablement, single MCP server ownership, and built-in / external /
   ``agent_config*.yaml`` caching.
"""

from __future__ import annotations

from datetime import timedelta
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness.config.plugins import bundles_on_disk
from src.dalton.capabilities import (
    INTERNAL_RESEARCH_CAPABILITIES,
    CapabilityId,
    capabilities_fingerprint,
    enabled_extra_plugin_dalton_specs,
    enabled_image_source_ids,
    enabled_trusted_provenance_servers,
    extra_data_map_specs,
    is_bundle_enabled,
    is_bundled_plugin_enabled_by_capability,
    is_mcp_server_enabled_by_capability,
    is_research_source_enabled,
)
from src.dalton.data_map import builder as data_map_builder
from src.dalton.data_map import health as data_map_health
from src.dalton.mcp_gateway.research_client import (
    discover_mcp_gateway_plugins,
    enabled_mcp_gateway_readable_prefixes,
)
from src.dalton.plugin_loader import (
    PluginIndex,
    _build_plugin_index_cached,
    _load_builtin_declarations_cached,
    _read_agent_config_mcp_servers_cached,
    agent_config_mcp_server_names,
    clear_plugin_index_cache,
    evaluate_declaration_switch,
    load_declared_bot_presets,
    load_plugin_index,
)
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime
from src.dalton.research_source_access import collect_local_source_catalog

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILTIN_PLUGINS_DIR = REPO_ROOT / "plugins"
RESEARCH_RUNTIME_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
EXTRA_PLUGINS_DIR = RESEARCH_RUNTIME_DIR / "extra_plugins"
SOURCES_YAML_PATH = REPO_ROOT / "src" / "dalton" / "data_map" / "sources.yaml"

_SKIP_NO_EXTRA = pytest.mark.skipif(
    not EXTRA_PLUGINS_DIR.is_dir(),
    reason="commercial extra_plugins not present",
)

_COMMERCIAL_BUNDLE_NAMES: frozenset[str] = frozenset(
    {
        "dalton-alphaengine",
        "dalton-bbg",
        "dalton-cnhk",
        "dalton-community",
        "dalton-estimates",
        "dalton-funda-ai",
        "dalton-guidepoint",
        "dalton-market-regime",
        "dalton-office",
        "dalton-sales-notes",
        "dalton-tmtb",
    }
)


def _reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if (
            key.startswith("DALTON_CAP_")
            or key.startswith("DALTON_PLUGIN_")
            or key
            in (
                "APP_ENV",
                "DALTON_PROFILE",
                "DALTON_HOST_PLATFORM",
                "DALTON_EXTRA_PLUGINS_DIR",
                "DALTON_RESEARCH_HOST_URL",
                "DALTON_RESEARCH_HOST_BASE_URL",
                "DALTON_DISCORD_HISTORY_MCP_URL",
                "DALTON_RESEARCH_HOST_EXTRA_MODULES",
                "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH",
                "LANGALPHA_CONFIG_FILE",
            )
        ):
            monkeypatch.delenv(key, raising=False)


def _load_full_index() -> PluginIndex:
    clear_plugin_index_cache()
    return load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": "scripts/dalton/research_runtime/extra_plugins"},
        builtin_roots=(BUILTIN_PLUGINS_DIR,),
        pre_claimed_servers=frozenset(),
    )


def _load_sources_yaml() -> dict[str, Any]:
    return yaml.safe_load(SOURCES_YAML_PATH.read_text(encoding="utf-8"))


def _write_bundle(
    root: Path,
    dir_name: str,
    *,
    manifest: dict[str, Any] | str | None = None,
    mcp_servers: dict[str, Any] | str | None = None,
    with_connector_py: bool = False,
) -> Path:
    bundle_dir = root / dir_name
    bundle_dir.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        text = manifest if isinstance(manifest, str) else json.dumps(manifest, ensure_ascii=False, indent=2)
        (bundle_dir / "plugin.json").write_text(text, encoding="utf-8")
    if mcp_servers is not None:
        text = (
            mcp_servers
            if isinstance(mcp_servers, str)
            else json.dumps({"mcpServers": mcp_servers}, ensure_ascii=False, indent=2)
        )
        (bundle_dir / "mcp.json").write_text(text, encoding="utf-8")
    if with_connector_py:
        (bundle_dir / "connector.py").write_text("def register(registry, config): pass\n", encoding="utf-8")
    return bundle_dir


# ---------------------------------------------------------------------------
# 1. Built-in & M9-bridge declaration parity
# ---------------------------------------------------------------------------


def test_builtin_dalton_declarations_parse_cleanly_without_extra_plugins() -> None:
    clear_plugin_index_cache()
    idx = load_plugin_index(
        environ={},
        builtin_roots=(BUILTIN_PLUGINS_DIR,),
        pre_claimed_servers=frozenset(),
    )
    dalton_builtins = idx.valid_declarations(builtin_only=True, dalton_only=True)
    assert {d.plugin_name for d in dalton_builtins} == {
        "dalton",
        "dalton-presets",
        "dalton-sec",
        "dalton-macro",
        "dalton-company-wiki",
        "dalton-research-all",
        "dalton-discord-history",
    }
    assert all(d.capability_declared for d in dalton_builtins)
    assert idx.trusted_provenance_servers() == frozenset(
        {
            "dalton_sec",
            "dalton_macro",
            "dalton_company_wiki",
            "dalton_research_all",
            "dalton_discord_history",
        }
    )
    discord_decl = idx.get_by_bundle_name("dalton-discord-history")
    assert discord_decl is not None
    assert discord_decl.research_connector is None
    assert discord_decl.connector_tier == "direct"
    assert discord_decl.required_any_tools == ("research",)
    assert len(discord_decl.data_map) == 1
    assert discord_decl.data_map[0].id == "discord-history"
    assert discord_decl.data_map[0].probe is not None
    assert discord_decl.data_map[0].probe.unprobed_reason == "Discord 历史不探测"

    presets_decl = idx.get_by_bundle_name("dalton-presets")
    assert presets_decl is not None
    assert [p["id"] for p in presets_decl.bot_presets] == ["research-director"]
    assert [dict(p) for p in presets_decl.bot_presets] == load_declared_bot_presets()


@_SKIP_NO_EXTRA
def test_parity_with_sources_yaml_provenance_and_health_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idx = _load_full_index()
    assert [d.plugin_name for d in idx.declarations if not d.is_valid] == []

    # Trusted provenance servers across capability-declared bundles == enabled_trusted_provenance_servers()
    # (excluding supplemental non-capability-declared bundles like dalton-wechat-mp)
    derived_trusted = frozenset(
        srv
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.capability_declared
        for srv in decl.trusted_provenance_servers
    )
    assert len(derived_trusted) == 16
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "http://127.0.0.1:8952/mcp")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "false")
    clear_plugin_index_cache()
    assert enabled_trusted_provenance_servers() == derived_trusted

    # All 11 commercial research_host connectors carry thin connector.py entrypoints
    commercial_decls = [
        d
        for d in idx.valid_declarations(extra_only=True, dalton_only=True)
        if d.connector_tier == "research_host" and d.capability_declared
    ]
    assert {d.plugin_name for d in commercial_decls} == _COMMERCIAL_BUNDLE_NAMES
    for decl in commercial_decls:
        assert decl.research_connector is not None
        assert decl.research_connector.entrypoint is not None
        assert decl.research_connector.entrypoint.is_file(), decl.plugin_name

    # 19 plugin routes in sources.yaml preserve exact order and every field
    sources_doc = _load_sources_yaml()
    yaml_catalog = sources_doc["catalog_routes"]
    yaml_plugin_route_ids = [rid for rid in yaml_catalog.keys() if rid != "all"]
    assert len(yaml_plugin_route_ids) == 19

    declared_yaml_entries = [
        (decl, dm)
        for decl, dm in idx.all_data_map_entries()
        if decl.capability_declared and dm.id in yaml_catalog
    ]
    assert [dm.id for _decl, dm in declared_yaml_entries] == yaml_plugin_route_ids

    all_caps: set[CapabilityId] = set()
    for decl, dm in declared_yaml_entries:
        entry = yaml_catalog[dm.id]
        assert dm.category == entry["category"], dm.id
        assert dm.title == entry["title"], dm.id
        assert dm.rules == entry["rules"], dm.id
        assert dm.description == entry["description"], dm.id
        assert dm.core_section2 is bool(entry.get("core_section2", True)), dm.id
        if dm.include_in_all and decl.capabilities:
            all_caps.update(CapabilityId(c) for c in decl.capabilities)
    assert frozenset(all_caps) == frozenset(INTERNAL_RESEARCH_CAPABILITIES)

    for subroute_id, expected_source_id in data_map_builder._ROUTE_ID_TO_SOURCE_ID.items():
        pair = idx.get_data_map_entry(subroute_id)
        assert pair is not None, subroute_id
        decl, _dm = pair
        assert decl.research_connector is not None
        assert decl.research_connector.route_id == expected_source_id, subroute_id

    today = data_map_health._probe_today()
    expected_unprobed = {
        "last30days": "成本高跳过探测",
        "discord-history": "Discord 历史不探测",
    }
    for rid in [*yaml_plugin_route_ids, "discord-history"]:
        pair = idx.get_data_map_entry(rid)
        assert pair is not None, rid
        decl, dm = pair
        assert dm.probe is not None, rid
        probe = dm.probe
        assert probe.unprobed_reason == expected_unprobed.get(rid), rid
        expected_target = data_map_health.resolve_route_probe_target(rid)
        assert probe.target == expected_target, rid
        if rid == "discord-history":
            continue
        cat = yaml_catalog[rid]["category"]
        _tool, legacy_bridge_args = data_map_health.build_route_probe_spec(rid, cat)
        if expected_target == "research_host":
            expected_conn_id, expected_op, expected_args = (
                data_map_health.resolve_research_host_probe_call(rid, legacy_bridge_args)
            )
            assert decl.research_connector is not None
            assert decl.research_connector.route_id == expected_conn_id, rid
            assert probe.operation == expected_op, rid
            reconstructed_args = dict(probe.args)
            if probe.window_days is not None:
                reconstructed_args["start"] = (today - timedelta(days=probe.window_days)).isoformat()
                reconstructed_args["end"] = today.isoformat()
            assert reconstructed_args == expected_args, rid

    # dalton-mcp-gateway uses single-layer top-level capability and has no redundant switch keys
    gw_decl = idx.get_by_bundle_name("dalton-mcp-gateway")
    assert gw_decl is not None and gw_decl.is_valid
    assert gw_decl.connector_tier == "mcp_gateway"
    assert gw_decl.capability_declared is True
    assert gw_decl.enabled_env is None
    assert gw_decl.capabilities == (
        "alphaengine",
        "estimates",
        "cn_hk",
        "sales_notes",
        "tmtb",
        "funda_ai",
    )

    # dalton-wechat-mp untouched
    wx_decl = idx.get_by_bundle_name("dalton-wechat-mp")
    assert wx_decl is not None and wx_decl.is_valid
    assert wx_decl.capability_declared is False
    assert wx_decl.enabled_env == "DALTON_PLUGIN_WECHAT_MP_ENABLED"
    assert len(wx_decl.data_map) == 1 and wx_decl.data_map[0].order == 1000


# ---------------------------------------------------------------------------
# 2. Batch 2 M8 Cutover acceptance tests
# ---------------------------------------------------------------------------


def test_unmounted_extra_plugins_disables_commercial_sources_intentionally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intentional M8 change: without DALTON_EXTRA_PLUGINS_DIR, commercial sources return False."""
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")

    for commercial_route in (
        "alphaengine",
        "transcript",
        "guidepoint",
        "sales-notes",
        "sales-mail",
        "tmtb",
        "funda-ai",
        "estimates",
        "cn-hk",
        "market-regime",
        "bbg",
        "xueqiu",
        "tmeet",
    ):
        assert is_research_source_enabled(commercial_route) is False, commercial_route

    # Built-in open sources stay enabled
    assert is_research_source_enabled("company-wiki") is True
    assert is_research_source_enabled("all") is True
    assert is_research_source_enabled("sec") is True
    assert is_research_source_enabled("fred") is True
    assert is_research_source_enabled("treasury") is True


@_SKIP_NO_EXTRA
def test_batch2_cutover_core_everflow_and_research_host_binding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # --- Core profile with extra_plugins mounted ---
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    assert enabled_extra_plugin_dalton_specs() == ()
    assert extra_data_map_specs() == ()
    core_trusted = enabled_trusted_provenance_servers()
    assert "dalton_alphaengine" not in core_trusted
    assert "dalton_wechat_mp" not in core_trusted
    assert enabled_mcp_gateway_readable_prefixes() == frozenset()

    core_bundle_names = {b.package or b.name for b in bundles_on_disk()}
    assert _COMMERCIAL_BUNDLE_NAMES.isdisjoint(core_bundle_names)
    assert "dalton-company-wiki" in core_bundle_names
    assert "dalton-sec" in core_bundle_names
    assert "dalton-wechat-mp" not in core_bundle_names

    core_md = data_map_builder.render_static_data_map_markdown()
    assert "`company-wiki`" in core_md
    assert "`alphaengine`" not in core_md
    assert "`sec`" not in core_md

    # --- Everflow profile with research-host + extra_plugins ---
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    ef_enabled_names = {s.plugin_name for s in enabled_extra_plugin_dalton_specs()}
    assert _COMMERCIAL_BUNDLE_NAMES.issubset(ef_enabled_names)
    assert "dalton-mcp-gateway" in ef_enabled_names
    assert "dalton-wechat-mp" in ef_enabled_names

    assert is_research_source_enabled("alphaengine") is True
    assert is_research_source_enabled("sales-mail") is True
    assert is_research_source_enabled("bbg") is True
    assert is_research_source_enabled("wechat-mp") is True

    # Trusted provenance & image sources derived from PluginIndex
    assert "dalton_alphaengine" in load_plugin_index().trusted_provenance_servers()
    ef_trusted = enabled_trusted_provenance_servers()
    assert "dalton_alphaengine" in ef_trusted
    assert "dalton_wechat_mp" in ef_trusted
    assert enabled_image_source_ids() == frozenset(
        {"company-wiki", "sales-notes", "tmtb", "funda-ai", "wechat-mp"}
    )

    # MCP gateway single-layer switch: ignores DALTON_PLUGIN_MCP_GATEWAY_ENABLED=false
    monkeypatch.setenv("DALTON_PLUGIN_MCP_GATEWAY_ENABLED", "false")
    gw_plugins = discover_mcp_gateway_plugins()
    assert len(gw_plugins) == 1 and gw_plugins[0].plugin_name == "dalton-mcp-gateway"
    assert enabled_mcp_gateway_readable_prefixes() == frozenset({"mail", "digest", "tmtb", "funda"})

    ef_bundle_names = {b.package or b.name for b in bundles_on_disk()}
    assert _COMMERCIAL_BUNDLE_NAMES.issubset(ef_bundle_names)
    assert "dalton-wechat-mp" in ef_bundle_names

    # ResearchHostRuntime boots with sibling shared_runtime + thin connector.py files via DALTON_EXTRA_PLUGINS_DIR
    cfg = ResearchHostConfig(
        data_root=tmp_path / "rh_data",
        mcp_token="mcp-tok-test",
        admin_token="admin-tok-test",
        profile=DeploymentProfile.EVERFLOW,
        extra_python_paths=[str(RESEARCH_RUNTIME_DIR)],
        environ=dict(os.environ),
    )
    rt = ResearchHostRuntime(cfg)
    assert {
        "company-wiki",
        "federated",
        "alphaengine",
        "guidepoint",
        "sales-notes",
        "tmtb",
        "funda-ai",
        "estimates",
        "cnhk",
        "market-regime",
        "bbg",
        "community",
        "office",
        "wechat-mp",
    }.issubset(set(rt.registry.connectors.keys()))
    assert rt.registry.federated_aliases.get("sales_mail") == ("sales-notes", "tmtb")
    health = rt.health_payload()
    assert health["plugin_declarations"]["builtin"] >= 7
    assert health["plugin_declarations"]["extra"] >= 13
    assert health["plugin_declarations"]["invalid"] == 0
    # Public /healthz stays minimal (no plugin_declarations)
    assert "plugin_declarations" not in rt.public_health_payload()

    # Offline catalog preserves AlphaEngineConnector.daily_quota and sales_mail alias
    catalog = collect_local_source_catalog(profile=DeploymentProfile.EVERFLOW, environ=os.environ)
    by_id = {s.source_id: s for s in catalog.sources}
    assert "alphaengine" in by_id and by_id["alphaengine"].daily_quota is not None
    assert catalog.federated_aliases.get("sales_mail") == ("sales-notes", "tmtb")


# ---------------------------------------------------------------------------
# 3. Unit tests: single-layer switch, capability: null, conflicts, ownership, caching
# ---------------------------------------------------------------------------


def test_single_layer_switch_and_extra_null_capability_rejected(tmp_path: Path) -> None:
    builtin_root = tmp_path / "builtin"
    extra_root = tmp_path / "extra"
    builtin_root.mkdir()
    extra_root.mkdir()

    _write_bundle(
        builtin_root,
        "core_pack",
        manifest={
            "name": "core-pack",
            "extensions": {"ai.dalton": {"capability": None, "connector_tier": "direct"}},
        },
    )
    _write_bundle(
        extra_root,
        "single-layer",
        manifest={
            "name": "single-layer",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "enabled_env": "DALTON_SHOULD_BE_IGNORED",
                    "everflow_default": False,
                    "connector_tier": "direct",
                }
            },
        },
        mcp_servers={"single_srv": {"type": "stdio", "command": "echo"}},
    )
    _write_bundle(
        extra_root,
        "or-caps",
        manifest={
            "name": "or-caps",
            "extensions": {
                "ai.dalton": {
                    "capability": ["estimates", "cn_hk"],
                    "connector_tier": "direct",
                }
            },
        },
    )
    _write_bundle(
        extra_root,
        "env-only",
        manifest={
            "name": "env-only",
            "extensions": {
                "ai.dalton": {
                    "enabled_env": "DALTON_ENV_ONLY_TEST",
                    "everflow_default": True,
                    "connector_tier": "direct",
                }
            },
        },
    )
    _write_bundle(
        extra_root,
        "everflow-default-only",
        manifest={
            "name": "everflow-default-only",
            "extensions": {
                "ai.dalton": {
                    "connector_tier": "direct",
                    "everflow_default": True,
                }
            },
        },
    )
    _write_bundle(
        extra_root,
        "third-party-upstream",
        manifest={
            "name": "third-party-upstream",
            "extensions": {
                "ai.langalpha": {
                    "servers": {
                        "third_party_srv": {"description": "Third party"},
                    }
                }
            },
        },
        mcp_servers={"third_party_srv": {"type": "stdio", "command": "echo"}},
    )
    _write_bundle(
        extra_root,
        "bad-null",
        manifest={
            "name": "bad-null",
            "extensions": {
                "ai.dalton": {
                    "capability": None,
                    "connector_tier": "direct",
                    "trusted_provenance_servers": ["bad_null_srv"],
                }
            },
        },
        mcp_servers={"bad_null_srv": {"type": "stdio", "command": "echo"}},
    )
    _write_bundle(
        extra_root,
        "bad-unknown-cap",
        manifest={
            "name": "bad-unknown-cap",
            "extensions": {"ai.dalton": {"capability": "nonexistent_cap"}},
        },
    )
    _write_bundle(
        extra_root,
        "bad-empty-caps",
        manifest={
            "name": "bad-empty-caps",
            "extensions": {"ai.dalton": {"capability": []}},
        },
    )
    _write_bundle(extra_root, "bad-json", manifest="{not valid json")

    clear_plugin_index_cache()
    idx = load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": str(extra_root)},
        builtin_roots=(builtin_root,),
        pre_claimed_servers=frozenset(),
    )

    core_decl = idx.get_by_bundle_name("core-pack")
    assert core_decl is not None and core_decl.is_valid
    assert evaluate_declaration_switch(core_decl, active_capabilities=frozenset()) is True

    sl_decl = idx.get_by_bundle_name("single-layer")
    assert sl_decl is not None and sl_decl.is_valid and sl_decl.enabled_env is None
    assert (
        evaluate_declaration_switch(
            sl_decl,
            active_capabilities=frozenset({CapabilityId.ALPHAENGINE}),
            environ={"DALTON_SHOULD_BE_IGNORED": "false"},
        )
        is True
    )
    assert (
        evaluate_declaration_switch(
            sl_decl,
            active_capabilities=frozenset(),
            environ={"DALTON_SHOULD_BE_IGNORED": "true"},
        )
        is False
    )

    or_decl = idx.get_by_bundle_name("or-caps")
    assert or_decl is not None and or_decl.is_valid
    assert evaluate_declaration_switch(or_decl, active_capabilities=frozenset()) is False
    assert evaluate_declaration_switch(or_decl, active_capabilities=frozenset({CapabilityId.CN_HK})) is True

    env_decl = idx.get_by_bundle_name("env-only")
    assert env_decl is not None and env_decl.is_valid
    assert evaluate_declaration_switch(env_decl, profile=DeploymentProfile.CORE, environ={}) is False
    assert (
        evaluate_declaration_switch(
            env_decl, profile=DeploymentProfile.CORE, environ={"DALTON_ENV_ONLY_TEST": "true"}
        )
        is True
    )
    assert evaluate_declaration_switch(env_decl, profile=DeploymentProfile.EVERFLOW, environ={}) is True
    assert (
        evaluate_declaration_switch(
            env_decl, profile=DeploymentProfile.EVERFLOW, environ={"DALTON_ENV_ONLY_TEST": "0"}
        )
        is False
    )

    ef_only = idx.get_by_bundle_name("everflow-default-only")
    assert ef_only is not None and ef_only.is_valid
    assert evaluate_declaration_switch(ef_only, profile=DeploymentProfile.CORE, environ={}) is False
    # Design §2.2: extra plugin with neither capability nor enabled_env stays disabled even in Everflow.
    assert evaluate_declaration_switch(ef_only, profile=DeploymentProfile.EVERFLOW, environ={}) is False

    third_party = idx.get_by_bundle_name("third-party-upstream")
    assert third_party is not None and third_party.is_valid and not third_party.has_dalton_extension
    assert is_bundle_enabled(third_party, index=idx, profile=DeploymentProfile.EVERFLOW) is False

    for bad_name in ("bad-null", "bad-unknown-cap", "bad-empty-caps", "bad-json"):
        decl = idx.get_by_path(extra_root / bad_name)
        assert decl is not None and not decl.is_valid and decl.invalid_reason is not None
        assert is_bundle_enabled(decl, index=idx, capabilities=frozenset(CapabilityId)) is False
        assert idx.get_by_bundle_name(bad_name) is None
    assert "bad_null_srv" not in idx.trusted_provenance_servers()


def test_conflict_disablement_and_single_server_ownership(tmp_path: Path) -> None:
    builtin_root = tmp_path / "builtin"
    extra_root = tmp_path / "extra"
    builtin_root.mkdir()
    extra_root.mkdir()

    _write_bundle(
        builtin_root,
        "aaa_owner",
        manifest={
            "name": "aaa-owner",
            "extensions": {
                "ai.dalton": {
                    "capability": None,
                    "trusted_provenance_servers": ["aaa_only_srv"],
                    "research_connector": {"route_id": "base-wiki"},
                }
            },
        },
        mcp_servers={
            "dup_builtin_srv": {"type": "stdio", "command": "echo"},
            "aaa_only_srv": {"type": "stdio", "command": "echo"},
        },
    )
    _write_bundle(
        builtin_root,
        "zzz_loser",
        manifest={
            "name": "zzz-loser",
            "extensions": {
                "ai.dalton": {
                    "capability": None,
                    "trusted_provenance_servers": ["dup_builtin_srv"],
                }
            },
        },
        mcp_servers={
            "dup_builtin_srv": {"type": "stdio", "command": "echo"},
        },
    )
    _write_bundle(
        extra_root,
        "00-yaml-clash",
        manifest={
            "name": "yaml-clash",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "trusted_provenance_servers": ["yaml_claimed_srv"],
                }
            },
        },
        mcp_servers={
            "yaml_claimed_srv": {"type": "stdio", "command": "echo"},
        },
    )
    _write_bundle(
        extra_root,
        "01-contract-extra",
        manifest={
            "name": "contract-extra",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "image_source": True,
                    "image_source_id": "custom-img-id",
                    "required_any_tools": ["top_ignored"],
                    "trusted_provenance_servers": ["dup_extra_srv"],
                    "research_connector": {
                        "route_id": "contract-route",
                        "image_source": True,
                        "required_any_tools": ["rc_tool"],
                        "route_aliases": ["shared-feed"],
                    },
                    "mcp_gateway": {
                        "sources": ["legacy_alias_ignored"],
                        "readable_library_prefixes": ["list_ignored"],
                    },
                }
            },
        },
        mcp_servers={"dup_extra_srv": {"type": "stdio", "command": "echo"}},
    )
    _write_bundle(
        extra_root,
        "02-extra-dup",
        manifest={
            "name": "extra-dup",
            "extensions": {
                "ai.dalton": {
                    "capability": "estimates",
                    "trusted_provenance_servers": ["dup_extra_srv", "loser_only_srv"],
                }
            },
        },
        mcp_servers={
            "dup_extra_srv": {"type": "stdio", "command": "echo"},
            "loser_only_srv": {"type": "stdio", "command": "echo"},
        },
    )
    _write_bundle(
        extra_root,
        "03-route-clash-reserved",
        manifest={
            "name": "route-clash-reserved",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "research_connector": {"route_id": "federated"},
                }
            },
        },
        mcp_servers={"srv_03": {"type": "stdio", "command": "echo"}},
    )
    _write_bundle(
        extra_root,
        "04-sibling-b",
        manifest={
            "name": "sibling-b",
            "extensions": {
                "ai.dalton": {
                    "capability": "tmtb",
                    "research_connector": {
                        "route_id": "sib-b",
                        "route_aliases": ["shared-feed"],
                    },
                }
            },
        },
        mcp_servers={"srv_sib_b": {"type": "stdio", "command": "echo"}},
    )

    clear_plugin_index_cache()
    idx = load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": str(extra_root)},
        builtin_roots=(builtin_root,),
        pre_claimed_servers=frozenset({"yaml_claimed_srv"}),
    )

    assert idx.get_by_mcp_server("dup_builtin_srv") is idx.get_by_bundle_name("aaa_owner")
    assert idx.get_by_mcp_server("yaml_claimed_srv") is None
    assert idx.get_by_mcp_server("dup_extra_srv") is idx.get_by_bundle_name("contract_extra")
    assert idx.get_by_mcp_server("loser_only_srv") is None
    assert idx.trusted_provenance_servers() == frozenset({"aaa_only_srv", "dup_extra_srv"})

    # Conflicted extra plugin's bundle and server are disabled by capability helpers
    assert is_bundled_plugin_enabled_by_capability("extra-dup", index=idx) is False
    assert is_mcp_server_enabled_by_capability("loser_only_srv", index=idx) is False
    assert is_mcp_server_enabled_by_capability("yaml_claimed_srv", index=idx) is True
    assert idx.get_by_path(extra_root / "03-route-clash-reserved").conflict_reason is not None  # type: ignore[union-attr]

    contract_decl = idx.get_by_bundle_name("contract-extra")
    assert contract_decl is not None
    assert not hasattr(contract_decl, "effective_required_any_tools")
    assert contract_decl.required_any_tools == ("rc_tool",)
    assert contract_decl.effective_image_source_id == "custom-img-id"
    assert contract_decl.mcp_gateway is not None
    assert contract_decl.mcp_gateway.extra_sources == ()
    assert contract_decl.mcp_gateway.readable_library_prefixes == ()
    assert len(idx.get_by_route_alias("shared-feed")) == 2


def test_cache_hit_invalidation_and_fingerprint_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin_root = tmp_path / "builtin"
    extra_root = tmp_path / "extra"
    builtin_root.mkdir()
    extra_root.mkdir()

    _write_bundle(
        builtin_root,
        "builtin_one",
        manifest={
            "name": "builtin-one",
            "extensions": {"ai.dalton": {"capability": None}},
        },
    )
    extra_dir = _write_bundle(
        extra_root,
        "dyn-plugin",
        manifest={
            "name": "dyn-plugin",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "trusted_provenance_servers": ["dyn_srv"],
                }
            },
        },
        mcp_servers={"dyn_srv": {"type": "stdio", "command": "echo"}},
    )
    cfg_path = tmp_path / "agent_config.yaml"
    cfg_path.write_text("mcp:\n  servers:\n    - name: user_srv\n      command: echo\n", encoding="utf-8")

    clear_plugin_index_cache()
    monkeypatch.setenv("LANGALPHA_CONFIG_FILE", str(cfg_path))
    env = {"DALTON_EXTRA_PLUGINS_DIR": str(extra_root)}

    # 1. agent_config*.yaml mtime cache hits on repeated calls (process env)
    assert agent_config_mcp_server_names() == frozenset({"user_srv"})
    assert _read_agent_config_mcp_servers_cached.cache_info().misses == 1
    assert agent_config_mcp_server_names() == frozenset({"user_srv"})
    assert _read_agent_config_mcp_servers_cached.cache_info().hits == 1

    # 2. PluginIndex hits on unchanged files
    idx1 = load_plugin_index(environ=env, builtin_roots=(builtin_root,))
    assert _build_plugin_index_cached.cache_info().misses == 1
    idx2 = load_plugin_index(environ=env, builtin_roots=(builtin_root,))
    assert idx2 is idx1
    assert _build_plugin_index_cached.cache_info().hits == 1
    assert _read_agent_config_mcp_servers_cached.cache_info().misses == 1

    # 3. Updating plugin.json invalidates index cache (builtin cache still hits!) & changes fingerprint
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
    fp_before = capabilities_fingerprint()
    builtin_misses_before = _load_builtin_declarations_cached.cache_info().misses
    builtin_hits_before = _load_builtin_declarations_cached.cache_info().hits

    pj_path = extra_dir / "plugin.json"
    old_mtime_ns = pj_path.stat().st_mtime_ns
    pj_path.write_text(
        json.dumps(
            {
                "name": "dyn-plugin",
                "extensions": {
                    "ai.dalton": {
                        "capability": "estimates",
                        "trusted_provenance_servers": ["dyn_srv"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    os.utime(pj_path, ns=(old_mtime_ns + 1_000_000, old_mtime_ns + 1_000_000))

    idx3 = load_plugin_index(environ=env, builtin_roots=(builtin_root,))
    assert idx3 is not idx1
    dyn3 = idx3.get_by_bundle_name("dyn-plugin")
    assert dyn3 is not None and dyn3.capabilities == ("estimates",)
    assert _load_builtin_declarations_cached.cache_info().misses == builtin_misses_before
    assert _load_builtin_declarations_cached.cache_info().hits == builtin_hits_before + 1
    assert capabilities_fingerprint() != fp_before


def test_round2a_shared_runtime_lazy_imports_relative_extra_dir_and_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2A invariants:
    - shared_runtime.py does not top-level import any commercial connector implementation;
    - relative DALTON_EXTRA_PLUGINS_DIR resolves against repo root regardless of CWD;
    - primary_data_map_entry and merge_route_aliases centralize alias/tuple normalization.
    """
    import ast
    from types import SimpleNamespace

    from src.dalton.plugin_loader import (
        iter_extra_plugin_root_dirs,
        merge_route_aliases,
        primary_data_map_entry,
    )

    # 1. shared_runtime.py has zero top-level imports of commercial connector modules
    sr_path = RESEARCH_RUNTIME_DIR / "host_connectors" / "shared_runtime.py"
    if sr_path.is_file():
        tree = ast.parse(sr_path.read_text(encoding="utf-8"))
        forbidden_mods = {
            "alphaengine",
            "bbg",
            "cnhk",
            "community",
            "estimates",
            "guidepoint",
            "library_connectors",
            "market_regime",
            "office",
        }
        imported: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[-1])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[-1])
        assert imported.isdisjoint(forbidden_mods), f"shared_runtime.py imported connector modules: {imported & forbidden_mods}"

    # 2. Relative DALTON_EXTRA_PLUGINS_DIR resolves against repo root even from another CWD
    if EXTRA_PLUGINS_DIR.is_dir():
        monkeypatch.chdir(tmp_path)
        roots = iter_extra_plugin_root_dirs({"DALTON_EXTRA_PLUGINS_DIR": "scripts/dalton/research_runtime/extra_plugins"})
        assert roots == [EXTRA_PLUGINS_DIR.resolve()]

    # 3. primary_data_map_entry and merge_route_aliases helpers
    dm0 = SimpleNamespace(id="a")
    dm1 = SimpleNamespace(id="b")
    assert primary_data_map_entry(SimpleNamespace(data_map=(dm0, dm1))) is dm0
    assert primary_data_map_entry(SimpleNamespace(data_map=())) is None
    assert primary_data_map_entry(SimpleNamespace(data_map=dm0)) is dm0

    spec_a = SimpleNamespace(research_connector=SimpleNamespace(route_id="sales-notes", route_aliases=("sales-mail",)))
    spec_b = SimpleNamespace(research_connector=SimpleNamespace(route_id="tmtb", route_aliases=("sales-mail",)))
    assert merge_route_aliases([spec_a, spec_b]) == {"sales_mail": ("sales-notes", "tmtb")}
    assert merge_route_aliases([spec_a, spec_b], active_routes={"sales-notes"}) == {"sales_mail": ("sales-notes",)}


@pytest.mark.asyncio
async def test_round2b_data_map_single_route_set_wiki_store_and_federated_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2B invariants:
    - overlay list-replacement semantics in agent_config_mcp_server_names;
    - data_map builder uses caller's capability-filtered route set and hides private names when unmounted;
    - wiki_store omits route/provider for capability-declared sources (sales-notes) and keeps them for wechat-mp;
    - federated explicit sources returns 400 bad_request when declared+enabled+unregistered, 403 when disabled;
    - load_plugin_index() does not import src.server.models.bot.
    """
    import sys

    from src.dalton.data_map import builder as data_map_builder
    from src.dalton.plugin_loader import agent_config_mcp_server_names
    from src.dalton.research_host.connector_registry import ConnectorRegistry
    from src.dalton.research_host.federated import FederatedResearchConnector
    from src.dalton.research_host.wiki_store import OpenWikiStore

    # 1. Overlay list-replacement semantics via upstream load_yaml_config
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "agent_config.yaml").write_text(
        "mcp:\n  servers:\n    - name: base_only_srv\n      command: echo\n    - name: shared_srv\n      command: echo\n",
        encoding="utf-8",
    )
    (cfg_dir / "agent_config.testoverlay.yaml").write_text(
        "mcp:\n  servers:\n    - name: overlay_only_srv\n      command: echo\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("APP_ENV", "testoverlay")
    monkeypatch.setenv("LANGALPHA_CONFIG_FILE", str(cfg_dir / "agent_config.yaml"))
    assert agent_config_mcp_server_names() == frozenset({"overlay_only_srv"})

    # 2. Data map single visible route set & no private library names when extra_plugins unmounted
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    unmounted_routes = {
        r["id"]: r
        for r in data_map_builder.merge_catalog_routes(
            catalog_routes=None,
            capabilities=frozenset(
                {
                    CapabilityId.COMPANY_WIKI,
                    CapabilityId.SALES_NOTES,
                    CapabilityId.TMTB,
                    CapabilityId.FUNDA_AI,
                    CapabilityId.ALPHAENGINE,
                    CapabilityId.GUIDEPOINT,
                }
            ),
        )
    }
    assert "all" in unmounted_routes
    all_copy = f"{unmounted_routes['all']['rules']} {unmounted_routes['all']['description']}"
    for private_token in ("四库", "销售邮件", "TMT总结", "FUNDA AI", "卖方研报", "专家访谈"):
        assert private_token not in all_copy, f"Unmounted `all` leaked {private_token!r}: {all_copy}"

    if EXTRA_PLUGINS_DIR.is_dir():
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
        monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "0")
        narrow_routes = [
            r["id"]
            for r in data_map_builder.merge_catalog_routes(
                catalog_routes=None,
                capabilities=frozenset({CapabilityId.COMPANY_WIKI}),
            )
        ]
        assert "alphaengine" not in narrow_routes
        assert "sales-notes" not in narrow_routes
        assert "company-wiki" in narrow_routes

        # 3. wiki_store omits route/provider for sales-notes (capability-declared) and keeps them for wechat-mp
        monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "1")
        wiki_store = OpenWikiStore(tmp_path / "wiki_data")
        sales_img = wiki_store.register_image_asset(
            image_bytes=b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"sales-img",
            suffix=".png",
            source="sales-notes",
            doc_key="mail:1",
            title="Sales Chart",
            doc_date="2026-10-01",
            metadata={},
            created_at="2026-10-01T00:00:00Z",
        )
        wx_img = wiki_store.register_image_asset(
            image_bytes=b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"wx-img",
            suffix=".png",
            source="wechat-mp",
            doc_key="wx:1",
            title="WeChat Chart",
            doc_date="2026-10-01",
            metadata={},
            created_at="2026-10-01T00:00:00Z",
        )
        all_caps = frozenset(CapabilityId)
        st_sales, resp_sales = wiki_store.read_image(
            sales_img,
            active_caps=all_caps,
            profile=DeploymentProfile.EVERFLOW,
            environ=dict(os.environ),
        )
        assert st_sales == 200
        assert resp_sales["_sources"][0]["route"] == "company-wiki"
        assert resp_sales["_sources"][0]["provider"] == "dalton_company_wiki:company-wiki"

        st_wx, resp_wx = wiki_store.read_image(
            wx_img,
            active_caps=all_caps,
            profile=DeploymentProfile.EVERFLOW,
            environ=dict(os.environ),
        )
        assert st_wx == 200
        assert resp_wx["_sources"][0]["route"] == "wechat-mp"
        assert resp_wx["_sources"][0]["provider"] == "dalton_research_all:wechat-mp"

        # 4. Federated explicit sources: enabled+unregistered -> 400 bad_request; disabled+unregistered -> 403
        from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

        empty_reg = ConnectorRegistry()
        fed = FederatedResearchConnector(
            empty_reg,
            wiki_store,
            profile=DeploymentProfile.EVERFLOW,
            environ=dict(os.environ),
        )
        id_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u1", tier="internal")
        )
        try:
            res_enabled = await fed.call_tool(
                "search",
                {"query": "NVDA", "params": {"sources": ["alphaengine"]}},
                active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            )
            assert res_enabled["ok"] is False
            assert res_enabled["status"] == "bad_request"
            assert "Unknown source" in res_enabled["error"]

            res_disabled = await fed.call_tool(
                "search",
                {"query": "NVDA", "params": {"sources": ["alphaengine"]}},
                active_caps=frozenset({CapabilityId.COMPANY_WIKI}),
            )
            assert res_disabled["ok"] is False
            assert res_disabled["status"] == "capability_disabled"
            assert res_disabled["http_status"] == 403
            assert "alphaengine" in res_disabled["error"]
        finally:
            CURRENT_CALLER_IDENTITY.reset(id_tok)

    # 5. load_plugin_index() does not import src.server.models.bot
    monkeypatch.delitem(sys.modules, "src.server.models.bot", raising=False)
    clear_plugin_index_cache()
    idx_no_bot = load_plugin_index(environ={})
    assert idx_no_bot.get_by_bundle_name("dalton-presets") is not None
    assert "src.server.models.bot" not in sys.modules


def test_round3_wiki_image_source_id_fallback_and_host_runtime_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 invariants:
    - wiki_store falls back to valid_declarations(dalton_only=True) when image_source_id != route_id;
    - _host_runtime.py is loaded by file path and deduplicated across repeated/aliased roots;
    - research_host.__main__.load_shared_and_host_env reuses config_env shared dotenv selection (DALTON_DOTENV_PATH).
    """
    from src.dalton.research_host.__main__ import load_shared_and_host_env
    from src.dalton.research_host.connector_registry import (
        ConnectorRegistry,
        discover_extra_shared_runtime_modules,
        load_extra_shared_runtime,
    )
    from src.dalton.research_host.wiki_store import OpenWikiStore

    # 1. image_source_id != route_id hits valid_declarations(dalton_only=True) fallback in wiki_store.read_image
    _reset_env(monkeypatch)
    extra_root = tmp_path / "extra_plugins"
    extra_root.mkdir()
    custom_dir = _write_bundle(
        extra_root,
        "custom-img-bundle",
        manifest={
            "name": "custom-img-bundle",
            "extensions": {
                "ai.dalton": {
                    "enabled_env": "DALTON_TEST_CUSTOM_IMG_ENABLED",
                    "everflow_default": True,
                    "connector_tier": "research_host",
                    "image_source": True,
                    "image_source_id": "custom-img",
                    "research_connector": {
                        "route_id": "custom-route",
                        "server_name": "dalton_custom_route",
                    },
                }
            },
        },
        mcp_servers={"dalton_custom_route": {"type": "streamable-http", "url": "http://127.0.0.1:8951/mcp/custom-route"}},
    )
    (custom_dir / "connector.py").write_text("# stub connector entrypoint\n", encoding="utf-8")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
    clear_plugin_index_cache()

    wiki_store = OpenWikiStore(tmp_path / "wiki_custom")
    img_id = wiki_store.register_image_asset(
        image_bytes=b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"custom-img-bytes",
        suffix=".png",
        source="custom-img",
        doc_key="custom:1",
        title="Custom Source Image",
        doc_date="2026-10-01",
        metadata={},
        created_at="2026-10-01T00:00:00Z",
    )
    status, resp = wiki_store.read_image(
        img_id,
        active_caps=frozenset(CapabilityId),
        profile=DeploymentProfile.EVERFLOW,
        environ=dict(os.environ),
    )
    assert status == 200
    assert resp["ok"] is True
    assert resp["document"]["source"] == "custom-img"
    assert resp["_sources"][0]["route"] == "custom-img"
    assert resp["_sources"][0]["provider"] == "dalton_research_all:custom-img"

    # 2. _host_runtime.py path-based loading & deduplication across duplicate roots
    runtime_file = extra_root / "_host_runtime.py"
    runtime_file.write_text(
        "LOAD_COUNT = 1\n"
        "REGISTER_CALLS = []\n"
        "EXTRA_HOST_ENV_KEYS = frozenset({'DALTON_TEST_RUNTIME_KEY'})\n"
        "def register(registry, config, *, active_caps=None):\n"
        "    REGISTER_CALLS.append(True)\n",
        encoding="utf-8",
    )
    dup_env = {"DALTON_EXTRA_PLUGINS_DIR": f"{extra_root}{os.pathsep}{extra_root}"}
    mods = discover_extra_shared_runtime_modules(environ=dup_env)
    assert len(mods) == 1
    assert mods[0].__name__.startswith("_dalton_extra_host_runtime_")
    loaded_names = load_extra_shared_runtime(ConnectorRegistry(), config=object(), environ=dup_env)
    assert len(loaded_names) == 1
    assert len(mods[0].REGISTER_CALLS) == 1

    # 3. load_shared_and_host_env reuses config_env selection (DALTON_DOTENV_PATH) for probe + filtering
    repo_env = tmp_path / "shared.env"
    repo_env.write_text(
        f"APP_ENV=dalton\nDALTON_EXTRA_PLUGINS_DIR={extra_root}\n",
        encoding="utf-8",
    )
    host_env = tmp_path / "host.env"
    host_env.write_text(
        "DALTON_TEST_RUNTIME_KEY=secret-ok\nAPP_ENV=core\n",
        encoding="utf-8",
    )
    target: dict[str, str] = {
        "DALTON_DOTENV_PATH": str(repo_env),
        "PYTHON_DOTENV_DISABLED": "0",
    }
    loaded_paths = load_shared_and_host_env(env_file=str(host_env), environ=target)
    assert repo_env.resolve() in loaded_paths
    assert host_env.resolve() in loaded_paths
    assert target["DALTON_TEST_RUNTIME_KEY"] == "secret-ok"
    assert target["APP_ENV"] == "dalton"
