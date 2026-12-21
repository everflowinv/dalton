"""Contract test between backend pricing_export and model-usage-cost skill converter."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from src.dalton.services.team_model_catalog.compiled import compile_catalog_from_payload
from src.dalton.services.team_model_catalog.constants import empty_catalog_payload
from src.dalton.services.team_model_catalog.pricing_export import export_model_pricing_snapshot
from src.llms.pricing_utils import calculate_total_cost

_SKILL_SCRIPTS_DIR = (
    Path(__file__).resolve().parents[3]
    / "scripts"
    / "dalton"
    / "data_assets"
    / "skills"
    / "model-usage-cost"
    / "scripts"
)
if str(_SKILL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SKILL_SCRIPTS_DIR))

import model_usage_cost_cli as skill_cli  # noqa: E402


def _build_synthetic_snapshot() -> tuple[dict, dict[str, dict]]:
    tiered_card = {
        "input_tiers": [
            {
                "max_tokens": 200000,
                "rate": 2.0,
                "cached_input": 0.1,
                "cache_5m": 2.5,
                "cache_1h": 4.0,
            },
            {
                "max_tokens": None,
                "rate": 4.0,
                "cached_input": 0.2,
                "cache_5m": 5.0,
                "cache_1h": 8.0,
            },
        ],
        "output_tiers": [
            {"max_tokens": 200000, "rate": 10.0},
            {"max_tokens": None, "rate": 15.0},
        ],
        "input_pricing_mode": "input_dependent",
        "output_pricing_mode": "input_dependent",
    }
    progressive_card = {
        "input_tiers": [
            {"max_tokens": 100000, "rate": 1.0, "cached_input": 0.1},
            {"max_tokens": 500000, "rate": 2.0, "cached_input": 0.2},
        ],
        "output_tiers": [
            {"max_tokens": 100000, "rate": 4.0},
            {"max_tokens": 500000, "rate": 8.0},
        ],
        "output_pricing_mode": "input_dependent",
    }
    matrix_card = {
        "pricing_mode": "2d_matrix",
        "matrix": [
            {"input_max": 32000, "output_max": 200, "input": 0.5, "output": 1.5, "cached_input": 0.05},
            {"input_max": None, "output_max": None, "input": 1.0, "output": 3.0, "cached_input": 0.1},
        ],
    }
    peak_card = {
        "input": 0.3,
        "cached_input": 0.006,
        "output": 1.2,
        "peak_utc": [[1, 4]],
        "off_peak": {"input": 0.15, "cached_input": 0.003, "output": 0.6},
    }
    upstream_models = {
        "syn-tiered": {"provider": "vendor-a", "model_id": "syn-tiered"},
        "syn-progressive": {"provider": "vendor-b", "model_id": "syn-progressive"},
        "syn-matrix": {"provider": "vendor-c", "model_id": "syn-matrix"},
        "syn-peak": {"provider": "vendor-d", "model_id": "syn-peak"},
        "syn-sub-est": {"provider": "vendor-sub", "model_id": "syn-sub-est"},
    }
    upstream_providers = {
        "provider_config": {
            "vendor-a": {"billing": "cash", "sdk": "openai"},
            "vendor-b": {"billing": "cash", "sdk": "openai"},
            "vendor-c": {"billing": "cash", "sdk": "openai"},
            "vendor-d": {"billing": "cash", "sdk": "openai"},
            "vendor-sub": {"billing": "subscription", "sdk": "openai"},
        },
        "models": {
            "vendor-a": [{"id": "syn-tiered", "alias": ["syn-tiered-old"], "pricing": tiered_card}],
            "vendor-b": [{"id": "syn-progressive", "pricing": progressive_card}],
            "vendor-c": [{"id": "syn-matrix", "pricing": matrix_card}],
            "vendor-d": [{"id": "syn-peak", "pricing": peak_card}],
            "vendor-sub": [{"id": "syn-sub-est", "pricing": {"input": 0.0, "output": 0.0}}],
        },
    }
    native_overlay = {
        "dalton_meta": {
            "syn-sub-est": {
                "billing": "subscription",
                "notional_pricing": {
                    "input": 2.0,
                    "cached_input": 0.5,
                    "output": 6.0,
                    "estimated": True,
                },
            }
        }
    }
    compiled = compile_catalog_from_payload(
        empty_catalog_payload(),
        revision=15,
        oauth_sync_enabled=True,
        upstream_models_override=upstream_models,
        upstream_providers_override=upstream_providers,
        native_overlay_override=native_overlay,
        from_db=False,
    )
    snap = export_model_pricing_snapshot(compiled, generated_at="2026-12-21T08:00:00Z")
    return snap, {"syn-tiered": tiered_card}


@pytest.mark.parametrize(
    "fresh,cache_write_1h,cache_read,output",
    [
        # Exactly at tier-0 upper bound: prompt = 200_000 (<= max_tokens)
        (150_000, 20_000, 30_000, 12_000),
        # Exactly at tier-1 lower bound: prompt = 200_001 (= max_tokens + 1)
        (150_001, 20_000, 30_000, 12_000),
    ],
)
def test_exported_input_dependent_tiers_match_calculate_total_cost_at_boundary(
    fresh: int,
    cache_write_1h: int,
    cache_read: int,
    output: int,
) -> None:
    snap, cards = _build_synthetic_snapshot()
    prices, meta = skill_cli.convert_backend_pricing_snapshot(snap)
    assert meta["catalog_revision"] == 15

    entry = skill_cli.match_price_entry(prices, "vendor-a", "syn-tiered-old")
    assert entry is not None
    assert entry["cache_write_basis"] == "1h"

    actual = skill_cli._compute_entry_usd(
        entry,
        (fresh, cache_write_1h, cache_read, output),
        {"unit": "model-response"},
    )
    expected = calculate_total_cost(
        input_tokens=fresh + cache_write_1h + cache_read,
        output_tokens=output,
        cached_tokens=cache_read,
        cache_1h_tokens=cache_write_1h,
        pricing=cards["syn-tiered"],
    )["total_cost"]
    assert actual == pytest.approx(expected, rel=1e-12, abs=1e-12)


def test_exported_unsupported_peak_and_estimated_cards_convert_as_contracted() -> None:
    snap, _ = _build_synthetic_snapshot()
    prices, meta = skill_cli.convert_backend_pricing_snapshot(snap)
    assert set(meta["unsupported_models"]) == {"syn-progressive", "syn-matrix"}

    for prov, model in (("vendor-b", "syn-progressive"), ("vendor-c", "syn-matrix")):
        blocked = skill_cli.match_price_entry(prices, prov, model)
        assert blocked is not None
        assert blocked["public_price"] is False
        assert blocked["input"] is None
        assert blocked["unsupported_reason"]

    peak = skill_cli.match_price_entry(prices, "vendor-d", "syn-peak")
    assert peak is not None
    assert peak["peak_estimate"] is True
    assert peak["input"] == 0.3
    assert peak["output"] == 1.2

    sub_est = skill_cli.match_price_entry(prices, "vendor-sub", "syn-sub-est")
    assert sub_est is not None
    assert sub_est["estimated"] is True
    assert "估算" in sub_est["note"]


def test_supplement_prices_json_has_no_duplicates_and_no_overlap_with_backend_export() -> None:

    prices_path = (
        Path(__file__).resolve().parents[3]
        / "scripts"
        / "dalton"
        / "data_assets"
        / "skills"
        / "model-usage-cost"
        / "references"
        / "prices.json"
    )
    raw = prices_path.read_bytes()
    import price_catalog_schema as schema  # noqa: E402

    # Check the parser's normalized keys, as runtime loads them.
    parsed, _ = schema.parse_price_catalog_bytes(raw, allow_empty=True)
    entries = []
    for (provider, model), items in parsed.items():
        assert (provider, model) != ("openai", "gpt-6.2-astra")
        effs = [item.get("effective_from") for item in items]
        assert len(effs) == len(set(effs)), f"duplicate supplement entry: {(provider, model)} {effs}"
        entries.append({"provider": provider, "model": model})

    compiled = compile_catalog_from_payload(
        empty_catalog_payload(),
        revision=0,
        oauth_sync_enabled=True,
        from_db=False,
    )
    snap = export_model_pricing_snapshot(compiled, generated_at="2026-12-21T00:00:00Z")
    backend_prices, _ = skill_cli.convert_backend_pricing_snapshot(snap)
    for row in entries:
        hit = skill_cli.match_price_entry(
            backend_prices,
            row["provider"],
            row["model"],
            strip_oauth=True,
        )
        assert hit is None, (
            f"supplement entry {(row['provider'], row['model'])} overlaps backend card {hit.get('model_key')}"
        )
