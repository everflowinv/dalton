"""yfinance answers first; FMP backs it up and alone serves the rest.

Quota-marker mechanics (write on 429 / "Limit Reach", read in
``FMPClient._make_request``) live in ``tests/unit/data_client/test_fmp_client.py``.
"""

from __future__ import annotations

import inspect
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec, patch

import pytest

from src.dalton import market_data_fallback as mdf
from src.dalton.market_data_fallback import (
    FallbackFinancialSource,
    fmp_cannot_answer,
)
from src.data_client.base import FinancialDataSource
from src.data_client.fmp.financial_source import FMPFinancialSource
from src.data_client.fmp.fmp_client import FMPRequestError, FmpQuotaExhausted
from src.data_client.yfinance.financial_source import YFinanceFinancialSource

YF_ROW = [{"symbol": "AAPL", "name": "Apple Inc."}]
# A quote method's answer must carry a usable price (see _answered).
YF_QUOTE_ROW = [{"symbol": "AAPL", "name": "Apple Inc.", "price": 189.5}]
FMP_ROW = [{"symbol": "AAPL", "price": 190.0}]

# 2026-10-24 19:00 UTC = 15:00 US/Eastern (EDT) that day: FMP's documented reset.
RESET = datetime(2026, 10, 24, 19, 0, tzinfo=timezone.utc)

# (method, args) for every yfinance-first protocol method. autospec enforces
# signatures, so each call shape has to be a legal one.
YF_METHOD_CALLS = [
    ("get_company_profile", ("AAPL",)),
    ("get_realtime_quote", ("AAPL",)),
    ("get_income_statements", ("AAPL",)),
    ("get_cash_flows", ("AAPL",)),
    ("get_key_metrics", ("AAPL",)),
    ("get_financial_ratios", ("AAPL",)),
    ("get_price_performance", ("AAPL",)),
    ("get_analyst_price_targets", ("AAPL",)),
    ("get_analyst_ratings", ("AAPL",)),
    ("get_earnings_history", ("AAPL",)),
    ("screen_stocks", ()),
    ("search_stocks", ("apple",)),
]


def _sources():
    fmp = create_autospec(FMPFinancialSource, instance=True)
    yf = create_autospec(YFinanceFinancialSource, instance=True)
    return fmp, yf, FallbackFinancialSource(fmp, yf)


@pytest.fixture(autouse=True)
def _reset_yahoo_rate_limit_cooldown(monkeypatch: pytest.MonkeyPatch):
    from src.dalton import yahoo_cooldown as yc

    monkeypatch.setattr(yc, "_yahoo_rate_limited_until", 0.0)
    yield
    monkeypatch.setattr(yc, "_yahoo_rate_limited_until", 0.0)


def _call(method: str, args: tuple, source: FallbackFinancialSource) -> Any:
    kwargs = {"marketCapMoreThan": 1e12} if method == "screen_stocks" else {}
    return getattr(source, method)(*args, **kwargs)


# ---------------------------------------------------------------------------
# Per-method primary/secondary
# ---------------------------------------------------------------------------


def test_the_call_table_covers_every_yfinance_first_method():
    assert {m for m, _ in YF_METHOD_CALLS} == mdf._YFINANCE_FIRST


@pytest.mark.parametrize("method,args", YF_METHOD_CALLS)
@pytest.mark.asyncio
async def test_every_yfinance_method_answers_yfinance_first(method, args):
    fmp, yf, source = _sources()
    row = YF_QUOTE_ROW if method in mdf._QUOTE_METHODS else YF_ROW
    getattr(yf, method).return_value = row

    assert await _call(method, args, source) == row
    getattr(fmp, method).assert_not_awaited()
    getattr(yf, method).assert_awaited_once()


@pytest.mark.parametrize("method,args", YF_METHOD_CALLS)
@pytest.mark.asyncio
async def test_a_yfinance_failure_falls_back_to_fmp(method, args):
    fmp, yf, source = _sources()
    getattr(yf, method).side_effect = ValueError("yahoo down")
    getattr(fmp, method).return_value = FMP_ROW

    assert await _call(method, args, source) == FMP_ROW
    getattr(fmp, method).assert_awaited_once()


@pytest.mark.parametrize("method,args", YF_METHOD_CALLS)
@pytest.mark.asyncio
async def test_an_empty_yfinance_answer_falls_back_to_fmp(method, args):
    fmp, yf, source = _sources()
    getattr(yf, method).return_value = []
    getattr(fmp, method).return_value = FMP_ROW

    assert await _call(method, args, source) == FMP_ROW
    getattr(fmp, method).assert_awaited_once()


@pytest.mark.asyncio
async def test_fmp_unavailable_after_empty_yfinance_raises_with_the_reason():
    # B2: an FMP outage or exhausted quota after yfinance answered nothing
    # has no answer left — yfinance's [] must not stand in as "no such data".
    fmp, yf, source = _sources()
    yf.get_realtime_quote.return_value = []
    fmp.get_realtime_quote.return_value = []
    assert await source.get_realtime_quote("AAPL") == []

    fmp.get_realtime_quote.side_effect = FMPRequestError("upstream down")
    with pytest.raises(FMPRequestError, match="upstream down"):
        await source.get_realtime_quote("AAPL")

    # A request-level FMP refusal (4xx) is not an outage: yfinance's answer
    # still stands.
    fmp.get_realtime_quote.side_effect = FMPRequestError("not found", status_code=404)
    assert await source.get_realtime_quote("AAPL") == []


@pytest.mark.asyncio
async def test_fmp_quota_marker_raises_after_empty_yfinance():
    # B2: quota exhausted + empty yfinance surfaces the quota failure, not
    # an empty list read as "no data".
    fmp, yf, source = _sources()
    yf.get_realtime_quote.return_value = []
    fmp.get_realtime_quote.side_effect = FmpQuotaExhausted(RESET)

    with pytest.raises(FmpQuotaExhausted):
        await source.get_realtime_quote("AAPL")


@pytest.mark.asyncio
async def test_fmp_quota_marker_surfaces_the_yfinance_failure():
    fmp, yf, source = _sources()
    yf.search_stocks.side_effect = ValueError("yahoo down")
    fmp.search_stocks.side_effect = FmpQuotaExhausted(RESET)

    with pytest.raises(ValueError, match="yahoo down"):
        await source.search_stocks("apple", limit=5)


@pytest.mark.asyncio
async def test_yfinance_only_keeps_a_failure_off_fmp():
    # A watchlist warm-up over every ticker must not spend FMP's daily quota
    # when Yahoo rate-limits the burst.
    fmp, yf, source = _sources()
    yf.get_company_profile.side_effect = ValueError("rate limited")

    with mdf.yfinance_only(), pytest.raises(ValueError, match="rate limited"):
        await source.get_company_profile("AAPL")

    fmp.get_company_profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_yfinance_only_returns_an_empty_answer_as_is():
    fmp, yf, source = _sources()
    yf.get_company_profile.return_value = []

    with mdf.yfinance_only():
        assert await source.get_company_profile("AAPL") == []

    fmp.get_company_profile.assert_not_awaited()
    # Outside the block the usual fallback applies again.
    fmp.get_company_profile.return_value = FMP_ROW
    assert await source.get_company_profile("AAPL") == FMP_ROW


@pytest.mark.parametrize("price", [None, 0, -1])
@pytest.mark.asyncio
async def test_a_zero_priced_quote_row_counts_as_empty(price):
    fmp, yf, source = _sources()
    yf.get_realtime_quote.return_value = [{"symbol": "AAPL", "price": price}]
    fmp.get_realtime_quote.return_value = FMP_ROW

    assert await source.get_realtime_quote("AAPL") == FMP_ROW
    fmp.get_realtime_quote.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_quote_row_without_a_price_key_is_not_an_answer():
    fmp, yf, source = _sources()
    yf.get_realtime_quote.return_value = [{"symbol": "AAPL"}]
    fmp.get_realtime_quote.return_value = FMP_ROW

    assert await source.get_realtime_quote("AAPL") == FMP_ROW
    fmp.get_realtime_quote.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_profile_with_a_name_stands_even_with_price_none():
    fmp, yf, source = _sources()
    row = [{"symbol": "AAPL", "companyName": "Apple Inc.", "price": None}]
    yf.get_company_profile.return_value = row

    assert await source.get_company_profile("AAPL") == row
    fmp.get_company_profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_screener_row_with_an_empty_price_is_an_answer():
    fmp, yf, source = _sources()
    row = [{"symbol": "AAPL", "price": None}]
    yf.screen_stocks.return_value = row

    assert await source.screen_stocks(marketCapMoreThan=1e12) == row
    fmp.screen_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_single_row_without_a_price_key_is_an_answer():
    fmp, yf, source = _sources()
    yf.search_stocks.return_value = YF_ROW

    assert await source.search_stocks("apple", limit=5) == YF_ROW
    fmp.search_stocks.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_yfinance_empty_profile_falls_back_to_fmp(monkeypatch):
    """The real adapter's [] on an empty Yahoo info reaches FMP."""
    import yfinance as yf_mod

    import src.data_client.yfinance.financial_source as yf_fin

    ticker = create_autospec(yf_mod.Ticker, instance=True)
    ticker.info = {}  # _get_profile returns [] the moment info is empty
    monkeypatch.setattr(
        yf_fin,
        "yahoo_ticker",
        create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
    )

    fmp = create_autospec(FMPFinancialSource, instance=True)
    fmp.get_company_profile.return_value = FMP_ROW
    source = FallbackFinancialSource(fmp, YFinanceFinancialSource())

    assert await source.get_company_profile("AAPL") == FMP_ROW
    fmp.get_company_profile.assert_awaited_once_with("AAPL")


@pytest.mark.asyncio
async def test_revenue_segments_go_straight_to_fmp():
    fmp, yf, source = _sources()
    fmp.get_revenue_by_segment.return_value = FMP_ROW

    assert await source.get_revenue_by_segment("AAPL") == FMP_ROW
    yf.get_revenue_by_segment.assert_not_awaited()
    fmp.get_revenue_by_segment.assert_awaited_once_with("AAPL")


@pytest.mark.asyncio
async def test_routed_cn_profile_served_by_fmp_when_tushare_and_yfinance_miss():
    from src.data_client.fallbacks import Fallback, recording
    from src.data_client.financial_data_provider import (
        MarketRoute,
        RoutedFinancialSource,
    )

    fmp, yf, fallback_source = _sources()
    tushare = create_autospec(FinancialDataSource, instance=True)
    tushare.get_company_profile.side_effect = ConnectionError("tushare down")
    fmp_cn_row = [{"symbol": "600519.SS", "companyName": "Kweichow Moutai"}]
    fmp.get_company_profile.return_value = fmp_cn_row

    routed = RoutedFinancialSource(
        default=fallback_source,
        by_market={"cn": MarketRoute(tushare, name="tushare")},
        default_name=fallback_source.default_name,
    )

    # 1) yfinance raises -> FMP answers -> served_by is "fmp"
    yf.get_company_profile.side_effect = ValueError("yahoo down")
    with recording() as taken_err:
        assert await routed.get_company_profile("600519.SH") == fmp_cn_row
    assert taken_err == [
        Fallback(
            symbol="600519.SH",
            what="company profile",
            source="tushare",
            error="ConnectionError",
            served_by="fmp",
        )
    ]
    assert fallback_source.default_name == "fmp"

    # 2) yfinance returns [] -> FMP answers -> served_by is "fmp"
    yf.get_company_profile.side_effect = None
    yf.get_company_profile.return_value = []
    with recording() as taken_empty:
        assert await routed.get_company_profile("600519.SH") == fmp_cn_row
    assert taken_empty == [
        Fallback(
            symbol="600519.SH",
            what="company profile",
            source="tushare",
            error="ConnectionError",
            served_by="fmp",
        )
    ]
    assert fallback_source.default_name == "fmp"


@pytest.mark.asyncio
async def test_routed_cn_profile_served_by_yfinance_when_fmp_quota_exhausted():
    from src.data_client.fallbacks import Fallback, recording
    from src.data_client.financial_data_provider import (
        MarketRoute,
        RoutedFinancialSource,
    )

    fmp, yf, fallback_source = _sources()
    tushare = create_autospec(FinancialDataSource, instance=True)
    tushare.get_company_profile.side_effect = ConnectionError("tushare down")
    fmp.get_company_profile.side_effect = FmpQuotaExhausted(RESET)
    yf_cn_row = [{"symbol": "600519.SS", "companyName": "Kweichow Moutai"}]
    yf.get_company_profile.return_value = yf_cn_row

    routed = RoutedFinancialSource(
        default=fallback_source,
        by_market={"cn": MarketRoute(tushare, name="tushare")},
        default_name="fmp",
    )

    with recording() as taken:
        assert await routed.get_company_profile("600519.SH") == yf_cn_row
    assert taken == [
        Fallback(
            symbol="600519.SH",
            what="company profile",
            source="tushare",
            error="ConnectionError",
            served_by="yfinance",
        )
    ]
    assert fallback_source.default_name == "yfinance"


def test_only_fmp_errors_count_as_unavailable():
    assert not fmp_cannot_answer(ValueError("x"))
    assert fmp_cannot_answer(FMPRequestError("timed out"))


def test_every_protocol_method_is_routed():
    methods = {
        name
        for name, member in inspect.getmembers(FinancialDataSource)
        if inspect.iscoroutinefunction(member) and name != "close"
    }
    assert methods <= set(vars(FallbackFinancialSource))


# ---------------------------------------------------------------------------
# Registry wiring and endpoint behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_registry_builds_yfinance_first_behind_fmp():
    import src.data_client.registry as registry

    registry._financial_data_provider = None
    try:
        with (
            patch.object(registry, "_fmp_available", return_value=True, autospec=True),
            patch.object(
                registry, "_yfinance_available", return_value=True, autospec=True
            ),
            patch.object(
                registry, "_langalpha_data_available", return_value=False, autospec=True
            ),
            patch("src.data_client.fmp.get_fmp_client", autospec=True),
        ):
            provider = await registry.get_financial_data_provider()
        source = provider.financial
        assert isinstance(source, FallbackFinancialSource)
        assert isinstance(source._yfinance, YFinanceFinancialSource)
        assert isinstance(source._fmp, FMPFinancialSource)
    finally:
        registry._financial_data_provider = None


@pytest.mark.asyncio
async def test_search_endpoint_errors_without_caching_when_yfinance_and_fmp_fail(
    monkeypatch,
):
    import httpx
    from fastapi import HTTPException
    from yfinance.data import YfData

    import src.data_client as data_client
    from src.data_client.financial_data_provider import FinancialDataProvider
    from src.server.app import market_data
    from src.utils.cache import redis_cache
    from src.utils.cache.redis_cache import RedisCacheClient

    fmp = create_autospec(FMPFinancialSource, instance=True)
    fmp.search_stocks.side_effect = FMPRequestError("quota", status_code=429)
    provider = FinancialDataProvider(
        financial=FallbackFinancialSource(fmp, YFinanceFinancialSource())
    )
    cache = create_autospec(RedisCacheClient, instance=True)
    cache.get.return_value = None

    monkeypatch.setattr(
        redis_cache,
        "get_cache_client",
        create_autospec(redis_cache.get_cache_client, return_value=cache),
    )
    monkeypatch.setattr(
        data_client,
        "get_financial_data_provider",
        create_autospec(data_client.get_financial_data_provider, return_value=provider),
    )

    bad_json_resp = httpx.Response(200, text="<html>bad gateway</html>")
    cache_get_mock = create_autospec(YfData.cache_get, return_value=bad_json_resp)
    monkeypatch.setattr(YfData, "cache_get", cache_get_mock)

    with pytest.raises(HTTPException) as exc_info:
        await market_data.search_stocks(
            user_id="u1", query="apple", limit=5, exchange=[]
        )

    assert exc_info.value.status_code == 500
    # No search result is cached as "no match" (the autospec FMP source
    # bypasses FMPClient, so no quota marker is written here either).
    cache.set.assert_not_awaited()

    empty_resp = httpx.Response(200, json={"quotes": []})
    cache_get_mock.return_value = empty_resp
    assert await YFinanceFinancialSource().search_stocks("zzzz", limit=5) == []


@pytest.mark.asyncio
async def test_fmp_search_raises_when_symbol_is_empty_and_name_is_429(monkeypatch):
    from src.data_client.fmp.fmp_client import FMPClient

    client = FMPClient(api_key="test")
    make_request = create_autospec(client._make_request)

    async def _side_effect(endpoint, params=None):
        if endpoint == "search-symbol":
            return []
        raise FMPRequestError("quota", status_code=429)

    make_request.side_effect = _side_effect
    monkeypatch.setattr(client, "_make_request", make_request)

    yf = create_autospec(YFinanceFinancialSource, instance=True)
    yf.search_stocks.side_effect = ValueError("yahoo down")
    source = FallbackFinancialSource(FMPFinancialSource(client), yf)

    with pytest.raises(FMPRequestError):
        await source.search_stocks("apple", limit=5)


@pytest.mark.asyncio
async def test_fmp_search_keeps_symbol_rows_when_name_is_429(monkeypatch):
    from src.data_client.financial_data_provider import PartialSearch
    from src.data_client.fmp.fmp_client import FMPClient

    client = FMPClient(api_key="test")
    make_request = create_autospec(client._make_request)
    sym_rows = [{"symbol": "AAPL", "name": "Apple Inc."}]

    async def _side_effect(endpoint, params=None):
        if endpoint == "search-symbol":
            return sym_rows
        raise FMPRequestError("quota", status_code=429)

    make_request.side_effect = _side_effect
    monkeypatch.setattr(client, "_make_request", make_request)

    yf = create_autospec(YFinanceFinancialSource, instance=True)
    source = FallbackFinancialSource(FMPFinancialSource(client), yf)
    # The rows reach the caller marked partial, so it shows them without caching them.
    for yahoo in ({"side_effect": ValueError("yahoo down")}, {"side_effect": None, "return_value": []}):
        yf.search_stocks.configure_mock(**yahoo)
        with pytest.raises(PartialSearch) as partial:
            await source.search_stocks("AAPL", limit=5)
        assert partial.value.rows == sym_rows


@pytest.mark.asyncio
async def test_yfinance_analyst_price_targets_maps_consensus_to_mean(monkeypatch):
    import yfinance as yf_mod

    import src.data_client.yfinance.financial_source as yf_fin

    ticker = create_autospec(yf_mod.Ticker, instance=True)
    ticker.analyst_price_targets = {
        "current": 180.0,
        "high": 250.0,
        "low": 160.0,
        "mean": 215.5,
        "median": 210.0,
    }
    monkeypatch.setattr(
        yf_fin,
        "yahoo_ticker",
        create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
    )

    rows = await YFinanceFinancialSource().get_analyst_price_targets("AAPL")
    assert rows == [
        {
            "symbol": "AAPL",
            "targetHigh": 250.0,
            "targetLow": 160.0,
            "targetMean": 215.5,
            "targetMedian": 210.0,
            "targetConsensus": 215.5,
        }
    ]


@pytest.mark.parametrize(
    ("raw_symbol", "expected_yahoo"),
    [
        ("USDCNY", "USDCNY=X"),
        ("USDCNY=X", "USDCNY=X"),
        ("USD-CNY", "USDCNY=X"),
        ("EURUSD", "EURUSD=X"),
        ("USDHKD", "USDHKD=X"),
        ("BTC-USD", "BTC-USD"),
        ("AAPL", "AAPL"),
        ("GOOGL", "GOOGL"),
    ],
)
def test_yahoo_symbol_normalizes_fx_pairs(raw_symbol: str, expected_yahoo: str):
    from src.data_client.yfinance.yahoo import yahoo_symbol

    assert yahoo_symbol(raw_symbol) == expected_yahoo


@pytest.mark.parametrize(
    ("input_symbol", "expected_yf_symbol", "expected_price"),
    [
        ("USDCNY", "USDCNY=X", 7.1234),
        ("USDCNY=X", "USDCNY=X", 7.1234),
        ("EURUSD", "EURUSD=X", 1.0845),
        ("USDHKD", "USDHKD=X", 7.7721),
    ],
)
@pytest.mark.asyncio
async def test_fetch_quote_fx_served_by_yfinance_when_fmp_quota_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    input_symbol: str,
    expected_yf_symbol: str,
    expected_price: float,
):
    import pandas as pd
    import yfinance as yf_mod

    import src.data_client.yfinance.yahoo as yf_yahoo
    import src.tools.market_data.quotes as quotes_mod
    from src.data_client.fmp.data_source import FMPDataSource
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry
    from src.data_client.yfinance.data_source import YFinanceDataSource

    real_ticker_cls = yf_mod.Ticker
    seen_yf_symbols: list[str] = []

    def _build_ticker(sym: str):
        seen_yf_symbols.append(sym)
        ticker = create_autospec(real_ticker_cls, instance=True)
        if sym == expected_yf_symbol:
            prev_close = round(expected_price - 0.01, 4)
            open_p = round(expected_price - 0.005, 4)
            high_p = round(expected_price + 0.01, 4)
            low_p = round(expected_price - 0.02, 4)
            ticker.fast_info = {
                "lastPrice": expected_price,
                "regularMarketPreviousClose": prev_close,
                "open": open_p,
                "dayHigh": high_p,
                "dayLow": low_p,
                "lastVolume": 0,
            }
            ticker.history_metadata = {
                "regularMarketPrice": expected_price,
                "chartPreviousClose": prev_close,
                "regularMarketTime": 1761523200,
                "exchangeTimezoneName": "Europe/London",
            }
            ticker.history.return_value = pd.DataFrame(
                [{"Open": open_p, "High": high_p, "Low": low_p, "Close": expected_price, "Volume": 0}],
                index=[pd.Timestamp("2025-10-27", tz="UTC")],
            )
        else:
            ticker.fast_info = {"lastPrice": None}
            ticker.history_metadata = {}
            ticker.history.return_value = pd.DataFrame()
        return ticker

    ticker_factory = create_autospec(real_ticker_cls, side_effect=_build_ticker)
    monkeypatch.setattr(yf_yahoo.yf, "Ticker", ticker_factory)

    fmp_source = create_autospec(FMPDataSource, instance=True)
    fmp_source.get_snapshots.side_effect = FmpQuotaExhausted(RESET)

    import src.server.services.cache.quote_cache_service as quote_cache_mod

    provider = MarketDataProvider(
        entries=[
            ProviderEntry(name="yfinance", source=YFinanceDataSource(), markets={"all"}),
            ProviderEntry(name="fmp", source=fmp_source, markets={"all"}),
        ]
    )
    monkeypatch.setattr(
        quote_cache_mod,
        "get_market_data_provider",
        create_autospec(quote_cache_mod.get_market_data_provider, return_value=provider),
    )
    monkeypatch.setattr(
        quote_cache_mod,
        "fill_quote_names",
        create_autospec(quote_cache_mod.fill_quote_names, return_value=None),
    )

    content, artifact = await quotes_mod.fetch_quote([input_symbol])

    assert seen_yf_symbols == [expected_yf_symbol]
    fmp_source.get_snapshots.assert_not_awaited()
    assert len(artifact["quotes"]) == 1
    quote_row = artifact["quotes"][0]
    assert quote_row["source"] == "yfinance"
    assert quote_row["price"] == pytest.approx(expected_price)
    assert "(no data:" not in content


# ---------------------------------------------------------------------------
# Yahoo rate-limit cooldown: skip FMP without writing long negative caches
# ---------------------------------------------------------------------------


def _http_429_error() -> Exception:
    import httpx

    req = httpx.Request("GET", "https://query1.finance.yahoo.com/v8/finance/chart/AAPL")
    resp = httpx.Response(429, request=req)
    return httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp)


def test_importing_market_data_fallback_in_fresh_process_has_no_circular_import():
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-c", "import src.dalton.market_data_fallback; print('import ok')"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "import ok"


def _monotonic_clock(start: float):
    from src.dalton import yahoo_cooldown as yc

    now = [start]

    def _read() -> float:
        return now[0]

    return now, create_autospec(yc.time.monotonic, side_effect=_read)


@pytest.mark.parametrize("rate_limit_kind", ["yf_error", "http_429"])
@pytest.mark.asyncio
async def test_realtime_quote_fallback_skips_fmp_during_yahoo_cooldown_and_recovers_after(
    monkeypatch: pytest.MonkeyPatch,
    rate_limit_kind: str,
):
    from yfinance.exceptions import YFRateLimitError

    from src.dalton import yahoo_cooldown as yc

    clock, clock_mock = _monotonic_clock(1000.0)
    monkeypatch.setattr(yc.time, "monotonic", clock_mock)

    fmp, yf, source = _sources()
    fmp.get_realtime_quote.return_value = FMP_ROW

    # 1) Yahoo rate-limit hit arms cooldown and skips FMP, returning no-data [].
    yf.get_realtime_quote.side_effect = (
        YFRateLimitError() if rate_limit_kind == "yf_error" else _http_429_error()
    )
    assert await source.get_realtime_quote("AAPL") == []
    fmp.get_realtime_quote.assert_not_awaited()
    assert yc.is_yahoo_rate_limited()

    # 2) Still inside cooldown: empty Yahoo answer or non-429 error skips FMP.
    clock[0] += yc.YAHOO_RATE_LIMIT_COOLDOWN_SECONDS - 1.0
    yf.get_realtime_quote.side_effect = None
    yf.get_realtime_quote.return_value = []
    assert await source.get_realtime_quote("MSFT") == []
    fmp.get_realtime_quote.assert_not_awaited()

    yf.get_realtime_quote.side_effect = ValueError("transient yahoo error")
    assert await source.get_realtime_quote("NVDA") == []
    fmp.get_realtime_quote.assert_not_awaited()

    # 3) After cooldown expires: fallback to FMP resumes normally.
    clock[0] += 2.0
    assert not yc.is_yahoo_rate_limited()
    yf.get_realtime_quote.side_effect = None
    yf.get_realtime_quote.return_value = []
    assert await source.get_realtime_quote("AAPL") == FMP_ROW
    fmp.get_realtime_quote.assert_awaited_once_with("AAPL")


@pytest.mark.parametrize("rate_limit_kind", ["yf_error", "http_429"])
@pytest.mark.asyncio
async def test_profile_fallback_skips_fmp_via_failure_path_and_never_caches_none_in_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    rate_limit_kind: str,
):
    from yfinance.exceptions import YFRateLimitError

    from src.dalton import yahoo_cooldown as yc
    from src.data_client.financial_data_provider import FinancialDataProvider
    from src.server.services.cache import profile_cache_service as pcs
    from src.utils.cache.redis_cache import RedisCacheClient

    clock, clock_mock = _monotonic_clock(1500.0)
    monkeypatch.setattr(yc.time, "monotonic", clock_mock)

    fmp, yf, source = _sources()
    fmp.get_company_profile.return_value = [{"symbol": "AAPL", "companyName": "Apple Inc."}]
    provider = FinancialDataProvider(financial=source)

    def _empty_mget(keys: list[str]) -> list[Any]:
        return [None for _ in keys]

    cache = create_autospec(RedisCacheClient, instance=True)
    cache.mget.side_effect = _empty_mget
    monkeypatch.setattr(
        pcs,
        "get_cache_client",
        create_autospec(pcs.get_cache_client, return_value=cache),
    )
    monkeypatch.setattr(
        pcs,
        "get_financial_data_provider",
        create_autospec(pcs.get_financial_data_provider, return_value=provider),
    )
    monkeypatch.setattr(
        pcs,
        "display_names_many",
        create_autospec(pcs.display_names_many, return_value={}),
    )

    # 1) Yahoo rate-limit error skips FMP and fails through profile_cache_service
    # without writing a 1-hour {"profile": None} cache entry.
    yf.get_company_profile.side_effect = (
        YFRateLimitError() if rate_limit_kind == "yf_error" else _http_429_error()
    )
    res1 = await pcs.get_profiles(["AAPL"])
    assert res1.found == {}
    assert "AAPL" in res1.failed
    fmp.get_company_profile.assert_not_awaited()
    cache.set_many.assert_not_awaited()
    assert yc.is_yahoo_rate_limited()

    # 2) Still inside cooldown: empty Yahoo answer also fails without calling FMP
    # or writing {"profile": None}.
    clock[0] += yc.YAHOO_RATE_LIMIT_COOLDOWN_SECONDS - 1.0
    yf.get_company_profile.side_effect = None
    yf.get_company_profile.return_value = []
    res2 = await pcs.get_profiles(["MSFT"])
    assert res2.found == {}
    assert "MSFT" in res2.failed
    fmp.get_company_profile.assert_not_awaited()
    cache.set_many.assert_not_awaited()

    # 3) After cooldown expires: FMP fallback resumes and answers normally.
    clock[0] += 2.0
    assert not yc.is_yahoo_rate_limited()
    res3 = await pcs.get_profiles(["AAPL"])
    assert res3.failed == {}
    assert res3.found["AAPL"] is not None
    assert res3.found["AAPL"]["name"] == "Apple Inc."
    fmp.get_company_profile.assert_awaited_once_with("AAPL")


@pytest.mark.asyncio
async def test_fmp_data_source_get_snapshots_skips_request_during_yahoo_cooldown(
    monkeypatch: pytest.MonkeyPatch,
):
    from src.dalton import yahoo_cooldown as yc
    from src.data_client.fmp.data_source import FMPDataSource, _bound_fmp_client
    from src.data_client.fmp.fmp_client import FMPClient

    clock, clock_mock = _monotonic_clock(1800.0)
    monkeypatch.setattr(yc.time, "monotonic", clock_mock)

    fmp_client = create_autospec(FMPClient, instance=True)
    fmp_client.get_batch_quotes.return_value = [
        {"symbol": "AAPL", "price": 191.0, "change": 1.0, "previousClose": 190.0}
    ]

    token = _bound_fmp_client.set(fmp_client)
    try:
        source = FMPDataSource()

        # Inside cooldown: direct FMPDataSource.get_snapshots() makes no request and returns [].
        yc.record_yahoo_rate_limit()
        assert await source.get_snapshots(["AAPL"], asset_type="stocks") == []
        fmp_client.get_batch_quotes.assert_not_awaited()

        # After cooldown elapses: FMPDataSource.get_snapshots() resumes normally.
        clock[0] += yc.YAHOO_RATE_LIMIT_COOLDOWN_SECONDS + 1.0
        rows = await source.get_snapshots(["AAPL"], asset_type="stocks")
        assert len(rows) == 1
        assert rows[0]["symbol"] == "AAPL"
        assert rows[0]["price"] == 191.0
        fmp_client.get_batch_quotes.assert_awaited_once_with(["AAPL"])
    finally:
        _bound_fmp_client.reset(token)


@pytest.mark.asyncio
async def test_snapshot_fallback_skips_fmp_during_yahoo_cooldown_and_recovers_after(
    monkeypatch: pytest.MonkeyPatch,
):
    from yfinance.exceptions import YFRateLimitError

    from src.dalton import yahoo_cooldown as yc
    from src.data_client.fmp.data_source import FMPDataSource, _bound_fmp_client
    from src.data_client.fmp.fmp_client import FMPClient
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry
    from src.data_client.yfinance.data_source import YFinanceDataSource

    clock, clock_mock = _monotonic_clock(2000.0)
    monkeypatch.setattr(yc.time, "monotonic", clock_mock)

    yf_source = create_autospec(YFinanceDataSource, instance=True)
    fmp_client = create_autospec(FMPClient, instance=True)
    fmp_client.get_batch_quotes.return_value = [
        {"symbol": "AAPL", "price": 191.0, "change": 1.0, "previousClose": 190.0}
    ]

    provider = MarketDataProvider(
        entries=[
            ProviderEntry(name="yfinance", source=yf_source, markets={"all"}),
            ProviderEntry(name="fmp", source=FMPDataSource(), markets={"all"}),
        ]
    )

    token = _bound_fmp_client.set(fmp_client)
    try:
        # 1) Yahoo rate limit during snapshot call: FMP sends no request, returns [].
        yf_source.get_snapshots.side_effect = YFRateLimitError()
        assert await provider.get_snapshots(["AAPL"], asset_type="stocks") == []
        fmp_client.get_batch_quotes.assert_not_awaited()
        assert yc.is_yahoo_rate_limited()

        # 2) Subsequent call inside cooldown with empty Yahoo response still skips FMP.
        clock[0] += yc.YAHOO_RATE_LIMIT_COOLDOWN_SECONDS - 5.0
        yf_source.get_snapshots.side_effect = None
        yf_source.get_snapshots.return_value = []
        assert await provider.get_snapshots(["MSFT"], asset_type="stocks") == []
        fmp_client.get_batch_quotes.assert_not_awaited()

        # 3) Once cooldown elapses, FMP snapshot fallback resumes.
        clock[0] += 10.0
        assert not yc.is_yahoo_rate_limited()
        rows = await provider.get_snapshots(["AAPL"], asset_type="stocks")
        assert len(rows) == 1
        assert rows[0]["symbol"] == "AAPL"
        assert rows[0]["source"] == "fmp"
        fmp_client.get_batch_quotes.assert_awaited_once_with(["AAPL"])
    finally:
        _bound_fmp_client.reset(token)


@pytest.mark.asyncio
async def test_real_yfinance_snapshot_rate_limit_arms_cooldown_and_skips_fmp(
    monkeypatch: pytest.MonkeyPatch,
):
    import yfinance as yf_mod
    from yfinance.exceptions import YFRateLimitError

    import src.data_client.yfinance.yahoo as yf_yahoo
    from src.dalton import yahoo_cooldown as yc
    from src.data_client.fmp.data_source import FMPDataSource, _bound_fmp_client
    from src.data_client.fmp.fmp_client import FMPClient
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry
    from src.data_client.yfinance.data_source import YFinanceDataSource

    ticker = create_autospec(yf_mod.Ticker, instance=True)
    ticker.history.side_effect = YFRateLimitError()
    monkeypatch.setattr(
        yf_yahoo.yf,
        "Ticker",
        create_autospec(yf_mod.Ticker, return_value=ticker),
    )

    fmp_client = create_autospec(FMPClient, instance=True)
    fmp_client.get_batch_quotes.return_value = [
        {"symbol": "AAPL", "price": 190.0, "previousClose": 189.0}
    ]

    provider = MarketDataProvider(
        entries=[
            ProviderEntry(name="yfinance", source=YFinanceDataSource(), markets={"all"}),
            ProviderEntry(name="fmp", source=FMPDataSource(), markets={"all"}),
        ]
    )

    token = _bound_fmp_client.set(fmp_client)
    try:
        assert await provider.get_snapshots(["AAPL"], asset_type="stocks") == []
        assert yc.is_yahoo_rate_limited()
        fmp_client.get_batch_quotes.assert_not_awaited()
    finally:
        _bound_fmp_client.reset(token)


@pytest.mark.asyncio
async def test_fmp_quota_exhausted_sets_retry_after_and_skips_overlapping_retry():
    """R1: FmpQuotaExhausted derives retry_after from reset_at so overlapping MCP calls never retry."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    from mcp_servers._envelope import error_from_exception
    from mcp_servers._market import NormalizedMarketServer

    reset_at = datetime.now(timezone.utc) + timedelta(hours=2)
    exc = FmpQuotaExhausted(reset_at)
    assert exc.retry_after is not None and exc.retry_after > 3600

    # Explicit Retry-After header takes precedence over reset_at.
    explicit = FmpQuotaExhausted(reset_at, retry_after=12.0)
    assert explicit.retry_after == 12.0

    refusal = error_from_exception(exc, "FMP quota exhausted")
    assert refusal["error"] == "rate_limited"
    assert refusal["retry_after_seconds"] > 3600

    mcp = NormalizedMarketServer("test-r1")
    calls = 0
    both_entered = asyncio.Event()

    async def _call():
        nonlocal calls
        calls += 1
        if calls == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        return refusal

    r1, r2 = await asyncio.gather(
        mcp._within_limit(_call),
        mcp._within_limit(_call),
    )
    assert r1["error"] == "rate_limited"
    assert r2["error"] == "rate_limited"
    # Only the 2 initial overlapping calls ran; neither retried FMP.
    assert calls == 2


@pytest.mark.asyncio
async def test_fmp_make_request_cache_key_and_stable_url_without_version():
    """S2: FMPClient._make_request builds stable URL and cache key without removed version arg."""
    import httpx
    from src.data_client.fmp.fmp_client import FMPClient

    client = FMPClient(api_key="test-s2-key-12345")
    resp = create_autospec(httpx.Response, instance=True)
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = [{"symbol": "AAPL", "price": 195.0}]
    resp.raise_for_status.return_value = None

    http = create_autospec(httpx.AsyncClient, instance=True)
    http.is_closed = False
    http.get.return_value = resp
    client._client = http

    try:
        first = await client._make_request("quote", params={"symbol": "AAPL"})
        second = await client._make_request("quote", params={"symbol": "AAPL"})
    finally:
        await client.close()

    assert first == [{"symbol": "AAPL", "price": 195.0}]
    assert second == first
    assert http.get.await_count == 1
    assert http.get.await_args.args[0] == f"{client.STABLE_BASE}/quote"

