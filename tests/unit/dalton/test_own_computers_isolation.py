"""Tests for Step 2 of own-computer isolation: team credentials and internal URLs."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import create_autospec

import httpx
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from harness.config.core import (
    CoreConfig,
    FilesystemConfig,
    LoggingConfig,
    MAX_RELAY_TIMEOUT_S,
    MCPConfig,
    MCPServerConfig,
    SandboxConfig,
    SecurityConfig,
)
from harness.core.paths import WorkspaceLayout
from harness.core.sandbox import assets as sandbox_assets
from harness.core.sandbox import execution as sandbox_exec
from harness.core.sandbox.jobs.runner import JobContext, JobRef
from harness.core.sandbox.sandbox import Sandbox
from src.config import env as app_env
from src.dalton import (
    chat_upload_storage,
    own_computers,
    research_source_access as rsa,
    sandbox_caller_identity,
    settings as dalton_settings,
    sharing,
    transcription_storage,
)
from src.dalton.discord_history_headers import _DISCORD_HISTORY_OWNER_MARKER
from src.dalton.services import chat_uploads, transcriptions
from src.dalton.services.chat_uploads import build_sandbox_object_relay_request
from src.server import runtime as server_runtime
from src.server.app import egress_relay as egress_relay_app
from src.server.builtin import mcp as builtin_mcp
from src.server.database import mcp_oauth as mcp_oauth_db
from src.server.database import mcp_servers as mcp_servers_db
from src.server.database import shared_workspaces as shared_ws_db
from src.server.services import mcp_config as mcp_config_svc
from src.server.services import mcp_sources as mcp_sources_svc
from src.server.services import org_connectors as org_connectors_svc
from src.server.services.egress import builtin_parts, credentials, relay as relay_svc
from src.server.services.egress.errors import RelayError, RelayRejection
from src.server.services.egress.reachability import effective_relay_base_url
from src.server.services.egress.relay_jwt import mint_relay_jwt
from src.server.services.persistence import blobs as persistence_blobs
from src.server.services.persistence import restore as persistence_restore
from src.server.services.persistence.transfer import ScanEntry
from src.utils import egress_guard
from src.utils import storage as storage_mod
from src.utils.cache import redis_cache
from src.utils.egress_guard import PinnedTarget
from tests.conftest import create_test_app


_RH_TOKEN = "rh-team-secret-token-xyz"
_DISCORD_TOKEN = "discord-team-secret-token-abc"
_RH_URL = "http://research-host.internal:8951"
_DISCORD_URL = "http://discord-gw.internal:8099/mcp"
_PERSONAL_HEADER = "personal-user-key-999"


def _sample_servers() -> list[MCPServerConfig]:
    return [
        MCPServerConfig(
            name="dalton_research_all",
            transport="http",
            url=f"{_RH_URL}/mcp/federated",
            headers={"Authorization": f"Bearer {_RH_TOKEN}"},
            enabled=True,
        ),
        MCPServerConfig(
            name="dalton_company_wiki",
            transport="http",
            url=f"{_RH_URL}/mcp/company-wiki",
            headers={"Authorization": f"Bearer {_RH_TOKEN}"},
            enabled=True,
        ),
        MCPServerConfig(
            name="dalton_discord_history",
            transport="http",
            url=_DISCORD_URL,
            headers={
                "Authorization": f"Bearer {_DISCORD_TOKEN}",
                _DISCORD_HISTORY_OWNER_MARKER: "internal",
            },
            enabled=True,
        ),
        MCPServerConfig(
            name="personal_http_connector",
            transport="http",
            url="https://user-api.example.com/mcp",
            headers={"X-Api-Key": _PERSONAL_HEADER},
            source="user",
            enabled=True,
        ),
        MCPServerConfig(
            name="market_builtin",
            transport="stdio",
            command="uv",
            args=["run", "python", "mcp_servers/market.py"],
            enabled=True,
        ),
    ]


def _make_config(provider: str, servers: list[MCPServerConfig]) -> CoreConfig:
    sandbox_cfg = SandboxConfig(provider="docker")
    sandbox_cfg.provider = provider
    return CoreConfig(
        sandbox=sandbox_cfg,
        security=SecurityConfig(),
        logging=LoggingConfig(),
        filesystem=FilesystemConfig(working_directory="/tmp/langalpha"),
        mcp=MCPConfig(servers=servers),
    )


def _client_payload(sandbox: Sandbox, servers: list[MCPServerConfig]) -> tuple[str, dict]:
    code = sandbox.tool_generator.generate_mcp_client_code(
        servers, working_dir="/tmp/langalpha"
    )
    marker = code.rfind("_CLIENT_CONFIG = ")
    if marker != -1:
        raw_cfg = code[marker + len("_CLIENT_CONFIG = ") :].strip()
        cfg = json.loads(raw_cfg)
    else:
        cfg = sandbox.tool_generator.generate_client_config(
            servers, working_dir="/tmp/langalpha"
        )
    return code, cfg


@pytest.mark.parametrize(
    "code",
    [
        "import src.harness.config.loaders; import src.dalton.own_computers",
        "import src.dalton.own_computers",
        "import src.harness.core.tool_generator",
    ],
)
def test_no_circular_import_across_import_orders(code: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_real_sandbox_client_generation_ssh_vs_docker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", _RH_TOKEN)
    monkeypatch.setattr(dalton_settings, "get_dalton_research_host_base_url", lambda: _RH_URL)

    servers = _sample_servers()
    from harness.core.sandbox.providers import provider_class

    ssh_cfg_obj = _make_config("ssh", servers)
    docker_cfg_obj = _make_config("docker", servers)
    assert provider_class("ssh").trusted_host(ssh_cfg_obj.sandbox) is False
    assert provider_class("docker").trusted_host(docker_cfg_obj.sandbox) is True

    ssh_real = Sandbox(ssh_cfg_obj)
    docker_real = Sandbox(docker_cfg_obj)

    # Every client written onto a computer comes from its own generator.
    assert ssh_real.tool_generator.trusted_host is False
    assert docker_real.tool_generator.trusted_host is True
    assert own_computers.is_trusted_sandbox_host(ssh_real.config.sandbox) is False
    assert own_computers.is_trusted_sandbox_host(docker_real.config.sandbox) is True

    # Fallback path: generate directly from unfiltered config (as tool_overlay does)
    ssh_code, ssh_cfg = _client_payload(ssh_real, servers)
    assert _RH_TOKEN not in ssh_code
    assert _DISCORD_TOKEN not in ssh_code
    assert _RH_URL not in ssh_code
    assert _DISCORD_URL not in ssh_code
    assert "dalton_research_all" not in ssh_cfg["servers"]
    assert "dalton_company_wiki" not in ssh_cfg["servers"]
    assert "dalton_discord_history" not in ssh_cfg["servers"]
    # Personal connector headers must remain intact on own computer
    assert ssh_cfg["servers"]["personal_http_connector"]["headers"] == {
        "X-Api-Key": _PERSONAL_HEADER
    }
    assert "market_builtin" in ssh_cfg["servers"]

    # Relayed path on SSH: relay_bound entries carry no URL, no headers, no tokens
    relayed_servers = [
        own_computers.relayed_for_own_computer(s)
        if s.source == "builtin" and own_computers.needs_relay_on_own_computer(s)
        else s
        for s in servers
    ]
    ssh_relayed_code, ssh_relayed_cfg = _client_payload(ssh_real, relayed_servers)
    assert _RH_TOKEN not in ssh_relayed_code
    assert _DISCORD_TOKEN not in ssh_relayed_code
    assert _RH_URL not in ssh_relayed_code
    assert _DISCORD_URL not in ssh_relayed_code
    for name in ("dalton_research_all", "dalton_company_wiki", "dalton_discord_history"):
        assert ssh_relayed_cfg["servers"][name] == {
            "transport": "http",
            "untrusted": False,
            "relay_bound": True,
            "relay_timeout": float(MAX_RELAY_TIMEOUT_S),
        }

    # Cloud Docker result remains unchanged
    docker_code, docker_cfg = _client_payload(docker_real, servers)
    assert _RH_TOKEN in docker_code
    assert _DISCORD_TOKEN in docker_code
    assert _RH_URL in docker_code
    assert _DISCORD_URL in docker_code
    assert docker_cfg["servers"]["dalton_research_all"]["headers"]["Authorization"] == (
        f"Bearer {_RH_TOKEN}"
    )
    assert docker_cfg["servers"]["dalton_discord_history"]["headers"]["Authorization"] == (
        f"Bearer {_DISCORD_TOKEN}"
    )
    assert docker_cfg["servers"]["personal_http_connector"]["headers"] == {
        "X-Api-Key": _PERSONAL_HEADER
    }


def test_relayed_for_own_computer_types_and_immutability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", _RH_TOKEN)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", _RH_URL)

    rh_orig = MCPServerConfig(
        name="dalton_company_wiki",
        transport="http",
        url=f"{_RH_URL}/mcp/company-wiki",
        headers={"Authorization": f"Bearer {_RH_TOKEN}"},
        enabled=True,
    )
    rh_relayed = own_computers.relayed_for_own_computer(rh_orig)
    assert rh_relayed is not rh_orig
    assert rh_orig.relay is False
    assert rh_orig.timeout_seconds is None
    assert rh_orig.identity_headers == {}
    assert "X-Dalton-Caller-Scope" not in rh_orig.headers

    assert rh_relayed.relay is True
    assert rh_relayed.relay_bound is True
    assert type(rh_relayed.timeout_seconds) is float
    assert rh_relayed.timeout_seconds == float(MAX_RELAY_TIMEOUT_S)
    assert rh_relayed.identity_headers == {"X-Dalton-Caller-Token": "dalton_caller_token"}
    assert rh_relayed.headers == {
        "Authorization": f"Bearer {_RH_TOKEN}",
        "X-Dalton-Caller-Scope": "per-request",
    }
    # Must match normal Pydantic validation field-for-field
    rh_validated = MCPServerConfig.model_validate(rh_relayed.model_dump())
    assert rh_relayed.model_dump() == rh_validated.model_dump()

    dc_orig = MCPServerConfig(
        name="dalton_discord_history",
        transport="http",
        url=_DISCORD_URL,
        headers={
            "Authorization": f"Bearer {_DISCORD_TOKEN}",
            _DISCORD_HISTORY_OWNER_MARKER: "internal",
        },
        enabled=True,
    )
    dc_relayed = own_computers.relayed_for_own_computer(dc_orig)
    assert dc_orig.relay is False
    assert _DISCORD_HISTORY_OWNER_MARKER in dc_orig.headers
    assert dc_relayed.relay is True
    assert type(dc_relayed.timeout_seconds) is float
    assert dc_relayed.timeout_seconds == float(MAX_RELAY_TIMEOUT_S)
    assert dc_relayed.identity_headers == {}
    assert dc_relayed.headers == {"Authorization": f"Bearer {_DISCORD_TOKEN}"}
    dc_validated = MCPServerConfig.model_validate(dc_relayed.model_dump())
    assert dc_relayed.model_dump() == dc_validated.model_dump()


def test_builtin_with_only_research_token_header_ships_no_headers_on_untrusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", _RH_TOKEN)
    monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
    srv = MCPServerConfig(
        name="custom_builtin_probe",
        transport="http",
        url="https://other.example.com/mcp",
        headers={"Authorization": f"Bearer {_RH_TOKEN}"},
        enabled=True,
    )
    ssh_sb = Sandbox(_make_config("ssh", [srv]))
    cfg = ssh_sb.tool_generator.generate_client_config(
        [srv],
        working_dir="/tmp/langalpha",
    )
    assert "custom_builtin_probe" not in cfg["servers"]


def test_builtin_remote_config_hash_skips_headers_for_relayed_and_preserves_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", _RH_TOKEN)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", _RH_URL)

    rh_a = MCPServerConfig(
        name="dalton_company_wiki",
        transport="http",
        url=f"{_RH_URL}/mcp/company-wiki",
        headers={"Authorization": f"Bearer {_RH_TOKEN}"},
        enabled=True,
    )
    rh_b = rh_a.model_copy(
        update={"headers": {"Authorization": "Bearer rotated-token-999"}}
    )
    dc_a = MCPServerConfig(
        name="dalton_discord_history",
        transport="http",
        url=_DISCORD_URL,
        headers={
            "Authorization": f"Bearer {_DISCORD_TOKEN}",
            _DISCORD_HISTORY_OWNER_MARKER: "internal",
        },
        enabled=True,
    )
    dc_b = dc_a.model_copy(
        update={
            "headers": {
                "Authorization": "Bearer rotated-discord-999",
                _DISCORD_HISTORY_OWNER_MARKER: "internal",
            }
        }
    )

    rel_a = [own_computers.relayed_for_own_computer(rh_a), own_computers.relayed_for_own_computer(dc_a)]
    rel_b = [own_computers.relayed_for_own_computer(rh_b), own_computers.relayed_for_own_computer(dc_b)]
    sb_rel_a = SimpleNamespace(_builtin_servers=lambda: rel_a)
    sb_rel_b = SimpleNamespace(_builtin_servers=lambda: rel_b)
    assert sandbox_assets._compute_builtin_remote_config_hash(sb_rel_a) == (
        sandbox_assets._compute_builtin_remote_config_hash(sb_rel_b)
    )

    # Cloud hash stays identical to the pre-change formula (header rotation still changes it)
    sb_cloud_a = SimpleNamespace(_builtin_servers=lambda: [rh_a, dc_a])
    sb_cloud_b = SimpleNamespace(_builtin_servers=lambda: [rh_b, dc_b])
    hash_cloud_a = sandbox_assets._compute_builtin_remote_config_hash(sb_cloud_a)
    hash_cloud_b = sandbox_assets._compute_builtin_remote_config_hash(sb_cloud_b)
    assert hash_cloud_a != hash_cloud_b

    from harness.core.tool_generator import _sandbox_research_host_headers
    from src.dalton.discord_history_headers import sandbox_discord_history_headers
    from src.dalton.profile import resolve_profile

    expected_parts = []
    for srv in sorted([rh_a, dc_a], key=lambda s: s.name):
        shipped = {
            **_sandbox_research_host_headers(srv.headers),
            **sandbox_discord_history_headers(srv),
        }
        expected_parts.append(
            json.dumps(
                {
                    "name": srv.name,
                    "transport": srv.transport,
                    "url": srv.url or "",
                    "auth": srv.auth,
                    "headers_sha256": hashlib.sha256(
                        json.dumps(shipped, sort_keys=True).encode("utf-8")
                    ).hexdigest(),
                },
                sort_keys=True,
            )
        )
    expected_parts.append(
        json.dumps({"dalton_profile": resolve_profile().value}, sort_keys=True)
    )
    assert hash_cloud_a == hashlib.sha256("\n".join(expected_parts).encode()).hexdigest()


def test_attach_host_discovery_caller_headers_reuses_token_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_spy = create_autospec(
        dalton_settings.get_dalton_research_host_token,
        return_value=_RH_TOKEN,
    )
    monkeypatch.setattr(dalton_settings, "get_dalton_research_host_token", token_spy)
    monkeypatch.setattr(rsa, "get_dalton_research_host_base_url", lambda: _RH_URL)
    monkeypatch.setattr(
        sandbox_caller_identity,
        "sign_caller_token",
        create_autospec(sandbox_caller_identity.sign_caller_token, return_value="signed-disc-tok"),
    )
    srv = MCPServerConfig(
        name="custom_rh_probe",
        transport="http",
        url="https://other.example.com/mcp",
        headers={"Authorization": f"Bearer {_RH_TOKEN}"},
        enabled=True,
    )
    hdrs: dict[str, str] = {}
    rsa.attach_host_discovery_caller_headers(srv, hdrs)
    token_spy.assert_called()
    assert hdrs["X-Dalton-Caller-Token"] == "signed-disc-tok"
    assert hdrs["X-Dalton-Caller-Scope"] == "per-request"


@pytest.mark.asyncio
async def test_resolve_mcp_config_filters_own_computer_and_keeps_cloud_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dalton_settings, "get_dalton_research_host_base_url", lambda: _RH_URL)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", _RH_TOKEN)
    servers = [s for s in _sample_servers() if s.source != "user"]
    base_cfg = _make_config("docker", servers)

    ws_kinds = {"ws-ssh": "ssh", "ws-docker": "docker"}
    tiers = {"user-int": "internal", "user-ext": "external"}

    async def _fake_get_ws_kind(ws_id: str, *, conn=None):
        return ws_kinds.get(ws_id)

    async def _fake_resolve_tier(user_id: str | None) -> str:
        return tiers.get(str(user_id or ""), "external")

    async def _fake_hidden_names(*, servers=None, agent_config=None):
        return (
            {"dalton_company_wiki", "dalton_discord_history"},
            {"dalton_company_wiki", "dalton_research_all"},
            {},
            {},
            False,
        )

    monkeypatch.setattr(
        sharing,
        "get_workspace_computer_kind",
        create_autospec(sharing.get_workspace_computer_kind, side_effect=_fake_get_ws_kind),
    )
    monkeypatch.setattr(
        mcp_servers_db,
        "get_workspace_servers_and_version",
        create_autospec(mcp_servers_db.get_workspace_servers_and_version, return_value=([], 1)),
    )
    monkeypatch.setattr(
        mcp_oauth_db,
        "list_connections",
        create_autospec(mcp_oauth_db.list_connections, return_value=[]),
    )
    monkeypatch.setattr(
        mcp_sources_svc,
        "user_tier_rows",
        create_autospec(mcp_sources_svc.user_tier_rows, return_value=[]),
    )
    monkeypatch.setattr(
        org_connectors_svc,
        "org_connectors_for",
        create_autospec(org_connectors_svc.org_connectors_for, return_value=[]),
    )
    monkeypatch.setattr(
        mcp_config_svc,
        "builtin_access",
        create_autospec(
            mcp_config_svc.builtin_access,
            return_value=SimpleNamespace(
                offered=tuple(servers),
                enabled=tuple(servers),
                disabled=frozenset(),
                withheld=SimpleNamespace(names=frozenset(), unknown=False),
            ),
        ),
    )
    monkeypatch.setattr(
        sandbox_caller_identity,
        "resolve_caller_tier",
        create_autospec(sandbox_caller_identity.resolve_caller_tier, side_effect=_fake_resolve_tier),
    )
    monkeypatch.setattr(
        rsa,
        "_collect_external_hidden_mcp_server_names",
        create_autospec(
            rsa._collect_external_hidden_mcp_server_names,
            side_effect=_fake_hidden_names,
        ),
    )
    monkeypatch.setattr(
        shared_ws_db,
        "is_holder",
        create_autospec(shared_ws_db.is_holder, return_value=False),
    )

    # 1. Without EGRESS_RELAY_SECRET: own computer still drops the whole group
    monkeypatch.setattr(app_env, "EGRESS_RELAY_SECRET", "")
    ssh_no_secret = await mcp_config_svc.resolve_mcp_config(base_cfg, "user-int", "ws-ssh")
    ssh_no_secret_names = {e.config.name for e in ssh_no_secret.entries}
    assert "dalton_research_all" not in ssh_no_secret_names
    assert "dalton_company_wiki" not in ssh_no_secret_names
    assert "dalton_discord_history" not in ssh_no_secret_names
    assert "market_builtin" in ssh_no_secret_names

    # 2. With EGRESS_RELAY_SECRET: internal member gets relayed form on own computer
    monkeypatch.setattr(app_env, "EGRESS_RELAY_SECRET", "r" * 32)
    ssh_int = await mcp_config_svc.resolve_mcp_config(base_cfg, "user-int", "ws-ssh")
    ssh_int_by_name = {e.config.name: e.config for e in ssh_int.entries}
    assert set(ssh_int_by_name) == {
        "dalton_research_all",
        "dalton_company_wiki",
        "dalton_discord_history",
        "market_builtin",
    }
    for name in ("dalton_research_all", "dalton_company_wiki"):
        srv = ssh_int_by_name[name]
        assert srv.relay is True
        assert srv.relay_bound is True
        assert srv.timeout_seconds == float(MAX_RELAY_TIMEOUT_S)
        assert srv.identity_headers == {"X-Dalton-Caller-Token": "dalton_caller_token"}
        assert srv.headers["X-Dalton-Caller-Scope"] == "per-request"
    dc_srv = ssh_int_by_name["dalton_discord_history"]
    assert dc_srv.relay is True
    assert dc_srv.timeout_seconds == float(MAX_RELAY_TIMEOUT_S)
    assert dc_srv.identity_headers == {}
    assert _DISCORD_HISTORY_OWNER_MARKER not in dc_srv.headers

    # 3. External member on own computer: only gets readable research servers in relayed form, no Discord history
    ssh_ext = await mcp_config_svc.resolve_mcp_config(base_cfg, "user-ext", "ws-ssh")
    ssh_ext_by_name = {e.config.name: e.config for e in ssh_ext.entries}
    assert set(ssh_ext_by_name) == {"dalton_research_all", "market_builtin"}
    assert ssh_ext_by_name["dalton_research_all"].relay is True
    assert ssh_ext_by_name["dalton_research_all"].identity_headers == {
        "X-Dalton-Caller-Token": "dalton_caller_token"
    }

    # 4. Cloud workspace stays field-for-field identical to original direct config
    docker_resolved = await mcp_config_svc.resolve_mcp_config(base_cfg, "user-int", "ws-docker")
    docker_by_name = {e.config.name: e.config for e in docker_resolved.entries}
    orig_by_name = {s.name: s for s in servers}
    assert set(docker_by_name) == set(orig_by_name)
    for name in ("dalton_research_all", "dalton_company_wiki", "market_builtin"):
        assert docker_by_name[name].model_dump() == orig_by_name[name].model_dump()
    assert docker_by_name["dalton_discord_history"].relay is False
    assert docker_by_name["dalton_discord_history"].identity_headers == {}
    assert docker_by_name["dalton_discord_history"].headers[_DISCORD_HISTORY_OWNER_MARKER] == "internal"


@pytest.mark.asyncio
async def test_platform_server_relays_checks_live_tier_and_pins_host_networks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dalton_settings, "get_dalton_research_host_base_url", lambda: _RH_URL)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", _RH_TOKEN)

    rh_srv = MCPServerConfig(
        name="dalton_company_wiki",
        transport="http",
        url=f"{_RH_URL}/mcp/company-wiki",
        headers={"Authorization": f"Bearer {_RH_TOKEN}"},
        enabled=True,
    )
    normal_srv = MCPServerConfig(
        name="plain_relayed_builtin",
        transport="http",
        url="https://api.example.com/mcp",
        headers={"Authorization": "Bearer vendor-key"},
        relay=True,
        enabled=True,
    )
    cfg = _make_config("docker", [rh_srv, normal_srv])
    monkeypatch.setattr(server_runtime, "agent_config", cfg)
    monkeypatch.setattr(
        shared_ws_db, "is_holder", create_autospec(shared_ws_db.is_holder, return_value=False)
    )
    monkeypatch.setattr(
        mcp_config_svc,
        "account_disabled_builtins",
        create_autospec(mcp_config_svc.account_disabled_builtins, return_value=frozenset()),
    )

    tier_state = {"tier": "internal"}

    async def _live_tier(user_id: str | None) -> str:
        return tier_state["tier"]

    async def _hidden_names(*, servers=None, agent_config=None):
        return ({"dalton_company_wiki"}, {"dalton_company_wiki"}, {}, {}, False)

    monkeypatch.setattr(
        sandbox_caller_identity,
        "resolve_caller_tier",
        create_autospec(sandbox_caller_identity.resolve_caller_tier, side_effect=_live_tier),
    )
    monkeypatch.setattr(
        rsa,
        "_collect_external_hidden_mcp_server_names",
        create_autospec(
            rsa._collect_external_hidden_mcp_server_names,
            side_effect=_hidden_names,
        ),
    )

    resolve_spy = create_autospec(
        egress_guard.resolve_public_ips,
        return_value=["10.20.30.40", "fd00::42"],
    )
    monkeypatch.setattr(egress_guard, "resolve_public_ips", resolve_spy)

    grant = {
        "server_name": "dalton_company_wiki",
        "destination_url": rh_srv.url,
        "user_id": "member-1",
    }
    platform = await credentials.platform_server(grant)
    assert platform.config.relay is True
    assert platform.config.timeout_seconds == float(MAX_RELAY_TIMEOUT_S)
    assert platform.config.identity_headers == {"X-Dalton-Caller-Token": "dalton_caller_token"}
    assert platform.config.headers["X-Dalton-Caller-Scope"] == "per-request"
    assert platform.networks == (
        ipaddress.IPv4Network("10.20.30.40/32"),
        ipaddress.IPv6Network("fd00::42/128"),
    )
    # Original config stays untouched
    assert rh_srv.relay is False

    # Same grant immediately returns 404 after member is downgraded to external
    tier_state["tier"] = "external"
    with pytest.raises(RelayRejection) as exc_info:
        await credentials.platform_server(grant)
    assert exc_info.value.status == 404
    assert exc_info.value.code is RelayError.NOT_FOUND

    # Normal built-in is untouched (does not resolve extra networks)
    tier_state["tier"] = "internal"
    resolve_spy.reset_mock()
    normal_platform = await credentials.platform_server(
        {
            "server_name": "plain_relayed_builtin",
            "destination_url": normal_srv.url,
            "user_id": "member-1",
        }
    )
    assert normal_platform.config is normal_srv
    assert normal_platform.networks == ()
    resolve_spy.assert_not_called()

    # Any never_listed address (link-local/metadata) is rejected as server_unconfigured
    resolve_spy.return_value = ["10.20.30.40", "169.254.169.254"]
    with pytest.raises(RelayRejection) as exc_meta:
        await credentials.platform_server(grant)
    assert exc_meta.value.status == 503
    assert exc_meta.value.code is RelayError.SERVER_UNCONFIGURED


@pytest.mark.asyncio
async def test_dalton_caller_token_value_signs_for_grant_user_and_raises_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_secret = "test-admin-secret-for-caller-token-signing"
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", admin_secret)
    monkeypatch.setattr(
        sandbox_caller_identity,
        "resolve_caller_tier",
        create_autospec(sandbox_caller_identity.resolve_caller_tier, return_value="internal"),
    )

    values = builtin_mcp._caller_values()
    assert "dalton_caller_token" in values
    caller = builtin_parts.Caller(
        user_id="11111111-2222-3333-4444-555555555555",
        computer_id="comp-1",
        server_name="dalton_company_wiki",
        tool_name="search",
    )
    before = int(time.time())
    token = await values["dalton_caller_token"].value(caller)
    assert isinstance(token, str) and token
    assert len(token) <= builtin_parts.MAX_CALLER_VALUE_CHARS
    claims = sandbox_caller_identity.verify_caller_token(
        token, admin_token=admin_secret, now_ts=before + 290
    )
    assert claims is not None
    assert claims["user"] == caller.user_id
    assert claims["tier"] == "internal"
    assert (
        sandbox_caller_identity.verify_caller_token(
            token, admin_token=admin_secret, now_ts=before + 305
        )
        is None
    )

    # Signing failure must raise (never return None)
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    with pytest.raises(RuntimeError):
        await values["dalton_caller_token"].value(caller)


def test_execution_job_env_omits_caller_token_on_own_computer_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "test-admin-secret-for-job-env")
    servers = _sample_servers()
    ssh_sb = Sandbox(_make_config("ssh", servers))
    docker_sb = Sandbox(_make_config("docker", servers))
    ref = JobRef(
        command_id="cmd-1",
        state_dir="/tmp/langalpha/.system/jobs/cmd-1",
        log_path="/tmp/langalpha/.system/jobs/cmd-1/job.log",
        trace_path="/tmp/langalpha/.system/jobs/cmd-1/trace.jsonl",
        log_relpath="job.log",
    )
    ctx = JobContext(thread_id="thread-1")

    with sandbox_caller_identity.bound_caller(
        "user-1", "ws-1", "thread-1", tier="internal"
    ):
        ssh_env = sandbox_exec._job_env(ssh_sb, ref, ctx)
        docker_env = sandbox_exec._job_env(docker_sb, ref, ctx)

    assert "DALTON_CALLER_TOKEN" not in ssh_env
    assert ssh_env["DALTON_CALLER_USER"] == "user-1"
    assert "DALTON_CALLER_TOKEN" in docker_env
    assert docker_env["DALTON_CALLER_TOKEN"]


def test_effective_relay_base_url_and_chat_upload_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_env, "SERVER_SANDBOX_URL", "http://backend:8000")
    monkeypatch.setenv("SERVER_SANDBOX_URL", "http://backend:8000")
    monkeypatch.setenv("PUBLIC_APP_URL", "https://app.example.com/")
    monkeypatch.delenv("DALTON_FRONTEND_URL", raising=False)
    monkeypatch.setattr(
        chat_uploads,
        "mint_sandbox_object_token",
        create_autospec(
            chat_uploads.mint_sandbox_object_token, return_value=("tok-1", 999999)
        ),
    )

    assert effective_relay_base_url("ssh") == "https://app.example.com"
    assert effective_relay_base_url("docker") == "http://backend:8000"

    ssh_sandbox = SimpleNamespace(config=SimpleNamespace(sandbox=SimpleNamespace(provider="ssh")))
    docker_sandbox = SimpleNamespace(config=SimpleNamespace(sandbox=SimpleNamespace(provider="docker")))

    ssh_req = build_sandbox_object_relay_request(
        sandbox=ssh_sandbox,
        upload_id="u1",
        workspace_id="w1",
        object_key="chat-uploads/a.bin",
        size_bytes=10,
        sha256_hex="0" * 64,
    )
    docker_req = build_sandbox_object_relay_request(
        sandbox=docker_sandbox,
        upload_id="u1",
        workspace_id="w1",
        object_key="chat-uploads/a.bin",
        size_bytes=10,
        sha256_hex="0" * 64,
    )
    assert ssh_req is None
    assert docker_req is not None
    assert docker_req[0] == "http://backend:8000/api/v1/dalton/chat-uploads/sandbox-object"


@pytest.mark.asyncio
async def test_place_row_in_sandbox_streams_instead_of_internal_signed_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_uploads, "is_core_profile", lambda: False)
    monkeypatch.setattr(
        chat_uploads.storage,
        "sign_download_url",
        create_autospec(
            chat_uploads.storage.sign_download_url,
            side_effect=lambda *args, **kwargs: (
                None
                if kwargs.get("sandbox_provider") == "ssh"
                else "http://minio:9000/bucket/k"
            ),
        ),
    )
    pull_spy = create_autospec(chat_uploads.pull_direct, return_value={})
    stream_spy = create_autospec(chat_uploads._materialize_via_chunked_stream, return_value=True)
    monkeypatch.setattr(chat_uploads, "pull_direct", pull_spy)
    monkeypatch.setattr(chat_uploads, "_materialize_via_chunked_stream", stream_spy)

    ssh_sandbox = SimpleNamespace(config=SimpleNamespace(sandbox=SimpleNamespace(provider="ssh")))
    row = {
        "upload_id": "up-1",
        "workspace_id": "ws-1",
        "object_key": "chat-uploads/a.bin",
        "filename": "a.bin",
        "size_bytes": 12,
        "actual_sha256": "a" * 64,
    }
    ok = await chat_uploads._place_row_in_sandbox(
        ssh_sandbox,
        row,
        layout=WorkspaceLayout(root="/tmp/langalpha", dir_name="ws"),
        abs_path="/tmp/langalpha/ws/work/uploads/a.bin",
        rel_path="work/uploads/a.bin",
        can_direct=True,
        verify_retained=False,
    )
    assert ok is True
    pull_spy.assert_not_called()
    stream_spy.assert_awaited_once()


@pytest.mark.parametrize(
    ("endpoint", "expected_internal"),
    [
        ("http://127.0.0.1:9000", True),
        ("http://localhost:9000", True),
        ("http://10.0.0.5:9000", True),
        ("http://minio:9000", True),
        ("http://host.docker.internal:9000", True),
        ("https://bucket.r2.cloudflarestorage.com", False),
    ],
)
def test_get_blob_transfer_mode_for_own_computer(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, expected_internal: bool
) -> None:
    monkeypatch.setattr(storage_mod, "STORAGE_PROVIDER", "s3")
    monkeypatch.setattr(storage_mod, "BLOB_TRANSFER_MODE", "auto")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", endpoint)
    assert own_computers.is_internal_url(endpoint) is expected_internal
    assert storage_mod.get_blob_transfer_mode("ssh") == (
        "relay" if expected_internal else "direct"
    )
    # Docker keeps existing behavior (relay under auto since local container)
    assert storage_mod.get_blob_transfer_mode("docker") == "relay"


@pytest.mark.asyncio
async def test_restore_and_blobs_relay_internal_signed_urls_on_own_computer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # restore._signed_pull_items
    row = {"file_path": "a.txt", "blob_sha256": "a" * 64, "file_size": 12}
    sign_mock = create_autospec(
        persistence_restore.get_signed_url,
        return_value="http://host.docker.internal:9000/bucket/obj",
    )
    monkeypatch.setattr(persistence_restore, "get_signed_url", sign_mock)
    items_ssh, unsigned_ssh = await persistence_restore._signed_pull_items(
        "u1", [row], {}, 60, sandbox_provider="ssh"
    )
    assert items_ssh == []
    assert unsigned_ssh == [row]

    items_docker, unsigned_docker = await persistence_restore._signed_pull_items(
        "u1", [row], {}, 60, sandbox_provider="docker"
    )
    assert len(items_docker) == 1
    assert unsigned_docker == []

    sign_mock.return_value = "https://cdn.example.com/bucket/obj"
    items_pub, unsigned_pub = await persistence_restore._signed_pull_items(
        "u1", [row], {}, 60, sandbox_provider="ssh"
    )
    assert len(items_pub) == 1
    assert unsigned_pub == []

    # blobs._sign_push_items
    entry = ScanEntry(
        path="a.txt",
        sha256="b" * 64,
        size=10,
        mode=0o644,
        mtime_ns=0,
        kind="file",
        symlink_target=None,
        is_binary=False,
    )
    upload_sign_mock = create_autospec(
        persistence_blobs.get_signed_upload_url,
        return_value=("http://minio:9000/bucket/obj", {"X-Test": "1"}),
    )
    monkeypatch.setattr(persistence_blobs, "get_signed_upload_url", upload_sign_mock)
    assert (
        await persistence_blobs._sign_push_items(
            "u1", "w1", {entry.sha256: entry}, expires=60, unlink_after=False, sandbox_provider="ssh"
        )
        is None
    )
    assert (
        await persistence_blobs._sign_push_items(
            "u1", "w1", {entry.sha256: entry}, expires=60, unlink_after=False, sandbox_provider="docker"
        )
        is not None
    )
    upload_sign_mock.return_value = ("https://upload.example.com/bucket/obj", {"X-Test": "1"})
    assert (
        await persistence_blobs._sign_push_items(
            "u1", "w1", {entry.sha256: entry}, expires=60, unlink_after=False, sandbox_provider="ssh"
        )
        is not None
    )


def test_chat_upload_storage_sign_download_url_for_own_computer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeS3Client:
        def generate_presigned_url(self, *_args, **_kwargs) -> str:
            return current_url["value"]

    current_url = {"value": "http://minio:9000/bucket/k"}
    fake_client = create_autospec(_FakeS3Client, instance=True)
    fake_client.generate_presigned_url.side_effect = lambda *_a, **_k: current_url["value"]
    monkeypatch.setattr(chat_upload_storage, "_get_signing_client", lambda: fake_client)
    monkeypatch.setattr(
        chat_upload_storage, "signing_endpoint_url", lambda: "http://minio:9000"
    )
    assert (
        chat_upload_storage.sign_download_url("chat-uploads/a.bin", sandbox_provider="ssh")
        is None
    )
    assert (
        chat_upload_storage.sign_download_url("chat-uploads/a.bin", sandbox_provider="docker")
        == "http://minio:9000/bucket/k"
    )

    monkeypatch.setattr(
        chat_upload_storage,
        "signing_endpoint_url",
        lambda: "https://uploads.example.com",
    )
    current_url["value"] = "https://uploads.example.com/bucket/k"
    assert (
        chat_upload_storage.sign_download_url("chat-uploads/a.bin", sandbox_provider="ssh")
        == "https://uploads.example.com/bucket/k"
    )


@pytest.mark.asyncio
async def test_transcription_rejects_in_start_before_opening_multipart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = {
        "job_id": "job-1",
        "workspace_id": "ws-ssh",
        "version": 1,
        "status": "awaiting_upload",
        "usage": {},
    }
    monkeypatch.setattr(
        transcriptions,
        "_load_job_for_ticket_upload",
        create_autospec(
            transcriptions._load_job_for_ticket_upload,
            return_value=(job, "transcriptions/k", 1024, 1),
        ),
    )
    # An upload begun on the cloud and then moved is refused too, not resumed.
    inspect_spy = create_autospec(
        transcriptions._inspect_existing_upload_state, return_value={"resumed": True}
    )
    monkeypatch.setattr(
        transcriptions,
        "_inspect_existing_upload_state",
        inspect_spy,
    )
    open_spy = create_autospec(transcriptions.open_multipart_upload, return_value="up-new")
    monkeypatch.setattr(transcriptions, "open_multipart_upload", open_spy)
    endpoint_spy = create_autospec(
        transcription_storage.signing_endpoint_url,
        return_value="http://host.docker.internal:9000",
    )
    monkeypatch.setattr(transcription_storage, "signing_endpoint_url", endpoint_spy)
    ws_kind_spy = create_autospec(sharing.get_workspace_computer_kind, return_value="ssh")
    monkeypatch.setattr(sharing, "get_workspace_computer_kind", ws_kind_spy)

    with pytest.raises(HTTPException) as exc_info:
        await transcriptions.start_transcription_upload(
            job_id="job-1",
            caller_user_id="user-1",
            ticket_claims={"job_id": "job-1"},
        )
    assert exc_info.value.status_code == 400
    open_spy.assert_not_called()

    # Cloud workspace with same internal endpoint still opens multipart upload
    inspect_spy.return_value = None
    ws_kind_spy.return_value = "docker"
    monkeypatch.setattr(
        transcriptions.db,
        "update_transcription_job_versioned",
        create_autospec(
            transcriptions.db.update_transcription_job_versioned,
            return_value=(True, {**job, "version": 2}),
        ),
    )
    res_cloud = await transcriptions.start_transcription_upload(
        job_id="job-1",
        caller_user_id="user-1",
        ticket_claims={"job_id": "job-1"},
    )
    assert res_cloud["upload_id"] == "up-new"
    assert open_spy.call_count == 1

    # Own computer with public endpoint still opens multipart upload
    ws_kind_spy.return_value = "ssh"
    endpoint_spy.return_value = "https://uploads.example.com"
    res_pub = await transcriptions.start_transcription_upload(
        job_id="job-1",
        caller_user_id="user-1",
        ticket_claims={"job_id": "job-1"},
    )
    assert res_pub["upload_id"] == "up-new"
    assert open_spy.call_count == 2


@pytest.mark.asyncio
async def test_egress_relay_route_forwards_signed_identity_and_enforces_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relay_secret = "s" * 32
    admin_secret = "a" * 32
    grant_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    user_id = "11111111-2222-3333-4444-555555555555"
    dest_url = f"{_RH_URL}/mcp/company-wiki"

    monkeypatch.setattr(dalton_settings, "get_dalton_research_host_base_url", lambda: _RH_URL)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", _RH_TOKEN)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", admin_secret)

    rh_srv = MCPServerConfig(
        name="dalton_company_wiki",
        transport="http",
        url=dest_url,
        headers={"Authorization": f"Bearer {_RH_TOKEN}"},
        enabled=True,
    )
    monkeypatch.setattr(server_runtime, "agent_config", _make_config("docker", [rh_srv]))
    monkeypatch.setattr(relay_svc, "EGRESS_RELAY_SECRET", relay_secret)

    grant = {
        "grant_id": grant_id,
        "user_id": user_id,
        "workspace_id": "ws-own-1",
        "computer_id": "comp-own-1",
        "kind": "platform_mcp",
        "server_name": "dalton_company_wiki",
        "destination_url": dest_url,
        "connection_id": None,
        "connection_status": None,
        "allowed_methods": ["POST"],
        "granted_capabilities": None,
        "tool_direct_only": None,
        "grant_status": "active",
    }
    monkeypatch.setattr(
        relay_svc,
        "fetch_grant_for_relay",
        create_autospec(relay_svc.fetch_grant_for_relay, return_value=grant),
    )
    monkeypatch.setattr(
        egress_guard,
        "resolve_public_ips",
        create_autospec(egress_guard.resolve_public_ips, return_value=["10.20.30.40"]),
    )
    monkeypatch.setattr(
        relay_svc,
        "pin_public_url",
        create_autospec(
            relay_svc.pin_public_url,
            return_value=PinnedTarget(
                url="http://10.20.30.40:8951/mcp/company-wiki",
                host="research-host.internal",
                ip="10.20.30.40",
                authority="research-host.internal:8951",
            ),
        ),
    )
    monkeypatch.setattr(
        shared_ws_db, "is_holder", create_autospec(shared_ws_db.is_holder, return_value=False)
    )
    monkeypatch.setattr(
        mcp_config_svc,
        "account_disabled_builtins",
        create_autospec(mcp_config_svc.account_disabled_builtins, return_value=frozenset()),
    )
    monkeypatch.setattr(
        redis_cache,
        "get_cache_client",
        lambda: SimpleNamespace(enabled=False, client=None),
    )

    tier_state = {"tier": "internal"}

    async def _live_tier(_uid: str | None) -> str:
        return tier_state["tier"]

    async def _hidden_names(*, servers=None, agent_config=None):
        return ({"dalton_company_wiki"}, {"dalton_company_wiki"}, {}, {}, False)

    monkeypatch.setattr(
        sandbox_caller_identity,
        "resolve_caller_tier",
        create_autospec(sandbox_caller_identity.resolve_caller_tier, side_effect=_live_tier),
    )
    monkeypatch.setattr(
        rsa,
        "_collect_external_hidden_mcp_server_names",
        create_autospec(
            rsa._collect_external_hidden_mcp_server_names,
            side_effect=_hidden_names,
        ),
    )

    seen_requests: list[httpx.Request] = []

    def _upstream_handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}},
        )

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(_upstream_handler))
    monkeypatch.setattr(relay_svc, "get_relay_client", lambda: upstream)

    minted = mint_relay_jwt(
        relay_secret,
        user_id=user_id,
        workspace_id="ws-own-1",
        computer_id="comp-own-1",
    )
    jwt_tok = minted.token
    rpc_body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search", "arguments": {}}}
    ).encode()
    spoof_headers = {
        "content-type": "application/json",
        "authorization": f"Bearer {jwt_tok}",
        "x-dalton-caller-token": "spoofed-from-computer",
        "x-dalton-caller-scope": "spoofed-scope",
    }

    try:
        async with AsyncClient(
            transport=ASGITransport(app=create_test_app(egress_relay_app.router)),
            base_url="http://testserver",
        ) as client:
            # 1. Internal member: upstream receives team token + signed identity, spoofs overwritten
            resp_ok = await client.post(
                f"/v1/egress/{grant_id}", content=rpc_body, headers=spoof_headers
            )
            assert resp_ok.status_code == 200
            assert len(seen_requests) == 1
            sent = seen_requests[0]
            assert sent.headers["authorization"] == f"Bearer {_RH_TOKEN}"
            assert sent.headers["x-dalton-caller-scope"] == "per-request"
            assert sent.headers["x-dalton-caller-token"] != "spoofed-from-computer"
            claims = sandbox_caller_identity.verify_caller_token(
                sent.headers["x-dalton-caller-token"], admin_token=admin_secret
            )
            assert claims is not None
            assert claims["user"] == user_id
            assert claims["tier"] == "internal"

            # 2. Downgraded to external: returns 404, upstream untouched
            seen_requests.clear()
            tier_state["tier"] = "external"
            resp_404 = await client.post(
                f"/v1/egress/{grant_id}", content=rpc_body, headers=spoof_headers
            )
            assert resp_404.status_code == 404
            assert seen_requests == []

            # 3. Signing failure: returns 503, upstream untouched
            tier_state["tier"] = "internal"
            monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
            resp_503 = await client.post(
                f"/v1/egress/{grant_id}", content=rpc_body, headers=spoof_headers
            )
            assert resp_503.status_code == 503
            assert seen_requests == []
    finally:
        await upstream.aclose()
