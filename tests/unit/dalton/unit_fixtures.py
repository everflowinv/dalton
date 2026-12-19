"""Dalton-owned unit-test fixtures and helpers, imported by ``tests/unit/conftest.py``."""

from __future__ import annotations

import sys

import pytest

from tests.unit.packs.deployment import runs


def _clear_yahoo_cooldown() -> None:
    yc = sys.modules.get("src.dalton.yahoo_cooldown")
    if yc is not None:
        with yc._yahoo_rate_limit_lock:
            yc._yahoo_rate_limited_until = 0.0


@pytest.fixture(autouse=True)
def _dalton_reset_yahoo_cooldown():
    """A Yahoo 429 cooldown left by one unit test makes later FMP snapshot tests in the worker return []."""
    _clear_yahoo_cooldown()
    yield
    _clear_yahoo_cooldown()


@pytest.fixture
def clean_search_env(monkeypatch: pytest.MonkeyPatch):
    """Clear every registered web provider's key so search_api autodetect ignores the host shell."""
    from src.tools.web.manifest import get_web_providers

    for spec in get_web_providers().values():
        if spec.env_key:
            monkeypatch.delenv(spec.env_key, raising=False)


def assert_brokerage_pending_refused(resp) -> None:
    """With finance the brokerage refusal answers first; without it the unserved-connector refusal does."""
    assert resp.status_code == 403
    if runs("finance"):
        assert "disabled in Dalton" in resp.json()["detail"]
    else:
        assert resp.json()["detail"]["type"] == "connector_unavailable"
