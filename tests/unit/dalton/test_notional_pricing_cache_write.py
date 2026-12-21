"""Unit tests for cache_5m / cache_1h preservation on flat notional pricing cards."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

from src.dalton.llm import notional_pricing as np_mod
from src.dalton.llm import overlay as overlay_mod
from src.dalton.llm.notional_pricing import (
    _canonical_card_signature,
    build_notional_price_index,
    calculate_notional_cost,
    normalize_notional_card,
    resolve_notional_card,
)


def test_normalize_flat_card_preserves_present_cache_write_rates() -> None:
    card = normalize_notional_card(
        {
            "input": 4,
            "output": 20,
            "cache_read": 0.2,
            "cache_5m": 5,
            "cache_1h": 8,
            "source_kind": "official",
            "estimated": False,
        },
        include_source_meta=True,
    )
    assert card == {
        "input": 4.0,
        "output": 20.0,
        "cached_input": 0.2,
        "cache_5m": 5.0,
        "cache_1h": 8.0,
        "source_kind": "official",
        "estimated": False,
    }


def test_normalize_flat_card_omits_absent_or_none_cache_write_rates() -> None:
    card = normalize_notional_card(
        {
            "input": 4.0,
            "output": 20.0,
            "cached_input": 0.2,
            "cache_5m": None,
        }
    )
    assert card == {
        "input": 4.0,
        "output": 20.0,
        "cached_input": 0.2,
    }
    assert "cache_5m" not in card
    assert "cache_1h" not in card


def test_flat_notional_card_bills_cache_1h_and_cache_5m_without_charging_input_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_card = {
        "input": 4.0,
        "cache_5m": 5.0,
        "cache_1h": 8.0,
        "cached_input": 0.2,
        "output": 20.0,
    }
    dalton_meta = {
        "synthetic-sub-oauth": {
            "billing": "subscription",
            "notional_pricing": raw_card,
        }
    }
    monkeypatch.setattr(
        overlay_mod,
        "load_dalton_meta",
        create_autospec(overlay_mod.load_dalton_meta, return_value=dalton_meta),
    )
    overlay_loader = create_autospec(
        overlay_mod.load_overlay_data,
        return_value={"models": {}},
    )

    idx = build_notional_price_index(overlay_loader=overlay_loader)
    resolved = resolve_notional_card("synthetic-sub-oauth", index=idx)
    assert resolved == raw_card

    # Design doc §2 example: 1,000,000 input (500K fresh, 300K cache_1h, 200K cached_read),
    # 100,000 output -> 0.5*4 + 0.3*8 + 0.2*0.2 + 0.1*20 = 6.44 (not 5.24).
    cost_1h, breakdown_1h = calculate_notional_cost(
        resolved,
        input_tokens=1_000_000,
        cached_tokens=200_000,
        cache_1h_tokens=300_000,
        output_tokens=100_000,
    )
    assert cost_1h == pytest.approx(6.44)
    assert breakdown_1h["input"] == {"tokens": 500_000, "cost": pytest.approx(2.0)}
    assert breakdown_1h["cached_input"] == {"tokens": 200_000, "cost": pytest.approx(0.04)}
    assert breakdown_1h["cache_1h_creation"] == {"tokens": 300_000, "cost": pytest.approx(2.4)}
    assert breakdown_1h["output"] == {"tokens": 100_000, "cost": pytest.approx(2.0)}

    # Same example with 300K cache_5m -> 0.5*4 + 0.3*5 + 0.2*0.2 + 0.1*20 = 5.54.
    cost_5m, breakdown_5m = calculate_notional_cost(
        resolved,
        input_tokens=1_000_000,
        cached_tokens=200_000,
        cache_5m_tokens=300_000,
        output_tokens=100_000,
    )
    assert cost_5m == pytest.approx(5.54)
    assert breakdown_5m["input"] == {"tokens": 500_000, "cost": pytest.approx(2.0)}
    assert breakdown_5m["cache_5m_creation"] == {"tokens": 300_000, "cost": pytest.approx(1.5)}


def test_flat_notional_card_without_write_rates_keeps_existing_behavior() -> None:
    card = normalize_notional_card({"input": 4.0, "output": 20.0, "cached_input": 0.2})
    assert card == {"input": 4.0, "output": 20.0, "cached_input": 0.2}

    cost, breakdown = calculate_notional_cost(
        card,
        input_tokens=1_000_000,
        cached_tokens=200_000,
        cache_1h_tokens=300_000,
        output_tokens=100_000,
    )
    assert cost == pytest.approx(5.24)
    assert breakdown["input"] == {"tokens": 800_000, "cost": pytest.approx(3.2)}
    assert "cache_1h_creation" not in breakdown
    assert "cache_5m_creation" not in breakdown


def test_canonical_card_signature_distinguishes_cache_write_rates() -> None:
    base = normalize_notional_card({"input": 4.0, "output": 20.0, "cached_input": 0.2})
    with_5m = normalize_notional_card(
        {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_5m": 5.0}
    )
    with_1h = normalize_notional_card(
        {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_1h": 8.0}
    )
    with_1h_alt = normalize_notional_card(
        {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_1h": 10.0}
    )
    assert len(
        {
            _canonical_card_signature(base),
            _canonical_card_signature(with_5m),
            _canonical_card_signature(with_1h),
            _canonical_card_signature(with_1h_alt),
        }
    ) == 4
    assert np_mod._canonical_card_signature(with_1h) == np_mod._canonical_card_signature(
        {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_1h": 8.0}
    )
