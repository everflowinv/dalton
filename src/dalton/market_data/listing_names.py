"""Company names for listings whose symbol is an exchange number.

``600519.SH`` or ``7203.T`` says nothing to a reader, and the quote sources a
deployment without LangAlpha Data uses return no name. Mainland and Hong Kong
listings take their Chinese short name from Tencent's quote page; Tokyo, Korea
and Taiwan take Yahoo's. A name is kept in Redis for a month, so a list asks
upstream once per listing. Names are decoration: a failed or slow lookup leaves
the quote as it was.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterable
from typing import Any, Protocol

import httpx

from src.utils.cache.redis_cache import get_cache_client

logger = logging.getLogger(__name__)

_KEY = "listing-name:v1:"
_HIT_TTL = 30 * 24 * 3600
#: A miss, or a name carrying a one-day trading mark.
_SHORT_TTL = 24 * 3600
_DEADLINE_S = 2.0
#: The cache reads around it included.
_TOTAL_S = 2.5
#: After a failed lookup the source is left alone this long.
_BACKOFF_S = 60.0
_BATCH = 200

_LISTING = re.compile(r"^(\d[0-9A-Z]{3,5})\.(SH|SS|SZ|BJ|HK|T|KS|KQ|TW|TWO)$")
_TENCENT_PREFIX = {"SH": "sh", "SS": "sh", "SZ": "sz", "BJ": "bj", "HK": "hk"}
_TENCENT_ROW = re.compile(r'v_s_([a-z]{2}\w+)="([^"]*)"')
_HAN = re.compile(r"[\u4e00-\u9fff]")
#: Ex-dividend and first-days marks the exchange puts before the name for a day.
_DAY_MARK = re.compile(r"^(?:XD|XR|DR|N|C)(?=[\u4e00-\u9fff])")
#: Hong Kong share-class marks (``小米集团-W``). ``-R`` stays: it is a different counter.
_CLASS_MARK = re.compile(r"-(?:SW|[WSBP])$")

#: local name, English name, seconds to keep
Entry = tuple[str | None, str | None, int]

_retry_after: dict[str, float] = {}


class NamedRow(Protocol):
    symbol: str
    name: str | None
    name_local: str | None
    name_en: str | None


def _tencent_code(symbol: str) -> str | None:
    match = _LISTING.match(symbol)
    if match is None or match[2] not in _TENCENT_PREFIX:
        return None
    code = match[1].zfill(5) if match[2] == "HK" else match[1]
    return _TENCENT_PREFIX[match[2]] + code


def _tencent_entry(raw: str) -> Entry:
    name = raw.strip()
    if _HAN.search(name):
        name = re.sub(r"\s+", "", name)
    plain = _CLASS_MARK.sub("", _DAY_MARK.sub("", name))
    if not plain:
        return None, None, _SHORT_TTL
    return plain, None, _SHORT_TTL if _DAY_MARK.match(name) else _HIT_TTL


async def _from_tencent(symbols: list[str]) -> dict[str, Entry]:
    codes = {symbol: _tencent_code(symbol) for symbol in symbols}
    async with httpx.AsyncClient(timeout=_DEADLINE_S) as client:
        response = await client.get("https://qt.gtimg.cn/q=" + ",".join(f"s_{code}" for code in dict.fromkeys(codes.values())))
    response.raise_for_status()
    rows = dict(_TENCENT_ROW.findall(response.content.decode("gb18030", "replace")))
    return {
        symbol: _tencent_entry(rows[code].split("~")[1])
        for symbol, code in codes.items() if "~" in rows.get(code, "")
    }


async def _from_yahoo(symbols: list[str]) -> dict[str, Entry]:
    from src.dalton.isolated_threads import MARKET_QUOTES, run_in
    from src.dalton.yahoo_cooldown import is_yahoo_rate_limited
    from src.data_client.yfinance.yahoo import yahoo_quote_rows

    # Heeds the shared cooldown and never starts it: that would hold back quotes.
    if is_yahoo_rate_limited():
        raise RuntimeError("Yahoo is in its rate-limit cooldown")
    rows = await run_in(MARKET_QUOTES, yahoo_quote_rows, symbols, "longName,shortName",
                        timeout=_DEADLINE_S, lang="zh-Hant-TW", region="TW")
    found: dict[str, Entry] = {}
    for symbol, row in rows.items():
        name = str(row.get("longName") or row.get("shortName") or "").strip()
        if name:
            local = bool(_HAN.search(name))
            found[symbol] = (name, None, _HIT_TTL) if local else (None, name, _HIT_TTL)
    return found


_SOURCES = {"tencent": _from_tencent, "yahoo": _from_yahoo}


async def _ask(source: str, symbols: list[str]) -> dict[str, Entry]:
    """Every symbol's entry from *source*, a miss included; nothing when it fails."""
    if not symbols or time.monotonic() < _retry_after.get(source, 0.0):
        return {}
    out: dict[str, Entry] = {}
    try:
        async with asyncio.timeout(_DEADLINE_S):
            for start in range(0, len(symbols), _BATCH):
                batch = symbols[start:start + _BATCH]
                found = await _SOURCES[source](batch)
                out.update({symbol: found.get(symbol, (None, None, _SHORT_TTL)) for symbol in batch})
    except Exception as exc:  # noqa: BLE001 - a name never fails the quote it decorates
        _retry_after[source] = time.monotonic() + _BACKOFF_S
        logger.info("listing_names.lookup_failed | source=%s symbols=%d error=%s",
                    source, len(symbols), type(exc).__name__)
    return out


async def listing_names(symbols: Iterable[str]) -> dict[str, tuple[str | None, str | None]]:
    """(local name, English name) for each numbered listing in *symbols*; others are left out."""
    wanted = [s for s in dict.fromkeys(symbols) if _LISTING.match(s)]
    if not wanted:
        return {}
    cache = get_cache_client()
    names: dict[str, tuple[str | None, str | None]] = {}
    missing: dict[str, list[str]] = {source: [] for source in _SOURCES}
    for symbol, held in zip(wanted, await cache.mget([_KEY + s for s in wanted])):
        if held is not None:
            names[symbol] = (held[0], held[1])
        else:
            missing["tencent" if _tencent_code(symbol) else "yahoo"].append(symbol)
    if not any(missing.values()):
        return names
    writes: list[tuple[str, Any, int | None]] = []
    for answered in await asyncio.gather(*(_ask(source, asked) for source, asked in missing.items())):
        for symbol, (local, english, ttl) in answered.items():
            names[symbol] = (local, english)
            writes.append((_KEY + symbol, [local, english], ttl))
    await cache.set_many(writes)
    return names


async def name_rows(rows: Iterable[NamedRow]) -> None:
    """Name the quote rows that arrived without one, or leave them all as they are."""
    unnamed = [row for row in rows if not (row.name or row.name_local or row.name_en)]
    try:
        async with asyncio.timeout(_TOTAL_S):
            names = await listing_names(row.symbol for row in unnamed)
    except Exception as exc:  # noqa: BLE001 - a name never fails the quote it decorates
        logger.info("listing_names.failed | error=%s", type(exc).__name__)
        return
    for row in unnamed:
        local, english = names.get(row.symbol, (None, None))
        row.name_local, row.name_en = local, english
        row.name = local or english
