"""Dalton bot profile visibility policy.

Upstream keeps ``general`` in ``agent_profiles.profiles()`` because
``running_name()`` falls back to it when a stored profile's pack stops running.
Dalton omits ``general`` from the choices offered to the web and rejected on
create/update, as a fixed code constant (no configuration switch).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal, TypeVar, get_args

_ProfileT = TypeVar("_ProfileT")

HIDDEN_BOT_PROFILES: frozenset[str] = frozenset({"general"})
ProfileScope = Literal["platform", "finance"]
VALID_PROFILE_SCOPES: frozenset[str] = frozenset(get_args(ProfileScope))


def normalize_profile_scope(raw: object, where: str, *, default: str = "finance") -> str:
    """Validate and normalize an optional ``profile_scope`` declaration."""
    if raw is None:
        return default
    if isinstance(raw, str) and (cleaned := raw.strip().lower()) in VALID_PROFILE_SCOPES:
        return cleaned
    raise ValueError(f"Invalid profile_scope {raw!r} in {where}")


def offered_bot_profiles(profiles: Iterable[_ProfileT]) -> tuple[_ProfileT, ...]:
    """Return profiles offered to clients and accepted when saving a bot."""
    return tuple(p for p in profiles if getattr(p, "name", None) not in HIDDEN_BOT_PROFILES)


def apply_profile_prompt_context(context: dict[str, Any]) -> bool:
    """Set ``finance_profile_active`` and disable finance-only prompt flags when inactive."""
    context.setdefault("finance_profile_active", is_profile_scope_active("finance"))
    active = bool(context["finance_profile_active"])
    if not active:
        context["research_writing_enabled"] = False
        context["research_connectors_enabled"] = False
        context["sellside_research_enabled"] = False
        context["market_regime_enabled"] = False
        context["industry_weekly_radar_enabled"] = False
    return active


def is_profile_scope_active(scope: str) -> bool:
    """Return True unless the active turn scope explicitly leaves out pack ``scope``."""
    if scope == "platform":
        return True
    from harness.agent.parts import left_out

    return all(part.name != scope for part in left_out())


def extra_left_out_bundles(left: Iterable[Any]) -> tuple[str, ...]:
    """Return Dalton MCP-bearing plugin bundle names whose ``profile_scope`` is in ``left``.

    Returns ``()`` without reading the plugin index when ``left`` is empty.
    """
    left_names = frozenset(
        name for part in left if isinstance((name := getattr(part, "name", None)), str) and name
    )
    if not left_names:
        return ()
    from src.dalton.plugin_loader import load_plugin_index

    out: list[str] = []
    seen: set[str] = set()
    for decl in load_plugin_index().valid_declarations(dalton_only=True):
        if not decl.mcp_servers:
            continue
        scope = decl.profile_scope or "finance"
        if scope != "platform" and scope in left_names and decl.plugin_name not in seen:
            seen.add(decl.plugin_name)
            out.append(decl.plugin_name)
    return tuple(out)


def is_tool_word_on(word: str, ceiling: Any = None) -> bool:
    """Return True unless the active turn ToolCeiling switches ``word`` off."""
    if ceiling is None:
        from harness.agent.parts import ceiling as active_ceiling

        ceiling = active_ceiling()
    return ceiling is None or word not in ceiling.words_off
