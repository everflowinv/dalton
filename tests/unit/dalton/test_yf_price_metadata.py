"""Yahoo's price currency comes with the chart reply, not from another request."""

from types import SimpleNamespace

from yfinance.scrapers.history import HistoryMetadata

from plugins.yfinance.yf_price_mcp_server import _declared_currency


class _Ticker:
    def __init__(self, metadata):
        self.history_metadata = HistoryMetadata(SimpleNamespace(_history_metadata=metadata))
        self.info_reads = 0

    @property
    def info(self):
        self.info_reads += 1
        return {"currency": "USD"}


def test_currency_is_read_from_the_chart_metadata() -> None:
    ticker = _Ticker({"currency": "GBp"})

    assert _declared_currency(ticker) == "GBp"
    assert ticker.info_reads == 0


def test_info_is_read_only_when_the_metadata_has_no_currency() -> None:
    ticker = _Ticker({})

    assert _declared_currency(ticker) == "USD"
    assert ticker.info_reads == 1
