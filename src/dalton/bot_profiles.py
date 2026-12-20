"""Dalton bot profile visibility policy.

Upstream keeps ``general`` in ``agent_profiles.profiles()`` because
``running_name()`` falls back to it when a stored profile's pack stops running.
Dalton omits ``general`` from the choices offered to the web and rejected on
create/update, as a fixed code constant (no configuration switch).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, TypeVar

_ProfileT = TypeVar("_ProfileT")

HIDDEN_BOT_PROFILES: frozenset[str] = frozenset({"general"})


def offered_bot_profiles(profiles: Iterable[_ProfileT]) -> tuple[_ProfileT, ...]:
    """Return profiles offered to clients and accepted when saving a bot."""
    return tuple(p for p in profiles if getattr(p, "name", None) not in HIDDEN_BOT_PROFILES)


def is_tool_word_on(word: str, ceiling: Any = None) -> bool:
    """Return True unless the active turn ToolCeiling switches ``word`` off."""
    if ceiling is None:
        from harness.agent.parts import ceiling as active_ceiling

        ceiling = active_ceiling()
    return ceiling is None or word not in ceiling.words_off
