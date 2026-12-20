"""System-generated Dalton Data Map builder and daily PostgreSQL cache coordinator.

Multi-worker rule:
- Never store health or rendered data map state in module-level variables across turns.
- Durable truth lives in PostgreSQL (`dalton_data_source_health` and `dalton_data_map_scoped_cache`).
- A `ContextVar` carries the turn's pre-fetched markdown from async graph construction into
  synchronous Jinja2 rendering within the same turn; when absent, on cache miss, or when
  PostgreSQL is unreachable/slow, rendering falls back to the static `"未体检"` data map
  from `sources.yaml` without rebuilding or writing to PostgreSQL on the turn path.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import contextvars
from datetime import date, datetime
import logging
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from harness.agent import parts as harness_parts
from harness.config import plugins as harness_plugins
from src.dalton.bot_profiles import is_profile_scope_active, is_tool_word_on
from src.dalton.capabilities import (
    CapabilityId,
    effective_capabilities,
    has_capability,
    is_research_source_enabled,
)
from src.dalton.database import data_map as db_data_map
from src.dalton.settings import get_deployment_timezone

logger = logging.getLogger(__name__)

SOURCES_YAML_PATH: Path = Path(__file__).resolve().parent / "sources.yaml"
MAX_DATA_MAP_TOKENS = 1500
CACHE_READ_TIMEOUT_S = 2.0

_PAREN_NOTE_RE = re.compile(r"(\([^()\n]*\)|（[^（）\n]*）)")
_DIRECT_BULLET_RE = re.compile(r"^- `([^`]+)`\(")
_ROUTE_BULLET_RE = re.compile(r"^- `([^`]+)`\[")

# Per-turn execution context only (never cross-request module cache).
_TURN_DATA_MAP_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "dalton_turn_data_map", default=None
)


def today_cache_date() -> date:
    """Return today's calendar date in the deployment timezone for daily data map caching."""
    return datetime.now(ZoneInfo(get_deployment_timezone())).date()


def load_sources_spec(path: Path | None = None) -> dict[str, Any]:
    """Load `sources.yaml` from disk."""
    target = path or SOURCES_YAML_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return dict(raw) if isinstance(raw, Mapping) else {}


def estimate_data_map_tokens(markdown: str) -> int:
    """Estimate token count of `markdown` using `tiktoken` (`o200k_base`)."""
    try:
        import tiktoken

        return len(tiktoken.get_encoding("o200k_base").encode(markdown))
    except Exception:
        return max(1, len(markdown) // 2)


def _is_x_search_enabled(
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
) -> bool:
    """Whether this turn mounts ``x_search``."""
    _ = search_api
    if x_search_enabled is not None:
        return bool(x_search_enabled)
    return False


def _apply_search_api_filter(
    markdown: str,
    search_api: str | None,
    x_search_enabled: bool | None = None,
) -> str:
    """Drop the ``x_search`` line when that tool is not mounted for the turn."""
    if _is_x_search_enabled(search_api, x_search_enabled):
        return markdown
    return "\n".join(
        line
        for line in markdown.splitlines()
        if not line.lstrip().startswith("- `x_search`")
    )


_TEAM_MEMORY_PRINCIPLE_CLAUSE = (
    "；`conversation_search` 仅在团队记忆开启时可用；当前是否开启以对话中的运行时说明为准"
    "——开启时问到公司或主题，先用 `conversation_search` 查团队以前的观点、假设和决定，"
    "并在答案里说明与之前看法相比有什么变化"
)


def _apply_team_memory_filter(markdown: str, team_memory_enabled: bool) -> str:
    """Filter `conversation_search` and its archive stats line when Team Memory is disabled for the turn."""
    if team_memory_enabled:
        return markdown
    filtered_lines: list[str] = []
    for line in markdown.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("- `conversation_search`") or stripped.startswith("- 归档统计："):
            continue
        if _TEAM_MEMORY_PRINCIPLE_CLAUSE in line:
            line = line.replace(_TEAM_MEMORY_PRINCIPLE_CLAUSE, "")
        filtered_lines.append(line)
    return "\n".join(filtered_lines)


def format_health_status(record: Mapping[str, Any] | None) -> str:
    """Format a source's health record into `可用` / `不可用（原因）` / `未体检`."""
    if not isinstance(record, Mapping):
        return "未体检"
    status = str(record.get("status") or "unprobed").strip().lower()
    if status == "available":
        return "可用"
    if status == "unavailable":
        reason = str(
            record.get("error_type")
            or (record.get("detail") or {}).get("reason")
            if isinstance(record.get("detail"), Mapping)
            else record.get("error_type") or ""
        ).strip()
        if not reason:
            reason = "调用失败"
        return f"不可用({reason[:32]})"
    unprobed_reason = str(
        (record.get("detail") or {}).get("reason")
        if isinstance(record.get("detail"), Mapping)
        else ""
    ).strip() or str(record.get("error_type") or "").strip()
    if unprobed_reason:
        return f"未体检({unprobed_reason[:32]})"
    return "未体检"


def _normalize_rules_text(rules: Any) -> str:
    if isinstance(rules, str):
        return "；".join(part.strip() for part in rules.splitlines() if part.strip())
    if isinstance(rules, Sequence) and not isinstance(rules, (bytes, bytearray)):
        parts = [str(item).strip() for item in rules if str(item).strip()]
        return "；".join(parts)
    return ""


def _parse_capability_requirement(raw: Any) -> tuple[CapabilityId, ...]:
    """Normalize a YAML ``capability`` field to a tuple of ``CapabilityId``."""
    if raw is None:
        return ()
    if isinstance(raw, CapabilityId):
        return (raw,)
    if isinstance(raw, str):
        cleaned = raw.strip()
        return (CapabilityId(cleaned),) if cleaned else ()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        out: list[CapabilityId] = []
        for item in raw:
            if isinstance(item, CapabilityId):
                out.append(item)
            elif isinstance(item, str) and item.strip():
                out.append(CapabilityId(item.strip()))
        return tuple(out)
    return ()


def _capabilities_satisfied(
    raw_requirement: Any,
    active_caps: frozenset[CapabilityId],
) -> bool:
    req = _parse_capability_requirement(raw_requirement)
    return all(cap in active_caps for cap in req)


def _normalize_excluded_sources(
    excluded_sources: frozenset[str] | set[str] | Sequence[str] | None,
) -> frozenset[str]:
    if not excluded_sources:
        return frozenset()
    return frozenset(str(s).strip().lower() for s in excluded_sources if str(s).strip())


def _is_route_excluded(
    route_id: str,
    excluded: frozenset[str],
    *,
    index: Any = None,
) -> bool:
    if not excluded:
        return False
    norm = str(route_id or "").strip().lower()
    if not norm:
        return False
    if norm in excluded:
        return True
    if index is None:
        from src.dalton.plugin_loader import load_plugin_index

        index = load_plugin_index()
    pair = index.get_data_map_entry(norm)
    if pair is not None and pair[0].research_connector is not None:
        return pair[0].research_connector.route_id.lower() in excluded
    return False


def _entry_server_name(decl: Any) -> str:
    rc = decl.research_connector
    if rc is not None and rc.server_name:
        return str(rc.server_name).strip()
    if len(decl.mcp_servers) == 1:
        return str(decl.mcp_servers[0]).strip()
    return ""


def _has_words_off() -> bool:
    ceiling = harness_parts.ceiling()
    return ceiling is not None and bool(ceiling.words_off)


def _left_out_bundle_servers() -> frozenset[str]:
    if not harness_parts.left_out():
        return frozenset()
    from harness.agent.subagents.ceiling import left_out_bundles

    bundles = left_out_bundles()
    return harness_plugins.bundle_servers(bundles) if bundles else frozenset()


def _has_turn_filters() -> bool:
    return (
        _has_words_off()
        or bool(harness_parts.left_out())
        or not is_profile_scope_active("finance")
    )


def _item_allowed_by_ceiling(item: Mapping[str, Any]) -> bool:
    raw = item.get("tool_word")
    word = raw.strip() if isinstance(raw, str) else ""
    if word == "market_data" and not is_profile_scope_active("finance"):
        return False
    return not word or is_tool_word_on(word)


def _route_allowed_by_ceiling(
    server_name: str = "",
    *,
    decl: Any = None,
    unreachable_servers: frozenset[str] | None = None,
) -> bool:
    if decl is not None and getattr(decl, "profile_scope", None):
        if not is_profile_scope_active(decl.profile_scope):
            return False
    if not server_name:
        return True
    blocked = _left_out_bundle_servers() if unreachable_servers is None else unreachable_servers
    if server_name in blocked:
        return False
    word = harness_plugins.server_tool_words().get(server_name)
    if word == "market_data" and not is_profile_scope_active("finance"):
        return False
    return word is None or is_tool_word_on(word)


def _strip_execute_code_clauses(text: str) -> str:
    if "ExecuteCode" not in text:
        return text
    ended_period = text.endswith("。")
    kept = [part.strip() for part in text.split("；") if part.strip() and "ExecuteCode" not in part]
    cleaned = "；".join(kept)
    if cleaned and ended_period and not cleaned.endswith("。"):
        cleaned = f"{cleaned}。"
    return cleaned


def _apply_tool_ceiling_filter(markdown: str) -> str:
    """Filter a rendered/cached data map by the active turn's reachability and ToolCeiling."""
    if not _has_turn_filters():
        return markdown
    if not markdown or not markdown.strip():
        return ""

    code_on = is_tool_word_on("code")
    unreachable_servers = _left_out_bundle_servers()
    finance_active = is_profile_scope_active("finance")

    from src.dalton.plugin_loader import load_plugin_index

    spec = load_sources_spec()
    direct_tools = spec.get("direct_tools") or {}
    direct_by_id: dict[str, Mapping[str, Any]] = {}
    if isinstance(direct_tools, Mapping):
        for tid, raw in direct_tools.items():
            if isinstance(raw, Mapping):
                direct_by_id[str(tid).strip()] = raw
                display_id = str(raw.get("display_id") or "").strip()
                if display_id:
                    direct_by_id[display_id] = raw

    unavailable_list = spec.get("unavailable_sources") or []
    unavail_by_title: dict[str, Mapping[str, Any]] = {}
    if isinstance(unavailable_list, Sequence) and not isinstance(unavailable_list, (str, bytes)):
        for item in unavailable_list:
            if isinstance(item, Mapping):
                title = str(item.get("title") or item.get("id") or "").strip()
                if title:
                    unavail_by_title[title] = item

    idx = load_plugin_index()

    header_lines: list[str] = []
    sec1_heading: str | None = None
    sec1_lines: list[str] = []
    sec2_heading: str | None = None
    sec2_lines: list[str] = []
    sec3_heading: str | None = None
    sec3_lines: list[str] = []

    section = 0
    skip_nested = False
    for line in markdown.splitlines():
        if line.startswith("### 1. "):
            section = 1
            sec1_heading = line
            skip_nested = False
            continue
        if line.startswith("### 2. 已启用"):
            section = 2
            sec2_heading = line
            skip_nested = False
            continue
        if line.startswith("### 2. ") or line.startswith("### 3. "):
            section = 3
            sec3_heading = line
            skip_nested = False
            continue

        if section == 0:
            header_lines.append(line)
        elif section == 1:
            if not line.strip():
                skip_nested = False
                continue
            if line.startswith("  - "):
                if not skip_nested:
                    sec1_lines.append(line)
                continue
            match = _DIRECT_BULLET_RE.match(line)
            if match:
                item = direct_by_id.get(match.group(1))
                if item is not None and not _item_allowed_by_ceiling(item):
                    skip_nested = True
                    continue
                skip_nested = False
                if not code_on and ":" in line:
                    head, tail = line.split(":", 1)
                    cleaned_tail = _strip_execute_code_clauses(tail.strip())
                    if not cleaned_tail:
                        skip_nested = True
                        continue
                    line = f"{head}:{cleaned_tail}"
            sec1_lines.append(line)
        elif section == 2:
            if not code_on or not line.strip():
                continue
            match = _ROUTE_BULLET_RE.match(line)
            if match:
                rid = match.group(1)
                pair = idx.get_data_map_entry(rid)
                decl = pair[0] if pair is not None else None
                server_name = _entry_server_name(decl) if decl is not None else ""
                if not _route_allowed_by_ceiling(
                    server_name,
                    decl=decl,
                    unreachable_servers=unreachable_servers,
                ):
                    continue
            sec2_lines.append(line)
        else:
            if not line.strip():
                continue
            if line.startswith("- ") and ":" in line:
                title = line[2:].split(":", 1)[0].strip()
                item = unavail_by_title.get(title)
                if item is not None:
                    if not _item_allowed_by_ceiling(item):
                        continue
                    # Recompute alt-data secondary list when code is off or turn reachability narrowed.
                    if "note_template" in item and (
                        not code_on or unreachable_servers or not finance_active
                    ):
                        line = f"- {title}:{_resolve_unavailable_source_note(item, effective_capabilities(), index=idx, unreachable_servers=unreachable_servers)}"
            sec3_lines.append(line)

    has_sec1_entries = any(ln.startswith("- ") for ln in sec1_lines)
    has_sec2_entries = code_on and any(ln.startswith("- ") for ln in sec2_lines)
    has_sec3_entries = any(ln.startswith("- ") for ln in sec3_lines)
    if not has_sec1_entries and not has_sec2_entries and not has_sec3_entries:
        return ""

    out: list[str] = [*header_lines]
    section_idx = 1
    if has_sec1_entries and sec1_heading is not None:
        out.append(re.sub(r"^### \d+\.", f"### {section_idx}.", sec1_heading))
        out.extend(sec1_lines)
        section_idx += 1
    if has_sec2_entries and sec2_heading is not None:
        if section_idx > 1:
            out.append("")
        out.append(re.sub(r"^### \d+\.", f"### {section_idx}.", sec2_heading))
        out.extend(sec2_lines)
        section_idx += 1
    if has_sec3_entries and sec3_heading is not None:
        if section_idx > 1:
            out.append("")
        out.append(re.sub(r"^### \d+\.", f"### {section_idx}.", sec3_heading))
        out.extend(sec3_lines)
    return "\n".join(out).strip()


def _resolve_unavailable_source_note(
    item: Mapping[str, Any],
    active_caps: frozenset[CapabilityId],
    *,
    excluded_sources: frozenset[str] = frozenset(),
    index: Any = None,
    unreachable_servers: frozenset[str] | None = None,
) -> str:
    """Resolve an ``unavailable_sources`` note from plugin declarations and access filters."""
    if "note_template" in item:
        if not is_tool_word_on("code"):
            return str(item.get("fallback_note") or "").strip()
        from src.dalton.plugin_loader import load_plugin_index
        from src.dalton.profile import is_core_profile

        idx = load_plugin_index() if index is None else index
        blocked = _left_out_bundle_servers() if unreachable_servers is None else unreachable_servers
        core_profile = is_core_profile()
        enabled_source_ids = sorted(
            dm.id
            for _decl, dm in idx.all_data_map_entries()
            if dm.alt_data_secondary
            and dm.listed
            and not (core_profile and dm.core_section2 is False)
            and not _is_route_excluded(dm.id, excluded_sources, index=idx)
            and is_research_source_enabled(dm.id, capabilities=active_caps, index=idx)
            and _route_allowed_by_ceiling(
                _entry_server_name(_decl),
                decl=_decl,
                unreachable_servers=blocked,
            )
        )
        if enabled_source_ids:
            template = str(item.get("note_template") or "").strip()
            if template:
                return template.format(sources="/".join(enabled_source_ids))
            return str(item.get("note") or "").strip()
        return str(item.get("fallback_note") or "").strip()

    return str(item.get("note") or "").strip()


def _format_all_route_copy(
    visible_all_titles: Sequence[str],
) -> tuple[str, str]:
    """Return ``(rules, description)`` for the aggregate ``all`` route from visible entry titles."""
    titles = [t for t in visible_all_titles if t]
    if not titles:
        return "仅覆盖当前已启用的桥接子源", "跨已启用研究子源联搜，不确定资料在哪时初筛。"
    return "+".join(titles), f"{'/'.join(titles)}联搜，不确定资料在哪时初筛。"


def merge_catalog_routes(
    *,
    catalog_routes: Sequence[Mapping[str, Any]] | None = None,
    capabilities: frozenset[CapabilityId] | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Merge live `catalog()` routes with `PluginIndex` data-map declarations.

    - Routes whose required capability is disabled or omitted from `PluginIndex` are excluded.
    - Routes whose canonical source ID is in `excluded_sources` are omitted before rendering.
    """
    from src.dalton.plugin_loader import load_plugin_index
    from src.dalton.profile import is_core_profile

    active_caps = effective_capabilities() if capabilities is None else capabilities
    excluded = _normalize_excluded_sources(excluded_sources)
    idx = load_plugin_index()
    core_profile = is_core_profile()

    def _hidden_in_core(dm: Any) -> bool:
        return core_profile and dm.core_section2 is False

    def _route_enabled(rid: str) -> bool:
        return is_research_source_enabled(rid, capabilities=active_caps, index=idx)

    all_entries = idx.all_data_map_entries()
    all_subsource_ids = frozenset(
        dm.id for _decl, dm in all_entries if dm.id != "all" and dm.include_in_all
    )
    from src.dalton.capabilities import extra_data_map_specs

    unreachable_servers = _left_out_bundle_servers()
    extra_dm_entries = [
        (decl, dm)
        for decl in extra_data_map_specs(capabilities=active_caps)
        for dm in decl.data_map
        if dm.listed
        and not _hidden_in_core(dm)
        and not _is_route_excluded(dm.id, excluded, index=idx)
        and _route_enabled(dm.id)
        and _route_allowed_by_ceiling(
            _entry_server_name(decl),
            decl=decl,
            unreachable_servers=unreachable_servers,
        )
    ]

    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    all_row_idx: int | None = None

    def _make_row(
        route_id: str,
        decl: Any,
        dm: Any,
        *,
        category_override: str = "",
        raw_rules: str = "",
    ) -> dict[str, Any]:
        rules_text = _normalize_rules_text(dm.rules) or raw_rules
        row: dict[str, Any] = {
            "id": route_id,
            "category": str(category_override or dm.category or "research").strip(),
            "title": str(dm.title or route_id).strip(),
            "call": "",
            "rules": "" if route_id == "all" else rules_text,
            "description": "" if route_id == "all" else (dm.description or "未写说明"),
        }
        server_name = _entry_server_name(decl)
        if server_name:
            row["server_name"] = server_name
        return row

    if catalog_routes is not None:
        for raw_route in catalog_routes:
            if not isinstance(raw_route, Mapping):
                continue
            route_id = str(raw_route.get("id") or "").strip()
            if not route_id or _is_route_excluded(route_id, excluded, index=idx):
                continue
            pair = idx.get_data_map_entry(route_id)
            if pair is None or not _route_enabled(route_id):
                continue
            decl, dm = pair
            if _hidden_in_core(dm):
                continue
            if not _route_allowed_by_ceiling(
                _entry_server_name(decl),
                decl=decl,
                unreachable_servers=unreachable_servers,
            ):
                continue
            seen_ids.add(route_id)
            if route_id == "all":
                all_row_idx = len(merged)
            merged.append(
                _make_row(
                    route_id,
                    decl,
                    dm,
                    category_override=str(raw_route.get("category") or "").strip(),
                    raw_rules=_normalize_rules_text(raw_route.get("rules"))[:60],
                )
            )
        for decl, dm in extra_dm_entries:
            if dm.id in seen_ids:
                continue
            seen_ids.add(dm.id)
            merged.append(_make_row(dm.id, decl, dm))
    else:
        for decl, dm in all_entries:
            rid = dm.id
            if (
                not dm.listed
                or not rid
                or _is_route_excluded(rid, excluded, index=idx)
                or _hidden_in_core(dm)
                or not _route_enabled(rid)
                or not _route_allowed_by_ceiling(
                    _entry_server_name(decl),
                    decl=decl,
                    unreachable_servers=unreachable_servers,
                )
            ):
                continue
            seen_ids.add(rid)
            if rid == "all":
                all_row_idx = len(merged)
            merged.append(_make_row(rid, decl, dm))

    if not any(item["id"] in all_subsource_ids for item in merged):
        merged = [item for item in merged if item["id"] != "all"]
    elif all_row_idx is not None:
        visible_ids = frozenset(item["id"] for item in merged if item["id"] != "all")
        visible_all_titles = [
            dm.title or dm.id
            for _decl, dm in all_entries
            if dm.id != "all"
            and dm.include_in_all
            and dm.id in visible_ids
            and not _is_route_excluded(dm.id, excluded, index=idx)
        ]
        all_rules, all_desc = _format_all_route_copy(visible_all_titles)
        merged[all_row_idx]["rules"] = all_rules
        merged[all_row_idx]["description"] = all_desc

    return merged


def _format_conversation_stats_line(
    conversation_stats: Mapping[str, Any] | None,
    *,
    include_top_subjects: bool = True,
) -> str:
    """Format `dalton_conversation_cards` statistics into a compact summary line."""
    if not isinstance(conversation_stats, Mapping):
        return "归档统计：未统计（仅在团队记忆开启时可用 `conversation_search` 查 fact/estimate/model_assumption/opinion/question/decision/todo 卡片）。"

    total = int(conversation_stats.get("total_cards") or 0)
    min_date = str(conversation_stats.get("min_date") or "").strip()
    max_date = str(conversation_stats.get("max_date") or "").strip()
    date_span = f"{min_date}~{max_date}" if (min_date and max_date) else "暂无"

    by_type_raw = conversation_stats.get("by_type")
    by_type = dict(by_type_raw) if isinstance(by_type_raw, Mapping) else {}
    type_parts = [
        f"{t}:{int(by_type.get(t) or 0)}"
        for t in db_data_map.CARD_TYPES_ORDER
    ]
    type_str = " ".join(type_parts)

    if not include_top_subjects:
        return f"归档统计：覆盖 `{date_span}` | 共 **{total}** 张（{type_str}）。"

    top_raw = conversation_stats.get("top_subjects")
    top_items: list[str] = []
    if isinstance(top_raw, Sequence) and not isinstance(top_raw, (str, bytes)):
        for item in list(top_raw)[:10]:
            if isinstance(item, Mapping):
                lbl = str(item.get("label") or "").strip()
                cnt = int(item.get("count") or 0)
                if lbl:
                    top_items.append(f"{lbl}({cnt})")
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                top_items.append(f"{item[0]}({item[1]})")
    top_str = "、".join(top_items) if top_items else "暂无"

    return (
        f"归档统计：覆盖 `{date_span}` | 共 **{total}** 张"
        f"（{type_str}）| Top10：{top_str}。"
    )


def _strip_line_parenthetical_remarks(line: str) -> str:
    """Strip parenthetical remarks `(…)` / `（…）` from the description/remark part of a bullet line."""
    if not line.lstrip().startswith("- "):
        return line
    if ":" in line:
        head, tail = line.split(":", 1)
        cleaned_tail = _PAREN_NOTE_RE.sub("", tail).strip()
        return f"{head}:{cleaned_tail}"
    return _PAREN_NOTE_RE.sub("", line).strip()


def _build_data_map_lines(
    *,
    routes: list[dict[str, Any]],
    direct_tools: Mapping[str, Any],
    unavailable_list: Sequence[Any],
    health_lookup: Mapping[str, Mapping[str, Any]],
    conversation_stats: Mapping[str, Any] | None,
    include_x_search: bool,
    include_top_subjects: bool,
    active_caps: frozenset[CapabilityId],
    excluded_sources: frozenset[str] = frozenset(),
) -> list[str]:
    code_on = is_tool_word_on("code")
    effective_routes = routes if code_on else []

    direct_lines: list[str] = []
    for tool_id, raw_tool in direct_tools.items():
        tid = str(tool_id).strip()
        if not tid or not isinstance(raw_tool, Mapping):
            continue
        if tid == "x_search" and not include_x_search:
            continue
        if not _capabilities_satisfied(raw_tool.get("capability"), active_caps):
            continue
        if not _item_allowed_by_ceiling(raw_tool):
            continue
        display_id = str(raw_tool.get("display_id") or tid).strip()
        title = str(raw_tool.get("title") or tid).strip()
        call_hint = str(raw_tool.get("call") or display_id).strip()
        desc = str(raw_tool.get("description") or "未写说明").strip()
        if not code_on:
            desc = _strip_execute_code_clauses(desc)
            if not desc:
                continue
        st_label = format_health_status(health_lookup.get(tid))
        call_part = f"|`{call_hint}`" if (call_hint and call_hint != display_id) else ""
        direct_lines.append(f"- `{display_id}`({title}|{st_label}{call_part}):{desc}")
        if tid == "conversation_search":
            direct_lines.append(
                f"  - {_format_conversation_stats_line(conversation_stats, include_top_subjects=include_top_subjects)}"
            )

    unavail_lines: list[str] = []
    for item in unavailable_list:
        if not isinstance(item, Mapping):
            continue
        if not _capabilities_satisfied(item.get("capability"), active_caps):
            continue
        if not _item_allowed_by_ceiling(item):
            continue
        uid = str(item.get("id") or "").strip()
        utitle = str(item.get("title") or uid).strip()
        unote = _resolve_unavailable_source_note(
            item, active_caps, excluded_sources=excluded_sources
        )
        if utitle:
            unavail_lines.append(f"- {utitle}:{unote}")

    if not direct_lines and not effective_routes and not unavail_lines:
        return []

    lines: list[str] = ["## Dalton 数据地图"]
    section_idx = 1

    if direct_lines:
        has_conv_cap = CapabilityId.CONVERSATION_ARCHIVE in active_caps
        section1_label = "直接工具与对话归档" if has_conv_cap else "直接工具"
        lines.append(f"### {section_idx}. {section1_label}")
        lines.extend(direct_lines)
        section_idx += 1

    if effective_routes:
        from src.dalton.profile import is_core_profile

        if section_idx > 1:
            lines.append("")
        if is_core_profile():
            section2_label = "已启用的研究连接器（经 `ExecuteCode` 调用对应连接器）"
        else:
            section2_label = "已启用的研究连接器与金融/宏观/社区连接器（经 `ExecuteCode` 调用对应专用连接器）"
        lines.append(f"### {section_idx}. {section2_label}")

        for r in effective_routes:
            rid = r["id"]
            cat = r["category"]
            title = r["title"]
            rules_text = r["rules"]
            desc = r["description"]
            entry_name = str(r.get("server_name") or "").strip() or rid
            st_label = format_health_status(health_lookup.get(rid))
            rules_part = f"({rules_text})" if rules_text else ""
            lines.append(f"- `{rid}`[{cat}/{title}|{st_label}|`{entry_name}`]:{desc}{rules_part}")
        section_idx += 1

    if unavail_lines:
        if section_idx > 1:
            lines.append("")
        lines.append(f"### {section_idx}. 明确没有的数据（切勿以为查过）")
        lines.extend(unavail_lines)

    return lines


def render_data_map_markdown(
    *,
    catalog_routes: Sequence[Mapping[str, Any]] | None = None,
    health_map: Mapping[str, Mapping[str, Any]] | None = None,
    conversation_stats: Mapping[str, Any] | None = None,
    spec: Mapping[str, Any] | None = None,
    as_of_date: date | str | None = None,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    max_tokens: int = MAX_DATA_MAP_TOKENS,
    capabilities: frozenset[CapabilityId] | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> str:
    """Render the compact Dalton Data Map Markdown block (<= `max_tokens`).

    When the rendered output exceeds `max_tokens`, progressively drops:
    1) Top 10 subjects in the conversation archive stats line;
    2) Parenthetical remarks/rules on each bullet line until `<= max_tokens`.
    """
    _ = as_of_date  # Title is date-free to keep the static prompt prefix stable.
    active_caps = effective_capabilities() if capabilities is None else capabilities
    excluded = _normalize_excluded_sources(excluded_sources)
    loaded_spec = dict(spec) if isinstance(spec, Mapping) else load_sources_spec()
    health_lookup = dict(health_map) if isinstance(health_map, Mapping) else {}
    include_x = _is_x_search_enabled(search_api, x_search_enabled)

    routes = merge_catalog_routes(
        catalog_routes=catalog_routes,
        capabilities=active_caps,
        excluded_sources=excluded,
    )
    direct_tools = (
        dict(loaded_spec.get("direct_tools") or {})
        if isinstance(loaded_spec.get("direct_tools"), Mapping)
        else {}
    )
    unavailable_list = (
        list(loaded_spec.get("unavailable_sources") or [])
        if isinstance(loaded_spec.get("unavailable_sources"), Sequence)
        else []
    )

    lines = _build_data_map_lines(
        routes=routes,
        direct_tools=direct_tools,
        unavailable_list=unavailable_list,
        health_lookup=health_lookup,
        conversation_stats=conversation_stats,
        include_x_search=include_x,
        include_top_subjects=True,
        active_caps=active_caps,
        excluded_sources=excluded,
    )
    md = "\n".join(lines).strip()
    if not md or estimate_data_map_tokens(md) <= max_tokens:
        return md

    # Step 1: drop Top 10 subjects from conversation stats
    lines = _build_data_map_lines(
        routes=routes,
        direct_tools=direct_tools,
        unavailable_list=unavailable_list,
        health_lookup=health_lookup,
        conversation_stats=conversation_stats,
        include_x_search=include_x,
        include_top_subjects=False,
        active_caps=active_caps,
        excluded_sources=excluded,
    )
    md = "\n".join(lines).strip()
    if not md or estimate_data_map_tokens(md) <= max_tokens:
        return md

    # Step 2: progressively drop parenthetical remarks on each line until within budget
    mutable_lines = list(lines)
    for idx in range(len(mutable_lines)):
        updated = _strip_line_parenthetical_remarks(mutable_lines[idx])
        if updated != mutable_lines[idx]:
            mutable_lines[idx] = updated
            md = "\n".join(mutable_lines).strip()
            if estimate_data_map_tokens(md) <= max_tokens:
                return md

    # Step 3: truncate Section 2 (researchdata routes) lines from the end and append overflow notice
    overflow_line = "…其余路由见 `catalog()`"
    sec2_header_idx = next(
        (i for i, ln in enumerate(mutable_lines) if ln.startswith("### 2. ")),
        None,
    )
    sec3_header_idx = next(
        (i for i, ln in enumerate(mutable_lines) if ln.startswith("### 3. ")),
        None,
    )
    if sec2_header_idx is not None and sec3_header_idx is not None and sec3_header_idx > sec2_header_idx:
        sec2_end_idx = (
            sec3_header_idx - 1
            if mutable_lines[sec3_header_idx - 1] == ""
            else sec3_header_idx
        )
        prefix_lines = mutable_lines[: sec2_header_idx + 1]
        sec2_route_lines = list(mutable_lines[sec2_header_idx + 1 : sec2_end_idx])
        suffix_lines = mutable_lines[sec2_end_idx:]
        while sec2_route_lines:
            sec2_route_lines.pop()
            candidate_lines = [
                *prefix_lines,
                *sec2_route_lines,
                overflow_line,
                *suffix_lines,
            ]
            md = "\n".join(candidate_lines).strip()
            if estimate_data_map_tokens(md) <= max_tokens:
                return md

    return md


def render_static_data_map_markdown(
    *,
    spec: Mapping[str, Any] | None = None,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    team_memory_enabled: bool = False,
    capabilities: frozenset[CapabilityId] | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> str:
    """Render the static fallback data map with all sources marked `未体检` (never touches DB or network)."""
    md = render_data_map_markdown(
        catalog_routes=None,
        health_map={},
        conversation_stats=None,
        spec=spec,
        search_api=search_api,
        x_search_enabled=x_search_enabled,
        capabilities=capabilities,
        excluded_sources=excluded_sources,
    )
    return _apply_team_memory_filter(md, team_memory_enabled)


async def refresh_daily_data_map(
    *,
    cache_date: date | None = None,
    catalog_routes: Sequence[Mapping[str, Any]] | None = None,
    capabilities_fingerprint: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Build today's data map from Postgres health + conversation stats and save it to `dalton_data_map_scoped_cache`.

    Called only by the health check task (startup or daily CLI), never on a user turn path.
    """
    target_date = cache_date or today_cache_date()
    active_caps = effective_capabilities()
    fp = (
        capabilities_fingerprint.strip()
        if isinstance(capabilities_fingerprint, str) and capabilities_fingerprint.strip()
        else db_data_map.data_map_cache_fingerprint(active_caps)
    )
    health_map = await db_data_map.fetch_all_source_health(conn=conn)
    conv_stats: dict[str, Any] | None = None
    if CapabilityId.CONVERSATION_ARCHIVE in active_caps:
        try:
            conv_stats = await db_data_map.fetch_conversation_archive_stats(conn=conn)
        except Exception as exc:
            logger.warning("Failed to fetch conversation archive stats for data map: %s", type(exc).__name__)
            conv_stats = None

    rendered = render_data_map_markdown(
        catalog_routes=catalog_routes,
        health_map=health_map,
        conversation_stats=conv_stats,
        x_search_enabled=True,
        capabilities=active_caps,
    )
    token_est = estimate_data_map_tokens(rendered)
    payload: dict[str, Any] = {
        "cache_date": target_date.isoformat(),
        "capabilities_fingerprint": fp,
        "token_estimate": token_est,
        "health_count": len(health_map),
        "health_map": health_map,
        "conversation_stats": conv_stats,
    }
    if catalog_routes is not None:
        payload["catalog_routes"] = [dict(r) for r in catalog_routes if isinstance(r, Mapping)]

    if capabilities_fingerprint is not None:
        await db_data_map.upsert_cached_data_map(
            target_date,
            rendered,
            payload,
            capabilities_fingerprint=fp,
            conn=conn,
        )
    else:
        await db_data_map.upsert_cached_data_map(
            target_date,
            rendered,
            payload,
            conn=conn,
        )
    return {
        "cache_date": target_date.isoformat(),
        "capabilities_fingerprint": fp,
        "rendered_markdown": rendered,
        "token_estimate": token_est,
        "payload": payload,
    }


async def get_or_build_data_map_markdown(
    *,
    cache_date: date | None = None,
    conn: Any = None,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    timeout_s: float = CACHE_READ_TIMEOUT_S,
    team_memory_enabled: bool = False,
    capabilities_fingerprint: str | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> str:
    """Read today's cached data map from Postgres within `timeout_s` (2.0s).

    When ``excluded_sources`` is non-empty (e.g. external caller), renders structurally
    from the cached payload (or static fallback) after filtering out excluded source
    entries, rather than post-filtering rendered markdown text.

    On cache miss, timeout, or any DB error, returns the static `未体检` map without
    rebuilding, querying archive statistics, or writing to `dalton_data_map_scoped_cache`.
    `asyncio.CancelledError` always propagates.
    """
    target_date = cache_date or today_cache_date()
    excluded = _normalize_excluded_sources(excluded_sources)
    try:
        read_coro = (
            db_data_map.get_cached_data_map(
                target_date,
                capabilities_fingerprint=capabilities_fingerprint,
                conn=conn,
            )
            if capabilities_fingerprint is not None
            else db_data_map.get_cached_data_map(target_date, conn=conn)
        )
        cached = await asyncio.wait_for(read_coro, timeout=timeout_s)
        if cached and cached.get("rendered_markdown"):
            ceiling_filtered = _has_turn_filters()
            raw_payload = cached.get("payload")
            has_payload = isinstance(raw_payload, Mapping) and bool(raw_payload)
            if excluded or (ceiling_filtered and has_payload):
                payload = raw_payload if isinstance(raw_payload, Mapping) else {}
                raw_cat = payload.get("catalog_routes")
                raw_health = payload.get("health_map")
                raw_conv = payload.get("conversation_stats")
                md = render_data_map_markdown(
                    catalog_routes=raw_cat if isinstance(raw_cat, Sequence) else None,
                    health_map=raw_health if isinstance(raw_health, Mapping) else {},
                    conversation_stats=raw_conv if isinstance(raw_conv, Mapping) else None,
                    search_api=search_api,
                    x_search_enabled=x_search_enabled,
                    excluded_sources=excluded,
                )
                return _apply_team_memory_filter(md, team_memory_enabled)
            md = _apply_search_api_filter(
                str(cached["rendered_markdown"]), search_api, x_search_enabled
            )
            md = _apply_team_memory_filter(md, team_memory_enabled)
            return _apply_tool_ceiling_filter(md) if ceiling_filtered else md
        return render_static_data_map_markdown(
            search_api=search_api,
            x_search_enabled=x_search_enabled,
            team_memory_enabled=team_memory_enabled,
            excluded_sources=excluded,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "Data map Postgres cache read failed or timed out (%s); falling back to static unprobed data map",
            type(exc).__name__,
        )
        return render_static_data_map_markdown(
            search_api=search_api,
            x_search_enabled=x_search_enabled,
            team_memory_enabled=team_memory_enabled,
            excluded_sources=excluded,
        )


def set_turn_data_map(markdown: str | None) -> None:
    """Bind the pre-fetched data map markdown for the current async turn task."""
    _TURN_DATA_MAP_VAR.set(markdown)


async def warm_turn_data_map(
    *,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    cache_date: date | None = None,
    conn: Any = None,
    team_memory_enabled: bool = False,
    caller_tier: str | None = None,
) -> str:
    """Read today's cached data map (or static fallback) and bind it to the current turn context."""
    excluded: frozenset[str] = frozenset()
    if caller_tier is not None:
        from src.dalton.sandbox_caller_identity import normalize_caller_tier

        if normalize_caller_tier(caller_tier) == "external":
            from src.dalton.research_source_access import (
                resolve_external_unreadable_source_ids_async,
            )

            excluded = await resolve_external_unreadable_source_ids_async()
    md = await get_or_build_data_map_markdown(
        cache_date=cache_date,
        conn=conn,
        search_api=search_api,
        x_search_enabled=x_search_enabled,
        team_memory_enabled=team_memory_enabled,
        excluded_sources=excluded,
    )
    set_turn_data_map(md)
    return md


def _configured_x_search_enabled() -> bool:
    """Deployment ``x_search.enabled``. Only a real boolean turns the line on."""
    from src.config.tool_settings import _get_tool_config

    value = _get_tool_config("x_search.enabled", False)
    return value if isinstance(value, bool) else False


def filter_prompt_data_map(dm: str, *, team_memory_enabled: bool | None) -> str:
    """Apply team-memory (skipped when ``None``) and turn reachability/tool-ceiling filters."""
    if team_memory_enabled is not None:
        dm = _apply_team_memory_filter(dm, team_memory_enabled)
    return _apply_tool_ceiling_filter(dm)


def resolve_prompt_data_map(*, team_memory_enabled: bool | None = None) -> str:
    """Return the current turn's pre-warmed data map, or the static `未体检` fallback if unset.

    The static fallback's ``x_search`` line follows ``x_search.enabled``.
    It does not follow ``search_api``.
    """
    current = _TURN_DATA_MAP_VAR.get()
    if current == "":
        return ""
    if current and current.strip():
        return filter_prompt_data_map(current, team_memory_enabled=team_memory_enabled)
    if team_memory_enabled is None:
        effective = has_capability(CapabilityId.CONVERSATION_ARCHIVE)
    else:
        effective = bool(team_memory_enabled)
    return render_static_data_map_markdown(
        search_api=None,
        x_search_enabled=_configured_x_search_enabled(),
        team_memory_enabled=effective,
    )
