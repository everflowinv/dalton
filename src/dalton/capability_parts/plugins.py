"""Plugin declaration gating, conflict tracking, and MCP/research-source filters."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Any, TypeVar

from src.dalton.capability_parts.eval import (
    effective_capabilities,
    is_batch3_connectors_enabled,
)
from src.dalton.capability_parts.specs import (
    INTERNAL_RESEARCH_CAPABILITIES,
    UPSTREAM_RESEARCH_BUNDLE_NAME,
    CapabilityId,
)
from src.dalton.profile import DeploymentProfile

logger = logging.getLogger("src.dalton.capabilities")
_ServerT = TypeVar("_ServerT")

def has_any_research_connector_capability(
    capabilities: frozenset[CapabilityId] | None = None,
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
) -> bool:
    """Return True iff at least one internal research source capability or extra research connector is enabled."""
    active = (
        effective_capabilities(profile=profile, environ=environ)
        if capabilities is None
        else capabilities
    )
    if any(cap in active for cap in INTERNAL_RESEARCH_CAPABILITIES):
        return True
    return bool(
        extra_research_connector_specs(
            capabilities=active,
            profile=profile,
            environ=environ,
            index=index,
            research_host_configured=research_host_configured,
        )
    )


_EXTRA_PLUGIN_REGISTRATION_CONFLICTS: dict[Path, tuple[str, ...]] = {}


def _canonical_extra_plugin_dir(plugin_dir: Path | str) -> Path:
    path = Path(plugin_dir).expanduser()
    try:
        return path.resolve()
    except OSError:
        return path


def mark_extra_plugin_registration_conflict(
    plugin_dir: Path | str,
    conflicts: Iterable[str] = (),
) -> None:
    """Record an extra plugin rejected during research-host connector registration."""
    _EXTRA_PLUGIN_REGISTRATION_CONFLICTS[_canonical_extra_plugin_dir(plugin_dir)] = tuple(
        str(item) for item in conflicts if str(item)
    )


def clear_extra_plugin_registration_conflicts(
    plugin_dirs: Iterable[Path | str] | None = None,
) -> None:
    """Clear recorded research-host registration conflicts for ``plugin_dirs`` (or all if ``None``)."""
    if plugin_dirs is None:
        _EXTRA_PLUGIN_REGISTRATION_CONFLICTS.clear()
        return
    for plugin_dir in plugin_dirs:
        _EXTRA_PLUGIN_REGISTRATION_CONFLICTS.pop(_canonical_extra_plugin_dir(plugin_dir), None)


def is_extra_plugin_registration_conflicted(spec: Any) -> bool:
    """Return True if ``spec`` was rejected during research-host connector registration."""
    plugin_dir = getattr(spec, "plugin_dir", None)
    if plugin_dir is None:
        return False
    return _canonical_extra_plugin_dir(plugin_dir) in _EXTRA_PLUGIN_REGISTRATION_CONFLICTS


def _is_declaration_enabled(
    decl: Any,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
    for_source_visibility: bool = False,
) -> bool:
    """Evaluate whether one ``PluginDeclaration`` is enabled (single canonical entry point)."""
    from src.dalton.plugin_loader import evaluate_declaration_switch

    if not decl.is_valid:
        # Preserve upstream Bundle(readable=False) ComponentOwners disable-protection for unreadable built-ins without ai.dalton.
        if (
            not for_source_visibility
            and decl.is_builtin
            and not decl.manifest_readable
            and not decl.has_dalton_extension
        ):
            return True
        return False

    if not decl.is_builtin and is_extra_plugin_registration_conflicted(decl):
        return False

    if not decl.has_dalton_extension:
        if not decl.is_builtin or for_source_visibility:
            return False
        if is_upstream_research_bundle_name(decl.plugin_name) or is_upstream_research_bundle_name(
            decl.dir_name
        ):
            return is_upstream_research_skills_enabled(
                capabilities=capabilities,
                profile=profile,
                environ=environ,
            )
        return True

    rc = decl.research_connector
    if not decl.is_builtin and decl.connector_tier == "research_host" and rc is not None:
        if rc.entrypoint is None or not rc.entrypoint.is_file():
            return False

    if for_source_visibility:
        requires_host = (rc is not None and rc.source_requires_host) or (
            not decl.capability_declared and decl.connector_tier == "research_host"
        )
        if requires_host:
            host_ready = (
                is_batch3_connectors_enabled(profile=profile, environ=environ)
                if research_host_configured is None
                else research_host_configured
            )
            if not host_ready:
                return False
    elif decl.connector_tier == "research_host":
        host_ready = (
            is_batch3_connectors_enabled(profile=profile, environ=environ)
            if research_host_configured is None
            else research_host_configured
        )
        if not host_ready:
            return False

    if (
        not for_source_visibility
        and decl.is_builtin
        and rc is not None
        and rc.route_id == "federated"
    ):
        return has_any_research_connector_capability(
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=index,
            research_host_configured=research_host_configured,
        )

    if (
        not for_source_visibility
        and decl.is_builtin
        and decl.capabilities == (CapabilityId.CHANNEL_DISCORD.value,)
    ):
        if not is_discord_history_connector_url_valid(profile=profile, environ=environ):
            return False

    active = (
        effective_capabilities(profile=profile, environ=environ)
        if capabilities is None
        else capabilities
    )
    return evaluate_declaration_switch(
        decl,
        active_capabilities=active,
        profile=profile,
        environ=environ,
    )


def is_bundle_enabled(
    bundle_or_path: Any,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
) -> bool:
    """Evaluate whether a bundle instance, directory path, or ``PluginDeclaration`` is enabled."""
    from src.dalton.plugin_loader import PluginDeclaration, load_plugin_index

    idx = load_plugin_index(environ=environ) if index is None else index
    if isinstance(bundle_or_path, PluginDeclaration):
        decl: PluginDeclaration | None = bundle_or_path
    else:
        raw_path = (
            bundle_or_path
            if isinstance(bundle_or_path, (Path, str))
            else getattr(bundle_or_path, "path", None)
        )
        decl = idx.get_by_path(raw_path) if raw_path is not None else None
        if decl is None:
            # A bundle the index has not seen (one upstream adds, a test's
            # folder) follows the name check, which leaves unknown names on.
            if isinstance(bundle_or_path, (Path, str)):
                fallback_name = Path(bundle_or_path).name
            else:
                fallback_name = getattr(bundle_or_path, "package", None) or getattr(
                    bundle_or_path, "name", None
                )
            if fallback_name:
                return is_bundled_plugin_enabled_by_capability(
                    str(fallback_name),
                    capabilities=capabilities,
                    profile=profile,
                    environ=environ,
                    index=idx,
                    research_host_configured=research_host_configured,
                )
    if decl is None:
        return False
    return _is_declaration_enabled(
        decl,
        capabilities=capabilities,
        profile=profile,
        environ=environ,
        index=idx,
        research_host_configured=research_host_configured,
    )


def enabled_extra_plugin_dalton_specs(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
) -> tuple[Any, ...]:
    """Return all currently enabled extra plugin declarations from ``PluginIndex``."""
    from src.dalton.plugin_loader import load_plugin_index

    idx = load_plugin_index(environ=environ) if index is None else index
    return tuple(
        decl
        for decl in idx.valid_declarations(extra_only=True, dalton_only=True)
        if _is_declaration_enabled(
            decl,
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=idx,
            research_host_configured=research_host_configured,
        )
    )


def enabled_trusted_provenance_servers(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
) -> frozenset[str]:
    """Return trusted provenance MCP server names owned by enabled built-in and extra plugins."""
    from src.dalton.plugin_loader import load_plugin_index

    active = (
        effective_capabilities(profile=profile, environ=environ)
        if capabilities is None
        else capabilities
    )
    idx = load_plugin_index(environ=environ) if index is None else index
    return frozenset(
        srv
        for srv, owner in idx.by_mcp_server.items()
        if owner.has_dalton_extension
        and srv in owner.trusted_provenance_servers
        and _is_declaration_enabled(
            owner,
            capabilities=active,
            profile=profile,
            environ=environ,
            index=idx,
        )
    )


def extra_internal_library_servers(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    include_supplemental: bool = True,
    index: Any = None,
) -> tuple[str, ...]:
    """Return MCP server names for enabled extra plugins with ``research_connector.role == 'internal_library'``."""
    out: list[str] = []
    seen: set[str] = set()
    for decl in enabled_extra_plugin_dalton_specs(
        capabilities=capabilities,
        profile=profile,
        environ=environ,
        index=index,
    ):
        rc = decl.research_connector
        if rc is not None and rc.role == "internal_library" and rc.server_name:
            if not include_supplemental and rc.supplemental:
                continue
            if rc.server_name not in seen:
                seen.add(rc.server_name)
                out.append(rc.server_name)
    return tuple(out)


def extra_research_connector_specs(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
) -> tuple[Any, ...]:
    """Return enabled extra plugin declarations that declare a ``research_connector`` block."""
    return tuple(
        decl
        for decl in enabled_extra_plugin_dalton_specs(
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=index,
            research_host_configured=research_host_configured,
        )
        if decl.research_connector is not None
    )


def extra_data_map_specs(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
) -> tuple[Any, ...]:
    """Return enabled extra plugin declarations that declare one or more ``data_map`` entries."""
    return tuple(
        decl
        for decl in enabled_extra_plugin_dalton_specs(
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=index,
        )
        if decl.data_map
    )


def enabled_image_source_ids(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
) -> frozenset[str]:
    """Return image source IDs declared by all enabled built-in and extra plugins."""
    from src.dalton.plugin_loader import load_plugin_index

    idx = load_plugin_index(environ=environ) if index is None else index
    ids: set[str] = set()
    for decl in idx.valid_declarations(dalton_only=True):
        src_id = decl.effective_image_source_id
        if not src_id:
            continue
        if _is_declaration_enabled(
            decl,
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=idx,
            research_host_configured=research_host_configured,
        ):
            ids.add(src_id)
    return frozenset(ids)


def is_discord_history_connector_url_valid(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True iff the effective ``DALTON_DISCORD_HISTORY_MCP_URL`` is a valid HTTP(S) URL."""
    from src.dalton.settings import get_dalton_discord_history_mcp_url, is_valid_http_url

    url = get_dalton_discord_history_mcp_url(profile=profile, environ=environ)
    return is_valid_http_url(url)


def is_mcp_server_enabled_by_capability(
    server_name: str | None,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
    require_known: bool = False,
) -> bool:
    """Return True iff the named MCP server is active under capabilities and host configuration."""
    from src.dalton.plugin_loader import load_plugin_index

    cleaned = str(server_name or "").strip()
    if not cleaned:
        return True
    idx = load_plugin_index(environ=environ) if index is None else index
    owner = idx.get_by_mcp_server(cleaned)
    if owner is not None:
        return _is_declaration_enabled(
            owner,
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=idx,
            research_host_configured=research_host_configured,
        )
    if cleaned in idx.pre_claimed_servers:
        return True
    for decl in idx.declarations:
        if not decl.is_valid and cleaned in decl.mcp_servers:
            return False
    return not require_known


def filter_bundled_blueprint_entries(
    raw_bundles: Iterable[Any],
    *,
    include_disabled: bool = False,
) -> list[tuple[Any, list[tuple[str, dict[str, Any]]]]]:
    """Filter bundles and their MCP server dicts once using a shared ``PluginIndex``."""
    from src.dalton.plugin_loader import load_plugin_index

    plugin_index = None if include_disabled else load_plugin_index()
    out: list[tuple[Any, list[tuple[str, dict[str, Any]]]]] = []
    for bundle in raw_bundles:
        if not include_disabled and not is_bundle_enabled(bundle, index=plugin_index):
            continue
        servers = [
            (key, entry)
            for key, entry in bundle.servers.items()
            if isinstance(key, str)
            and isinstance(entry, dict)
            and (
                include_disabled
                or is_mcp_server_enabled_by_capability(key, index=plugin_index)
            )
        ]
        out.append((bundle, servers))
    return out


def is_upstream_research_bundle_name(name: str | None) -> bool:
    """Return True when ``name`` (bundle package name or dir name) identifies ``langalpha-research``."""
    cleaned = str(name or "").strip().replace("_", "-")
    return cleaned == UPSTREAM_RESEARCH_BUNDLE_NAME


def is_upstream_research_skills_enabled(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when the upstream ``langalpha-research`` bundle (and upstream ``onboarding``) is active.

    - Standalone Core (``DALTON_PROFILE=core``): defaults True.
    - Everflow (``DALTON_PROFILE=everflow``): defaults False (overridable via ``DALTON_CAP_UPSTREAM_RESEARCH_SKILLS``).
    """
    if capabilities is not None:
        return CapabilityId.UPSTREAM_RESEARCH_SKILLS in capabilities
    active = effective_capabilities(profile=profile, environ=environ)
    return CapabilityId.UPSTREAM_RESEARCH_SKILLS in active


def is_bundled_plugin_enabled_by_capability(
    bundle_name: str | None,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
    research_host_configured: bool | None = None,
) -> bool:
    """Return True iff the named bundled plugin is active under capabilities and host configuration.

    Resolves the winning bundle instance in ``PluginIndex`` and delegates to ``is_bundle_enabled``.
    """
    from src.dalton.plugin_loader import load_plugin_index

    cleaned = str(bundle_name or "").strip()
    if not cleaned:
        return True
    idx = load_plugin_index(environ=environ) if index is None else index
    decl = idx.get_by_bundle_name(cleaned)
    if decl is not None:
        return _is_declaration_enabled(
            decl,
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=idx,
            research_host_configured=research_host_configured,
        )
    normalized = cleaned.replace("_", "-") if "_" in cleaned else cleaned
    for candidate in idx.declarations:
        if not candidate.is_valid:
            names = {
                candidate.plugin_name,
                candidate.plugin_name.replace("_", "-"),
                candidate.dir_name,
                candidate.dir_name.replace("_", "-"),
            }
            if cleaned in names or normalized in names:
                return False
    if is_upstream_research_bundle_name(cleaned):
        return is_upstream_research_skills_enabled(
            capabilities=capabilities,
            profile=profile,
            environ=environ,
        )
    return True


def filter_mcp_servers_by_capability(
    servers: Iterable[_ServerT],
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> list[_ServerT]:
    """Filter MCPServerConfig objects to those whose required capability is enabled."""
    from src.dalton.plugin_loader import load_plugin_index

    active = effective_capabilities() if capabilities is None else capabilities
    idx = load_plugin_index()
    return [
        srv
        for srv in servers
        if is_mcp_server_enabled_by_capability(
            getattr(srv, "name", None), capabilities=active, index=idx
        )
    ]


def filter_mcp_server_dicts_by_capability(
    servers: Iterable[Mapping[str, Any]] | None,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> list[Mapping[str, Any]]:
    """Filter raw YAML ``mcp.servers`` entries before merge/validation."""
    if not servers:
        return []
    from src.dalton.plugin_loader import load_plugin_index

    active = effective_capabilities() if capabilities is None else capabilities
    idx = load_plugin_index()
    return [
        srv
        for srv in servers
        if not isinstance(srv, Mapping)
        or is_mcp_server_enabled_by_capability(
            srv.get("name"), capabilities=active, index=idx
        )
    ]


def filter_reconnectable_builtin_mcp(failed_servers: Iterable[str] | None) -> set[str]:
    """Filter ``failed_builtin_remote`` server names to those whose capability is enabled.

    Used by ``src/server/app/setup.py`` (`DALTON-HOOK(standalone-core)`) so a
    disabled server such as ``researchdata`` never triggers the background
    ``mcp-builtin-reconnect`` loop in Standalone Core deployments. Preserves
    the original server name string so exact matching against ``MCPConfig.servers``
    stays identical to upstream for names with leading/trailing whitespace.
    """
    if not failed_servers:
        return set()
    from src.dalton.plugin_loader import load_plugin_index

    active = effective_capabilities()
    idx = load_plugin_index()
    eligible: set[str] = set()
    for name in failed_servers:
        if not isinstance(name, str) or not name:
            continue
        if is_mcp_server_enabled_by_capability(name.strip(), capabilities=active, index=idx):
            eligible.add(name)
    return eligible


def filter_reconnect_targets(
    failed_servers: Iterable[str] | None,
    requested: Collection[str] | None = None,
) -> set[str]:
    """Select failed built-in remote servers eligible for background reconnect.

    Applies capability filtering first and, when ``requested`` is provided,
    intersects with ``requested`` so ``reconnect_builtin_remote`` only spawns
    reconnect tasks for enabled servers.
    """
    eligible = filter_reconnectable_builtin_mcp(failed_servers)
    if requested is None:
        return eligible
    allowed = {name for name in requested if isinstance(name, str) and name}
    return eligible & allowed


def start_mcp_builtin_reconnect_task(
    log: logging.Logger | None = None,
) -> asyncio.Task[None] | None:
    """Start the background ``mcp-builtin-reconnect`` task only for enabled failed servers.

    Called from ``src/server/app/setup.py`` via a single ``DALTON-HOOK(standalone-core)``
    delegation line so startup gating, filtered target hand-off, and logging live in Dalton.
    """
    from harness.core.mcp_registry import get_global_registry, reconnect_builtin_remote

    booted_registry = get_global_registry()
    if booted_registry is None:
        return None
    failed_builtin = filter_reconnectable_builtin_mcp(booted_registry.failed_builtin_remote)
    if not failed_builtin:
        return None
    task = asyncio.create_task(
        reconnect_builtin_remote(frozenset(failed_builtin)),
        name="mcp-builtin-reconnect",
    )
    (log or logger).info(
        "Reconnecting built-in MCP servers in the background: %s",
        ", ".join(sorted(failed_builtin)),
    )
    return task


def is_research_source_enabled(
    source_id: str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    index: Any = None,
) -> bool:
    """Return True iff the given research connector/source capability is enabled via ``PluginIndex``."""
    from src.dalton.plugin_loader import load_plugin_index

    cleaned = str(source_id or "").strip().lower()
    if not cleaned:
        return False
    idx = load_plugin_index(environ=environ) if index is None else index
    if cleaned == "all":
        for decl, dm in idx.all_data_map_entries():
            if not dm.include_in_all:
                continue
            if _is_declaration_enabled(
                decl,
                capabilities=capabilities,
                profile=profile,
                environ=environ,
                index=idx,
                for_source_visibility=True,
            ):
                return True
        return False

    decl = idx.get_by_route_id(cleaned)
    if decl is not None:
        return _is_declaration_enabled(
            decl,
            capabilities=capabilities,
            profile=profile,
            environ=environ,
            index=idx,
            for_source_visibility=True,
        )

    alias_owners = idx.get_by_route_alias(cleaned)
    if alias_owners:
        return any(
            _is_declaration_enabled(
                owner,
                capabilities=capabilities,
                profile=profile,
                environ=environ,
                index=idx,
                for_source_visibility=True,
            )
            for owner in alias_owners
        )
    return False

