"""Company names for listings whose symbol is an exchange number."""

import asyncio
from unittest.mock import create_autospec, patch

import httpx
import pytest

from src.dalton.market_data import listing_names as ln
from src.server.models.market_data import SnapshotData
from src.utils.cache.redis_cache import RedisCacheClient

pytestmark = pytest.mark.asyncio


@pytest.fixture
def cache():
    held: dict = {}
    client = create_autospec(RedisCacheClient, instance=True)
    client.mget.side_effect = lambda keys, **_: [held.get(k) for k in keys]
    client.set_many.side_effect = lambda items: held.update({k: v for k, v, _ in items}) or True
    ln._retry_after.clear()
    with patch.object(ln, "get_cache_client", autospec=True, return_value=client):
        yield client
    ln._retry_after.clear()


@pytest.fixture
def sources():
    tencent = create_autospec(ln._from_tencent, return_value={"600519.SH": ("贵州茅台", None, ln._HIT_TTL)})
    yahoo = create_autospec(ln._from_yahoo, return_value={"7203.T": (None, "Toyota Motor Corporation", ln._HIT_TTL)})
    with patch.dict(ln._SOURCES, {"tencent": tencent, "yahoo": yahoo}):
        yield tencent, yahoo


async def test_only_numbered_listings_are_asked_and_each_once(cache, sources):
    tencent, yahoo = sources
    symbols = ["AAPL", "600519.SH", "7203.T", "SAP.DE"]
    expected = {"600519.SH": ("贵州茅台", None), "7203.T": (None, "Toyota Motor Corporation")}
    assert await ln.listing_names(symbols) == expected
    assert await ln.listing_names(symbols) == expected
    tencent.assert_awaited_once_with(["600519.SH"])
    yahoo.assert_awaited_once_with(["7203.T"])


async def test_a_failed_source_costs_only_its_own_names_and_rests(cache, sources):
    tencent, yahoo = sources
    tencent.side_effect = OSError("down")
    for _ in range(2):
        assert await ln.listing_names(["600519.SH", "7203.T"]) == {"7203.T": (None, "Toyota Motor Corporation")}
    tencent.assert_awaited_once()
    assert [k for call in cache.set_many.await_args_list for k, *_ in call.args[0]] == [ln._KEY + "7203.T"]


async def test_a_listing_the_source_does_not_know_is_a_short_miss(cache, sources):
    assert await ln.listing_names(["300454.SZ"]) == {"300454.SZ": (None, None)}
    assert cache.set_many.await_args.args[0] == [(ln._KEY + "300454.SZ", [None, None], ln._SHORT_TTL)]


async def test_a_row_that_has_a_name_keeps_it(cache, sources):
    named = SnapshotData(symbol="600519.SH", name="Kweichow Moutai")
    bare = SnapshotData(symbol="600519.SH")
    us = SnapshotData(symbol="AAPL")
    await ln.name_rows([named, bare, us])
    assert (named.name, named.name_local) == ("Kweichow Moutai", None)
    assert (bare.name, bare.name_local) == ("贵州茅台", "贵州茅台")
    assert us.name is None


@pytest.mark.parametrize(("raw", "name", "ttl"), [
    ("贵州茅台", "贵州茅台", ln._HIT_TTL),
    ("五 粮 液", "五粮液", ln._HIT_TTL),
    ("小米集团-W", "小米集团", ln._HIT_TTL),
    ("腾讯控股-R", "腾讯控股-R", ln._HIT_TTL),
    ("XD贵州茅", "贵州茅", ln._SHORT_TTL),
    ("TCL科技", "TCL科技", ln._HIT_TTL),
    ("", None, ln._SHORT_TTL),
])
async def test_tencent_names_are_cleaned(raw, name, ttl):
    assert ln._tencent_entry(raw) == (name, None, ttl)


async def test_tencent_codes():
    asked = ["600519.SS", "300454.SZ", "0700.HK", "920819.BJ", "7203.T", "AAPL"]
    assert [ln._tencent_code(s) for s in asked] == ["sh600519", "sz300454", "hk00700", "bj920819", None, None]


async def test_tencent_page_is_read_by_code_and_not_by_order():
    page = 'v_s_hk00700="100~腾讯控股~00700~1";\nv_s_sh600519="1~贵州茅台~600519~1";\nv_pv_none_match="1";\n'
    answer = httpx.Response(200, content=page.encode("gb18030"), request=httpx.Request("GET", "https://qt.gtimg.cn"))
    with patch.object(httpx.AsyncClient, "get", autospec=True, return_value=answer) as get:
        found = await ln._from_tencent(["600519.SH", "600519.SS", "0700.HK", "999999.SZ"])
    assert {symbol: entry[0] for symbol, entry in found.items()} == {
        "600519.SH": "贵州茅台", "600519.SS": "贵州茅台", "0700.HK": "腾讯控股",
    }
    assert get.await_args.args[1] == "https://qt.gtimg.cn/q=s_sh600519,s_hk00700,s_sz999999"


async def test_yahoo_names_and_a_rate_limit_that_leaves_quotes_alone():
    from src.dalton import yahoo_cooldown
    from src.data_client.yfinance import yahoo

    rows = {"2330.TW": {"longName": "台積電"}, "7203.T": {"longName": "Toyota Motor Corporation"}, "6488.TWO": {}}
    with (
        patch.object(yahoo_cooldown, "is_yahoo_rate_limited", autospec=True, return_value=False),
        patch.object(yahoo_cooldown, "record_yahoo_rate_limit", autospec=True) as record,
        patch.object(yahoo, "yahoo_quote_rows", autospec=True, return_value=rows) as read,
    ):
        assert await ln._from_yahoo(list(rows)) == {
            "2330.TW": ("台積電", None, ln._HIT_TTL), "7203.T": (None, "Toyota Motor Corporation", ln._HIT_TTL),
        }
        read.side_effect = RuntimeError("status_code = 429")
        with pytest.raises(RuntimeError):
            await ln._from_yahoo(["7203.T"])
    record.assert_not_called()


async def test_a_stuck_cache_leaves_the_rows_as_they_were(cache, sources, monkeypatch):
    async def stuck(keys, **_):
        await asyncio.sleep(30)

    cache.mget.side_effect = stuck
    monkeypatch.setattr(ln, "_TOTAL_S", 0.01)
    row = SnapshotData(symbol="600519.SH", price=1.0)
    await ln.name_rows([row])
    assert (row.name, row.price) == (None, 1.0)
