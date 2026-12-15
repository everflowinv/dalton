"""A rate-limited crumb fetch leaves no crumb for later requests to reuse."""

import pytest
from yfinance.data import YfData
from yfinance.exceptions import YFRateLimitError

import src.data_client.yfinance  # noqa: F401  (installs the wrapper)
from src.dalton import yahoo_cooldown as yc
from src.dalton.yfinance_crumb import _forget_crumb_on_rate_limit, install


@pytest.fixture
def data(monkeypatch):
    monkeypatch.setattr(yc, "_yahoo_rate_limited_until", 0.0)
    yf_data = YfData()
    saved = yf_data._crumb
    yield yf_data
    yf_data._crumb = saved
    monkeypatch.setattr(yc, "_yahoo_rate_limited_until", 0.0)


def _fetch_storing(body, *, rate_limited):
    def fetch(self, timeout=30):
        self._crumb = body
        if rate_limited:
            raise YFRateLimitError()
        return body

    return fetch


@pytest.mark.parametrize(
    "body", ["Too Many Requests\r\n", "Rate limit exceeded", "<html>x</html>"]
)
def test_a_rate_limited_fetch_leaves_no_crumb(data, body):
    fetch = _forget_crumb_on_rate_limit(_fetch_storing(body, rate_limited=True))
    with pytest.raises(YFRateLimitError):
        fetch(data)
    assert data._crumb is None
    assert yc.is_yahoo_rate_limited()


def test_a_good_fetch_keeps_its_crumb(data):
    fetch = _forget_crumb_on_rate_limit(
        _fetch_storing("aB3dE5fG7hI", rate_limited=False)
    )
    assert fetch(data) == "aB3dE5fG7hI"
    assert data._crumb == "aB3dE5fG7hI"
    assert not yc.is_yahoo_rate_limited()


def test_importing_the_data_source_wraps_both_fetchers_once():
    install()
    install()
    for name in ("_get_crumb_basic", "_get_crumb_csrf"):
        fetch = getattr(YfData, name)
        assert fetch._dalton_forgets_crumb
        assert not getattr(fetch.__wrapped__, "_dalton_forgets_crumb", False)
