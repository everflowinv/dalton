"""Backend facade over the single-source Feishu Card Schema 2.0 renderer.

Delegates limits, pure rendering, card splitting, and body fingerprinting to
``plugins/dalton/skills/dalton-conventions/scripts/render_card.py``.
"""

from __future__ import annotations

from pathlib import Path

from src.dalton.report_skills import load_skill_module

_CONVENTIONS_SKILL_DIR = (
    Path(__file__).resolve().parents[4] / "plugins" / "dalton" / "skills" / "dalton-conventions"
)
_render_card = load_skill_module("scripts/render_card.py", skill_dir=_CONVENTIONS_SKILL_DIR)

__all__ = list(_render_card.__all__)
globals().update({name: getattr(_render_card, name) for name in __all__})
