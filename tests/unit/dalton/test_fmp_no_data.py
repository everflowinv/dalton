"""The same FMP request is not repeated for an hour after an empty answer or a 402."""

from __future__ import annotations

import logging
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton import fmp_no_data
from src.data_client.fmp import fmp_client as fmp_mod
from src.data_client.fmp.fmp_client import FMPClient, FMPRequestError
from src.data_client.ttl_cache import TtlCache


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    now = {"t": 1000.0}
    monkeypatch.setattr(fmp_no_data, "_answers", TtlCache(size=8, ttl=3600, clock=lambda: now["t"]))
    monkeypatch.setattr(fmp_mod, "_quota_store", create_autospec(fmp_mod._quota_store, return_value=None))
    monkeypatch.setattr(fmp_mod, "_BACKOFF_S", 0)
    return now


def _client(responses: list[httpx.Response], seen: list[str]) -> FMPClient:
    """A new client per call, as snapshots use it; *responses* are served in order."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return responses.pop(0)

    client = FMPClient(api_key="unit-key")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


@pytest.mark.asyncio
async def test_empty_answer_is_reused_for_the_same_request_only(clock: dict[str, float]) -> None:
    seen: list[str] = []
    responses = [httpx.Response(200, json=[]), httpx.Response(200, json=[{"symbol": "A", "price": 1}])]
    assert await _client(responses, seen).get_batch_quotes(["A"]) == []
    assert await _client(responses, seen).get_batch_quotes(["A"]) == []
    assert len(seen) == 1
    # Another symbol list is another request.
    assert await _client(responses, seen).get_batch_quotes(["A", "B"]) == [{"symbol": "A", "price": 1}]
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_empty_answer_expires(clock: dict[str, float]) -> None:
    seen: list[str] = []
    responses = [httpx.Response(200, json=[]), httpx.Response(200, json=[{"symbol": "A", "price": 1}])]
    assert await _client(responses, seen).get_batch_quotes(["A"]) == []
    clock["t"] += 3601
    assert await _client(responses, seen).get_batch_quotes(["A"]) == [{"symbol": "A", "price": 1}]


@pytest.mark.asyncio
async def test_a_live_quote_reuses_the_empty_answer(clock: dict[str, float]) -> None:
    seen: list[str] = []
    for _ in range(2):
        assert await _client([httpx.Response(200, json=[])], seen).get_quote("A") == []
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_402_is_raised_again_without_a_request(clock: dict[str, float]) -> None:
    seen: list[str] = []
    responses = [httpx.Response(402, text="premium")]
    for _ in range(2):
        with pytest.raises(FMPRequestError) as err:
            await _client(responses, seen).get_batch_quotes(["A"])
        assert err.value.status_code == 402
    assert len(seen) == 1


@pytest.mark.parametrize("status", [429, 500, 503])
@pytest.mark.asyncio
async def test_other_failures_are_asked_again(clock: dict[str, float], status: int) -> None:
    seen: list[str] = []
    for _ in range(2):
        with pytest.raises(FMPRequestError):
            await _client([httpx.Response(status) for _ in range(5)], seen).get_batch_quotes(["A"])
        assert len(fmp_no_data._answers) == 0
    assert len(seen) >= 2


@pytest.mark.asyncio
async def test_each_request_is_logged_without_the_key(
    clock: dict[str, float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=fmp_mod.__name__)
    responses = [httpx.Response(503), httpx.Response(200, json=[{"symbol": "A", "price": 1}])]
    await _client(responses, []).get_batch_quotes(["A"])
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("fmp.request")]
    key_fp = fmp_mod.fmp_key_fingerprint("unit-key")
    assert lines == [
        f"fmp.request | path=/stable/batch-quote status=503 key_fp={key_fp}",
        f"fmp.request | path=/stable/batch-quote status=200 key_fp={key_fp}",
    ]
    assert "unit-key" not in caplog.text
