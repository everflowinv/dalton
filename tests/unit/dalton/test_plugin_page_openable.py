"""Bundled plugin MCP entries must match enabled built-in servers."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from harness.config import plugins as bundle_reader
from harness.config.agent import AgentConfig
from harness.config.core import MCPConfig, MCPServerConfig
from src.config import env as config_env
from src.server import runtime
from src.server.services.egress import builtin_parts
from src.server.services.egress.metering import Meter
from src.server.services.egress.platform_accounts import (
    account_kind,
    disable_unreachable_platform_servers,
    shared_key_account,
)
from src.dalton.plugin_page import drop_unopenable_mcp_refs
from src.server.services.plugins.bundled import component_owners, list_bundled


def _write_bundle(root: Path, name: str, server_name: str) -> None:
    bundle = root / name
    bundle.mkdir(parents=True)
    (bundle / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "description": "test bundle",
                "version": "1.0.0",
                "extensions": {
                    "ai.langalpha": {
                        "servers": {
                            server_name: {
                                "description": "relay server",
                                "auth": "test_vendor_account",
                                "relay": True,
                                "tools": ["fetch"],
                            }
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (bundle / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    server_name: {
                        "type": "streamable-http",
                        "url": "https://vendor.example/mcp",
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def _runtime_config(server_name: str) -> AgentConfig:
    cfg = create_autospec(AgentConfig, instance=True)
    cfg.mcp = MCPConfig(
        servers=[
            MCPServerConfig(
                name=server_name,
                source="builtin",
                transport="http",
                url="https://vendor.example/mcp",
                auth="test_vendor_account",
                relay=True,
                tools=["fetch"],
            )
        ]
    )
    return cfg


def _install_test_credential_kind(monkeypatch: pytest.MonkeyPatch, env_key: str) -> None:
    meter = create_autospec(Meter, instance=True)
    meter.vendor = "test_vendor"
    kind = account_kind(
        shared_key_account(
            env_key=env_key,
            configured=lambda: True,
            meter=meter,
            vendor="test_vendor",
            name="Test Vendor",
        )
    )
    monkeypatch.setattr(
        builtin_parts,
        "credential_kinds",
        create_autospec(builtin_parts.credential_kinds, return_value={"test_vendor_account": kind}),
    )
    monkeypatch.setattr(config_env, "EGRESS_RELAY_SECRET", "s" * 32)


@pytest.mark.asyncio
async def test_plugin_components_omit_mcp_server_disabled_when_key_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "plugins"
    root.mkdir()
    _write_bundle(root, "vendor-bundle", "vendor_feed")
    monkeypatch.setattr(bundle_reader, "BUNDLES_DIR", root)
    monkeypatch.delenv("TEST_VENDOR_API_KEY", raising=False)
    _install_test_credential_kind(monkeypatch, "TEST_VENDOR_API_KEY")

    cfg = _runtime_config("vendor_feed")
    disable_unreachable_platform_servers(cfg)
    assert cfg.mcp.servers[0].enabled is False
    monkeypatch.setattr(runtime, "agent_config", cfg)

    (info,) = drop_unopenable_mcp_refs(await list_bundled())
    assert info.name == "vendor-bundle"
    assert [c for c in info.components if c.kind == "mcp"] == []
    assert component_owners().servers == {"vendor_feed": "vendor-bundle"}


@pytest.mark.asyncio
async def test_plugin_components_include_mcp_server_when_key_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "plugins"
    root.mkdir()
    _write_bundle(root, "vendor-bundle", "vendor_feed")
    monkeypatch.setattr(bundle_reader, "BUNDLES_DIR", root)
    monkeypatch.setenv("TEST_VENDOR_API_KEY", "test-key-value")
    _install_test_credential_kind(monkeypatch, "TEST_VENDOR_API_KEY")

    cfg = _runtime_config("vendor_feed")
    disable_unreachable_platform_servers(cfg)
    assert cfg.mcp.servers[0].enabled is True
    monkeypatch.setattr(runtime, "agent_config", cfg)

    (info,) = drop_unopenable_mcp_refs(await list_bundled())
    assert [(c.kind, c.name) for c in info.components if c.kind == "mcp"] == [
        ("mcp", "vendor_feed")
    ]


@pytest.mark.asyncio
async def test_card_stays_listed_when_its_skill_is_withheld_and_server_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bundle whose skill depends on a disabled server keeps its card (and switch)."""
    root = tmp_path / "plugins"
    root.mkdir()
    _write_bundle(root, "vendor-bundle", "vendor_feed")
    (root / "vendor-bundle" / "skills" / "xlsx").mkdir(parents=True)
    (root / "vendor-bundle" / "skills" / "xlsx" / "SKILL.md").write_text("# skill")
    monkeypatch.setattr(bundle_reader, "BUNDLES_DIR", root)
    monkeypatch.delenv("TEST_VENDOR_API_KEY", raising=False)
    _install_test_credential_kind(monkeypatch, "TEST_VENDOR_API_KEY")

    cfg = _runtime_config("vendor_feed")
    disable_unreachable_platform_servers(cfg)
    monkeypatch.setattr(runtime, "agent_config", cfg)

    (info,) = drop_unopenable_mcp_refs(await list_bundled(withheld={"skill": ["xlsx"]}))
    assert info.name == "vendor-bundle"
    assert info.components == []


@pytest.mark.asyncio
async def test_trimming_runs_after_visibility_and_keeps_hidden_cards_hidden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Trimming never adds a card back: it only edits cards already listed."""
    root = tmp_path / "plugins"
    root.mkdir()
    _write_bundle(root, "vendor-bundle", "vendor_feed")
    monkeypatch.setattr(bundle_reader, "BUNDLES_DIR", root)
    monkeypatch.delenv("TEST_VENDOR_API_KEY", raising=False)
    _install_test_credential_kind(monkeypatch, "TEST_VENDOR_API_KEY")
    cfg = _runtime_config("vendor_feed")
    disable_unreachable_platform_servers(cfg)
    monkeypatch.setattr(runtime, "agent_config", cfg)

    listed = await list_bundled()
    assert [c.name for c in listed[0].components if c.kind == "mcp"] == ["vendor_feed"]
    # A visibility filter that hid the card leaves nothing for trimming to restore.
    assert drop_unopenable_mcp_refs([]) == []
