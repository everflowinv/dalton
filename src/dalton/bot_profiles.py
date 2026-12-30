"""Dalton bot profile scope and tool-ceiling helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal, get_args

ProfileScope = Literal["platform", "finance"]
VALID_PROFILE_SCOPES: frozenset[str] = frozenset(get_args(ProfileScope))


def normalize_profile_scope(raw: object, where: str, *, default: str = "finance") -> str:
    """Validate and normalize an optional ``profile_scope`` declaration."""
    if raw is None:
        return default
    if isinstance(raw, str) and (cleaned := raw.strip().lower()) in VALID_PROFILE_SCOPES:
        return cleaned
    raise ValueError(f"Invalid profile_scope {raw!r} in {where}")


# The finance wording is the templates' own default text; only the general profile overrides it.
_GENERAL_PROFILE_COPY: Mapping[str, str] = {
    "memory_knowledge_clause": "",
    "memory_workspace_scope": "Working arrangements and ongoing plans for this workspace.",
    "memory_cos_project_note": "",
    "memory_analyst_project_note": "",
    "memory_not_saved": (
        "不要保存一次性计算结果、临时新闻或动态，以及没有长期用途的临时信息；"
        "产物写入任务目录 `<task_name>/` 或共享目录 `data/`。"
        "如果用户要求“记住”上述内容，只保存其明确表达的长期偏好或资源位置。"
    ),
    "memory_verify_fact": "Before acting on a recalled fact, verify it.",
    "citation_report_rules": "",
}


def apply_profile_prompt_context(context: dict[str, Any]) -> bool:
    """Set ``finance_profile_active``, disable finance-only flags, and supply profile copy."""
    context.setdefault("finance_profile_active", is_profile_scope_active("finance"))
    active = bool(context["finance_profile_active"])
    if not active:
        context["research_writing_enabled"] = False
        context["research_connectors_enabled"] = False
        context["sellside_research_enabled"] = False
        context["market_regime_enabled"] = False
        context["industry_weekly_radar_enabled"] = False
        context.setdefault("dalton_profile_copy", _GENERAL_PROFILE_COPY)
    return active


def is_profile_scope_active(scope: str) -> bool:
    """Return True unless the active turn scope explicitly leaves out pack ``scope``."""
    if scope == "platform":
        return True
    from harness.agent.parts import left_out

    return all(part.name != scope for part in left_out())


def offers_coverage_registration() -> bool:
    """Whether workspace creation may suggest registering a coverage unit this turn.

    Coverage units belong to the finance profile; a turn without it creates a
    plain workspace."""
    return is_profile_scope_active("finance")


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


def finance_components() -> dict[str, list[str]]:
    """The shipped connectors and skills a turn without the finance profile goes without.

    Read from the same declarations: the finance part's bundles and skills, and
    the ``profile_scope`` of Dalton's own plugins and skills.
    """
    from harness.agent.middleware.skills.dalton_registry import DALTON_SKILL_PROFILE_SCOPES
    from harness.agent.middleware.skills.registry import part_skills
    from harness.agent.parts import process_parts
    from harness.config.plugins import bundle_servers, bundle_skills

    parts = tuple(part for part in process_parts()[0] if part.name == "finance")
    bundles = {name for part in parts if part.bundles is not None for name in part.bundles()}
    bundles.update(extra_left_out_bundles(parts))
    skills = {*bundle_skills(bundles), *part_skills(parts)}
    skills.update(name for name, scope in DALTON_SKILL_PROFILE_SCOPES.items() if scope == "finance")
    return {"connectors": sorted(bundle_servers(bundles)), "skills": sorted(skills)}


def read_subagent_profile_scope(
    loaded: Mapping[str, Any],
    fields: dict[str, Any],
    plan: Any,
    make_diag: Callable[[str], Any],
) -> None:
    """Copy a valid optional ``profile_scope`` from subagent frontmatter into ``fields``.

    An invalid value is left out (the subagent keeps the plugin default) and
    recorded as a diagnostic on ``plan``.
    """
    raw = loaded.get("profile_scope")
    if raw is None:
        return
    try:
        fields["profile_scope"] = normalize_profile_scope(
            raw, f"subagent {getattr(plan, 'name', '')!r}"
        )
    except ValueError as exc:
        plan.diagnostics.append(make_diag(str(exc)))


def filter_bundled_agent_plans(
    bundled: Iterable[tuple[str, Any]],
) -> tuple[tuple[str, Any], ...]:
    """Filter bundled plugin subagent plans for the active turn scope.

    Returns ``bundled`` without inspecting plans or reading plugin declarations
    when ``left_out()`` is empty. Subagents from a Dalton plugin default to
    ``profile_scope="finance"`` unless their frontmatter declares otherwise.
    """
    from harness.agent.parts import left_out

    if not left_out():
        return bundled if isinstance(bundled, tuple) else tuple(bundled)
    from src.dalton.plugin_loader import load_plugin_index

    dalton_plugins = {
        decl.plugin_name
        for decl in load_plugin_index().valid_declarations(dalton_only=True)
    }
    active_scopes: dict[str, bool] = {}

    def _scope_active(scope: str) -> bool:
        if scope not in active_scopes:
            active_scopes[scope] = is_profile_scope_active(scope)
        return active_scopes[scope]

    out: list[tuple[str, Any]] = []
    for bundle_name, plan in bundled:
        row = getattr(plan, "row", None) or {}
        fields = row.get("fields") or {}
        raw_scope = fields.get("profile_scope")
        if raw_scope is None:
            if bundle_name not in dalton_plugins:
                out.append((bundle_name, plan))
                continue
            scope = "finance"
        else:
            scope = normalize_profile_scope(
                raw_scope, f"subagent {getattr(plan, 'name', '')!r}"
            )
        if _scope_active(scope):
            out.append((bundle_name, plan))
    return tuple(out)


def is_tool_word_on(word: str, ceiling: Any = None) -> bool:
    """Return True unless the active turn ToolCeiling switches ``word`` off."""
    if ceiling is None:
        from harness.agent.parts import ceiling as active_ceiling

        ceiling = active_ceiling()
    return ceiling is None or word not in ceiling.words_off
