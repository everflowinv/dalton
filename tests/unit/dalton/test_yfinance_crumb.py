"""yfinance keeps a rate-limit answer as its crumb; yahoo_ticker clears it."""

import pytest
from yfinance.data import YfData

from src.dalton.yfinance_crumb import clear_poisoned_crumb
from src.data_client.yfinance.yahoo import yahoo_ticker


@pytest.fixture
def crumb_store():
    data = YfData()
    saved = data._crumb
    yield data
    data._crumb = saved


@pytest.mark.parametrize("bad", ["Too Many Requests\r\n", "<html>blocked</html>", ""])
def test_a_rate_limit_answer_kept_as_crumb_is_dropped(crumb_store, bad):
    crumb_store._crumb = bad
    clear_poisoned_crumb()
    assert crumb_store._crumb is None


def test_a_real_crumb_is_kept(crumb_store):
    crumb_store._crumb = "aB3dE5fG7hI"
    clear_poisoned_crumb()
    assert crumb_store._crumb == "aB3dE5fG7hI"


def test_yahoo_ticker_clears_a_poisoned_crumb(crumb_store):
    crumb_store._crumb = "Too Many Requests"
    yahoo_ticker("AAPL")
    assert crumb_store._crumb is None
