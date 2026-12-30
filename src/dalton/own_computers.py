"""Opening members' own computers: which kinds they are, their defaults, and what may reach them.

Kept free of database, FastAPI, and ``src.server`` imports at module level so
``src/harness/core/tool_generator.py`` and ``src/utils/storage/__init__.py``
can import the pure helpers without pulling in server modules or violating
layer boundaries.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from harness.config.core import MAX_RELAY_TIMEOUT_S, header_key
from harness.core.sandbox.providers import BROUGHT_KINDS
from src.config.urls import host_class
from src.dalton.capabilities import CapabilityId, effective_capabilities
from src.dalton.discord_history_headers import (
    INTERNAL_ONLY_HIDDEN_MCP_SERVERS,
    _DISCORD_HISTORY_OWNER_MARKER,
)
from src.dalton.sandbox_caller_identity import DALTON_CALLER_TOKEN_VALUE, caller_env


def is_own_computer_kind(kind: str | None) -> bool:
    """Return True when ``kind`` is a member-brought computer (upstream ``BROUGHT_KINDS``)."""
    cleaned = str(kind or "").strip()
    return bool(cleaned) and cleaned in BROUGHT_KINDS


def is_trusted_sandbox_host(sandbox_config: Any) -> bool:
    """Return whether ``sandbox_config``'s provider kind may hold team credentials.

    Non-own-computer kinds return ``True`` immediately. For member-brought
    kinds, consults upstream ``provider_class(kind).trusted_host(sandbox_config)``
    (matching ``platform_secrets.py``).
    """
    kind = getattr(sandbox_config, "provider", None)
    if not is_own_computer_kind(kind):
        return True
    from harness.core.sandbox.providers import provider_class

    return bool(provider_class(kind).trusted_host(sandbox_config))


def caller_env_for(core_config: Any) -> dict[str, str]:
    """The calling turn's identity for a job's environment. An own computer gets
    no signed token: the relay signs one for each request it forwards."""
    env = caller_env()
    if not is_trusted_sandbox_host(getattr(core_config, "sandbox", None)):
        env.pop("DALTON_CALLER_TOKEN", None)
    return env


def with_own_computers(
    offered: Sequence[str], environ: Mapping[str, str] | None = None
) -> list[str]:
    """The configured kinds plus the ones a member brings, while ``own_computers`` is on."""
    if CapabilityId.OWN_COMPUTERS not in effective_capabilities(environ=environ):
        return list(offered)
    return list(dict.fromkeys((*offered, *BROUGHT_KINDS)))


def files_backup_for_create(kind: str, requested: bool, *, chosen: bool) -> bool:
    """A brought computer keeps no copy on the server unless its owner asks for one."""
    return requested if chosen or not is_own_computer_kind(kind) else False


def is_internal_url(url: str | None) -> bool:
    """Return True when ``url`` is loopback, private, dotless, container-alias, or unparsable.

    Reuses upstream ``src.config.urls.host_class`` so only dotted public DNS
    names and global IPs are treated as reachable from a member's own computer.
    """
    return host_class(str(url or "")) != "public"


def own_computer_relay_base_url() -> str:
    """Return the public backend origin a member's own computer should dial, or ``""``."""
    from src.dalton.settings import get_dalton_public_app_url

    return get_dalton_public_app_url()


def own_computer_relay_url(provider: str | None) -> str | None:
    """Return the public relay base URL for own computers, or ``None`` otherwise."""
    return own_computer_relay_base_url() if is_own_computer_kind(provider) else None


def must_relay_for_own_computer(
    sandbox_provider: str | None, url: str | None
) -> bool:
    """Return True when an own computer would be handed an internal signed URL."""
    return is_own_computer_kind(sandbox_provider) and is_internal_url(url)


def any_signature_internal_for_own_computer(
    sandbox_provider: str | None, signatures: Sequence[Any]
) -> bool:
    """Return True when any presigned upload tuple targets an internal URL on an own computer."""
    return is_own_computer_kind(sandbox_provider) and any(
        s is not None and is_internal_url(s[0]) for s in signatures
    )


def own_computer_blob_transfer_mode(sandbox_provider: str | None) -> str | None:
    """Return ``"relay"`` when an own computer would get an internal storage endpoint."""
    if not is_own_computer_kind(sandbox_provider):
        return None
    from src.dalton.storage_config import resolve_storage_endpoint_url

    endpoint = resolve_storage_endpoint_url()
    return "relay" if endpoint and is_internal_url(endpoint) else None


async def is_workspace_on_own_computer(
    workspace_id: str | None,
    *,
    conn: Any = None,
) -> bool:
    """Return True when ``workspace_id`` currently runs on a member-brought computer."""
    clean_ws = str(workspace_id or "").strip()
    if not clean_ws:
        return False
    from src.dalton.sharing import get_workspace_computer_kind

    return is_own_computer_kind(await get_workspace_computer_kind(clean_ws, conn=conn))


def targets_research_host_server(
    server_config: Any,
    *,
    base_url: str | None = None,
) -> bool:
    """Return True when an MCP server config points at the team research host or uses its token."""
    raw_url = str(getattr(server_config, "url", "") or "").strip()
    raw_headers = getattr(server_config, "headers", None) or {}
    raw_hdr_text = (
        " ".join(str(v) for v in raw_headers.values())
        if isinstance(raw_headers, Mapping)
        else ""
    )
    if (
        "DALTON_RESEARCH_HOST_URL" in raw_url
        or "DALTON_RESEARCH_HOST_BASE_URL" in raw_url
        or "DALTON_RESEARCH_HOST_TOKEN" in raw_hdr_text
    ):
        return True

    from src.dalton.settings import get_dalton_research_host_token

    token = get_dalton_research_host_token()
    if token and token in raw_hdr_text:
        return True

    if base_url is None:
        from src.dalton.settings import get_dalton_research_host_base_url

        candidate = get_dalton_research_host_base_url()
    else:
        candidate = base_url

    base = str(candidate or "").strip().rstrip("/")
    if base and raw_url.rstrip("/").startswith(base + "/mcp/"):
        return True
    return False


def needs_relay_on_own_computer(server_config: Any) -> bool:
    """Return True when a built-in MCP server must go through the egress relay on own computers.

    Covers the research data services group (including ``dalton_research_all``)
    and ``dalton_discord_history`` (reusing ``INTERNAL_ONLY_HIDDEN_MCP_SERVERS``),
    whose request headers carry team-shared tokens.
    """
    srv_name = str(getattr(server_config, "name", "") or "").strip()
    if srv_name in INTERNAL_ONLY_HIDDEN_MCP_SERVERS:
        return True
    return targets_research_host_server(server_config)


def relayed_for_own_computer(server: Any) -> Any:
    """Return a relayed copy of ``server`` without mutating the global config.

    Research-host servers gain ``identity_headers`` for per-request caller tokens
    and ``X-Dalton-Caller-Scope: per-request``; ``dalton_discord_history`` keeps
    only its original token header (dropping any internal owner marker).
    """
    raw_headers = getattr(server, "headers", None) or {}
    if targets_research_host_server(server):
        headers = {
            k: v
            for k, v in raw_headers.items()
            if header_key(k) != "x-dalton-caller-token"
        }
        headers["X-Dalton-Caller-Scope"] = "per-request"
        identity_headers = dict(getattr(server, "identity_headers", None) or {})
        identity_headers["X-Dalton-Caller-Token"] = DALTON_CALLER_TOKEN_VALUE
        update: dict[str, Any] = {
            "relay": True,
            "timeout_seconds": float(MAX_RELAY_TIMEOUT_S),
            "headers": headers,
            "identity_headers": identity_headers,
        }
    else:
        headers = {
            k: v
            for k, v in raw_headers.items()
            if k != _DISCORD_HISTORY_OWNER_MARKER
        }
        update = {
            "relay": True,
            "timeout_seconds": float(MAX_RELAY_TIMEOUT_S),
            "headers": headers,
        }
    return server.model_copy(update=update)


async def _resolve_host_exact_networks(
    url: str | None,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Resolve ``url``'s host into exact /32 and /128 networks via ``egress_guard``.

    Raises ``ValueError`` when any resolved address hits ``never_listed``
    (link-local or cloud metadata) or carries a scope id. Returns ``()`` on
    DNS or parse failure so upstream destination pinning handles the error.
    """
    from src.utils.egress_guard import (
        EgressBlockedError,
        EgressResolutionError,
        never_listed,
        resolve_public_ips,
    )

    try:
        parts = urlsplit(str(url or ""))
        host = parts.hostname
        if not host:
            return ()
        default_port = 443 if parts.scheme == "https" else 80
        port = parts.port or default_port
        raw_ips = await resolve_public_ips(host, port=port, allow_non_global=True)
    except EgressResolutionError:
        return ()
    except (EgressBlockedError, ValueError) as exc:
        raise ValueError(str(exc)) from None

    addrs = [ipaddress.ip_address(raw) for raw in raw_ips]
    if any(never_listed(addr) for addr in addrs):
        raise ValueError("host resolves to a link-local or metadata address")
    return tuple(ipaddress.ip_network(addr, strict=True) for addr in addrs)


async def resolve_relayed_platform_server(
    server: Any,
    name: str,
    user_id: str | None,
    *,
    agent_config: Any = None,
) -> tuple[Any, tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]]:
    """Convert team-token built-ins to relayed form for ``credentials.platform_server``.

    Re-checks live visibility for ``user_id`` (returning 404 when hidden) and
    returns exact host networks (/32, /128) for the server's configured host,
    rejecting any ``never_listed`` address as ``server_unconfigured``.
    Non-matching servers are returned unchanged with no extra networks.
    """
    if server is None or not needs_relay_on_own_computer(server):
        return server, ()

    from src.dalton.research_source_access import is_builtin_mcp_server_hidden_for_user
    from src.server.services.egress import builtin_parts
    from src.server.services.egress.errors import RelayError, RelayRejection

    if await is_builtin_mcp_server_hidden_for_user(
        name, user_id, agent_config=agent_config
    ):
        raise RelayRejection(404, RelayError.NOT_FOUND)

    relayed = relayed_for_own_computer(server)
    try:
        host_networks = await _resolve_host_exact_networks(relayed.url)
    except ValueError as exc:
        raise builtin_parts.server_unconfigured(name, str(exc)) from None
    return relayed, host_networks
