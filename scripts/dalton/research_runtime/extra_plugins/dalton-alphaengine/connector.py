"""Research-host connector entrypoint for ``dalton-alphaengine``."""

from __future__ import annotations

import os
from typing import Any

from host_connectors.alphaengine import AlphaEngineConnector, DEFAULT_ALPHAENGINE_UPSTREAM_URL
from host_connectors.bridge_alphaengine_proxy import (
    ALPHAENGINE_ALLOWED_PARAMS,
    read_alphaengine_usage_today,
)
from host_connectors.shared_runtime import resolve_bridge_usage_file
from src.dalton.capabilities import CapabilityId


def register(registry: Any, config: Any) -> None:
    cfg_env = getattr(config, "environ", None) or os.environ
    code_root = getattr(config, "code_root", None)
    usage_file = resolve_bridge_usage_file(cfg_env, config)
    ae_upstream_url = str(
        cfg_env.get("DALTON_ALPHAENGINE_MCP_URL") or DEFAULT_ALPHAENGINE_UPSTREAM_URL
    ).strip()
    ae_ownership_raw = (
        str(cfg_env.get("DALTON_ALPHAENGINE_OWNERSHIP_FILE") or "").strip()
        or str(cfg_env.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
        or None
    )
    ae_conn = AlphaEngineConnector(
        usage_file=usage_file,
        ownership_file=ae_ownership_raw,
        upstream_url=ae_upstream_url,
        code_root=code_root,
        quota_resolver=registry.quota_resolver,
        environ=cfg_env,
    )
    ae_conn.initialize_from_ownership(timeout_s=2.0)
    registry.register_connector(ae_conn)
    registry.register_health_probe("alphaengine", ae_conn.health)
    registry.register_lock_handoff(
        "alphaengine",
        ae_conn.handle_acquire_lock,
        capability=CapabilityId.ALPHAENGINE,
    )
    registry.register_lock_prepare_handoff(
        "alphaengine",
        CapabilityId.ALPHAENGINE,
        ae_conn.handle_prepare_handoff,
    )
    registry.register_shutdown_hook(ae_conn.shutdown)

    async def _ae_federated_leg(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        if ae_conn.lock_held and not ae_conn.standby:
            return await ae_conn.call_tool(
                "search_library",
                {
                    "query": query,
                    "start": start,
                    "end": end,
                    "limit": min(max(1, int(limit)), 50),
                    "params": params,
                },
                active_caps=frozenset({CapabilityId.ALPHAENGINE}),
                caller_key=caller_key,
            )
        return {
            "ok": False,
            "status": "standby",
            "error_code": "lock_not_acquired",
            "reason": "AlphaEngine connector is in standby (lock not acquired)",
            "results": [],
            "count": 0,
        }

    if ae_conn.lock_held:
        registry.register_federated_source(
            "alphaengine",
            CapabilityId.ALPHAENGINE,
            search_fn=_ae_federated_leg,
            allowed_params=ALPHAENGINE_ALLOWED_PARAMS,
            top_level_block=True,
            fuse_local=False,
            provenance_identity="internal_note",
            external_readable=True,
        )

    effective_usage_file = usage_file or ae_conn.usage_file
    registry.register_health_field(
        "alphaengine_usage",
        lambda _caps, uf=effective_usage_file: read_alphaengine_usage_today(uf),
        capability=CapabilityId.ALPHAENGINE,
    )
    registry.register_health_probe(
        "alphaengine_usage",
        lambda uf=effective_usage_file: read_alphaengine_usage_today(uf),
    )
