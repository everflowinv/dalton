"""Dalton new-account initial preference helpers (favorites seeding).

Lives in its own module so ``src/server/database/user.py`` can import it at
module load without circular dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.dalton.settings import get_dalton_settings


def resolve_new_account_favorites(*, model_config: Any = None) -> list[str]:
    """Return configured new-account favorite models listed by ``ModelConfig.listed_models()``.

    Reads ``models.new_account_favorites`` from ``src/dalton/dalton.yaml`` (empty in
    Core profile via ``dalton.core.yaml``), preserving configured order and selecting
    only keys present in the catalog's listed models (explicitly ``visible`` with a
    listable provider).
    """
    cfg = get_dalton_settings()
    raw = getattr(cfg.models, "new_account_favorites", None) or []
    if not raw:
        return []
    if model_config is None:
        from src.llms.llm import LLM as LLMFactory

        model_config = LLMFactory.get_model_config()
    listed = {name for name, _ in model_config.listed_models()}
    seen: set[str] = set()
    active: list[str] = []
    for item in raw:
        key = str(item or "").strip()
        if not key or key in seen or key not in listed:
            continue
        seen.add(key)
        active.append(key)
    return active


def build_new_account_other_preference(
    base: Mapping[str, Any] | None = None,
    *,
    inserted_now: bool = True,
    model_config: Any = None,
) -> dict[str, Any]:
    """Build the initial ``other_preference`` payload for a newly created account.

    When ``inserted_now`` is False (an existing account refreshed on login),
    returns ``{}`` so existing preferences are never overwritten. Otherwise starts
    from ``base`` and sets ``starred_models`` + ``favorites_starred_only: True``
    when at least one configured favorite is listed in the active catalog.
    """
    if not inserted_now:
        return {}
    out = dict(base or {})
    favorites = resolve_new_account_favorites(model_config=model_config)
    if favorites:
        out["starred_models"] = favorites
        out["favorites_starred_only"] = True
    return out


__all__ = [
    "build_new_account_other_preference",
    "resolve_new_account_favorites",
]
