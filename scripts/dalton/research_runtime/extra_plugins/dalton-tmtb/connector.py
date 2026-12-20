"""Research-host connector entrypoint for ``dalton-tmtb``."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from host_connectors.library_connectors import (
    TmtbConnector,
    get_shared_market_digest_store,
)
from src.dalton.capabilities import CapabilityId


def register(registry: Any, config: Any) -> None:
    md_store = get_shared_market_digest_store(
        Path(config.data_root),
        code_root=getattr(config, "code_root", None),
    )
    tmtb_conn = TmtbConnector(md_store)
    registry.register_connector(tmtb_conn)

    async def _tmtb_search(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            md_store.query,
            "tmtb",
            "search",
            query=query,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _tmtb_list(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            md_store.query,
            "tmtb",
            "list",
            query=query or None,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _tmtb_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(md_store.read, "tmtb", document, params)

    registry.register_federated_source(
        "tmtb",
        CapabilityId.TMTB,
        search_fn=_tmtb_search,
        list_fn=_tmtb_list,
        allowed_params=frozenset({"sender", "search_mode", "media"}),
        prefixes=("tmtb",),
        top_level_block=False,
        fuse_local=True,
        provenance_identity="internal_note",
        external_readable=True,
    )
    registry.register_prefix_reader("tmtb", CapabilityId.TMTB, _tmtb_read, source_id="tmtb")
