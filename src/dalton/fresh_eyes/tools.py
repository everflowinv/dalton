"""Read-only external tool builder for independent answers ("fresh eyes").

Mounts two categories only (see ``docs/dalton/design/fresh-eyes.md`` §4.5, §6):
1. In-process direct external read-only tools (web search/fetch, optional X
   search, market data quotes/prices/overview/options/screener, standalone SEC
   filings, financials, and macro series). Never mounts ``watch_market`` or any
   file/code/memory/subagent/write tool.
2. Research-host connectors enumerated dynamically from the connector registry
   where ``default_external_readable`` is ``True`` (excluding the ``federated``
   meta-aggregator). Every call signs ``tier="external"`` while carrying the
   clicker's real ``quota_user`` and ``quota_tier``. Zero connector IDs are
   hardcoded here.
"""

from __future__ import annotations

from functools import lru_cache
import json
import logging
import re
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from mcp.server.mcpserver import MCPServer

from src.dalton.mcp_gateway.research_client import (
    ResearchHostClient,
    build_research_host_headers,
    get_research_host_client,
)
from src.dalton.research_source_access import resolve_source_catalog_async
from src.dalton.sandbox_caller_identity import resolve_caller_tier
from src.dalton.settings import get_dalton_research_host_base_url, has_explicit_research_host_url

logger = logging.getLogger(__name__)

_TOOL_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_DISCOVERY_TIMEOUT_S = 5.0
_MAX_RESULT_CHARS = 24_000


def _sanitize_tool_name(connector_id: str, tool_name: str) -> str:
    raw = f"ext_{connector_id}_{tool_name}"
    cleaned = _TOOL_NAME_RE.sub("_", raw).strip("_")
    return cleaned[:64] if cleaned else "ext_research_tool"


def _format_tool_payload(payload: Any) -> str:
    if isinstance(payload, str):
        text = payload
    else:
        try:
            text = json.dumps(payload, ensure_ascii=False, default=str)
        except Exception:
            text = str(payload)
    if len(text) > _MAX_RESULT_CHARS:
        return text[:_MAX_RESULT_CHARS] + "\n...[truncated]"
    return text


@lru_cache(maxsize=1)
def _gateway_tool_specs() -> dict[str, tuple[str, Any]]:
    """Read authoritative descriptions and Pydantic arg models from ``data_tools.register_data_tools``."""
    from src.dalton.mcp_gateway.data_tools import register_data_tools

    tmp = MCPServer("fresh-eyes-schema")
    register_data_tools(tmp, load_plugins=False)
    return {
        t.name: (t.description or "", t.fn_metadata.arg_model)
        for t in tmp._tool_manager.list_tools()
    }


def build_direct_external_tools(agent_config: Any = None) -> list[BaseTool]:
    """Build in-process read-only external tools (no sandbox, no ``watch_market``)."""
    tools: list[BaseTool] = []

    try:
        from harness.agent.parts import web_tools
        from src.dalton.web_search_spec import resolve_web_search_provider_for_agent

        web = web_tools()
        if web is not None:
            search_api = getattr(agent_config, "search_api", None)
            search_depth = getattr(agent_config, "search_depth", "basic")
            effective_provider = resolve_web_search_provider_for_agent(search_api)
            if effective_provider is not None:
                tools.append(web.search(provider=effective_provider, depth=search_depth))
            tools.append(web.fetch())
    except Exception as exc:
        logger.warning("[fresh_eyes] web tools unavailable: %s", type(exc).__name__)

    if bool(getattr(agent_config, "x_search_enabled", False)):
        try:
            from src.dalton.web_search.x_search_direct import build_direct_x_search_tool

            tools.append(build_direct_x_search_tool())
        except Exception as exc:
            logger.warning("[fresh_eyes] x_search tool unavailable: %s", type(exc).__name__)

    from src.tools.market_data.tool import (
        get_company_overview,
        get_daily_prices,
        get_market_overview,
        get_options_chain,
        get_quote,
        screen_stocks,
    )
    from src.tools.sec.tool import get_sec_filing

    tools.extend(
        (
            get_quote,
            get_daily_prices,
            get_company_overview,
            get_market_overview,
            get_options_chain,
            screen_stocks,
            get_sec_filing,
        )
    )

    from src.dalton.mcp_gateway.data_tools import (
        _fetch_financials_impl,
        _fetch_macro_data_impl,
    )

    specs = _gateway_tool_specs()
    for name, impl in (
        ("get_financials", _fetch_financials_impl),
        ("get_macro_data", _fetch_macro_data_impl),
    ):
        description, arg_model = specs[name]

        async def _call(_impl=impl, **kwargs: Any) -> str:
            return _format_tool_payload(await _impl(**kwargs))

        tools.append(
            StructuredTool.from_function(
                coroutine=_call,
                name=name,
                description=description,
                args_schema=arg_model,
            )
        )
    return tools


async def _fetch_connector_tools_list(
    client: ResearchHostClient,
    *,
    connector_id: str,
    user_id: str,
    quota_tier: str,
    timeout_s: float = _DISCOVERY_TIMEOUT_S,
) -> list[dict[str, Any]]:
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    if not base_url:
        return []
    headers = build_research_host_headers(
        user_id=user_id,
        timeout_s=timeout_s,
        tier="external",
        quota_user=user_id,
        quota_tier=quota_tier,
    )
    http_client = client._get_http_client()
    resp = await http_client.post(
        f"{base_url}/mcp/{connector_id}",
        json={"jsonrpc": "2.0", "id": f"fe-list-{connector_id}", "method": "tools/list", "params": {}},
        headers=headers,
        timeout=timeout_s,
    )
    if resp.status_code != 200:
        logger.debug(
            "[fresh_eyes] tools/list %s returned HTTP %s", connector_id, resp.status_code
        )
        return []
    body = resp.json()
    result = body.get("result") if isinstance(body, dict) else None
    raw_tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(raw_tools, list):
        return []
    return [t for t in raw_tools if isinstance(t, dict) and t.get("name")]


def _wrap_research_tool(
    client: ResearchHostClient,
    *,
    connector_id: str,
    tool_spec: dict[str, Any],
    user_id: str,
    quota_tier: str,
    used_names: set[str],
) -> BaseTool:
    remote_name = str(tool_spec.get("name") or "").strip()
    base_name = _sanitize_tool_name(connector_id, remote_name)
    exposed_name = base_name
    suffix = 2
    while exposed_name in used_names:
        tail = f"_{suffix}"
        exposed_name = f"{base_name[: 64 - len(tail)]}{tail}"
        suffix += 1
    used_names.add(exposed_name)

    description = str(tool_spec.get("description") or "").strip() or (
        f"Read-only query on external research source '{connector_id}' ({remote_name})."
    )
    raw_schema = tool_spec.get("inputSchema")
    args_schema = raw_schema if isinstance(raw_schema, dict) else {"type": "object", "properties": {}}

    async def _invoke(**kwargs: Any) -> str:
        clean_args = {k: v for k, v in kwargs.items() if v is not None}
        res = await client.call_tool(
            connector_id,
            remote_name,
            clean_args,
            user_id=user_id,
            tier="external",
            quota_user=user_id,
            quota_tier=quota_tier,
        )
        return _format_tool_payload(res)

    return StructuredTool.from_function(
        coroutine=_invoke,
        name=exposed_name,
        description=description,
        args_schema=args_schema,
    )


async def build_research_host_external_tools(
    user_id: str,
    *,
    client: ResearchHostClient | None = None,
) -> list[BaseTool]:
    """Enumerate ``external_readable`` research-host connectors and wrap their tools."""
    if not has_explicit_research_host_url() and not get_dalton_research_host_base_url().strip():
        return []

    catalog = await resolve_source_catalog_async(fetch_live=True)
    eligible = [
        src.source_id
        for src in catalog.sources
        if src.source_id
        and src.source_id != "federated"
        and src.default_external_readable is True
        and (src.enabled is None or src.enabled is True)
    ]
    if not eligible:
        return []

    quota_tier = await resolve_caller_tier(user_id)
    rh_client = client if client is not None else get_research_host_client()
    tools: list[BaseTool] = []
    used_names: set[str] = set()

    for connector_id in eligible:
        try:
            listed = await _fetch_connector_tools_list(
                rh_client,
                connector_id=connector_id,
                user_id=user_id,
                quota_tier=quota_tier,
            )
        except Exception as exc:
            logger.warning(
                "[fresh_eyes] skipping connector %s during tools/list: %s",
                connector_id,
                type(exc).__name__,
            )
            continue
        for spec in listed:
            tools.append(
                _wrap_research_tool(
                    rh_client,
                    connector_id=connector_id,
                    tool_spec=spec,
                    user_id=user_id,
                    quota_tier=quota_tier,
                    used_names=used_names,
                )
            )
    return tools


async def build_fresh_eyes_tools(
    user_id: str,
    *,
    agent_config: Any = None,
    research_client: ResearchHostClient | None = None,
) -> list[BaseTool]:
    """Assemble the complete read-only external tool list for one independent answer."""
    direct = build_direct_external_tools(agent_config=agent_config)
    research = await build_research_host_external_tools(
        user_id,
        client=research_client,
    )
    return [*direct, *research]
