"""Shared loader for `legacy_shared.py` used by standalone research runtime CLIs."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from types import ModuleType

_LEGACY_SHARED_MOD: ModuleType | None = None
_DEFAULT_RUNTIME_DIR = Path(__file__).resolve().parent


def get_legacy_shared(runtime_dir: Path | None = None) -> ModuleType:
    """Import and cache `legacy_shared.py` from `runtime_dir`, env override, or cwd."""
    global _LEGACY_SHARED_MOD
    if _LEGACY_SHARED_MOD is not None:
        return _LEGACY_SHARED_MOD
    raw_code = os.environ.get("DALTON_RESEARCH_CODE", "").strip()
    candidates = (
        runtime_dir if runtime_dir is not None else _DEFAULT_RUNTIME_DIR,
        Path(raw_code).expanduser().resolve() if raw_code else None,
        Path.cwd() / "scripts" / "dalton" / "research_runtime",
    )
    for cand in candidates:
        if cand is not None and (cand / "legacy_shared.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break
    try:
        from scripts.dalton.research_runtime import legacy_shared as mod
    except ImportError:
        import legacy_shared as mod  # type: ignore[no-redef]
    _LEGACY_SHARED_MOD = mod
    return mod
