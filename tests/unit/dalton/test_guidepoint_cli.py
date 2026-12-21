"""Pytest unit tests for Guidepoint CLI and OAuth token storage."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_SCRIPTS = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts"
GP_CLI = (
    REPO_ROOT
    / "scripts"
    / "dalton"
    / "research_runtime"
    / "skills"
    / "guidepoint-transcript-search"
    / "scripts"
    / "gp_search.py"
)


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gp = _load_module("test_gp_search_mod", GP_CLI)


def _run_search_result(monkeypatch: pytest.MonkeyPatch, result: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    args = argparse.Namespace(
        query="enterprise AI adoption",
        keywords=None,
        size=1,
        recency_bias=30,
        start_date=None,
        end_date=None,
        json=True,
    )
    out = io.StringIO()
    monkeypatch.setattr(gp, "mcp_session", create_autospec(gp.mcp_session, return_value=({}, None)))
    monkeypatch.setattr(gp, "rpc", create_autospec(gp.rpc, return_value=({"result": result}, None)))
    with contextlib.redirect_stdout(out):
        status = gp.cmd_search(args)
    return status, json.loads(out.getvalue())


def test_tool_error_over_http_success_fails_and_preserves_details(monkeypatch: pytest.MonkeyPatch) -> None:
    error = {"error": {"code": "MCP_VALIDATION_INVALID_FIELD", "retryable": False, "message": "size must be <=30"}}
    status, payload = _run_search_result(
        monkeypatch,
        {
            "isError": True,
            "structuredContent": error,
            "content": [{"type": "text", "text": "size must be <=30"}],
        },
    )
    assert status == 1
    assert payload["ok"] is False
    assert payload["error"] == error


def test_structured_only_preserves_excerpt_context_and_citation(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {
        "data": [
            {
                "id": "a",
                "answer": "text",
                "context": "surrounding passage",
                "source_attribution": {"markdown": "citation"},
            }
        ]
    }
    status, payload = _run_search_result(monkeypatch, {"structuredContent": body})
    assert status == 0
    assert payload == body


def test_text_fallback_and_valid_empty_are_successful(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"data": []}
    status, payload = _run_search_result(
        monkeypatch,
        {"content": [{"type": "text", "text": json.dumps(body)}]},
    )
    assert status == 0
    assert payload == body


def test_unknown_shape_is_not_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    status, payload = _run_search_result(
        monkeypatch,
        {"content": [{"type": "text", "text": "unexpected upstream output"}]},
    )
    assert status == 1
    assert payload["error"] == "E_UPSTREAM_SHAPE"


@pytest.mark.parametrize(
    "flags",
    [
        ("--size", "40"),
        ("--recency-bias", "recent"),
        ("--recency-bias", "0"),
    ],
)
def test_invalid_cli_ranges_fail_before_network(flags: tuple[str, str]) -> None:
    r = subprocess.run(
        [sys.executable, str(GP_CLI), "search", "--query", "test", *flags],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2
    assert "error:" in r.stderr


def test_guidepoint_oauth_path_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oauth_mod = _load_module("test_guidepoint_oauth_mod", RESEARCH_SCRIPTS / "guidepoint_mcp_oauth.py")

    monkeypatch.delenv("GUIDEPOINT_TOKENS_FILE", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_HOME", raising=False)
    default_path = oauth_mod.resolve_token_store()
    assert default_path == (
        Path.home() / "Library" / "Application Support" / "Everflow" / "research" / "config" / "guidepoint_mcp_tokens.json"
    ).resolve()

    research_dir = tmp_path / "dalton_research"
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(research_dir))
    assert oauth_mod.resolve_token_store() == (research_dir / "config" / "guidepoint_mcp_tokens.json").resolve()

    override_file = tmp_path / "custom" / "tokens.json"
    monkeypatch.setenv("GUIDEPOINT_TOKENS_FILE", str(override_file))
    assert oauth_mod.resolve_token_store() == override_file.resolve()


def test_gp_search_and_data_gateway_default_to_research_host_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    for key in (
        "DALTON_RESEARCH_HOST_ENV_FILE",
        "DALTON_GUIDEPOINT_MCP_URL",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_PORT",
    ):
        monkeypatch.delenv(key, raising=False)

    dg = _load_module("test_dg_default_url_mod", RESEARCH_SCRIPTS / "data_gateway.py")
    assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:8951/mcp/guidepoint"
    assert gp._resolve_base_url() == "http://127.0.0.1:8951/mcp/guidepoint"

    monkeypatch.setenv("DALTON_RESEARCH_HOST_PORT", "19951")
    assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:19951/mcp/guidepoint"
    assert gp._resolve_base_url() == "http://127.0.0.1:19951/mcp/guidepoint"

    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:18951/")
    assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:18951/mcp/guidepoint"
    assert gp._resolve_base_url() == "http://127.0.0.1:18951/mcp/guidepoint"

    if not Path("/.dockerenv").exists():
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://host.docker.internal:18951/")
        assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:18951/mcp/guidepoint"
        assert gp._resolve_base_url() == "http://127.0.0.1:18951/mcp/guidepoint"

    # Legacy DALTON_GUIDEPOINT_MCP_URL is ignored; endpoint always derives from research-host URL
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:18951/")
    monkeypatch.setenv("DALTON_GUIDEPOINT_MCP_URL", "http://127.0.0.1:18999/override")
    assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:18951/mcp/guidepoint"
    assert gp._resolve_base_url() == "http://127.0.0.1:18951/mcp/guidepoint"


def test_gp_search_and_data_gateway_read_research_host_env_not_legacy_bridge_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dg = _load_module("test_dg_host_env_mod", RESEARCH_SCRIPTS / "data_gateway.py")
    fake_home = tmp_path / "home"
    cfg_dir = fake_home / ".config" / "dalton"
    cfg_dir.mkdir(parents=True)
    legacy_env = cfg_dir / "researchdata-bridge.env"
    legacy_env.write_text(
        "DALTON_RESEARCH_HOST_URL=http://127.0.0.1:18960\n"
        "DALTON_RESEARCH_HOST_TOKEN=legacy-tok\n"
        "DALTON_HOST_DIRECT_PAUSED=1\n",
        encoding="utf-8",
    )
    host_env = cfg_dir / "research-host.env"
    host_env.write_text(
        "DALTON_RESEARCH_HOST_URL=http://127.0.0.1:18951\n"
        "DALTON_RESEARCH_HOST_TOKEN=host-tok\n",
        encoding="utf-8",
    )
    override_host_env = tmp_path / "custom-research-host.env"
    override_host_env.write_text(
        "DALTON_RESEARCH_HOST_URL=http://127.0.0.1:18952\n"
        "DALTON_RESEARCH_HOST_TOKEN=override-tok\n"
        "DALTON_HOST_DIRECT_PAUSED=1\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(legacy_env))
    monkeypatch.setenv("DALTON_MAINTENANCE_ADMISSION_FILE", str(tmp_path / "missing-gate.json"))
    for key in (
        "DALTON_RESEARCH_HOST_ENV_FILE",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_PORT",
        "DALTON_GUIDEPOINT_MCP_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_HOST_DIRECT_PAUSED",
        "DALTON_BRIDGE_INTERNAL_CALL",
        "DALTON_OPS_CONTROLLED_PROBE",
    ):
        monkeypatch.delenv(key, raising=False)

    # Default ~/.config/dalton/research-host.env is read; researchdata-bridge.env is ignored
    assert gp._resolve_base_url() == "http://127.0.0.1:18951/mcp/guidepoint"
    assert gp._resolve_host_token() == "host-tok"
    assert gp._is_host_direct_paused() is False
    assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:18951/mcp/guidepoint"
    assert dg._resolve_research_host_token() == "host-tok"
    assert dg._is_host_direct_paused() is False

    # DALTON_RESEARCH_HOST_ENV_FILE override is honored
    monkeypatch.setenv("DALTON_RESEARCH_HOST_ENV_FILE", str(override_host_env))
    assert gp._resolve_base_url() == "http://127.0.0.1:18952/mcp/guidepoint"
    assert gp._resolve_host_token() == "override-tok"
    assert gp._is_host_direct_paused() is True
    assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:18952/mcp/guidepoint"
    assert dg._resolve_research_host_token() == "override-tok"
    assert dg._is_host_direct_paused() is True

    # Process environment still takes precedence over research-host.env; legacy override stays ignored
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:18999")
    monkeypatch.setenv("DALTON_GUIDEPOINT_MCP_URL", "http://127.0.0.1:18943/mcp")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "env-tok")
    assert gp._resolve_base_url() == "http://127.0.0.1:18999/mcp/guidepoint"
    assert gp._resolve_host_token() == "env-tok"
    assert dg._resolve_guidepoint_mcp_url() == "http://127.0.0.1:18999/mcp/guidepoint"
    assert dg._resolve_research_host_token() == "env-tok"
