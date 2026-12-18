"""Gemini grounding web search: mapping, errors, cache, and provider selection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.web_search.gemini_grounding import (
    DEFAULT_TIMEOUT_SECONDS,
    GeminiGroundingClient,
    GeminiGroundingSearchAdapter,
    OpenClawSearchEmptyGenerationError,
    parse_grounding_payload,
)
from src.tools.web.types import SearchRequest, WebErrorType, WebToolError
from src.utils.cache.redis_cache import RedisCacheClient

REPO_ROOT = Path(__file__).resolve().parents[3]
API_KEY = "gemini-test-key-not-in-url"
REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
SOURCE = "https://news.example/nvda"
ANSWER = "NVIDIA reported record data-center revenue."


def _sample(*, redirect: bool = True) -> dict[str, Any]:
    if redirect:
        chunks = [
            {"web": {"uri": REDIRECT, "title": "Redirected source"}},
            {"web": {"uri": "https://example.com/nvda", "title": "Example NVDA"}},
        ]
    else:
        chunks = [
            {"web": {"uri": "https://example.com/first", "title": "First"}},
            {"web": {"uri": "https://example.com/second", "title": "Second"}},
        ]
    return {
        "responseId": "resp-gemini-1",
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": ANSWER},
                        {"thought": True, "text": "hidden thought"},
                    ]
                },
                "groundingMetadata": {
                    "webSearchQueries": ["NVDA earnings"],
                    "groundingChunks": chunks,
                    "groundingSupports": [{"groundingChunkIndices": [1, 0]}],
                },
            }
        ],
    }


class _Cache:
    """In-memory stand-in with the real ``RedisCacheClient`` get/set signature."""

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.sets: list[tuple[str, int | None]] = []
        self.client = create_autospec(RedisCacheClient, instance=True)

        def fake_get(key: str) -> Any:
            return self.store.get(key)

        def fake_set(key: str, value: Any, ttl: int | None = None) -> bool:
            self.store[key] = json.loads(json.dumps(value))
            self.sets.append((key, ttl))
            return True

        self.client.get.side_effect = fake_get
        self.client.set.side_effect = fake_set

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "src.dalton.web_search.cache.get_cache_client",
            lambda: self.client,
        )


def _adapter_for(handler, *, redirect_handler=None) -> GeminiGroundingSearchAdapter:
    client = GeminiGroundingClient(
        api_key=API_KEY,
        model="gemini-2.5-flash",
        transport=httpx.MockTransport(handler),
    )
    redirect_transport = (
        httpx.MockTransport(redirect_handler) if redirect_handler is not None else None
    )
    return GeminiGroundingSearchAdapter(
        client=client,
        redirect_transport=redirect_transport,
    )


def test_sample_orders_citations_by_supports() -> None:
    parsed = parse_grounding_payload(_sample(), limit=10)
    assert "web_search_queries" not in parsed
    assert [item["url"] for item in parsed["citations"]] == [
        "https://example.com/nvda",
        REDIRECT,
    ]
    assert parsed["request_id"] == "resp-gemini-1"
    assert "hidden thought" not in parsed["answer"]


def test_missing_metadata_and_text_is_empty_generation() -> None:
    with pytest.raises(OpenClawSearchEmptyGenerationError):
        parse_grounding_payload(
            {"candidates": [{"content": {"parts": [{"text": "  "}]}}]},
            limit=5,
        )


def test_default_timeout_is_sixty_seconds() -> None:
    assert GeminiGroundingClient(api_key=API_KEY)._timeout == DEFAULT_TIMEOUT_SECONDS
    assert DEFAULT_TIMEOUT_SECONDS == 60.0


@pytest.mark.asyncio
async def test_generate_content_maps_answer_cards_and_resolved_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_sample())

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "vertexaisearch.cloud.google.com"
        return httpx.Response(302, headers={"location": SOURCE})

    cache = _Cache()
    cache.install(monkeypatch)
    adapter = _adapter_for(handler, redirect_handler=redirect_handler)
    req = SearchRequest(
        query="NVDA earnings",
        max_results=5,
        start_date="2026-01-01",
        end_date="2026-01-31",
        topic="news",
    )
    response = await adapter.search(req, {})

    request = seen[0]
    assert str(request.url) == (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-2.5-flash:generateContent"
    )
    assert request.headers["x-goog-api-key"] == API_KEY
    assert API_KEY not in str(request.url)
    assert API_KEY not in request.content.decode()
    body = json.loads(request.content)
    assert body["tools"] == [{"google_search": {}}]
    sent = body["contents"][0]["parts"][0]["text"]
    assert "NVDA earnings" in sent
    assert "Prefer sources published from 2026-01-01 through 2026-01-31." in sent
    assert "This is a preference, not a hard cutoff." in sent
    assert "Use at most 5 sources." in sent
    assert "news" not in sent

    assert response.provider == "gemini_grounding"
    assert [r.url for r in response.results] == ["https://example.com/nvda", SOURCE]
    assert response.results[0].title == "Example NVDA"
    assert response.extras[0]["type"] == "answer_box"
    assert response.extras[0]["title"] == "综合答案（来源见下）"
    assert response.extras[0]["content"] == ANSWER
    assert "hidden thought" not in response.extras[0]["content"]
    assert response.ui["provider"] == "gemini"
    assert response.ui["answer"] == ANSWER
    assert response.ui["request_id"] == "resp-gemini-1"
    assert len(cache.sets) == 1
    assert cache.sets[0][1] == 900


@pytest.mark.asyncio
async def test_count_is_clamped_into_the_query(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["contents"][0]["parts"][0]["text"])
        return httpx.Response(200, json=_sample(redirect=False))

    cache = _Cache()
    cache.install(monkeypatch)
    adapter = _adapter_for(handler)
    await adapter.search(SearchRequest(query="NVDA", max_results=50), {})
    await adapter.search(SearchRequest(query="NVDA", max_results=0), {})
    assert "Use at most 10 sources." in seen[0]
    assert "Use at most 1 sources." in seen[1]


@pytest.mark.asyncio
async def test_rate_limit_and_bad_request_and_other_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _Cache()
    cache.install(monkeypatch)

    def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "slow down"}},
        )

    with pytest.raises(WebToolError) as exc_limited:
        await _adapter_for(limited).search(SearchRequest(query="NVDA"), {})
    assert exc_limited.value.error.type is WebErrorType.RATE_LIMITED
    assert exc_limited.value.error.http_status == 429
    assert "slow down" not in exc_limited.value.error.message
    assert cache.sets == []

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"status": "INVALID_ARGUMENT", "message": "bad query"}},
        )

    with pytest.raises(WebToolError) as exc_bad:
        await _adapter_for(bad).search(SearchRequest(query="NVDA"), {})
    assert exc_bad.value.error.type is WebErrorType.PROVIDER_ERROR
    assert exc_bad.value.error.http_status == 400
    assert "bad query" not in exc_bad.value.error.message
    assert cache.sets == []

    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"error": {"message": "backend exploded"}})

    with pytest.raises(WebToolError) as exc_down:
        await _adapter_for(down).search(SearchRequest(query="NVDA"), {})
    assert exc_down.value.error.type is WebErrorType.PROVIDER_ERROR
    assert exc_down.value.error.http_status == 502
    assert "exploded" not in exc_down.value.error.message
    assert cache.sets == []


@pytest.mark.asyncio
async def test_empty_generation_retries_once_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"candidates": [{"content": {"parts": []}}]})
        return httpx.Response(200, json=_sample(redirect=False))

    cache = _Cache()
    cache.install(monkeypatch)
    response = await _adapter_for(handler).search(SearchRequest(query="NVDA"), {})
    assert calls["n"] == 2
    assert response.ui["answer"] == ANSWER
    assert response.extras[0]["title"] == "综合答案（来源见下）"


@pytest.mark.asyncio
async def test_empty_generation_twice_returns_empty_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"candidates": []})

    cache = _Cache()
    cache.install(monkeypatch)
    with pytest.raises(WebToolError) as raised:
        await _adapter_for(handler).search(SearchRequest(query="NVDA"), {})
    assert calls["n"] == 2
    assert raised.value.error.type is WebErrorType.EMPTY
    assert raised.value.error.native_kind == "empty_generation"
    assert cache.sets == []


@pytest.mark.asyncio
async def test_cache_hit_skips_the_request_and_key_changes_with_the_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json=_sample(redirect=False))

    cache = _Cache()
    cache.install(monkeypatch)
    adapter = _adapter_for(handler)
    first = await adapter.search(SearchRequest(query="NVDA earnings", max_results=5), {})
    second = await adapter.search(SearchRequest(query="NVDA earnings", max_results=5), {})
    await adapter.search(SearchRequest(query="AMD earnings", max_results=5), {})
    assert calls["n"] == 2
    assert second == first
    assert len(cache.sets) == 2
    assert cache.sets[0][0] != cache.sets[1][0]


@pytest.mark.asyncio
async def test_missing_key_does_not_call_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json=_sample(redirect=False))

    cache = _Cache()
    cache.install(monkeypatch)
    client = GeminiGroundingClient(api_key="", transport=httpx.MockTransport(handler))
    adapter = GeminiGroundingSearchAdapter(client=client)
    with pytest.raises(WebToolError) as raised:
        await adapter.search(SearchRequest(query="NVDA", max_results=3), {})
    assert calls["n"] == 0
    assert raised.value.error.type is WebErrorType.PROVIDER_ERROR
    assert "GEMINI_API_KEY" in raised.value.error.message
    assert cache.sets == []


def test_dalton_yaml_selects_gemini_grounding(monkeypatch: pytest.MonkeyPatch) -> None:
    """The overlay's default engine is Serper; Gemini Grounding stays a member choice,
    and the selector returns the unified WebSearch tool when ``search_api`` is ``gemini_grounding``.
    """
    import yaml

    from src.tools.web.search import get_web_search_tool

    data = yaml.safe_load((REPO_ROOT / "agent_config.dalton.yaml").read_text(encoding="utf-8"))
    assert data["search_api"] == "serper"
    assert data["x_search"]["enabled"] is True
    assert "model" not in (data.get("web_search") or {})

    from src.dalton.web_search.gemini_grounding import configured_gemini_search_model

    assert configured_gemini_search_model() == "gemini-3.5-flash-lite"

    monkeypatch.setattr("src.tools.web.search.get_search_api", lambda: "gemini_grounding")
    monkeypatch.setattr("src.config.tool_settings.get_search_api", lambda: "gemini_grounding")
    tool = get_web_search_tool(max_search_results=3)
    assert tool.name == "WebSearch"


def test_gemini_provider_is_registered_only_when_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.tools.web.manifest import get_web_providers
    from src.tools.web.search import _adapter

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("src.config.tool_settings.get_search_api", lambda: "tavily")
    get_web_providers.cache_clear()
    assert "gemini_grounding" not in get_web_providers()
    assert _adapter("gemini_grounding") is None
    assert "openclaw" not in get_web_providers()

    monkeypatch.setattr("src.config.tool_settings.get_search_api", lambda: "gemini_grounding")
    get_web_providers.cache_clear()
    spec = get_web_providers()["gemini_grounding"]
    assert spec.env_key == "GEMINI_API_KEY"
    assert spec.display_name == "Gemini Grounding"
    assert _adapter("gemini_grounding") is not None
    assert "openclaw" not in get_web_providers()


@pytest.mark.asyncio
async def test_get_web_search_tool_returns_the_gemini_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", API_KEY)
    monkeypatch.setattr("src.tools.web.search.get_search_api", lambda: "gemini_grounding")
    monkeypatch.setattr("src.config.tool_settings.get_search_api", lambda: "gemini_grounding")
    monkeypatch.setattr(
        "src.dalton.web_search.gemini_grounding.configured_gemini_search_model",
        lambda: "gemini-2.5-flash",
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_sample(redirect=False))

    transport = httpx.MockTransport(handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("src.dalton.web_search.gemini_grounding.httpx.AsyncClient", _Client)
    _Cache().install(monkeypatch)

    from src.tools.web.search import get_web_search_tool

    tool = get_web_search_tool(max_search_results=3)
    assert tool.name == "WebSearch"
    content, artifact = await tool.coroutine(
        query="NVDA earnings",
        start_date="2026-01-01",
        end_date="2026-01-31",
    )
    assert artifact["search_engine"] == "gemini_grounding"
    assert artifact["provider"] == "gemini"
    assert any(item.get("type") == "answer_box" for item in content)
    assert seen[0].headers["x-goog-api-key"] == API_KEY
    assert API_KEY not in str(seen[0].url)
    assert "gemini-2.5-flash:generateContent" in str(seen[0].url)


def test_gemini_grounding_default_model_reads_from_dalton_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.settings import DaltonWebSearchConfig, get_dalton_config
    from src.dalton.web_search.gemini_grounding import (
        DEFAULT_GEMINI_SEARCH_MODEL,
        configured_gemini_search_model,
    )

    assert DEFAULT_GEMINI_SEARCH_MODEL == "gemini-3.5-flash-lite"

    base_cfg = get_dalton_config()
    custom_cfg = base_cfg.model_copy(
        update={
            "web_search": DaltonWebSearchConfig(
                x_search_model=base_cfg.web_search.x_search_model,
                gemini_grounding_model="gemini-custom-grounding",
            )
        }
    )
    monkeypatch.setattr("src.dalton.settings.get_dalton_config", lambda: custom_cfg)
    monkeypatch.setattr(
        "src.config.tool_settings._get_tool_config",
        lambda key, default=None: default,
    )
    assert configured_gemini_search_model() == "gemini-custom-grounding"
    assert GeminiGroundingClient(api_key=API_KEY).model == "gemini-custom-grounding"

    # Explicit user override in agent config still wins over dalton.yaml
    monkeypatch.setattr(
        "src.config.tool_settings._get_tool_config",
        lambda key, default=None: "gemini-user-override" if key == "web_search.model" else default,
    )
    assert configured_gemini_search_model() == "gemini-user-override"

    # Missing web_search key in dalton.yaml falls back to settings default
    from src.dalton.settings import DaltonConfig

    monkeypatch.setattr("src.dalton.settings.get_dalton_config", lambda: DaltonConfig.model_validate({}))
    monkeypatch.setattr(
        "src.config.tool_settings._get_tool_config",
        lambda key, default=None: default,
    )
    assert configured_gemini_search_model() == "gemini-3.5-flash-lite"
