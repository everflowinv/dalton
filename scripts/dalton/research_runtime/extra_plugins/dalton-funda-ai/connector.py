"""Research-host connector entrypoint for ``dalton-funda-ai``."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from host_connectors.library_connectors import FundaAiConnector
from src.dalton.capabilities import CapabilityId


def register(registry: Any, config: Any) -> None:
    funda_conn = FundaAiConnector(Path(config.data_root))
    registry.register_connector(funda_conn)

    async def _funda_search(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            funda_conn.query,
            "search",
            query=query,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _funda_list(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            funda_conn.query,
            "list",
            query=query or None,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _funda_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(funda_conn.query, "read", document=document, params=params)

    registry.register_federated_source(
        "funda-ai",
        CapabilityId.FUNDA_AI,
        search_fn=_funda_search,
        list_fn=_funda_list,
        allowed_params=frozenset({"sender", "search_mode", "media"}),
        prefixes=("funda",),
        top_level_block=False,
        fuse_local=True,
        provenance_identity="internal_note",
        external_readable=True,
    )
    registry.register_prefix_reader("funda", CapabilityId.FUNDA_AI, _funda_read, source_id="funda-ai")
