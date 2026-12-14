"""Unit tests for crumb-free 1m chart pre-market fallback and shared pre-market path — no network."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from curl_cffi import requests as cf_requests
from yfinance.data import YfData

from src.dalton import extended_hours
from src.data_client.yfinance import data_source
from src.data_client.yfinance.data_source import (
    YFinanceDataSource,
    _fetch_single_snapshot_with_pre_market,
)

_ET = ZoneInfo("America/New_York")


def _ts(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=_ET).timestamp())


def _chart_payload(
    symbol: str,
    *,
    reg_price: float,
    reg_time: int,
    timestamps: list[int],
    closes: list[float | None],
    prev_close: float | None = None,
) -> dict:
    meta: dict = {
        "symbol": symbol,
        "regularMarketPrice": reg_price,
        "regularMarketTime": reg_time,
    }
    if prev_close is not None:
        meta["chartPreviousClose"] = prev_close
    return {
        "chart": {
            "result": [
                {
                    "meta": meta,
                    "timestamp": timestamps,
                    "indicators": {"quote": [{"close": closes}]},
                }
            ],
            "error": None,
        }
    }


def _fake_cf_response(payload: dict) -> cf_requests.Response:
    resp = create_autospec(cf_requests.Response, instance=True)
    resp.raise_for_status.return_value = None
    resp.json.return_value = payload
    return resp


def _pin_data_source_now(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    class _PinnedNow(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz is not None else moment.replace(tzinfo=None)

    monkeypatch.setattr(data_source, "datetime", _PinnedNow)


@pytest.mark.asyncio
async def test_pre_market_snapshot_falls_back_to_1m_chart_on_quote_401(monkeypatch):
    """When /v7/finance/quote fails (401/crumb 429 swallowed by yahoo_quotes), both batch and single paths recover pre-market price via crumb-free 1m chart."""
    pre_now = datetime(2026, 12, 14, 4, 15, tzinfo=_ET)
    fri_close = _ts(2026, 12, 11, 16, 0)
    mon_early_1 = _ts(2026, 12, 14, 4, 8)
    mon_early_2 = _ts(2026, 12, 14, 4, 10)
    mon_empty = _ts(2026, 12, 14, 4, 11)
    base_chart = {
        "symbol": "NVDA",
        "price": 125.57,
        "previous_close": 132.82,
        "change": -7.25,
        "change_percent": -5.4585,
        "as_of": fri_close * 1000,
        "regular_only": True,
        "volume": 7000,
    }

    _pin_data_source_now(monkeypatch, pre_now)
    monkeypatch.setattr(
        data_source,
        "_fetch_single_snapshot",
        create_autospec(
            data_source._fetch_single_snapshot,
            side_effect=lambda sym, ref: dict(base_chart, symbol=sym),
        ),
    )

    # Real yahoo_quotes catches 401 from YfData.get_raw_json, logs warning, returns {}.
    quote_401 = create_autospec(YfData.get_raw_json, side_effect=RuntimeError("HTTP 401 Unauthorized"))
    monkeypatch.setattr(YfData, "get_raw_json", quote_401)

    widened = float(np.float32(126.42))
    payload = _chart_payload(
        "NVDA",
        reg_price=125.57,
        reg_time=fri_close,
        timestamps=[mon_early_1, mon_early_2, mon_empty],
        closes=[126.10, widened, None],
        prev_close=132.82,
    )
    cf_get = create_autospec(cf_requests.get, return_value=_fake_cf_response(payload))
    monkeypatch.setattr(cf_requests, "get", cf_get)

    batch_snaps = await YFinanceDataSource().get_snapshots(["NVDA"])
    single_snap = _fetch_single_snapshot_with_pre_market("NVDA")

    assert len(batch_snaps) == 1
    for snap in (batch_snaps[0], single_snap):
        assert snap is not None
        assert snap["market_status"] == "early_trading"
        assert snap["regular_only"] is False
        assert snap["price"] == 125.57
        assert snap["regular_close"] == 125.57
        assert snap["last_trade_price"] == 126.42
        assert snap["last_trade_at"] == mon_early_2 * 1000
        assert snap["as_of"] == mon_early_2 * 1000
        assert snap["early_trading_change"] == pytest.approx(0.85)
        assert snap["early_trading_change_percent"] == pytest.approx(0.85 / 125.57 * 100)

    # YfData.get_raw_json was only called for /v7/finance/quote, never for the chart fallback.
    assert quote_401.call_count == 2
    assert all("/v7/finance/quote" in c.args[1] for c in quote_401.call_args_list)
    assert cf_get.call_count == 2
    assert cf_get.call_args.kwargs["params"] == {
        "interval": "1m",
        "range": "1d",
        "includePrePost": "true",
    }
    assert cf_get.call_args.kwargs["timeout"] == extended_hours._CHART_REQUEST_TIMEOUT_S
    assert cf_get.call_args.kwargs["impersonate"] == "chrome"


@pytest.mark.asyncio
async def test_pre_market_snapshot_does_not_fallback_when_quote_returns_partial_rows(
    monkeypatch,
):
    """When /v7/finance/quote returns at least one row (even if another symbol is missing), do NOT trigger 1m chart fallback."""
    pre_now = datetime(2026, 12, 14, 4, 15, tzinfo=_ET)
    fri_close = _ts(2026, 12, 11, 16, 0)
    result_rows = [
        {
            "symbol": "NVDA",
            "regularMarketPrice": 125.57,
            "regularMarketTime": fri_close,
            "preMarketPrice": 126.0,
            "preMarketTime": _ts(2026, 12, 14, 4, 9),
        }
    ]

    def _base(sym: str, ref) -> dict:
        price = 125.57 if sym == "NVDA" else 420.0
        return {
            "symbol": sym,
            "price": price,
            "previous_close": price - 1.0,
            "as_of": fri_close * 1000,
            "regular_only": True,
            "volume": 1000,
        }

    _pin_data_source_now(monkeypatch, pre_now)
    monkeypatch.setattr(
        data_source,
        "_fetch_single_snapshot",
        create_autospec(data_source._fetch_single_snapshot, side_effect=_base),
    )
    monkeypatch.setattr(
        YfData,
        "get_raw_json",
        create_autospec(YfData.get_raw_json, return_value={"quoteResponse": {"result": result_rows}}),
    )
    cf_get = create_autospec(cf_requests.get)
    monkeypatch.setattr(cf_requests, "get", cf_get)

    snaps = await YFinanceDataSource().get_snapshots(["NVDA", "MSFT"])
    cf_get.assert_not_called()
    assert [s.get("last_trade_price") for s in snaps] == [126.0, None]
    assert [s["regular_only"] for s in snaps] == [False, True]


@pytest.mark.asyncio
async def test_pre_market_chart_fallback_does_not_use_chart_previous_close_on_stale_snapshot(
    monkeypatch,
):
    """On Monday pre-market when the regular snapshot is still Thursday's, fallback omits previous_close instead of computing regular change from chartPreviousClose."""
    pre_now = datetime(2026, 12, 14, 4, 15, tzinfo=_ET)
    thu_close = _ts(2026, 12, 10, 16, 0)
    fri_close = _ts(2026, 12, 11, 16, 0)
    mon_early = _ts(2026, 12, 14, 4, 10)
    stale_thu_chart = {
        "symbol": "NVDA",
        "price": 132.82,
        "previous_close": 128.0,
        "change": 4.82,
        "change_percent": 3.7656,
        "as_of": thu_close * 1000,
        "regular_only": True,
        "volume": 7000,
    }

    _pin_data_source_now(monkeypatch, pre_now)
    monkeypatch.setattr(
        data_source,
        "_fetch_single_snapshot",
        create_autospec(
            data_source._fetch_single_snapshot,
            side_effect=lambda sym, ref: dict(stale_thu_chart, symbol=sym),
        ),
    )
    monkeypatch.setattr(
        YfData,
        "get_raw_json",
        create_autospec(YfData.get_raw_json, side_effect=RuntimeError("HTTP 401")),
    )

    payload = _chart_payload(
        "NVDA",
        reg_price=125.57,
        reg_time=fri_close,
        timestamps=[mon_early],
        closes=[126.42],
        prev_close=130.0,
    )
    payload["chart"]["result"][0]["meta"]["previousClose"] = 130.0
    payload["chart"]["result"][0]["meta"]["regularMarketPreviousClose"] = 130.0
    monkeypatch.setattr(
        cf_requests,
        "get",
        create_autospec(cf_requests.get, return_value=_fake_cf_response(payload)),
    )

    batch_snaps = await YFinanceDataSource().get_snapshots(["NVDA"])
    single_snap = _fetch_single_snapshot_with_pre_market("NVDA")

    assert len(batch_snaps) == 1
    for snap in (batch_snaps[0], single_snap):
        assert snap is not None
        assert snap["market_status"] == "early_trading"
        assert snap["regular_only"] is False
        assert snap["price"] == snap["regular_close"] == 125.57
        assert snap["previous_close"] is None
        assert snap["change"] is None
        assert snap["change_percent"] is None
        assert snap["regular_trading_change"] is None
        assert snap["regular_trading_change_percent"] is None
        assert snap["last_trade_price"] == 126.42
        assert snap["early_trading_change"] == pytest.approx(0.85)
        assert snap["early_trading_change_percent"] == pytest.approx(0.85 / 125.57 * 100)


@pytest.mark.asyncio
async def test_pre_market_chart_fallback_respects_batch_deadline_and_keeps_regular_snapshot(
    monkeypatch,
):
    """Timed-out chart requests are dropped at the batch deadline while regular snapshots and fast symbols return promptly."""
    pre_now = datetime(2026, 12, 14, 4, 15, tzinfo=_ET)
    fri_close = _ts(2026, 12, 11, 16, 0)
    mon_early = _ts(2026, 12, 14, 4, 10)

    def _base(sym: str, ref) -> dict:
        price = 125.57 if sym == "NVDA" else 420.0
        return {
            "symbol": sym,
            "price": price,
            "previous_close": price - 1.0,
            "as_of": fri_close * 1000,
            "regular_only": True,
            "volume": 1000,
        }

    _pin_data_source_now(monkeypatch, pre_now)
    monkeypatch.setattr(
        data_source,
        "_fetch_single_snapshot",
        create_autospec(data_source._fetch_single_snapshot, side_effect=_base),
    )
    monkeypatch.setattr(
        YfData,
        "get_raw_json",
        create_autospec(YfData.get_raw_json, side_effect=RuntimeError("HTTP 401")),
    )
    monkeypatch.setattr(extended_hours, "_CHART_BATCH_DEADLINE_S", 0.15)

    release_slow = threading.Event()
    fast_payload = _chart_payload(
        "NVDA",
        reg_price=125.57,
        reg_time=fri_close,
        timestamps=[mon_early],
        closes=[126.42],
    )

    def _fake_get(url: str, **kwargs) -> cf_requests.Response:
        if url.endswith("/MSFT"):
            release_slow.wait(timeout=3.0)
            raise TimeoutError("chart request timed out")
        return _fake_cf_response(fast_payload)

    monkeypatch.setattr(cf_requests, "get", create_autospec(cf_requests.get, side_effect=_fake_get))

    start = time.monotonic()
    try:
        snaps = await YFinanceDataSource().get_snapshots(["NVDA", "MSFT"])
        elapsed = time.monotonic() - start
    finally:
        release_slow.set()

    assert elapsed < 1.0
    assert len(snaps) == 2
    assert snaps[0]["market_status"] == "early_trading"
    assert snaps[0]["last_trade_price"] == 126.42
    assert snaps[1]["regular_only"] is True
    assert snaps[1]["price"] == 420.0
    assert "last_trade_price" not in snaps[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stale_bar_time",
    [
        _ts(2026, 12, 11, 19, 59),  # prior session after-hours
        _ts(2026, 12, 14, 3, 59),   # before 04:00 ET pre-market open
    ],
)
async def test_pre_market_snapshot_rejects_chart_bar_before_session_start(
    monkeypatch, stale_bar_time: int
):
    """If the 1m chart's last non-null trade predates today's 04:00 ET pre-market start, keep the regular snapshot."""
    pre_now = datetime(2026, 12, 14, 4, 15, tzinfo=_ET)
    fri_close = _ts(2026, 12, 11, 16, 0)
    base_chart = {
        "symbol": "NVDA",
        "price": 125.57,
        "previous_close": 132.82,
        "as_of": fri_close * 1000,
        "regular_only": True,
        "volume": 7000,
    }

    _pin_data_source_now(monkeypatch, pre_now)
    monkeypatch.setattr(
        data_source,
        "_fetch_single_snapshot",
        create_autospec(
            data_source._fetch_single_snapshot,
            side_effect=lambda sym, ref: dict(base_chart, symbol=sym),
        ),
    )
    monkeypatch.setattr(
        YfData,
        "get_raw_json",
        create_autospec(YfData.get_raw_json, side_effect=RuntimeError("HTTP 401")),
    )

    payload = _chart_payload(
        "NVDA",
        reg_price=125.57,
        reg_time=fri_close,
        timestamps=[stale_bar_time, _ts(2026, 12, 14, 4, 5)],
        closes=[126.90, None],
    )
    monkeypatch.setattr(
        cf_requests,
        "get",
        create_autospec(cf_requests.get, return_value=_fake_cf_response(payload)),
    )

    batch_snaps = await YFinanceDataSource().get_snapshots(["NVDA"])
    single_snap = _fetch_single_snapshot_with_pre_market("NVDA")

    assert batch_snaps == [base_chart]
    assert single_snap == base_chart


def test_single_snapshot_with_pre_market_skips_ineligible_symbols(monkeypatch):
    """Single-stock pre-market entry shares eligibility rules with batch get_snapshots."""
    pre_now = datetime(2026, 12, 14, 4, 15, tzinfo=_ET)
    _pin_data_source_now(monkeypatch, pre_now)

    base = {"symbol": "VOD.L", "price": 1.0, "regular_only": True}
    monkeypatch.setattr(
        data_source,
        "_fetch_single_snapshot",
        create_autospec(data_source._fetch_single_snapshot, return_value=dict(base)),
    )
    quotes_mock = create_autospec(data_source.yahoo_quotes, return_value={})
    chart_mock = create_autospec(extended_hours.yahoo_chart_pre_market_quotes, return_value={})
    monkeypatch.setattr(data_source, "yahoo_quotes", quotes_mock)
    monkeypatch.setattr(extended_hours, "yahoo_chart_pre_market_quotes", chart_mock)

    assert _fetch_single_snapshot_with_pre_market("VOD.L") == base
    assert _fetch_single_snapshot_with_pre_market("GSPC", is_index=True) == base
    quotes_mock.assert_not_called()
    chart_mock.assert_not_called()
