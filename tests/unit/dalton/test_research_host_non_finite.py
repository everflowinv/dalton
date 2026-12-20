"""Unit tests verifying research host replaces NaN / ±Infinity with JSON null."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

from fastapi.testclient import TestClient

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.app import (
    ResearchHostConfig,
    ResearchHostRuntime,
    create_app,
)
from src.dalton.research_host.connector_registry import ResearchConnector

MCP_TOKEN = "test-mcp-token"
ADMIN_TOKEN = "test-admin-token"


def _make_runtime(tmp_path: Path) -> ResearchHostRuntime:
    cfg = ResearchHostConfig(data_root=tmp_path, mcp_token=MCP_TOKEN, admin_token=ADMIN_TOKEN)
    return ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: frozenset({CapabilityId.COMPANY_WIKI}),
    )


def _sample_non_finite_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "pe": float("nan"),
        "pb": float("inf"),
        "chg": float("-inf"),
        "price": 12.5,
        "rows": [
            {"code": "0700.HK", "ratio": float("nan"), "vals": [1.0, float("inf"), float("-inf")]},
            (float("nan"), 2),
        ],
    }


def _assert_sanitized(data: dict[str, Any]) -> None:
    assert data["ok"] is True
    assert data["pe"] is None
    assert data["pb"] is None
    assert data["chg"] is None
    assert data["price"] == 12.5
    assert data["rows"] == [
        {"code": "0700.HK", "ratio": None, "vals": [1.0, None, None]},
        [None, 2],
    ]


def test_mcp_endpoint_replaces_non_finite_floats_with_null(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    connector = create_autospec(ResearchConnector, instance=True)
    connector.route_id = "probe"
    connector.server_name = "hk-cn-probe"
    connector.required_capabilities = (CapabilityId.COMPANY_WIKI,)
    connector.require_all_capabilities = False
    connector.external_readable = True
    connector.list_tools.return_value = []
    connector.call_tool.return_value = _sample_non_finite_payload()
    rt.registry.register_connector(connector)

    client = TestClient(create_app(runtime=rt))
    resp = client.post(
        "/mcp/probe",
        headers={"Authorization": f"Bearer {MCP_TOKEN}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "quote", "arguments": {"symbol": "0700.HK"}},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    result = body["result"]
    _assert_sanitized(result["structuredContent"])
    text_parsed = json.loads(result["content"][0]["text"])
    _assert_sanitized(text_parsed)
    assert "NaN" not in result["content"][0]["text"]
    assert "Infinity" not in result["content"][0]["text"]


def test_ingest_and_internal_routes_replace_non_finite_floats_with_null(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)

    async def _ingest_proto(_body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise NotImplementedError

    async def _internal_tuple_proto(_body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise NotImplementedError

    async def _internal_dict_proto(_body: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    rt.registry.register_ingest(
        "probe_ingest",
        CapabilityId.COMPANY_WIKI,
        create_autospec(_ingest_proto, return_value=(200, _sample_non_finite_payload())),
    )
    rt.registry.register_internal_route(
        "POST",
        "probe/tuple",
        CapabilityId.COMPANY_WIKI,
        create_autospec(_internal_tuple_proto, return_value=(200, _sample_non_finite_payload())),
    )
    rt.registry.register_internal_route(
        "POST",
        "probe/dict",
        CapabilityId.COMPANY_WIKI,
        create_autospec(_internal_dict_proto, return_value=_sample_non_finite_payload()),
    )

    client = TestClient(create_app(runtime=rt))
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    for path in ("/ingest/probe_ingest", "/internal/probe/tuple", "/internal/probe/dict"):
        resp = client.post(path, headers=headers, json={})
        assert resp.status_code == 200, path
        _assert_sanitized(resp.json())
