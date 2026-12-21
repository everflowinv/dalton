"""Tests for Item 6: SpaceX (SPCX) and Anthropic (ANT) are listed (no hardcoded private exclusion) + Anthropic <-> ANT alias."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module(name: str, rel_path: str) -> Any:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_move_quant_allows_spcx_and_ant_as_listed_us_tickers() -> None:
    """dalton-stock-move move_quant must not reject SPCX or ANT/Anthropic as unlisted."""
    mq = _load_module(
        "test_move_quant_item6",
        "plugins/dalton/skills/dalton-stock-move/scripts/move_quant.py",
    )
    for sym in ("SPCX", "ANT"):
        ok, reason = mq.supports_extended_session(sym)
        assert ok is True, f"{sym} should be supported as a listed US ticker, got {reason}"
        assert sym not in mq.PRIVATE_TICKERS
    assert "ANTHROPIC" not in mq.PRIVATE_TICKERS


def test_move_quant_blocks_openai_fallback_and_coverage_private_in_extended_session(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """OPENAI retains fallback private guard, coverage is_private=true blocks pre/post before yfinance,
    and SPCX/ANT continue to pass."""
    import sys
    import types

    mq = _load_module(
        "test_move_quant_private_extended",
        "plugins/dalton/skills/dalton-stock-move/scripts/move_quant.py",
    )

    # Fallback set keeps OPENAI only (SPCX and ANT stay allowed)
    assert mq.PRIVATE_TICKERS == {"OPENAI"}
    ok_openai, reason_openai = mq.supports_extended_session("OPENAI")
    assert ok_openai is False
    assert reason_openai and "OPENAI" in reason_openai
    for sym in ("SPCX", "ANT"):
        ok_sym, reason_sym = mq.supports_extended_session(sym)
        assert ok_sym is True, f"{sym} should stay allowed, got {reason_sym}"

    # Fake yfinance that fails loudly if download() is ever reached for private tickers
    download_calls: list[Any] = []

    def _forbidden_download(*args: Any, **kwargs: Any) -> Any:
        download_calls.append((args, kwargs))
        raise AssertionError("yf.download must not be called for private tickers")

    fake_yf = types.ModuleType("yfinance")
    fake_yf.download = _forbidden_download  # type: ignore[attr-defined]
    fake_yf.Ticker = lambda _sym: types.SimpleNamespace(info={})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", fake_yf)

    cov_path = tmp_path / "coverage.yaml"
    cov_path.write_text(
        """
companies:
  - ticker: STRIPE
    name: Stripe
    tier: Watch
    is_private: true
    peer_group: payments
  - ticker: SPCX
    name: SpaceX
    tier: Core
    peer_group: space
  - ticker: ANT
    name: Anthropic
    tier: Core
    peer_group: ai
""",
        encoding="utf-8",
    )

    # 1) Coverage-marked private ticker is blocked in run_analyze pre/post before yf.download
    res_cov = mq.run_analyze("STRIPE", session="pre", coverage_path=str(cov_path))
    assert res_cov["ok"] is False
    assert res_cov["unsupported_session"] is True
    assert "STRIPE" in (res_cov.get("error") or "")

    # 2) OPENAI fallback is blocked in run_analyze pre/post even without coverage entry
    res_openai = mq.run_analyze("OPENAI", session="post", coverage_path=str(cov_path))
    assert res_openai["ok"] is False
    assert res_openai["unsupported_session"] is True
    assert "OPENAI" in (res_openai.get("error") or "")

    assert download_calls == []


def test_weekly_review_screen_movers_does_not_skip_spcx_or_anthropic_by_hardcode(
    tmp_path: Path,
) -> None:
    """dalton-weekly-review screen_movers must determine listed vs unlisted from data,
    not by hardcoding SPCX/SpaceX/Anthropic/ANT as private."""
    sm = _load_module(
        "test_weekly_screen_movers_item6",
        "plugins/dalton/skills/dalton-weekly-review/scripts/screen_movers.py",
    )
    cov_path = tmp_path / "coverage.yaml"
    cov_path.write_text(
        """
companies:
  - ticker: SPCX
    name: SpaceX
    tier: Core
    peer_group: space
  - ticker: ANT
    name: Anthropic
    tier: Core
    peer_group: ai
  - ticker: PRIVATE_CO
    name: Some Private Co
    tier: Watch
    is_private: true
    peer_group: ai
""",
        encoding="utf-8",
    )
    entries, _groups, skipped = sm.load_universe_from_coverage(str(cov_path))
    entry_tickers = {e["ticker"] for e in entries}
    assert "SPCX" in entry_tickers
    assert "ANT" in entry_tickers
    assert "PRIVATE_CO" not in entry_tickers
    assert any("PRIVATE_CO" in s for s in skipped)

