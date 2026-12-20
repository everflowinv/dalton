"""Attach server-side Dalton workflow tools to the analyst's ``general-purpose`` subagent.

Dalton workflows drive the two language-review rounds and model historical
number audit through ``general-purpose`` dispatches, and ``check_language`` /
``check_model_numbers`` are server-side tools no sandbox tool set can host — so
backend-bound instances ride that one spec, picked by name. Every other Dalton
governance tool stays main-agent-only.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


def general_purpose_tool_attacher(
    role: str,
    filesystem_backend: Any,
    subagents: list[dict[str, Any]],
) -> Callable[[dict[str, Any]], None] | None:
    """Bind workflow tools onto ``general-purpose`` in ``subagents`` for analyst turns.

    Returns the same spec mutator so specs compiled later in the turn get the
    tools too, or ``None`` when nothing is bound.
    """
    if role != "analyst":
        return None

    extra_gp_tools: list[Any] = []
    try:
        from src.dalton.bot_profiles import is_profile_scope_active
        from src.dalton.tools.publish_tools import create_publish_tools

        check_language = next(
            tool
            for tool in create_publish_tools(filesystem_backend)
            if getattr(tool, "name", "") == "check_language"
        )
        extra_gp_tools.append(check_language)

        if is_profile_scope_active("finance"):
            from src.dalton.tools.model_audit_tools import create_model_audit_tools

            check_model_numbers = next(
                tool
                for tool in create_model_audit_tools(filesystem_backend)
                if getattr(tool, "name", "") == "check_model_numbers"
            )
            extra_gp_tools.append(check_model_numbers)
    except Exception as e:
        logger.debug("[DALTON_TOOLS] workflow subagent tools not bound: %s", e)

    if not extra_gp_tools:
        return None

    def _attach(spec: dict[str, Any]) -> None:
        if spec.get("name") == "general-purpose":
            existing_names = {
                getattr(t, "name", None)
                for t in spec.get("tools") or ()
            }
            for extra_tool in extra_gp_tools:
                if getattr(extra_tool, "name", None) not in existing_names:
                    spec.setdefault("tools", []).append(extra_tool)

    for spec in subagents:
        _attach(spec)
    return _attach
