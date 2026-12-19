"""Batch 1 (M8/M9) parity and unit tests for unified ``PluginIndex`` and plugin declarations.

Verifies:
1. Exact item-by-item parity between ``PluginIndex`` declarations and all real legacy tables.
2. Zero behavior change for existing legacy readers in both Core and Everflow profiles.
3. Unit contracts for single-layer switch, extra-plugin ``capability: null`` rejection,
   ownership conflict disablement, and built-in ``lru_cache`` + external ``(path, mtime_ns)``
   cache hit/invalidation.
"""

from __future__ import annotations

from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness.config.plugins import bundles_on_disk
from src.dalton import content_assembly
from src.dalton.capabilities import (
    BRIDGE_ROUTE_CAPABILITY_MAP,
    BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES,
    BUNDLED_PLUGIN_CAPABILITY_MAP,
    CORE_CAPABILITY,
    EXTRA_ONLY_BUNDLED_PLUGINS,
    INTERNAL_RESEARCH_CAPABILITIES,
    MCP_SERVER_CAPABILITY_MAP,
    RESEARCH_CONNECTOR_BUNDLED_PLUGINS,
    RESEARCH_CONNECTOR_MCP_SERVERS,
    RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP,
    CapabilityId,
    enabled_extra_plugin_dalton_specs,
    extra_data_map_specs,
    extra_trusted_provenance_servers,
)
from src.dalton.data_map import builder as data_map_builder
from src.dalton.data_map import health as data_map_health
from src.dalton.mcp_gateway.research_client import discover_mcp_gateway_plugins
from src.dalton.plugin_loader import (
    PluginDeclaration,
    PluginIndex,
    _build_plugin_index_cached,
    _load_builtin_declarations_cached,
    clear_plugin_index_cache,
    evaluate_declaration_switch,
    load_declared_bot_presets,
    load_plugin_index,
)
from src.dalton.profile import DeploymentProfile
from src.dalton.provenance.declared_sources import _ALLOWED_SERVERS
from src.dalton.research_host.wiki_store import _IMAGE_SOURCE_CAPABILITY

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILTIN_PLUGINS_DIR = REPO_ROOT / "plugins"
EXTRA_PLUGINS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
SOURCES_YAML_PATH = REPO_ROOT / "src" / "dalton" / "data_map" / "sources.yaml"
RESEARCH_IMAGES_SCRIPT = (
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts" / "research_images.py"
)

_SKIP_NO_EXTRA = pytest.mark.skipif(
    not EXTRA_PLUGINS_DIR.is_dir(),
    reason="commercial extra_plugins not present",
)


def _reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if (
            key.startswith("DALTON_CAP_")
            or key.startswith("DALTON_PLUGIN_")
            or key in (
                "APP_ENV",
                "DALTON_PROFILE",
                "DALTON_HOST_PLATFORM",
                "DALTON_EXTRA_PLUGINS_DIR",
                "DALTON_RESEARCH_HOST_URL",
                "DALTON_RESEARCH_HOST_BASE_URL",
                "DALTON_DISCORD_HISTORY_MCP_URL",
            )
        ):
            monkeypatch.delenv(key, raising=False)


def _cap_req_from_decl(decl: PluginDeclaration) -> Any:
    """Convert a declaration's ``capability`` field to the legacy CapabilityRequirement shape."""
    if decl.plugin_name == "dalton-research-all":
        return INTERNAL_RESEARCH_CAPABILITIES
    if decl.capabilities is None:
        return CORE_CAPABILITY
    caps = tuple(CapabilityId(c) for c in decl.capabilities)
    return caps[0] if len(caps) == 1 else caps


def _load_full_index() -> PluginIndex:
    clear_plugin_index_cache()
    return load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": "scripts/dalton/research_runtime/extra_plugins"},
        builtin_roots=(BUILTIN_PLUGINS_DIR,),
        pre_claimed_servers=frozenset(),
    )


def _load_sources_yaml() -> dict[str, Any]:
    return yaml.safe_load(SOURCES_YAML_PATH.read_text(encoding="utf-8"))


def _load_research_images_sources() -> tuple[str, ...]:
    spec = importlib.util.spec_from_file_location("_test_research_images", RESEARCH_IMAGES_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return tuple(mod.SOURCES)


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
# 1. Parity against real legacy tables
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
    # dalton_discord_history must NOT declare research_connector; unprobed_reason sits on data_map.probe.
    discord_decl = idx.get_by_bundle_name("dalton-discord-history")
    assert discord_decl is not None
    assert discord_decl.research_connector is None
    assert discord_decl.connector_tier == "direct"
    assert discord_decl.required_any_tools == ("research",)
    assert len(discord_decl.data_map) == 1
    assert discord_decl.data_map[0].id == "discord-history"
    assert discord_decl.data_map[0].probe is not None
    assert discord_decl.data_map[0].probe.unprobed_reason == "Discord 历史不探测"

    # dalton-presets exposes validated bot_presets matching load_declared_bot_presets()
    presets_decl = idx.get_by_bundle_name("dalton-presets")
    assert presets_decl is not None
    assert [p["id"] for p in presets_decl.bot_presets] == ["research-director"]
    assert [dict(p) for p in presets_decl.bot_presets] == load_declared_bot_presets()


@_SKIP_NO_EXTRA
def test_parity_with_capabilities_legacy_tables() -> None:
    idx = _load_full_index()
    assert [d.plugin_name for d in idx.declarations if not d.is_valid] == []

    # 1. EXTRA_ONLY_BUNDLED_PLUGINS (11 commercial research_host packages declaring capability)
    derived_extra_only = frozenset(
        d.plugin_name
        for d in idx.valid_declarations(extra_only=True, dalton_only=True)
        if d.connector_tier == "research_host" and d.capability_declared
    )
    assert derived_extra_only == EXTRA_ONLY_BUNDLED_PLUGINS
    assert len(derived_extra_only) == 11

    # 2. MCP_SERVER_CAPABILITY_MAP (Dalton 16 servers)
    legacy_dalton_mcp = {
        srv: req for srv, req in MCP_SERVER_CAPABILITY_MAP.items() if srv.startswith("dalton_")
    }
    derived_dalton_mcp = {
        srv: _cap_req_from_decl(decl)
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.capability_declared
        for srv in decl.mcp_servers
    }
    assert len(legacy_dalton_mcp) == 16
    assert derived_dalton_mcp == legacy_dalton_mcp

    # 3. BUNDLED_PLUGIN_CAPABILITY_MAP (Dalton 18 bundles: 7 built-in + 11 extra)
    legacy_dalton_bundles = {
        name: req for name, req in BUNDLED_PLUGIN_CAPABILITY_MAP.items() if name.startswith("dalton")
    }
    derived_dalton_bundles = {
        decl.plugin_name: _cap_req_from_decl(decl)
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.capability_declared and decl.connector_tier != "mcp_gateway"
    }
    assert len(legacy_dalton_bundles) == 18
    assert derived_dalton_bundles == legacy_dalton_bundles

    # 4. RESEARCH_CONNECTOR_MCP_SERVERS (14) & RESEARCH_CONNECTOR_BUNDLED_PLUGINS (14)
    derived_rc_servers = frozenset(
        srv
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.connector_tier == "research_host" and decl.capability_declared
        for srv in decl.mcp_servers
    )
    derived_rc_bundles = frozenset(
        decl.plugin_name
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.connector_tier == "research_host" and decl.capability_declared
    )
    assert len(derived_rc_servers) == 14
    assert derived_rc_servers == RESEARCH_CONNECTOR_MCP_SERVERS
    assert derived_rc_bundles == RESEARCH_CONNECTOR_BUNDLED_PLUGINS

    # 5. BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES (13)
    derived_host_routes = frozenset(
        decl.research_connector.route_id
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.capability_declared and decl.research_connector is not None
    )
    assert len(derived_host_routes) == 13
    assert derived_host_routes == BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES

    # 6. BRIDGE_ROUTE_CAPABILITY_MAP (22) + RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP (bbg)
    derived_bridge_routes: dict[str, Any] = {}
    derived_host_only_routes: dict[str, Any] = {}
    all_caps: list[CapabilityId] = []

    for decl, dm in idx.all_data_map_entries():
        if not decl.capability_declared:
            continue
        req = _cap_req_from_decl(decl)
        if decl.research_connector is not None and decl.research_connector.source_requires_host:
            derived_host_only_routes[dm.id] = req
        else:
            derived_bridge_routes[dm.id] = req
        if dm.include_in_all and isinstance(req, CapabilityId) and req not in all_caps:
            all_caps.append(req)

    # Aliases (e.g. sales-mail -> OR of sibling declarations)
    for alias, owners in idx.by_route_alias.items():
        caps = tuple(
            CapabilityId(c)
            for owner in owners
            if owner.capability_declared and owner.capabilities
            for c in owner.capabilities
        )
        if caps:
            derived_bridge_routes[alias] = caps[0] if len(caps) == 1 else caps

    # Synthesized `all` route capability set matches INTERNAL_RESEARCH_CAPABILITIES
    assert frozenset(all_caps) == frozenset(INTERNAL_RESEARCH_CAPABILITIES)
    derived_bridge_routes["all"] = INTERNAL_RESEARCH_CAPABILITIES

    assert len(derived_bridge_routes) == len(BRIDGE_ROUTE_CAPABILITY_MAP) == 22
    for route_id, expected_req in BRIDGE_ROUTE_CAPABILITY_MAP.items():
        actual_req = derived_bridge_routes[route_id]
        if isinstance(expected_req, tuple) and isinstance(actual_req, tuple):
            assert frozenset(actual_req) == frozenset(expected_req), route_id
        else:
            assert actual_req == expected_req, route_id

    assert derived_host_only_routes == dict(RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP)


@_SKIP_NO_EXTRA
def test_parity_with_provenance_images_and_content_assembly_tables() -> None:
    idx = _load_full_index()

    # 7. declared_sources._ALLOWED_SERVERS - {"researchdata"} (16 servers)
    derived_trusted_core_and_commercial = frozenset(
        srv
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.capability_declared
        for srv in decl.trusted_provenance_servers
    )
    assert len(derived_trusted_core_and_commercial) == 16
    assert derived_trusted_core_and_commercial == (_ALLOWED_SERVERS - {"researchdata"})

    # 8. research_images.SOURCES (4) & wiki_store._IMAGE_SOURCE_CAPABILITY (4)
    derived_image_caps = {
        decl.effective_image_source_id: _cap_req_from_decl(decl)
        for decl in idx.valid_declarations(dalton_only=True)
        if decl.capability_declared and decl.effective_image_source_id
    }
    assert set(derived_image_caps.keys()) == set(_load_research_images_sources())
    assert derived_image_caps == _IMAGE_SOURCE_CAPABILITY

    # 9. content_assembly tables (line 918 all_internal_routes + lines 945-975)
    derived_internal_library_servers = {
        decl.research_connector.server_name: _cap_req_from_decl(decl)
        for decl in idx.valid_declarations(dalton_only=True)
        if (
            decl.capability_declared
            and decl.research_connector is not None
            and decl.research_connector.role == "internal_library"
        )
    }
    assert derived_internal_library_servers == content_assembly._DEDICATED_RESEARCH_SERVER_CAPS

    # all_internal_routes = include_in_all routes other than sell-side alphaengine
    derived_internal_routes = frozenset(
        dm.id
        for decl, dm in idx.all_data_map_entries()
        if decl.capability_declared and dm.include_in_all and dm.id != "alphaengine"
    )
    assert derived_internal_routes == frozenset(
        ("company-wiki", "guidepoint", "funda-ai", "sales-notes", "tmtb")
    )

    derived_required_tools = idx.required_any_tools_map()
    assert derived_required_tools == content_assembly._SERVER_REQUIRED_ANY_TOOLS

    for srv, expected_cap in content_assembly._BATCH4_COMMERCIAL_SERVER_CAPS.items():
        decl = idx.get_by_mcp_server(srv)
        assert decl is not None
        assert _cap_req_from_decl(decl) == expected_cap


@_SKIP_NO_EXTRA
def test_parity_with_sources_yaml_builder_and_health_probes() -> None:
    idx = _load_full_index()
    sources_doc = _load_sources_yaml()
    yaml_catalog = sources_doc["catalog_routes"]

    # 20 plugin routes in sources.yaml (excluding synthetic `all`)
    yaml_plugin_route_ids = [rid for rid in yaml_catalog.keys() if rid != "all"]
    assert len(yaml_plugin_route_ids) == 20

    # Declared entries matching sources.yaml routes preserve exact order and every field.
    declared_yaml_entries = [
        (decl, dm)
        for decl, dm in idx.all_data_map_entries()
        if decl.capability_declared and dm.id in yaml_catalog
    ]
    assert [dm.id for _decl, dm in declared_yaml_entries] == yaml_plugin_route_ids

    for decl, dm in declared_yaml_entries:
        entry = yaml_catalog[dm.id]
        assert dm.category == entry["category"], dm.id
        assert dm.title == entry["title"], dm.id
        assert dm.rules == entry["rules"], dm.id
        assert dm.description == entry["description"], dm.id
        assert dm.core_section2 is bool(entry.get("core_section2", True)), dm.id
        expected_in_all = dm.id in (
            "alphaengine",
            "guidepoint",
            "company-wiki",
            "sales-notes",
            "tmtb",
            "funda-ai",
        )
        assert dm.include_in_all is expected_in_all, dm.id

    # builder._ROUTE_ID_TO_SOURCE_ID matches research_connector.route_id for all subroutes
    for subroute_id, expected_source_id in data_map_builder._ROUTE_ID_TO_SOURCE_ID.items():
        pair = idx.get_data_map_entry(subroute_id)
        assert pair is not None, subroute_id
        decl, _dm = pair
        assert decl.research_connector is not None
        assert decl.research_connector.route_id == expected_source_id, subroute_id

    # health.py probe parity: (target, connector_id, operation, arguments, window_days, unprobed_reason)
    today = data_map_health._probe_today()
    expected_unprobed = {
        "last30days": "成本高跳过探测",
        "gcal": "私有日历不探测",
        "discord-history": "Discord 历史不探测",
    }

    for rid in [*yaml_plugin_route_ids, "discord-history"]:
        pair = idx.get_data_map_entry(rid)
        assert pair is not None, rid
        decl, dm = pair
        assert dm.probe is not None, rid
        probe = dm.probe

        # Unprobed reason parity
        assert probe.unprobed_reason == expected_unprobed.get(rid), rid

        # Target parity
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

            if rid in data_map_health.WINDOWED_PROBE_ROUTE_IDS:
                assert probe.window_days is not None and probe.window_days > 0, rid
        elif expected_target == "dalton_macro":
            reconstructed_args = dict(probe.args)
            if probe.window_days is not None:
                reconstructed_args["start"] = (today - timedelta(days=probe.window_days)).isoformat()
                reconstructed_args["end"] = today.isoformat()
            if rid == "fred":
                assert probe.operation == "get_fred_series"
                assert reconstructed_args == {
                    "series": legacy_bridge_args["series"],
                    "start": legacy_bridge_args["start"],
                    "end": legacy_bridge_args["end"],
                    "limit": legacy_bridge_args["limit"],
                }
            else:
                assert probe.operation == "get_treasury_data"
                assert reconstructed_args == {
                    "dataset": legacy_bridge_args["dataset"],
                    "start": legacy_bridge_args["start"],
                    "end": legacy_bridge_args["end"],
                    "limit": legacy_bridge_args["limit"],
                }
        elif expected_target == "dalton_sec":
            assert probe.operation == legacy_bridge_args["operation"]
            assert dict(probe.args) == {
                "ticker": legacy_bridge_args["ticker"],
                "limit": legacy_bridge_args["limit"],
            }

    # dalton-mcp-gateway top-level capability matches mcp_gateway.required_capabilities
    gw_decl = idx.get_by_bundle_name("dalton-mcp-gateway")
    assert gw_decl is not None
    assert gw_decl.is_valid
    assert gw_decl.connector_tier == "mcp_gateway"
    assert gw_decl.capability_declared is True
    assert gw_decl.capabilities == (
        "alphaengine",
        "estimates",
        "cn_hk",
        "sales_notes",
        "tmtb",
        "funda_ai",
    )
    assert gw_decl.enabled_env is None  # single-layer switch ignores enabled_env

    # dalton-wechat-mp remains untouched and parses intact with default order=1000
    wx_decl = idx.get_by_bundle_name("dalton-wechat-mp")
    assert wx_decl is not None
    assert wx_decl.is_valid
    assert wx_decl.capability_declared is False
    assert wx_decl.enabled_env == "DALTON_PLUGIN_WECHAT_MP_ENABLED"
    assert wx_decl.everflow_default is True
    assert len(wx_decl.data_map) == 1
    assert wx_decl.data_map[0].id == "wechat-mp"
    assert wx_decl.data_map[0].include_in_all is True
    assert wx_decl.data_map[0].order == 1000
    assert wx_decl.data_map[0].probe is not None
    assert wx_decl.data_map[0].probe.operation == "list"
    assert dict(wx_decl.data_map[0].probe.args) == {"limit": 1}


# ---------------------------------------------------------------------------
# 2. Legacy readers unchanged in Core and Everflow
# ---------------------------------------------------------------------------


@_SKIP_NO_EXTRA
def test_legacy_readers_unchanged_in_core_and_everflow(monkeypatch: pytest.MonkeyPatch) -> None:
    # --- Core profile ---
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    assert enabled_extra_plugin_dalton_specs() == ()
    assert extra_data_map_specs() == ()
    assert extra_trusted_provenance_servers() == frozenset()

    gw_plugins_core = discover_mcp_gateway_plugins()
    assert len(gw_plugins_core) == 1
    assert gw_plugins_core[0].plugin_name == "dalton-mcp-gateway"
    assert gw_plugins_core[0].enabled_env == "DALTON_PLUGIN_MCP_GATEWAY_ENABLED"
    assert gw_plugins_core[0].required_capabilities == (
        "alphaengine",
        "estimates",
        "cn_hk",
        "sales_notes",
        "tmtb",
        "funda_ai",
    )

    core_bundle_names = {b.package or b.name for b in bundles_on_disk()}
    assert EXTRA_ONLY_BUNDLED_PLUGINS.isdisjoint(core_bundle_names)
    assert "dalton-company-wiki" in core_bundle_names
    assert "dalton-sec" in core_bundle_names
    assert "dalton-wechat-mp" not in core_bundle_names

    core_md = data_map_builder.render_static_data_map_markdown()
    assert "`company-wiki`" in core_md
    assert "`alphaengine`" not in core_md
    assert "`wechat-mp`" not in core_md
    assert "`sec`" not in core_md
    assert "`fred`" not in core_md
    assert "`treasury`" not in core_md

    # --- Everflow profile with research-host + extra_plugins ---
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))

    # None of the 11 commercial research connectors should be returned by old enabled_extra_plugin_dalton_specs
    # (they have no connector.py yet and their routes are still in BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES).
    ef_enabled_names = {s.plugin_name for s in enabled_extra_plugin_dalton_specs()}
    assert EXTRA_ONLY_BUNDLED_PLUGINS.isdisjoint(ef_enabled_names)
    assert ef_enabled_names == {"dalton-mcp-gateway", "dalton-wechat-mp"}

    ef_extra_dm_ids = {s.data_map.id for s in extra_data_map_specs() if s.data_map is not None}
    assert ef_extra_dm_ids == {"wechat-mp"}
    assert extra_trusted_provenance_servers() == frozenset({"dalton_wechat_mp"})

    gw_plugins_ef = discover_mcp_gateway_plugins()
    assert len(gw_plugins_ef) == 1
    assert gw_plugins_ef[0].plugin_name == "dalton-mcp-gateway"

    ef_bundle_names = {b.package or b.name for b in bundles_on_disk()}
    assert EXTRA_ONLY_BUNDLED_PLUGINS.issubset(ef_bundle_names)
    assert "dalton-wechat-mp" in ef_bundle_names

    ef_md = data_map_builder.render_static_data_map_markdown()
    assert "`alphaengine`" in ef_md
    assert "`company-wiki`" in ef_md
    assert "`wechat-mp`" in ef_md
    assert "`sec`" in ef_md


# ---------------------------------------------------------------------------
# 3. Unit tests: single-layer switch, capability: null rejection, conflicts, caching
# ---------------------------------------------------------------------------


def test_single_layer_switch_and_extra_null_capability_rejected(tmp_path: Path) -> None:
    builtin_root = tmp_path / "builtin"
    extra_root = tmp_path / "extra"
    builtin_root.mkdir()
    extra_root.mkdir()

    # Built-in with capability: null is valid
    _write_bundle(
        builtin_root,
        "core_pack",
        manifest={
            "name": "core-pack",
            "extensions": {"ai.dalton": {"capability": None, "connector_tier": "direct"}},
        },
    )

    # Extra with capability + enabled_env + everflow_default=false -> single-layer ignores enabled_env & everflow_default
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

    # Extra with OR capability list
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

    # Extra without capability key uses enabled_env + everflow_default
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

    # Extra with capability: null -> REJECTED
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

    # Extra with unknown capability -> REJECTED
    _write_bundle(
        extra_root,
        "bad-unknown-cap",
        manifest={
            "name": "bad-unknown-cap",
            "extensions": {"ai.dalton": {"capability": "nonexistent_cap"}},
        },
    )

    # Extra with empty capability list -> REJECTED
    _write_bundle(
        extra_root,
        "bad-empty-caps",
        manifest={
            "name": "bad-empty-caps",
            "extensions": {"ai.dalton": {"capability": []}},
        },
    )

    # Extra without capability and without enabled_env -> still valid, evaluated via everflow_default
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

    # Third-party extra with only upstream ai.langalpha (no ai.dalton) -> remains valid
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

    # Extra with malformed JSON -> REJECTED
    _write_bundle(extra_root, "bad-json", manifest="{not valid json")

    clear_plugin_index_cache()
    idx = load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": str(extra_root)},
        builtin_roots=(builtin_root,),
        pre_claimed_servers=frozenset(),
    )

    core_decl = idx.get_by_bundle_name("core-pack")
    assert core_decl is not None and core_decl.is_valid
    assert core_decl.capability_declared and core_decl.capabilities is None
    assert evaluate_declaration_switch(core_decl, active_capabilities=frozenset()) is True

    sl_decl = idx.get_by_bundle_name("single-layer")
    assert sl_decl is not None and sl_decl.is_valid
    assert sl_decl.enabled_env is None
    # enabled_env=false does NOT disable when capability is active
    assert (
        evaluate_declaration_switch(
            sl_decl,
            active_capabilities=frozenset({CapabilityId.ALPHAENGINE}),
            environ={"DALTON_SHOULD_BE_IGNORED": "false"},
        )
        is True
    )
    # enabled_env=true does NOT enable when capability is inactive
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

    # Extra without capability/enabled_env stays valid and follows everflow_default
    ef_only = idx.get_by_bundle_name("everflow-default-only")
    assert ef_only is not None and ef_only.is_valid
    assert ef_only.enabled_env is None and ef_only.everflow_default is True
    assert evaluate_declaration_switch(ef_only, profile=DeploymentProfile.CORE, environ={}) is False
    assert evaluate_declaration_switch(ef_only, profile=DeploymentProfile.EVERFLOW, environ={}) is True

    # Third-party extra with only upstream ai.langalpha stays valid in PluginIndex
    third_party = idx.get_by_bundle_name("third-party-upstream")
    assert third_party is not None and third_party.is_valid
    assert third_party.has_dalton_extension is False
    assert idx.get_by_mcp_server("third_party_srv") is third_party
    # Valid in the index, but an extra with no Dalton switch stays off in both shapes (design §2.2).
    assert evaluate_declaration_switch(third_party, profile=DeploymentProfile.CORE, environ={}) is False
    assert evaluate_declaration_switch(third_party, profile=DeploymentProfile.EVERFLOW, environ={}) is False

    # All invalid extra bundles are present in by_dir with invalid_reason, excluded from winners
    for bad_name in ("bad-null", "bad-unknown-cap", "bad-empty-caps", "bad-json"):
        decl = idx.get_by_path(extra_root / bad_name)
        assert decl is not None, bad_name
        assert decl.is_valid is False, bad_name
        assert decl.invalid_reason is not None, bad_name
        assert evaluate_declaration_switch(decl, active_capabilities=frozenset(CapabilityId)) is False
        assert idx.get_by_bundle_name(bad_name) is None

    assert "bad_null_srv" not in idx.by_mcp_server
    assert "bad_null_srv" not in idx.trusted_provenance_servers()


def test_conflict_disablement_for_names_servers_routes_and_aliases(tmp_path: Path) -> None:
    builtin_root = tmp_path / "builtin"
    extra_root = tmp_path / "extra"
    builtin_root.mkdir()
    extra_root.mkdir()

    # Built-in winner claiming bundle name "base-wiki", server "base_wiki_srv", route "base-wiki"
    _write_bundle(
        builtin_root,
        "base_wiki",
        manifest={
            "name": "base-wiki",
            "extensions": {
                "ai.dalton": {
                    "capability": "company_wiki",
                    "connector_tier": "research_host",
                    "trusted_provenance_servers": ["base_wiki_srv"],
                    "research_connector": {"route_id": "base-wiki"},
                    "data_map": {
                        "id": "base-wiki",
                        "category": "research",
                        "title": "Base Wiki",
                        "rules": "r",
                        "description": "d",
                    },
                }
            },
        },
        mcp_servers={"base_wiki_srv": {"type": "stdio", "command": "echo"}},
    )

    # 1. Extra colliding on manifest name with built-in
    _write_bundle(
        extra_root,
        "01-name-clash",
        manifest={
            "name": "base-wiki",
            "extensions": {"ai.dalton": {"capability": "alphaengine"}},
        },
        mcp_servers={"unique_srv_1": {"type": "stdio", "command": "echo"}},
    )

    # 2. Extra colliding on MCP server with built-in
    _write_bundle(
        extra_root,
        "02-server-clash-builtin",
        manifest={
            "name": "srv-clash-builtin",
            "extensions": {"ai.dalton": {"capability": "alphaengine"}},
        },
        mcp_servers={"base_wiki_srv": {"type": "stdio", "command": "echo"}},
    )

    # 3. Extra colliding on MCP server with pre-claimed agent_config server
    _write_bundle(
        extra_root,
        "03-server-clash-yaml",
        manifest={
            "name": "srv-clash-yaml",
            "extensions": {"ai.dalton": {"capability": "alphaengine"}},
        },
        mcp_servers={"user_yaml_srv": {"type": "stdio", "command": "echo"}},
    )

    # 4. Extra whose research_connector.server_name is not in its own mcp.json
    _write_bundle(
        extra_root,
        "04-server-not-owned",
        manifest={
            "name": "srv-not-owned",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "research_connector": {
                        "route_id": "unowned-route",
                        "server_name": "other_srv",
                    },
                }
            },
        },
        mcp_servers={"own_srv": {"type": "stdio", "command": "echo"}},
    )

    # 5. Extra colliding on reserved core route ("federated")
    _write_bundle(
        extra_root,
        "05-route-clash-reserved",
        manifest={
            "name": "route-clash-reserved",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "research_connector": {"route_id": "federated"},
                }
            },
        },
        mcp_servers={"srv_05": {"type": "stdio", "command": "echo"}},
    )

    # 6. Extra colliding on built-in route ("base-wiki")
    _write_bundle(
        extra_root,
        "06-route-clash-builtin",
        manifest={
            "name": "route-clash-builtin",
            "extensions": {
                "ai.dalton": {
                    "capability": "alphaengine",
                    "research_connector": {"route_id": "base-wiki"},
                }
            },
        },
        mcp_servers={"srv_06": {"type": "stdio", "command": "echo"}},
    )

    # 7 & 8. Two sibling extras legally sharing route_aliases=["shared-feed"]
    _write_bundle(
        extra_root,
        "07-sibling-a",
        manifest={
            "name": "sibling-a",
            "extensions": {
                "ai.dalton": {
                    "capability": "sales_notes",
                    "connector_tier": "research_host",
                    "research_connector": {
                        "route_id": "sib-a",
                        "route_aliases": ["shared-feed"],
                    },
                }
            },
        },
        mcp_servers={"srv_sib_a": {"type": "stdio", "command": "echo"}},
    )
    _write_bundle(
        extra_root,
        "08-sibling-b",
        manifest={
            "name": "sibling-b",
            "extensions": {
                "ai.dalton": {
                    "capability": "tmtb",
                    "connector_tier": "research_host",
                    "research_connector": {
                        "route_id": "sib-b",
                        "route_aliases": ["shared-feed"],
                    },
                }
            },
        },
        mcp_servers={"srv_sib_b": {"type": "stdio", "command": "echo"}},
    )

    # 9. Extra whose route_aliases collides with a primary route_id ("sib-a") -> REJECTED
    _write_bundle(
        extra_root,
        "09-alias-clash-primary",
        manifest={
            "name": "alias-clash-primary",
            "extensions": {
                "ai.dalton": {
                    "capability": "funda_ai",
                    "research_connector": {
                        "route_id": "sib-c",
                        "route_aliases": ["sib-a"],
                    },
                }
            },
        },
        mcp_servers={"srv_09": {"type": "stdio", "command": "echo"}},
    )

    clear_plugin_index_cache()
    idx = load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": str(extra_root)},
        builtin_roots=(builtin_root,),
        pre_claimed_servers=frozenset({"user_yaml_srv"}),
    )

    # Built-in stays winner
    assert idx.get_by_bundle_name("base-wiki") is idx.get_by_path(builtin_root / "base_wiki")
    assert idx.get_by_mcp_server("base_wiki_srv") is idx.get_by_path(builtin_root / "base_wiki")
    assert idx.get_by_route_id("base-wiki") is idx.get_by_path(builtin_root / "base_wiki")

    for conflicted_dir in (
        "01-name-clash",
        "02-server-clash-builtin",
        "03-server-clash-yaml",
        "04-server-not-owned",
        "05-route-clash-reserved",
        "06-route-clash-builtin",
        "09-alias-clash-primary",
    ):
        decl = idx.get_by_path(extra_root / conflicted_dir)
        assert decl is not None, conflicted_dir
        assert decl.is_valid is False, conflicted_dir
        assert decl.conflict_reason is not None, conflicted_dir
        assert evaluate_declaration_switch(decl, active_capabilities=frozenset(CapabilityId)) is False

    # Conflicted extra's unique server must not leak into by_mcp_server
    assert "unique_srv_1" not in idx.by_mcp_server
    assert "user_yaml_srv" not in idx.by_mcp_server

    # Sibling shared route_aliases both succeed and auto-derive server_name from mcp.json
    sib_a = idx.get_by_bundle_name("sibling-a")
    sib_b = idx.get_by_bundle_name("sibling-b")
    assert sib_a is not None and sib_a.is_valid
    assert sib_b is not None and sib_b.is_valid
    assert sib_a.research_connector is not None and sib_a.research_connector.server_name == "srv_sib_a"
    assert sib_b.research_connector is not None and sib_b.research_connector.server_name == "srv_sib_b"
    assert idx.get_by_route_alias("shared-feed") == (sib_a, sib_b)


def test_single_server_ownership_governs_trusted_provenance_and_contract_rules(tmp_path: Path) -> None:
    builtin_root = tmp_path / "builtin"
    extra_root = tmp_path / "extra"
    builtin_root.mkdir()
    extra_root.mkdir()

    # Two built-ins declaring the same MCP server: aaa_owner wins ownership (not trusted),
    # zzz_loser declares it in trusted_provenance_servers -> must NOT enter trusted_provenance_servers().
    _write_bundle(
        builtin_root,
        "aaa_owner",
        manifest={
            "name": "aaa-owner",
            "extensions": {
                "ai.dalton": {
                    "capability": None,
                    "trusted_provenance_servers": ["aaa_only_srv"],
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
                    "trusted_provenance_servers": ["dup_builtin_srv", "yaml_claimed_srv"],
                }
            },
        },
        mcp_servers={
            "dup_builtin_srv": {"type": "stdio", "command": "echo"},
            "yaml_claimed_srv": {"type": "stdio", "command": "echo"},
        },
    )

    # Extra verifying:
    # - required_any_tools takes research_connector over top-level (no merge)
    # - effective_image_source_id prefers explicit image_source_id over route_id
    # - mcp_gateway ignores legacy `sources` alias and list-shaped readable_library_prefixes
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
    # Second extra declaring same MCP server as 01-contract-extra -> conflict, no ownership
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

    clear_plugin_index_cache()
    idx = load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": str(extra_root)},
        builtin_roots=(builtin_root,),
        pre_claimed_servers=frozenset({"yaml_claimed_srv"}),
    )

    # Server ownership is computed once: by_mcp_server and trusted_provenance_servers agree
    assert idx.get_by_mcp_server("dup_builtin_srv") is idx.get_by_bundle_name("aaa_owner")
    # A YAML-defined name fences extra plugins only; a built-in keeps it (old behaviour).
    assert idx.get_by_mcp_server("yaml_claimed_srv") is idx.get_by_bundle_name("zzz_loser")
    assert idx.get_by_mcp_server("dup_extra_srv") is idx.get_by_bundle_name("contract_extra")
    assert idx.get_by_mcp_server("loser_only_srv") is None
    assert idx.trusted_provenance_servers() == frozenset({"aaa_only_srv", "dup_extra_srv", "yaml_claimed_srv"})

    # Single required_any_tools rule, explicit image_source_id precedence, no legacy gateway aliases
    contract_decl = idx.get_by_bundle_name("contract-extra")
    assert contract_decl is not None
    assert contract_decl.required_any_tools == ("rc_tool",)
    assert idx.required_any_tools_map() == {"dup_extra_srv": frozenset({"rc_tool"})}
    assert contract_decl.effective_image_source_id == "custom-img-id"
    assert contract_decl.mcp_gateway is not None
    assert contract_decl.mcp_gateway.extra_sources == ()
    assert contract_decl.mcp_gateway.readable_library_prefixes == ()


def test_cache_hit_and_invalidation_on_mtime_change(tmp_path: Path) -> None:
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

    clear_plugin_index_cache()
    env = {"DALTON_EXTRA_PLUGINS_DIR": str(extra_root)}

    idx1 = load_plugin_index(environ=env, builtin_roots=(builtin_root,), pre_claimed_servers=frozenset())
    assert _build_plugin_index_cached.cache_info().misses == 1
    assert _build_plugin_index_cached.cache_info().hits == 0
    assert _load_builtin_declarations_cached.cache_info().misses == 1

    # Second call with unchanged files -> exact same cached PluginIndex instance
    idx2 = load_plugin_index(environ=env, builtin_roots=(builtin_root,), pre_claimed_servers=frozenset())
    assert idx2 is idx1
    assert _build_plugin_index_cached.cache_info().hits == 1
    assert _build_plugin_index_cached.cache_info().misses == 1
    assert _load_builtin_declarations_cached.cache_info().misses == 1

    # Modify external plugin.json with strictly newer mtime_ns -> index cache misses, builtin cache HITS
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

    idx3 = load_plugin_index(environ=env, builtin_roots=(builtin_root,), pre_claimed_servers=frozenset())
    assert idx3 is not idx1
    dyn3 = idx3.get_by_bundle_name("dyn-plugin")
    assert dyn3 is not None and dyn3.capabilities == ("estimates",)
    assert _build_plugin_index_cached.cache_info().misses == 2
    assert _load_builtin_declarations_cached.cache_info().misses == 1  # built-in root was NOT re-parsed
    assert _load_builtin_declarations_cached.cache_info().hits == 1

    # Modify external mcp.json with strictly newer mtime_ns -> index cache misses and picks up new server
    mj_path = extra_dir / "mcp.json"
    old_mj_ns = mj_path.stat().st_mtime_ns
    mj_path.write_text(
        json.dumps({"mcpServers": {"dyn_srv_v2": {"type": "stdio", "command": "echo"}}}),
        encoding="utf-8",
    )
    os.utime(mj_path, ns=(old_mj_ns + 1_000_000, old_mj_ns + 1_000_000))

    idx4 = load_plugin_index(environ=env, builtin_roots=(builtin_root,), pre_claimed_servers=frozenset())
    assert idx4 is not idx3
    assert idx4.get_by_mcp_server("dyn_srv") is None
    assert idx4.get_by_mcp_server("dyn_srv_v2") is not None
    assert _build_plugin_index_cached.cache_info().misses == 3
    assert _load_builtin_declarations_cached.cache_info().misses == 1
    assert _load_builtin_declarations_cached.cache_info().hits == 2
