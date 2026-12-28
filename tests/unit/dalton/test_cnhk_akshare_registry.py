"""The CN/HK question router against the installed AkShare: the calls it declares, and whose rows it answers with."""

from __future__ import annotations

import datetime as dt
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from unittest.mock import create_autospec

import akshare
import pandas as pd
import pytest
import requests

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts/dalton/research_runtime/skills/cn-hk-findata/scripts"


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    monkeypatch.delitem(sys.modules, "data_fallback", raising=False)
    spec = importlib.util.spec_from_file_location("cnhk_adapter_under_test", _SCRIPTS / "financemcp_adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("data_fallback", None)


def _answer(monkeypatch: pytest.MonkeyPatch, name: str, frame: pd.DataFrame):
    stub = create_autospec(getattr(akshare, name), return_value=frame)
    monkeypatch.setattr(akshare, name, stub)
    return stub


def test_every_declared_call_matches_the_installed_akshare(adapter) -> None:
    wrong = []
    for entry in adapter._load_registry():
        for spec in adapter._entry_source_specs(entry):
            try:
                inspect.signature(getattr(akshare, spec["function"])).bind(**spec["args"])
            except (AttributeError, TypeError) as exc:
                wrong.append((entry["id"], str(exc)))
    assert wrong == []


def test_a_whole_market_table_answers_for_the_asked_stock_only(adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    table = pd.DataFrame({"股票代码": ["000425", "600519", "300750"], "计划": ["a", "b", "c"]})
    _answer(monkeypatch, "stock_repurchase_em", table)
    assert [r["股票代码"] for r in adapter.run_ask_akshare("600519回购")["data"]["rows"]] == ["600519"]
    assert len(adapter.run_ask_akshare("最近的回购")["data"]["rows"]) == 3
    absent = adapter.run_ask_akshare("000858回购")
    assert (absent["ok"], absent["data"]["rows"]) == (True, [])
    assert "000858" in absent["summary"]


def test_a_northbound_question_says_the_answer_is_southbound(adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, "stock_hsgt_stock_statistics_em", pd.DataFrame({"股票代码": ["00700"], "持股数量": [1]}))
    assert "2024-08-19" in adapter.run_ask_akshare("北向持股")["summary"]


def test_half_an_answer_names_the_half_that_failed(adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, "stock_repurchase_em", pd.DataFrame({"股票代码": ["600519"]}))
    _answer(monkeypatch, "stock_fhps_detail_em", pd.DataFrame()).side_effect = RuntimeError("HTTP 403")
    out = adapter.run_ask_akshare("600519回购以及分红")
    assert [r["module"] for r in out["results"]] == ["repurchase"]
    assert [f["module"] for f in out["failed_intents"]] == ["fhps_detail"]


def test_a_board_list_is_not_cut_to_the_company_the_board_shares_a_name_with(
    adapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    _answer(monkeypatch, "stock_board_concept_cons_em", pd.DataFrame({"代码": ["300024", "002747"], "名称": ["机器人", "埃斯顿"]}))
    assert len(adapter.run_ask_akshare("机器人概念有哪些股票")["data"]["rows"]) == 2


@pytest.mark.parametrize(
    ("question", "first"),
    [
        ("600519大宗交易", "dzjy_stock"),
        ("大宗交易", "dzjy"),
        ("000425增减持", "ggcg_stock"),
        ("中国平安 601318 分红", "fhps_detail"),  # the name cache only knows its Hong Kong code
        ("00700分红", "fhps_hk"),
        ("00700分析师预测", "profit_forecast_hk"),
        ("510300 ETF成分", "etf_holdings"),
    ],
)
def test_a_code_picks_the_per_stock_entry_and_none_picks_the_market(adapter, question: str, first: str) -> None:
    ticker = adapter._extract_ticker_from_text(question)
    matched = [entry["id"] for entry, _ in adapter._match_multi_intents(question, ticker=ticker)]
    assert matched[0] == first
    assert not {"ggcg", "fhps", "dzjy"} & set(matched) or ticker is None


def test_dates_follow_beijing_time_and_the_exchanges(adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime(2026, 12, 28, 1, 0, tzinfo=dt.UTC).astimezone(tz)  # 09:00 on Monday in Beijing

    monkeypatch.setattr(adapter.dt, "datetime", Clock)
    resolved = adapter._build_resolver_map("今日涨停", None)
    names = ("{today}", "{last_trade_date}", "{prev_trade_date}", "{prev_connect_date}")
    # Hong Kong was closed on Friday 25 December.
    assert [resolved[n] for n in names] == ["20261228", "20261225", "20261225", "20261224"]


def test_a_comparison_uses_the_days_both_stocks_traded(adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    prices = {
        "600519": [("2026-12-23", 10.0), ("2026-12-24", 11.0), ("2026-12-25", 20.0)],
        "00700": [("2026-12-23", 10.0), ("2026-12-24", 12.0)],
    }

    def hist(ticker: str, market: str = "a", days: int = 120) -> list:
        return [{"date": d, "close": c} for d, c in prices[ticker]]

    monkeypatch.setattr(adapter, "tencent_stock_hist", create_autospec(adapter.tencent_stock_hist, side_effect=hist))
    out = adapter.run_ask_akshare("600519和00700 60日对比")
    assert out["comparison"]["return_60d"] == pytest.approx({"600519": 0.1, "00700": 0.2, "diff": -0.1})
    assert "2026-12-24" in out["summary"] and "2026-12-25" not in out["summary"]


@pytest.mark.parametrize(
    ("ticker", "market", "symbol", "path", "bars"),
    [
        ("00941", "hk", "hk00941", "/hkfqkline/get", "qfqday"),  # /fqkline/get answers unadjusted prices for Hong Kong
        ("688981", "a", "sh688981", "/newfqkline/get", "day"),  # never went ex-dividend
    ],
)
def test_tencent_history_asks_the_path_that_adjusts_prices(
    adapter, monkeypatch: pytest.MonkeyPatch, ticker: str, market: str, symbol: str, path: str, bars: str
) -> None:
    def get(url: str, params=None, **kwargs) -> requests.Response:
        asked = params["param"].split(",")
        served = url.endswith(path) and (asked[0], asked[-1]) == (symbol, "qfq")
        response = requests.Response()
        response.status_code = 200
        row = ["2026-12-24", "1", "2", "3", "0.5", "10"]
        response._content = json.dumps({"data": {symbol: {bars: [row]} if served else {}}}).encode()
        return response

    monkeypatch.setattr(requests, "get", create_autospec(requests.get, side_effect=get))
    assert [r["close"] for r in adapter.tencent_stock_hist(ticker, market, 60)] == [2.0]
