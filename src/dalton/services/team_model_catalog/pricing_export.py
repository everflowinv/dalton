"""Read-only pricing snapshot projection over a compiled team model catalog."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from src.dalton.llm.notional_pricing import extract_public_price_source
from src.dalton.services.team_model_catalog.service import _utcnow_iso
from src.dalton.services.team_model_catalog.snapshot import _find_manifest_card

PRICING_SNAPSHOT_SCHEMA_VERSION = 1
PRICING_SNAPSHOT_CURRENCY = "USD"
PRICING_SNAPSHOT_UNIT = "per_1m_tokens"


def _extract_card_aliases(card: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(card, Mapping):
        return []
    raw_aliases = card.get("alias")
    if not isinstance(raw_aliases, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for alias in raw_aliases:
        cleaned = str(alias).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def export_model_pricing_snapshot(
    compiled: Any,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Project all active model pricing cards from ``compiled`` into a read-only snapshot.

    Subscription models emit their nominal card exclusively (never a ``$0.0`` cash card on
    a subscription route), while cash models emit their cash card (including any merged
    team catalog price overrides). Zero database reads or writes occur.
    """
    model_config = compiled.model_config
    llm_cfg = getattr(model_config, "llm_config", None) or {}
    model_view = getattr(compiled, "model_view", None) or {}

    models: list[dict[str, Any]] = []
    if isinstance(model_view, Mapping):
        for raw_key, view in model_view.items():
            if not isinstance(view, Mapping):
                continue
            key_str = str(raw_key)
            entry = llm_cfg.get(key_str) if isinstance(llm_cfg, Mapping) else None
            if not isinstance(entry, Mapping):
                continue

            provider = str(entry.get("provider") or "").strip()
            model_id = str(entry.get("model_id") or key_str).strip()
            billing = "subscription" if str(view.get("billing") or "").strip().lower() == "subscription" else "cash"
            # Read exclusively from notional_pricing on subscription routes so a $0.0
            # subscription cash card cannot shadow the estimated/reference nominal card.
            card = view.get("notional_pricing") if billing == "subscription" else view.get("pricing")
            if not isinstance(card, Mapping) or not card:
                continue

            manifest_card = _find_manifest_card(model_config, provider, model_id)
            record: dict[str, Any] = copy.deepcopy(dict(card))
            record.update(
                {
                    "model_key": key_str,
                    "provider": provider,
                    "model_id": model_id,
                    "aliases": _extract_card_aliases(manifest_card),
                    "billing": billing,
                }
            )

            source_meta = extract_public_price_source(view.get("price_source_meta"))
            if not source_meta:
                source_meta = extract_public_price_source(card)
            record.update(source_meta)
            models.append(record)

    models.sort(key=lambda item: (item["provider"], item["model_id"], item["model_key"]))
    return {
        "schema_version": PRICING_SNAPSHOT_SCHEMA_VERSION,
        "catalog_revision": int(getattr(compiled, "revision", 0) or 0),
        "generated_at": generated_at if generated_at is not None else _utcnow_iso(),
        "currency": PRICING_SNAPSHOT_CURRENCY,
        "unit": PRICING_SNAPSHOT_UNIT,
        "models": models,
    }
