"""High-level capability fingerprint and public payload builders."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

from src.dalton.capability_parts.eval import (
    active_feature_skill,
    effective_capabilities,
    get_connector_providers_summary,
)
from src.dalton.capability_parts.plugins import _is_declaration_enabled
from src.dalton.capability_parts.specs import CapabilityId
from src.dalton.profile import resolve_profile

def _serialize_plugin_declarations_for_fingerprint(decls: Iterable[Any]) -> str:
    """Return deterministic compact JSON for all enabled built-in and extra plugin declarations."""
    entries: list[dict[str, Any]] = []
    for decl in sorted(decls, key=lambda d: (str(d.plugin_name), str(d.dir_name))):
        rc = decl.research_connector
        entries.append(
            {
                "plugin_name": decl.plugin_name,
                "is_builtin": decl.is_builtin,
                "capability_declared": decl.capability_declared,
                "capabilities": list(decl.capabilities) if decl.capabilities is not None else None,
                "connector_tier": decl.connector_tier,
                "trusted_provenance_servers": sorted(decl.trusted_provenance_servers),
                "mcp_servers": sorted(decl.mcp_servers),
                "required_any_tools": list(decl.required_any_tools),
                "research_connector": (
                    {
                        "route_id": rc.route_id,
                        "server_name": rc.server_name,
                        "role": rc.role,
                        "prefixes": list(rc.prefixes),
                        "probe_operation": rc.probe_operation,
                        "image_source": rc.image_source,
                        "route_aliases": list(rc.route_aliases),
                        "source_requires_host": rc.source_requires_host,
                        **({"supplemental": True} if rc.supplemental else {}),
                    }
                    if rc is not None
                    else None
                ),
                "data_map": [
                    {
                        "id": dm.id,
                        "category": dm.category,
                        "title": dm.title,
                        "rules": dm.rules,
                        "description": dm.description,
                        "include_in_all": dm.include_in_all,
                        "order": dm.order,
                        "core_section2": dm.core_section2,
                        "listed": dm.listed,
                        "alt_data_secondary": dm.alt_data_secondary,
                        "probe": (
                            {
                                "target": dm.probe.target,
                                "operation": dm.probe.operation,
                                "args": dict(dm.probe.args),
                                "window_days": dm.probe.window_days,
                                "unprobed_reason": dm.probe.unprobed_reason,
                                "require_non_empty": dm.probe.require_non_empty,
                                "expand_when_undated": dm.probe.expand_when_undated,
                            }
                            if dm.probe is not None
                            else None
                        ),
                    }
                    for dm in decl.data_map
                ],
                **(
                    {"image_source": True, "image_source_id": decl.effective_image_source_id}
                    if decl.effective_image_source_id
                    else {}
                ),
            }
        )
    return json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def capabilities_fingerprint(
    capabilities: frozenset[CapabilityId] | None = None,
) -> str:
    """Return a deterministic 16-char hex digest of enabled capabilities, providers, and plugin declarations."""
    from src.dalton.plugin_loader import load_plugin_index

    active = effective_capabilities() if capabilities is None else capabilities
    canonical_caps = ",".join(sorted(cap.value for cap in active))
    providers = get_connector_providers_summary()
    canonical_providers = ",".join(
        f"{name}:{int(bool(info.get('ready')))}:{int(bool(info.get('event_credentials_ready', False)))}:{int(bool(info.get('langsmith_tracing_enabled', False)))}"
        for name, info in sorted(providers.items())
    )
    canonical = f"{canonical_caps}|connectors={canonical_providers}"
    idx = load_plugin_index()
    enabled_decls = [
        decl
        for decl in idx.valid_declarations(dalton_only=True)
        if _is_declaration_enabled(
            decl,
            capabilities=active,
            index=idx,
            for_source_visibility=True,
        )
    ]
    if enabled_decls:
        canonical_plugins = _serialize_plugin_declarations_for_fingerprint(enabled_decls)
        canonical = f"{canonical}|plugins={canonical_plugins}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def get_capabilities_payload() -> dict[str, Any]:
    """Build the read-only ``GET /api/v1/dalton/capabilities`` response payload."""
    from src.config.env import LANGALPHA_DATA_ENABLED
    from src.config.features import system_flag
    from src.dalton.plugin_loader import load_declared_bot_presets
    from src.dalton.settings import (
        get_brand_name,
        is_artifact_publishing_enabled,
        is_computer_cli_tokens_enabled,
    )

    profile = resolve_profile()
    caps = effective_capabilities(profile=profile)
    brand_name = get_brand_name()
    connector_providers = get_connector_providers_summary()
    return {
        "profile": profile.value,
        "capabilities": sorted(cap.value for cap in caps),
        "connector_providers": connector_providers,
        "fingerprint": capabilities_fingerprint(caps),
        "brand_name": brand_name,
        "brand": {
            "name": brand_name,
        },
        "ticker_logos": bool(LANGALPHA_DATA_ENABLED),
        "market_enabled": True,
        # File and chart comments share the publishing switch; the UI hides them when off.
        "artifact_comments": bool(is_artifact_publishing_enabled()),
        # Per-computer CLI tokens (`la` in sandbox); hides CLI-dependent agent actions when off.
        "computer_cli_tokens": bool(is_computer_cli_tokens_enabled()),
        # Completed-run delivery-failure dismiss is backed by Dalton's execution delivery hook.
        "delivery_dismiss_supported": True,
        # The skill the chat's market-watch toggle sends, from the skills' declared feature.
        "market_watch_skill": active_feature_skill("market_watch"),
        # Plugin-declared bot creation presets (empty when bots feature is off).
        "bot_presets": load_declared_bot_presets() if system_flag("bots").enabled else [],
    }

