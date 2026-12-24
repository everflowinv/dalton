"""One-sided date ranges and argument refusals on AlphaEngine's library search."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

RUNTIME_DIR = str(Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime")
if RUNTIME_DIR not in sys.path:
    sys.path.insert(0, RUNTIME_DIR)

from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from src.dalton.capabilities import CapabilityId  # noqa: E402
from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity  # noqa: E402


async def _search(tmp_path: Path, arguments: dict[str, Any], result: dict[str, Any]) -> tuple[dict, dict]:
    sent: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content)["params"]["arguments"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "cache.sqlite",
        usage_file=tmp_path / "usage.json",
        alphaengine_usage_file=tmp_path / "usage.jsonl",
        query_log_dir=tmp_path / "qlog",
        http_client_factory=lambda **kw: httpx.AsyncClient(**{**kw, "transport": httpx.MockTransport(handler)}),
    )
    ae.initialize()
    token = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u1", tier="internal"))
    try:
        res = await ae.call_tool("search_library", arguments, active_caps=frozenset({CapabilityId.ALPHAENGINE}))
    finally:
        CURRENT_CALLER_IDENTITY.reset(token)
        ae.release_owner_lock()
    return res, sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"start": "2026-08-01"}, ("2026-08-01", "2026-12-24")),
        ({"end": "2026-12-20"}, ("2025-11-15", "2026-12-20")),
        ({"start": "2026-08-01", "end": "2026-09-01"}, ("2026-08-01", "2026-09-01")),
        ({}, (None, None)),
    ],
)
async def test_a_one_sided_range_is_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: dict[str, str], expected: tuple[str | None, str | None]
) -> None:
    from host_connectors import alphaengine

    today = create_autospec(alphaengine._ae_cache.default_bridge_today, return_value="2026-12-24")
    monkeypatch.setattr(alphaengine._ae_cache, "default_bridge_today", today)
    ok = {"structuredContent": {"results": [], "count": 0, "has_more": False}, "isError": False}
    res, sent = await _search(tmp_path, {"query": "NVIDIA", **given}, ok)
    assert res["ok"] is True
    assert (sent.get("date_from"), sent.get("date_to")) == expected


@pytest.mark.asyncio
async def test_a_date_refusal_reaches_the_caller_and_a_category_one_does_not(tmp_path: Path) -> None:
    async def refused_with(text: str) -> dict[str, Any]:
        refused = {"content": [{"type": "text", "text": text}], "isError": True}
        return (await _search(tmp_path, {"query": "NVIDIA", "start": "2026-13-01"}, refused))[0]

    text = "E_BAD_DATE: 2026-13-01，格式应为 YYYY-MM-DD"
    res = await refused_with(text)
    assert (res["ok"], res["error_code"], res["error"]) == (False, "invalid_arguments", text)
    # It lists every category, the ones external members are not offered too.
    res = await refused_with("E_BAD_CATEGORY: x，应为 personal_meetings")
    assert res["ok"] is False and "personal_meetings" not in res["error"]
