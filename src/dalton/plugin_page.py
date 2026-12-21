"""Plugin page: list only the MCP entries a reader can open.

A built-in server that startup disabled (for example, its deployment key is
missing) has no row on the MCP tab, so its entry on a plugin card would lead
nowhere. Runs after every visibility filter, so it only trims the entries of
cards that are already shown and never decides whether a card is listed.
"""

from __future__ import annotations

from collections.abc import Sequence

from src.server.models.plugin import PluginInfo
from src.server.services.mcp_config import builtin_names


def drop_unopenable_mcp_refs(plugins: Sequence[PluginInfo]) -> list[PluginInfo]:
    enabled = builtin_names(enabled_only=True)
    return [
        p.model_copy(
            update={
                "components": [
                    c for c in p.components if c.kind != "mcp" or c.name in enabled
                ]
            }
        )
        for p in plugins
    ]
