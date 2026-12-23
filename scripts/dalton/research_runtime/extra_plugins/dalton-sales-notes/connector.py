"""Research-host connector entrypoint for ``dalton-sales-notes``."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from host_connectors.library_connectors import (
    SalesNotesConnector,
    get_shared_market_digest_store,
)
from src.dalton.capabilities import CapabilityId


def register(registry: Any, config: Any) -> None:
    md_store = get_shared_market_digest_store(
        Path(config.data_root),
        code_root=getattr(config, "code_root", None),
    )
    sn_conn = SalesNotesConnector(md_store)
    registry.register_connector(sn_conn)
    registry.register_ingest("sales-notes", CapabilityId.SALES_NOTES, md_store.ingest_sales_note)

    async def _sn_search(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            md_store.query,
            "sales-notes",
            "search",
            query=query,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _sn_list(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            md_store.query,
            "sales-notes",
            "list",
            query=query or None,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _sn_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(md_store.read, "sales-notes", document, params)
        except ValueError as exc:
            return {"ok": False, "status": "error", "error": str(exc)}

    registry.register_federated_source(
        "sales-notes",
        CapabilityId.SALES_NOTES,
        search_fn=_sn_search,
        list_fn=_sn_list,
        allowed_params=frozenset({"sender", "layer", "search_mode", "media"}),
        prefixes=("mail", "digest"),
        top_level_block=False,
        fuse_local=True,
        provenance_identity="internal_note",
        external_readable=True,
    )
    registry.register_prefix_reader("mail", CapabilityId.SALES_NOTES, _sn_read, source_id="sales-notes")
    registry.register_prefix_reader("digest", CapabilityId.SALES_NOTES, _sn_read, source_id="sales-notes")
