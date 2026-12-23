"""Sidecar data files shipped beside specific built-in MCP server entrypoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

MCP_SERVER_SIDECAR_FILES: dict[str, tuple[str, ...]] = {
    "dalton_sec_mcp_server.py": ("dalton_sec_issuer_map.py", "sec_issuer_map.json"),
    "dalton_dev_ecosystem_mcp_server.py": ("github_collector.py", "reading_guide.py"),
}


def collect_mcp_server_sidecars(
    sources: dict[str, Path],
    entry_path: Path,
    *,
    server_name: str,
    logger: Any,
) -> None:
    """Register sidecar files living beside ``entry_path`` into ``sources``."""
    for sidecar_name in MCP_SERVER_SIDECAR_FILES.get(entry_path.name, ()):
        sidecar_path = entry_path.with_name(sidecar_name)
        if not sidecar_path.is_file():
            continue
        first_sidecar = sources.setdefault(sidecar_name, sidecar_path)
        if first_sidecar != sidecar_path:
            logger.error(
                f"MCP server sidecar files collide in the sandbox: {first_sidecar} and "
                f"{sidecar_path} both stage as {sidecar_name}",
                server=server_name,
            )
