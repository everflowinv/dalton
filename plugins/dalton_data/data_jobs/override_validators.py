"""Deployment-specific parameter override handlers for data tasks.

Loaded dynamically by ``src/dalton/data_jobs/overrides.py`` via
``load_deployment_data_jobs_module`` when ``plugins/dalton_data/data_jobs/`` is present.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PRICE_SCHEMA_PATH = (
    _REPO_ROOT
    / "scripts"
    / "dalton"
    / "data_assets"
    / "skills"
    / "model-usage-cost"
    / "scripts"
    / "price_catalog_schema.py"
)


def _load_price_catalog_schema() -> Any:
    spec = importlib.util.spec_from_file_location("_dalton_price_catalog_schema", _PRICE_SCHEMA_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load price catalog schema from {_PRICE_SCHEMA_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OverrideHandler:
    """Single-source override contract binding a validator name to its override path and mutators."""

    __slots__ = ("override_rel_path", "max_bytes", "summarize", "upsert_entry", "delete_entry")

    def __init__(
        self,
        *,
        override_rel_path: str,
        max_bytes: int,
        summarize: Callable[[bytes | None], dict[str, Any]],
        upsert_entry: Callable[..., tuple[bytes, dict[str, Any]]],
        delete_entry: Callable[..., tuple[bytes | None, dict[str, Any]]],
    ) -> None:
        self.override_rel_path = override_rel_path
        self.max_bytes = max_bytes
        self.summarize = summarize
        self.upsert_entry = upsert_entry
        self.delete_entry = delete_entry


_PRICE_SCHEMA = _load_price_catalog_schema()

OVERRIDE_HANDLERS: dict[str, OverrideHandler] = {
    "model_usage_prices": OverrideHandler(
        override_rel_path=str(_PRICE_SCHEMA.PRICES_OVERRIDE_REL_PATH),
        max_bytes=int(_PRICE_SCHEMA.MAX_PRICE_OVERRIDE_BYTES),
        summarize=_PRICE_SCHEMA.summarize_price_override_bytes,
        upsert_entry=_PRICE_SCHEMA.upsert_price_override_entry,
        delete_entry=_PRICE_SCHEMA.delete_price_override_entry,
    ),
}
