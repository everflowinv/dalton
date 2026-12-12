"""Unit tests for `src/dalton/research_host/federated.py`."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.connector_registry import ConnectorRegistry
from src.dalton.research_host.federated import FederatedResearchConnector
from src.dalton.research_host.wiki_store import OpenWikiStore


@pytest.mark.asyncio
async def test_federated_search_preserves_alphaengine_pagination_fields(
    tmp_path: Path,
) -> None:
    """`FederatedResearchConnector` preserves `cursor`, `has_more`, and `total_upstream` under `alphaengine`."""
    reg = ConnectorRegistry()
    wiki_store = OpenWikiStore(tmp_path / "fed_data")

    async def _ae_leg_proto(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        raise NotImplementedError

    ae_leg_double = create_autospec(
        _ae_leg_proto,
        return_value={
            "ok": True,
            "status": "ok",
            "results": [{"doc_id": "ae-100", "title": "Page 1 Note"}],
            "count": 1,
            "cursor": "cur-page-2",
            "has_more": True,
            "total_upstream": 42,
        },
    )

    reg.register_federated_source(
        "alphaengine",
        CapabilityId.ALPHAENGINE,
        search_fn=ae_leg_double,
        top_level_block=True,
        fuse_local=False,
        provenance_identity="internal_note",
        external_readable=True,
    )
    fed = FederatedResearchConnector(reg, wiki_store, fanout_grace_s=5.0)
    fed_res = await fed.call_tool(
        "search",
        {"query": "NVDA", "limit": 5},
        active_caps=frozenset({CapabilityId.ALPHAENGINE}),
    )
    assert fed_res["ok"] is True
    assert fed_res["alphaengine"]["cursor"] == "cur-page-2"
    assert fed_res["alphaengine"]["has_more"] is True
    assert fed_res["alphaengine"]["total_upstream"] == 42
    ae_leg_double.assert_awaited_once()
