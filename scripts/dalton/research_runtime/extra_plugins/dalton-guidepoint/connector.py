"""Research-host connector entrypoint for ``dalton-guidepoint``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from host_connectors.guidepoint import (
    GuidepointConnector,
    GuidepointTokenManager,
    resolve_guidepoint_tokens_file,
)
from src.dalton.capabilities import CapabilityId


def register(registry: Any, config: Any) -> None:
    cfg_env = getattr(config, "environ", None) or os.environ
    data_root = Path(config.data_root)
    gp_token_file = resolve_guidepoint_tokens_file(data_root=data_root, environ=cfg_env)
    gp_ownership_raw = str(cfg_env.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip() or None
    gp_manager = GuidepointTokenManager(
        gp_token_file,
        client_id=str(cfg_env.get("GUIDEPOINT_CLIENT_ID") or os.environ.get("GUIDEPOINT_CLIENT_ID", "")),
        client_secret=str(
            cfg_env.get("GUIDEPOINT_CLIENT_SECRET") or os.environ.get("GUIDEPOINT_CLIENT_SECRET", "")
        ),
        ownership_file=gp_ownership_raw,
    )
    gp_manager.initialize_from_ownership(timeout_s=2.0)
    gp_conn = GuidepointConnector(gp_manager)
    registry.register_connector(gp_conn)
    registry.register_health_probe("guidepoint", gp_manager.health)
    registry.register_lock_handoff(
        "guidepoint",
        gp_manager.acquire_lock_for_handoff,
        capability=CapabilityId.GUIDEPOINT,
    )
    registry.register_shutdown_hook(gp_manager.release_owner_lock)

    async def _gp_search_leg(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        return await gp_conn.call_tool(
            "search_library",
            {"query": query, "start": start, "end": end, "limit": min(limit, 30), "params": params},
            active_caps=frozenset({CapabilityId.GUIDEPOINT}),
            caller_key=caller_key,
        )

    registry.register_federated_source(
        "guidepoint",
        CapabilityId.GUIDEPOINT,
        search_fn=_gp_search_leg,
        allowed_params=frozenset({"size", "keywords", "recency_bias", "start_date", "end_date"}),
        top_level_block=True,
        fuse_local=False,
        provenance_identity="expert",
        external_readable=True,
    )
