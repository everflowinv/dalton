"""GPT-6.3 Astra (Codex OAuth) in the Dalton overlay; GPT-6.2 Astra OAuth hidden; users move via switch_model_refs."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.dalton.ops import switch_model_refs as sw
from src.dalton.llm import overlay as overlay_mod
from src.dalton.llm.notional_pricing import (
    build_notional_price_index,
    calculate_notional_cost,
    is_subscription_model,
    resolve_notional_card,
)
from src.dalton.services.team_model_catalog.service import get_default_curated_setup_candidates
from src.llms.llm import LLM
from src.llms.pricing_utils import resolve_pricing_identity

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_gpt63_astra_oauth_visible_and_gpt62_astra_oauth_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    listed = dict(mc.listed_models())

    entry = mc.get_model_config("gpt-6.3-astra-oauth")
    assert entry is not None
    assert entry["provider"] == "codex-oauth"
    assert entry["model_id"] == "gpt-6.3-astra"
    assert entry["display_name"] == "GPT-6.3 Astra"
    assert entry["visible"] is True
    assert entry["context"] == 1050000
    assert entry["input_modalities"] == ["text", "image", "pdf"]
    assert entry["reasoning"]["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert "plus" in entry["oauth_plans"]
    assert "gpt-6.3-astra-oauth" in listed

    # Dalton keeps the OpenAI API line hidden in the overlay (OAuth subscription line is visible).
    assert mc.get_model_config("gpt-6.3-astra")["visible"] is False
    assert "gpt-6.3-astra" not in listed

    # 6.2 Astra OAuth was retired upstream and removed from the overlay.
    assert mc.get_model_config("gpt-6.2-astra-oauth") is None
    assert "gpt-6.2-astra-oauth" not in listed

    curated = get_default_curated_setup_candidates()
    assert "gpt-6.3-astra-oauth" in curated
    assert "gpt-6.2-astra-oauth" not in curated
    setup_ts = (REPO_ROOT / "web/src/config/daltonSetup.ts").read_text(encoding="utf-8")
    assert "'gpt-6.3-astra-oauth'" in setup_ts
    assert "'gpt-6.2-astra-oauth'" not in setup_ts


def test_gpt63_astra_oauth_notional_pricing_matches_published_rates() -> None:
    key = "gpt-6.3-astra-oauth"
    assert overlay_mod.load_dalton_meta()[key]["notional_ref"] == "gpt-6.3-astra"
    prov, pid = resolve_pricing_identity(key)
    assert is_subscription_model(key, pricing_model_id=pid, pricing_provider=prov) is True
    card = resolve_notional_card(key, pricing_model_id=pid, pricing_provider=prov, index=build_notional_price_index())
    assert card is not None
    # Up to 272K input: 100K in x $8 + 100K out x $40.
    short_total, _ = calculate_notional_cost(card, input_tokens=100_000, output_tokens=100_000)
    assert short_total == pytest.approx(0.1 * 8.0 + 0.1 * 40.0)
    # Past 272K input the whole call bills at the long-context rate: 300K in x $16 + 100K out x $60.
    long_total, _ = calculate_notional_cost(card, input_tokens=300_000, output_tokens=100_000)
    assert long_total == pytest.approx(0.3 * 16.0 + 0.1 * 60.0)


def test_backend_pricing_export_includes_gpt63_astra() -> None:
    from src.dalton.services.team_model_catalog.compiled import compile_catalog_from_payload
    from src.dalton.services.team_model_catalog.constants import empty_catalog_payload
    from src.dalton.services.team_model_catalog.pricing_export import export_model_pricing_snapshot

    compiled = compile_catalog_from_payload(
        empty_catalog_payload(),
        revision=0,
        oauth_sync_enabled=True,
        from_db=False,
    )
    snap = export_model_pricing_snapshot(compiled, generated_at="2026-12-21T00:00:00Z")
    row = next(r for r in snap["models"] if r["provider"] == "openai" and r["model_id"] == "gpt-6.3-astra")
    assert row["input_pricing_mode"] == "input_dependent"
    assert row["output_pricing_mode"] == "input_dependent"
    assert row["input_tiers"][0]["max_tokens"] == 272000
    assert (row["input_tiers"][0]["rate"], row["input_tiers"][0]["cached_input"]) == (8.0, 0.4)
    assert row["output_tiers"][0]["rate"] == 40.0
    assert row["input_tiers"][1]["max_tokens"] is None
    assert (row["input_tiers"][1]["rate"], row["input_tiers"][1]["cached_input"]) == (16.0, 0.8)
    assert row["output_tiers"][1]["rate"] == 60.0


def test_switch_moves_gpt62_astra_oauth_selection_to_gpt63(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LLM, "_model_config", None)
    mappings = sw.parse_mappings(["gpt-6.2-astra-oauth"], ["gpt-6.3-astra-oauth"])
    sw.validate_target_models(mappings)
    patch, changed = sw.build_preference_patch(
        {
            "preferred_model": "gpt-6.2-astra-oauth",
            "fallback_models": ["gpt-6.2-astra-oauth", "gpt-6.2-sol-oauth"],
            "profiles": {"gpt-6.2-astra-oauth": {"reasoning_effort": "high"}},
        },
        {},
        mappings,
    )
    assert patch["preferred_model"] == "gpt-6.3-astra-oauth"
    assert patch["fallback_models"] == ["gpt-6.3-astra-oauth", "gpt-6.2-sol-oauth"]
    assert patch["profiles"] == {
        "gpt-6.3-astra-oauth": {"reasoning_effort": "high"},
        "gpt-6.2-astra-oauth": None,
    }
    assert {"preferred_model", "fallback_models", "profiles"} <= set(changed)
