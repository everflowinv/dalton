"""Billing identity stamped on an LLM client by ``LLM.get_llm()`` (one reader for sender and admission)."""

from __future__ import annotations

from typing import Any

_FIELDS = ("pricing_model_id", "pricing_provider", "billing_type")


def extract_client_billing_identity(llm: Any) -> dict[str, str]:
    """Non-empty ``pricing_model_id`` / ``pricing_provider`` / ``billing_type`` from client metadata."""
    meta = getattr(llm, "metadata", None)
    if not isinstance(meta, dict):
        meta = getattr(getattr(llm, "bound", None), "metadata", None)
    if not isinstance(meta, dict):
        return {}
    return {k: v for k in _FIELDS if isinstance((v := meta.get(k)), str) and v}
