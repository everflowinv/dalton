"""Unit tests for model pricing snapshot export, internal endpoint, and fallback card derivation."""

from __future__ import annotations

import logging
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.dalton.app import internal_usage_router as usage_router_mod
from src.dalton.app.router import router as dalton_api_router
from src.dalton.capabilities import CORE_CAPABILITY
from src.dalton.capability_parts.registries import DALTON_ROUTE_CAPABILITY_REGISTRY
from src.dalton.llm import notional_pricing as np_mod
from src.dalton.llm import overlay as overlay_mod
from src.dalton.services.team_model_catalog.compiled import compile_catalog_from_payload
from src.dalton.services.team_model_catalog.constants import empty_catalog_payload
from src.dalton.services.team_model_catalog.pricing_export import (
    PRICING_SNAPSHOT_CURRENCY,
    PRICING_SNAPSHOT_SCHEMA_VERSION,
    PRICING_SNAPSHOT_UNIT,
    export_model_pricing_snapshot,
)
from src.llms.pricing_utils import calculate_total_cost

VALID_SERVICE_TOKEN = "test-model-pricing-service-token-1234567890abcdef"


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(dalton_api_router)
    return app


def test_export_model_pricing_snapshot_covers_cash_nominal_tiered_and_off_peak() -> None:
    upstream_models = {
        "cash-peak-model": {"provider": "vendor-a", "model_id": "model-alpha"},
        "cash-tiered-model": {"provider": "vendor-b", "model_id": "model-beta"},
        "sub-plan-model": {"provider": "vendor-sub", "model_id": "model-gamma"},
        "sub-no-meta-model": {"provider": "vendor-sub", "model_id": "model-delta"},
    }
    upstream_providers = {
        "provider_config": {
            "vendor-a": {"billing": "cash", "sdk": "openai"},
            "vendor-b": {"billing": "cash", "sdk": "openai"},
            "vendor-sub": {"billing": "subscription", "sdk": "openai"},
        },
        "models": {
            "vendor-a": [
                {
                    "id": "model-alpha",
                    "alias": ["alpha-legacy", "alpha-legacy"],
                    "pricing": {"input": 1.0, "output": 2.0},
                }
            ],
            "vendor-b": [
                {
                    "id": "model-beta",
                    "alias": ["beta-v1"],
                    "pricing": {
                        "input_tiers": [
                            {"max_tokens": 200000, "rate": 2.0, "cached_input": 0.1, "cache_5m": 2.5},
                            {"max_tokens": None, "rate": 4.0, "cached_input": 0.2, "cache_5m": 5.0},
                        ],
                        "output_tiers": [
                            {"max_tokens": 200000, "rate": 10.0},
                            {"max_tokens": None, "rate": 15.0},
                        ],
                        "input_pricing_mode": "input_dependent",
                        "output_pricing_mode": "input_dependent",
                    },
                }
            ],
            "vendor-sub": [
                {
                    "id": "model-gamma",
                    "alias": ["gamma-plan"],
                    "pricing": {"input": 0.0, "cached_input": 0.0, "output": 0.0},
                },
                {
                    "id": "model-delta",
                    "pricing": {"input": 0.0, "cached_input": 0.0, "output": 0.0},
                },
            ],
        },
    }
    native_overlay = {
        "dalton_meta": {
            "sub-plan-model": {
                "billing": "subscription",
                "notional_pricing": {
                    "input": 4.0,
                    "output": 20.0,
                    "cached_input": 0.2,
                    "cache_5m": 5.0,
                    "cache_1h": 8.0,
                    "source_kind": "estimated",
                    "estimated": True,
                },
            },
            "sub-no-meta-model": {
                "billing": "subscription",
                "notional_pricing": {"input": 5.0, "output": 15.0, "cached_input": 0.5},
            },
        }
    }
    team_override_payload = {
        "providers": {
            "models": {
                "vendor-a": [
                    {
                        "id": "model-alpha",
                        "alias": ["alpha-legacy", "alpha-legacy"],
                        "pricing": {
                            "input": 3.0,
                            "output": 12.0,
                            "cached_input": 0.3,
                            "cache_hit": 0.3,
                            "cache_5m": 3.75,
                            "cache_1h": 6.0,
                            "cache_storage": 1.0,
                            "peak_utc": [[1, 4], [6, 10]],
                            "peak_days": [1, 2, 3, 4, 5],
                            "peak_days_utc_offset": 8,
                            "off_peak": {"input": 1.5, "output": 6.0, "cached_input": 0.15},
                            "source_kind": "official",
                            "estimated": False,
                        },
                    }
                ]
            }
        }
    }
    compiled = compile_catalog_from_payload(
        team_override_payload,
        revision=12,
        oauth_sync_enabled=True,
        upstream_models_override=upstream_models,
        upstream_providers_override=upstream_providers,
        native_overlay_override=native_overlay,
        from_db=True,
    )

    snap = export_model_pricing_snapshot(compiled, generated_at="2026-12-21T08:00:00Z")
    assert snap["schema_version"] == PRICING_SNAPSHOT_SCHEMA_VERSION
    assert snap["catalog_revision"] == 12
    assert snap["generated_at"] == "2026-12-21T08:00:00Z"
    assert snap["currency"] == PRICING_SNAPSHOT_CURRENCY
    assert snap["unit"] == PRICING_SNAPSHOT_UNIT

    by_key = {item["model_key"]: item for item in snap["models"]}
    assert set(by_key) == {
        "cash-peak-model",
        "cash-tiered-model",
        "sub-plan-model",
        "sub-no-meta-model",
    }

    peak = by_key["cash-peak-model"]
    assert peak["provider"] == "vendor-a"
    assert peak["model_id"] == "model-alpha"
    assert peak["aliases"] == ["alpha-legacy"]
    assert peak["billing"] == "cash"
    assert peak["cache_5m"] == 3.75
    assert peak["cache_1h"] == 6.0
    assert peak["cache_hit"] == 0.3
    assert peak["cache_storage"] == 1.0
    assert peak["peak_utc"] == [[1, 4], [6, 10]]
    assert peak["peak_days"] == [1, 2, 3, 4, 5]
    assert peak["peak_days_utc_offset"] == 8
    assert peak["off_peak"] == {"input": 1.5, "output": 6.0, "cached_input": 0.15}
    assert peak["source_kind"] == "official"
    assert peak["estimated"] is False

    tiered = by_key["cash-tiered-model"]
    assert tiered["billing"] == "cash"
    assert tiered["input_pricing_mode"] == "input_dependent"
    assert tiered["output_pricing_mode"] == "input_dependent"
    assert len(tiered["input_tiers"]) == 2
    assert len(tiered["output_tiers"]) == 2
    assert "source_kind" not in tiered
    assert "estimated" not in tiered

    sub = by_key["sub-plan-model"]
    assert sub["billing"] == "subscription"
    assert sub["aliases"] == ["gamma-plan"]
    assert sub["input"] == 4.0
    assert sub["output"] == 20.0
    assert sub["cached_input"] == 0.2
    assert sub["cache_5m"] == 5.0
    assert sub["cache_1h"] == 8.0
    assert sub["source_kind"] == "estimated"
    assert sub["estimated"] is True

    sub_no_meta = by_key["sub-no-meta-model"]
    assert "source_kind" not in sub_no_meta
    assert "estimated" not in sub_no_meta


def test_export_reflects_team_override_and_never_uses_zero_subscription_cash_card() -> None:
    upstream_models = {
        "cash-model": {"provider": "vendor-cash", "model_id": "cash-one"},
        "sub-model": {"provider": "vendor-sub", "model_id": "sub-one"},
    }
    upstream_providers = {
        "provider_config": {
            "vendor-cash": {"billing": "cash", "sdk": "openai"},
            "vendor-sub": {"billing": "subscription", "sdk": "openai"},
        },
        "models": {
            "vendor-cash": [
                {"id": "cash-one", "pricing": {"input": 1.0, "output": 4.0, "cached_input": 0.1}}
            ],
            "vendor-sub": [
                {"id": "sub-one", "pricing": {"input": 0.0, "output": 0.0, "cached_input": 0.0}}
            ],
        },
    }
    native_overlay = {
        "dalton_meta": {
            "sub-model": {
                "billing": "subscription",
                "notional_pricing": {
                    "input": 2.5,
                    "output": 9.0,
                    "cached_input": 0.25,
                    "source_kind": "estimated",
                    "estimated": True,
                },
            }
        }
    }
    db_override_payload = {
        "providers": {
            "models": {
                "vendor-cash": [
                    {
                        "id": "cash-one",
                        "pricing": {
                            "input": 7.5,
                            "output": 30.0,
                            "cache_read": 0.75,
                            "cache_5m": 9.0,
                            "cache_1h": 15.0,
                        },
                    }
                ]
            }
        }
    }
    compiled = compile_catalog_from_payload(
        db_override_payload,
        revision=42,
        oauth_sync_enabled=True,
        upstream_models_override=upstream_models,
        upstream_providers_override=upstream_providers,
        native_overlay_override=native_overlay,
        from_db=True,
    )

    snap = export_model_pricing_snapshot(compiled, generated_at="2026-12-21T08:00:00Z")
    assert snap["catalog_revision"] == 42
    by_key = {item["model_key"]: item for item in snap["models"]}

    assert by_key["cash-model"]["input"] == 7.5
    assert by_key["cash-model"]["output"] == 30.0
    assert by_key["cash-model"]["cached_input"] == 0.75
    assert by_key["cash-model"]["cache_5m"] == 9.0
    assert by_key["cash-model"]["cache_1h"] == 15.0

    assert by_key["sub-model"]["billing"] == "subscription"
    assert by_key["sub-model"]["input"] == 2.5
    assert by_key["sub-model"]["output"] == 9.0
    assert by_key["sub-model"]["source_kind"] == "estimated"
    assert by_key["sub-model"]["estimated"] is True


def test_real_catalog_export_contains_no_zero_priced_subscription_shadows() -> None:
    compiled = compile_catalog_from_payload(
        empty_catalog_payload(),
        revision=0,
        oauth_sync_enabled=True,
        from_db=False,
    )
    snap = export_model_pricing_snapshot(compiled, generated_at="2026-12-21T08:00:00Z")
    assert len(snap["models"]) > 0
    for item in snap["models"]:
        if item["billing"] == "subscription":
            has_nonzero_flat = (item.get("input") or 0) > 0 or (item.get("output") or 0) > 0
            has_tiers = bool(item.get("input_tiers") or item.get("output_tiers"))
            assert has_nonzero_flat or has_tiers, f"unexpected zero subscription card: {item}"


def test_internal_model_pricing_endpoint_auth_and_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[("internal_usage_router.py", "get_model_pricing_endpoint")]
        == CORE_CAPABILITY
    )
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", VALID_SERVICE_TOKEN)

    compiled = compile_catalog_from_payload(
        empty_catalog_payload(),
        revision=99,
        oauth_sync_enabled=True,
        from_db=True,
    )
    fake_confirmed = create_autospec(
        usage_router_mod.confirmed_catalog,
        return_value=compiled,
    )
    monkeypatch.setattr(usage_router_mod, "confirmed_catalog", fake_confirmed)

    client = TestClient(_make_app())
    url = "/api/v1/dalton/internal/model-pricing"

    assert client.get(url).status_code == 401
    assert (
        client.get(url, headers={"X-Service-Token": "wrong-token-12345678901234567890"}).status_code
        == 401
    )
    fake_confirmed.assert_not_awaited()

    resp = client.get(url, headers={"X-Service-Token": VALID_SERVICE_TOKEN})
    assert resp.status_code == 200
    fake_confirmed.assert_awaited_once()
    body = resp.json()
    assert body["schema_version"] == PRICING_SNAPSHOT_SCHEMA_VERSION
    assert body["catalog_revision"] == 99
    assert isinstance(body["generated_at"], str) and body["generated_at"].endswith("Z")
    assert body["currency"] == PRICING_SNAPSHOT_CURRENCY
    assert body["unit"] == PRICING_SNAPSHOT_UNIT
    assert isinstance(body["models"], list) and len(body["models"]) == len(compiled.model_view)


def test_exported_2d_matrix_card_matches_original_cost_calculation() -> None:
    matrix_card = {
        "pricing_mode": "2d_matrix",
        "discount": 0.8,
        "matrix": [
            {
                "input_max": 32000,
                "output_max": 200,
                "input": 0.29,
                "output": 1.14,
                "cached_input": 0.057,
            },
            {
                "input_max": 32000,
                "output_max": None,
                "input": 0.43,
                "output": 2.0,
                "cached_input": 0.086,
            },
            {
                "input_max": None,
                "output_max": None,
                "input": 0.57,
                "output": 2.29,
                "cached_input": 0.11,
            },
        ],
        "unit": "per_1m_tokens",
    }
    compiled = compile_catalog_from_payload(
        empty_catalog_payload(),
        revision=7,
        oauth_sync_enabled=True,
        upstream_models_override={
            "matrix-model": {"provider": "vendor-matrix", "model_id": "matrix-one"},
        },
        upstream_providers_override={
            "provider_config": {"vendor-matrix": {"billing": "cash", "sdk": "openai"}},
            "models": {"vendor-matrix": [{"id": "matrix-one", "pricing": matrix_card}]},
        },
        native_overlay_override={},
        from_db=False,
    )
    snap = export_model_pricing_snapshot(compiled, generated_at="2026-12-21T08:00:00Z")
    exported = next(item for item in snap["models"] if item["model_key"] == "matrix-model")
    assert exported["pricing_mode"] == "2d_matrix"
    assert exported["discount"] == 0.8
    assert exported["matrix"] == matrix_card["matrix"]

    for inp, out, cached in ((10_000, 150, 2_000), (20_000, 500, 4_000), (50_000, 800, 10_000)):
        expected = calculate_total_cost(
            input_tokens=inp,
            output_tokens=out,
            cached_tokens=cached,
            pricing=matrix_card,
        )
        actual = calculate_total_cost(
            input_tokens=inp,
            output_tokens=out,
            cached_tokens=cached,
            pricing=exported,
        )
        assert actual["total_cost"] == pytest.approx(expected["total_cost"])
        assert actual["breakdown"] == expected["breakdown"]


def test_fallback_oauth_cards_match_catalog_including_cache_write_rates() -> None:
    compiled = compile_catalog_from_payload(
        empty_catalog_payload(),
        revision=0,
        oauth_sync_enabled=True,
        from_db=False,
    )
    fallback_cards = np_mod.get_fallback_oauth_cards()
    checked_catalog_backed = 0
    for key, fb_card in fallback_cards.items():
        meta_entry = compiled.dalton_meta.get(key)
        raw_card = None
        if isinstance(meta_entry, dict):
            if isinstance(meta_entry.get("notional_pricing"), dict):
                raw_card = meta_entry["notional_pricing"]
            elif meta_entry.get("notional_ref"):
                raw_card = np_mod._lookup_pricing_in_model_config(
                    compiled.model_config, str(meta_entry["notional_ref"])
                )
        if raw_card is None:
            # Keys absent from the active catalog must retain their legacy fallback entry.
            assert key in np_mod._FALLBACK_OAUTH_LEGACY_CARDS
            assert fb_card == np_mod._FALLBACK_OAUTH_LEGACY_CARDS[key]
            continue

        expected = np_mod._extract_fallback_rates_from_card(raw_card)
        assert fb_card == expected, f"fallback mismatch for {key}: {fb_card} != {expected}"
        checked_catalog_backed += 1

    # Ensure cards with cache_5m and cache_1h were actually verified from the catalog.
    assert checked_catalog_backed >= 4
    assert any("cache_5m" in c and "cache_1h" in c for c in fallback_cards.values())


def test_fallback_oauth_derivation_failure_warns_skips_cache_and_retries(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(np_mod, "_FALLBACK_OAUTH_CARDS_CACHE", None)
    real_loader = overlay_mod.load_overlay_data
    failing_loader = create_autospec(
        overlay_mod.load_overlay_data,
        side_effect=RuntimeError("boom"),
    )
    monkeypatch.setattr(overlay_mod, "load_overlay_data", failing_loader)

    with caplog.at_level(logging.WARNING, logger=np_mod.__name__):
        first = np_mod.get_fallback_oauth_cards()
    assert first == np_mod._FALLBACK_OAUTH_LEGACY_CARDS
    assert np_mod._FALLBACK_OAUTH_CARDS_CACHE is None
    assert any("failed to derive fallback OAuth cards" in rec.message for rec in caplog.records)

    # Next call retries and caches the successful result.
    monkeypatch.setattr(overlay_mod, "load_overlay_data", real_loader)
    second = np_mod.get_fallback_oauth_cards()
    assert np_mod._FALLBACK_OAUTH_CARDS_CACHE is second
    assert len(second) > len(np_mod._FALLBACK_OAUTH_LEGACY_CARDS)
