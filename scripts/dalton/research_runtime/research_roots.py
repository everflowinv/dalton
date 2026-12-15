"""Shared host research runtime directory resolution."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_research_roots(default_code_root: Path) -> tuple[Path, Path]:
    """Resolve `(code_root, home_root)` from `DALTON_RESEARCH_CODE` / `DALTON_RESEARCH_HOME`."""
    raw_code = os.environ.get("DALTON_RESEARCH_CODE", "").strip()
    raw_home = os.environ.get("DALTON_RESEARCH_HOME", "").strip()
    code_root = Path(raw_code).expanduser().resolve() if raw_code else default_code_root.resolve()
    home_root = (
        Path(raw_home).expanduser().resolve()
        if raw_home
        else (Path.home() / "Library" / "Application Support" / "Everflow" / "research")
    )
    return code_root, home_root
