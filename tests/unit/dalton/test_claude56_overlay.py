"""Claude Opus 5.6 / Sonnet 5.6 in the Dalton native overlay and default selections."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from src.dalton.llm import overlay as overlay_mod
from src.dalton.llm.notional_pricing import (
    build_notional_price_index,
    is_subscription_model,
    resolve_notional_card,
)
from src.dalton.services.team_model_catalog.service import get_default_curated_setup_candidates
from src.dalton.settings import get_dalton_settings
from src.llms.llm import LLM
from src.llms.pricing_utils import find_model_pricing, resolve_pricing_identity

REPO_ROOT = Path(__file__).resolve().parents[3]

EXPECTED_NEW_MODELS: dict[str, tuple[str, str, str]] = {
    "claude-opus-5-6": ("anthropic", "claude-opus-5-6", "Claude Opus 5.6"),
    "claude-sonnet-5-6": ("anthropic", "claude-sonnet-5-6", "Claude Sonnet 5.6"),
    "claude-opus-5-6-oauth": ("claude-oauth", "claude-opus-5-6", "Claude Opus 5.6"),
    "claude-sonnet-5-6-oauth": ("claude-oauth", "claude-sonnet-5-6", "Claude Sonnet 5.6"),
    "claude-opus-5-6-code": ("claude-code", "claude-opus-5-6", "Claude Opus 5.6"),
    "claude-sonnet-5-6-code": ("claude-code", "claude-sonnet-5-6", "Claude Sonnet 5.6"),
}

RETAINED_55_MODELS: tuple[str, ...] = (
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5-5-oauth",
    "claude-sonnet-5-5-oauth",
    "claude-opus-5-5-code",
    "claude-sonnet-5-5-code",
)

EXPECTED_PRICING: dict[str, dict[str, Any]] = {
    "claude-opus-5-6": {
        "input": 4.0,
        "cached_input": 0.2,
        "cache_5m": 5.0,
        "cache_1h": 8.0,
        "output": 20.0,
        "unit": "per_1m_tokens",
    },
    "claude-sonnet-5-6": {
        "input": 2.0,
        "cached_input": 0.1,
        "cache_5m": 2.5,
        "cache_1h": 4.0,
        "output": 10.0,
        "unit": "per_1m_tokens",
    },
}


def test_claude56_models_registered_and_55_models_retained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    listed = dict(mc.listed_models())

    for key, (provider, model_id, display_name) in EXPECTED_NEW_MODELS.items():
        entry = mc.get_model_config(key)
        assert entry is not None, f"{key} missing from merged catalog"
        assert entry["provider"] == provider, key
        assert entry["model_id"] == model_id, key
        assert entry["display_name"] == display_name, key
        assert entry["visible"] is True, key
        assert entry["context"] == 1_000_000, key
        assert entry["parameters"]["max_tokens"] == 128_000, key
        assert entry["reasoning"]["default"] == "medium", key
        assert entry["reasoning"]["efforts"] == ["low", "medium", "high", "xhigh", "max"], key
        if provider != "claude-code":
            assert key in listed, key

        if provider in ("anthropic", "claude-oauth"):
            thinking = entry["parameters"]["thinking"]
            assert thinking["type"] == "adaptive", key
            assert thinking["block_binding"]["prefix_mismatch_behavior"] == "drop_block", key
            assert "thinking-binding-controls-2026-08-01" in entry["additional_betas"], key

    for key in RETAINED_55_MODELS:
        entry = mc.get_model_config(key)
        assert entry is not None, f"retained model {key} missing"
        assert entry["visible"] is True, f"retained model {key} must stay visible"
        if entry["provider"] != "claude-code":
            assert key in listed, key


def test_claude56_pricing_matches_55_and_notional_refs_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    meta = overlay_mod.load_dalton_meta()
    index = build_notional_price_index()

    for model_id, expected_rates in EXPECTED_PRICING.items():
        old_id = model_id.replace("5-6", "5-5")
        assert find_model_pricing(model_id, provider="anthropic") == expected_rates
        assert find_model_pricing(model_id, provider="anthropic") == find_model_pricing(
            old_id, provider="anthropic"
        )
        assert find_model_pricing(model_id, provider="claude-oauth") == expected_rates

        cards = [c for c in mc.manifest["models"]["anthropic"] if c.get("id") == model_id]
        assert len(cards) == 1, model_id
        assert cards[0]["context_window"] == 1_000_000
        assert cards[0]["max_output"] == 128_000

        assert meta[model_id]["family"] == "anthropic-claude"
        assert meta[model_id]["billing"] == "cash"
        assert meta[model_id]["tool_calling"] is True

        oauth_key = f"{model_id}-oauth"
        assert meta[oauth_key]["family"] == "anthropic-claude"
        assert meta[oauth_key]["billing"] == "subscription"
        assert meta[oauth_key]["notional_ref"] == model_id
        prov, pid = resolve_pricing_identity(oauth_key)
        assert is_subscription_model(oauth_key, pricing_model_id=pid, pricing_provider=prov) is True
        assert resolve_notional_card(oauth_key, pricing_model_id=pid, pricing_provider=prov, index=index) is not None


def test_claude56_defaults_updated_and_upstream_preserved() -> None:
    dalton_settings = get_dalton_settings()
    assert dalton_settings.models.probe_models["claude-oauth"] == "claude-sonnet-5-6-oauth"
    assert "claude-opus-5-6-oauth" in dalton_settings.models.new_account_favorites
    assert "claude-sonnet-5-6-oauth" in dalton_settings.models.new_account_favorites
    assert "claude-opus-5-5-oauth" not in dalton_settings.models.new_account_favorites
    assert "claude-sonnet-5-5-oauth" not in dalton_settings.models.new_account_favorites
    assert "claude-opus-5-6-oauth" in dalton_settings.publish.reviewer_models
    assert "claude-opus-5-5-oauth" not in dalton_settings.publish.reviewer_models
    assert "claude-opus-5-6-oauth" in dalton_settings.publish.audit_fallback_models
    assert "claude-opus-5-5-oauth" not in dalton_settings.publish.audit_fallback_models

    agent_dalton = yaml.safe_load((REPO_ROOT / "agent_config.dalton.yaml").read_text(encoding="utf-8"))
    assert agent_dalton["llm"]["name"] == "gemini-4-neon-high-oauth"
    assert "claude-opus-5-6-oauth" in agent_dalton["llm"]["fallback"]
    assert "claude-opus-5-5-oauth" not in agent_dalton["llm"]["fallback"]

    agent_upstream = yaml.safe_load((REPO_ROOT / "agent_config.yaml").read_text(encoding="utf-8"))
    assert agent_upstream["llm"]["name"] == "claude-opus-5-5"

    curated = get_default_curated_setup_candidates()
    assert "claude-opus-5-6-oauth" in curated
    assert "claude-opus-5-5-oauth" not in curated

    setup_ts = (REPO_ROOT / "web/src/config/daltonSetup.ts").read_text(encoding="utf-8")
    assert "{ primary: 'claude-opus-5-6-oauth', fallback: 'claude-opus-5-5-medium-oauth' }" in setup_ts

    apply_role_py = (REPO_ROOT / "scripts/dalton/apply_role_models.py").read_text(encoding="utf-8")
    assert 'or "claude-opus-5-6-oauth"' in apply_role_py

    sheet_tsx = (
        REPO_ROOT / "web/src/pages/Settings/panels/dalton/TeamModelEditSheet.tsx"
    ).read_text(encoding="utf-8")
    assert 'placeholder="claude-sonnet-5-6"' in sheet_tsx
