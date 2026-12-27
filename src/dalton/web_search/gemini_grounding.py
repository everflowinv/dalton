"""Web search through the Gemini API with Google Search grounding.

The request matches the OpenClaw gateway's Gemini path: ``generateContent``
on the configured Gemini grounding model (``web_search.gemini_grounding_model``
in ``dalton.yaml``, overridable), ``tools: [{"google_search": {}}]``,
and the API key only in the ``x-goog-api-key`` header. Date bounds are a
sentence in the query, the same soft constraint the gateway used, because
grounding has no date parameter. ``count`` is clamped to 1–10 and the
citation list is cut to that size.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Literal, Mapping, Optional, Tuple

import httpx

from src.dalton.web_search.cache import get_cached_search, search_cache_key, store_cached_search
from src.dalton.web_search.formatting import (
    EMPTY_GENERATION_MESSAGE,
    OpenClawSearchEmptyGenerationError,
    OpenClawSearchRequestError,
    _favicon_url,
    unwrap_untrusted_text,
)
from src.dalton.web_search.redirects import resolve_grounding_redirects
from src.tools.web.providers._shared import (
    http_status_error,
    missing_key_error,
    site_operators,
    time_range_to_start_date,
    today,
)
from src.tools.web.types import (
    SearchRequest,
    SearchResponse,
    SearchResult,
    WebError,
    WebErrorType,
    WebToolError,
)

logger = logging.getLogger(__name__)

GEMINI_API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_TIMEOUT_SECONDS = 60.0
SEARCH_ENGINE = "gemini_grounding"
PROVIDER_NAME = "gemini"

ANSWER_ONLY_HEADING = "综合答案（无来源链接）"
ANSWER_WITH_SOURCES_HEADING = "综合答案（来源见下）"
RATE_LIMITED_MESSAGE = "网页搜索请求过于频繁，请稍后重试"
UNAVAILABLE_MESSAGE = "网页搜索暂不可用"

_MODEL_RE_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


class GroundingUnavailable(Exception):
    """The Gemini call cannot be completed. The message is safe to show."""

    def __init__(
        self,
        message: str,
        *,
        http_status: Optional[int] = None,
        missing_key: bool = False,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.missing_key = missing_key


def _default_gemini_search_model() -> str:
    from src.dalton.settings import get_gemini_grounding_model

    return get_gemini_grounding_model()


DEFAULT_GEMINI_SEARCH_MODEL = _default_gemini_search_model()


def configured_gemini_search_model() -> str:
    """``web_search.model`` from agent config, else ``web_search.gemini_grounding_model`` from ``dalton.yaml``."""
    default_model = _default_gemini_search_model()
    try:
        from src.config.tool_settings import _get_tool_config

        raw = _get_tool_config("web_search.model", default_model)
    except Exception:
        return default_model
    model = str(raw or "").strip()
    return model or default_model


def clamp_result_count(max_results: int) -> int:
    try:
        count = int(max_results)
    except (TypeError, ValueError):
        count = 1
    return max(1, min(count, 10))


def augment_query(
    query: str,
    *,
    count: int,
    date_after: Optional[str],
    date_before: Optional[str],
) -> str:
    """The query plus the gateway's soft date preference and a source cap."""
    notes: List[str] = []
    if date_after or date_before:
        start = date_after or "any time"
        end = date_before or "any time"
        notes.append(
            "Prefer sources published from "
            f"{start} through {end}. This is a preference, not a hard cutoff."
        )
    notes.append(f"Use at most {count} sources.")
    return f"{query.strip()}\n\n" + "\n".join(notes)


def _candidate(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    candidates = payload.get("candidates")
    if isinstance(candidates, list) and candidates and isinstance(candidates[0], Mapping):
        return candidates[0]
    return {}


def candidate_text(payload: Mapping[str, Any]) -> str:
    content = _candidate(payload).get("content")
    parts = content.get("parts") if isinstance(content, Mapping) else None
    if not isinstance(parts, list):
        return ""
    chunks: List[str] = []
    for part in parts:
        if not isinstance(part, Mapping) or part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            chunks.append(text.strip())
    return "\n\n".join(chunks)


def _error_status_name(body: Any) -> str:
    if not isinstance(body, Mapping):
        return ""
    err = body.get("error")
    if isinstance(err, Mapping):
        return str(err.get("status") or "").strip()
    if isinstance(err, str):
        return err.strip()
    return ""


def ordered_citations(metadata: Mapping[str, Any], *, limit: int) -> List[Dict[str, str]]:
    """``groundingChunks[].web`` in ``groundingSupports`` order, then the rest.

    A chunk index is kept once. Chunks no support cites keep their original
    order after the cited ones. The list is cut to ``limit``.
    """
    chunks = metadata.get("groundingChunks")
    if not isinstance(chunks, list):
        chunks = []
    supports = metadata.get("groundingSupports")
    if not isinstance(supports, list):
        supports = []

    order: List[int] = []
    seen: set[int] = set()

    def add(index: Any) -> None:
        if isinstance(index, bool) or not isinstance(index, int):
            return
        if index < 0 or index >= len(chunks) or index in seen:
            return
        seen.add(index)
        order.append(index)

    for support in supports:
        if not isinstance(support, Mapping):
            continue
        indices = support.get("groundingChunkIndices")
        if isinstance(indices, list):
            for index in indices:
                add(index)
    for index in range(len(chunks)):
        add(index)

    citations: List[Dict[str, str]] = []
    seen_urls: set[str] = set()
    for index in order:
        chunk = chunks[index]
        web = chunk.get("web") if isinstance(chunk, Mapping) else None
        if not isinstance(web, Mapping):
            continue
        url = str(web.get("uri") or "").strip()
        title = str(web.get("title") or "").strip()
        if not url and not title:
            continue
        if url and url in seen_urls:
            continue
        if url:
            seen_urls.add(url)
        citations.append({"url": url, "title": title})
        if len(citations) >= limit:
            break
    return citations


def parse_grounding_payload(
    payload: Mapping[str, Any],
    *,
    limit: int,
) -> Dict[str, Any]:
    """Extract normalized ``answer``, ``citations``, and ``request_id`` from ``generateContent``.

    No grounding metadata and no text is an empty generation (the caller retries once).
    """
    text = unwrap_untrusted_text(candidate_text(payload))
    meta = _candidate(payload).get("groundingMetadata")
    has_meta = isinstance(meta, Mapping)
    if not has_meta and not text:
        raise OpenClawSearchEmptyGenerationError(EMPTY_GENERATION_MESSAGE)

    citations = ordered_citations(meta, limit=limit) if has_meta else []
    out: Dict[str, Any] = {"answer": text, "citations": citations}
    response_id = payload.get("responseId")
    if isinstance(response_id, str) and response_id.strip():
        out["request_id"] = response_id.strip()
    return out


def _raise_for_status(status: int, body: Any) -> None:
    status_name = _error_status_name(body)
    if status == 429 or status_name == "RESOURCE_EXHAUSTED":
        raise OpenClawSearchRequestError(RATE_LIMITED_MESSAGE, code="PROVIDER_RATE_LIMITED")
    if status == 400:
        raise OpenClawSearchRequestError(
            "Search failed: 参数错误 (HTTP 400)",
            code="INVALID_REQUEST",
        )
    raise GroundingUnavailable(f"{UNAVAILABLE_MESSAGE} (HTTP {status})", http_status=status)


class GeminiGroundingClient:
    """One ``generateContent`` call with Google Search grounding."""

    model: str = ""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        if api_key is None:
            api_key = os.environ.get("GEMINI_API_KEY", "")
        self._api_key = str(api_key or "")
        chosen = (model or configured_gemini_search_model()).strip()
        self.model = chosen or _default_gemini_search_model()
        self._timeout = (
            float(timeout_seconds) if timeout_seconds is not None else DEFAULT_TIMEOUT_SECONDS
        )
        self._transport = transport

    def _endpoint(self) -> str:
        if not self.model or any(ch not in _MODEL_RE_OK for ch in self.model):
            raise OpenClawSearchRequestError(
                "Search failed: 参数错误 (model)",
                code="INVALID_REQUEST",
            )
        return f"{GEMINI_API_ROOT}/models/{self.model}:generateContent"

    async def raw_results(
        self,
        query: str,
        max_results: int = 5,
        date_after: Optional[str] = None,
        date_before: Optional[str] = None,
    ) -> Dict[str, Any]:
        """POST one grounded generation and return ``{answer, citations, request_id?}``."""
        if not self._api_key.strip():
            raise GroundingUnavailable("GEMINI_API_KEY is not set", missing_key=True)
        count = clamp_result_count(max_results)
        sent = augment_query(
            query, count=count, date_after=date_after, date_before=date_before
        )
        url = self._endpoint()
        body = {
            "contents": [{"role": "user", "parts": [{"text": sent}]}],
            "tools": [{"google_search": {}}],
        }
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        status = 0
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(url, headers=headers, json=body)
            status = response.status_code
            try:
                parsed: Any = response.json()
            except Exception:
                parsed = None
            if status >= 400:
                _raise_for_status(status, parsed)
            if not isinstance(parsed, Mapping):
                raise GroundingUnavailable(UNAVAILABLE_MESSAGE)
            return parse_grounding_payload(parsed, limit=count)
        except (OpenClawSearchRequestError, OpenClawSearchEmptyGenerationError, GroundingUnavailable):
            raise
        except httpx.HTTPError:
            raise GroundingUnavailable(UNAVAILABLE_MESSAGE) from None
        finally:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "web search provider=%s model=%s status=%s elapsed_ms=%s",
                PROVIDER_NAME,
                self.model,
                status or "-",
                elapsed_ms,
            )


def _build_search_response(
    citations: List[Dict[str, Any]],
    meta: Mapping[str, Any],
    *,
    soft_date_hint: bool = False,
) -> SearchResponse:
    """Build an upstream ``SearchResponse`` directly from Gemini grounding output."""
    results = tuple(
        SearchResult(
            title=unwrap_untrusted_text(str(row.get("title") or "")),
            url=url,
            content=unwrap_untrusted_text(str(row.get("content") or row.get("snippet") or "")),
            published_date=(
                str(published)
                if (published := row.get("published_date") or row.get("date"))
                else None
            ),
            favicon=_favicon_url(url) or None,
        )
        for row in citations
        if (url := unwrap_untrusted_text(str(row.get("url") or "")))
    )
    answer = unwrap_untrusted_text(str(meta.get("answer") or ""))
    extras: Tuple[Dict[str, Any], ...] = ()
    if answer:
        extras = (
            {
                "type": "answer_box",
                "title": ANSWER_WITH_SOURCES_HEADING if results else ANSWER_ONLY_HEADING,
                "content": answer,
            },
        )
    ui: Dict[str, Any] = {"provider": PROVIDER_NAME}
    if answer:
        ui["answer"] = answer
    request_id = meta.get("request_id")
    if isinstance(request_id, str) and request_id:
        ui["request_id"] = request_id
    notes: Tuple[str, ...] = (
        ("Date bounds are a soft preference for Gemini Grounding; verify publication dates on source pages.",)
        if soft_date_hint
        else ()
    )
    return SearchResponse(
        results=results,
        provider=SEARCH_ENGINE,
        extras=extras,
        ui=ui,
        notes=notes,
        billed=bool(results or extras),
    )


class GeminiGroundingSearchAdapter:
    """Upstream ``SearchAdapter`` implementation over Gemini Google Search grounding."""

    name = SEARCH_ENGINE
    supports = frozenset({
        "time_range", "start_date", "end_date",
        "include_domains", "exclude_domains",
    })
    finest_window: Literal["h", "d"] = "d"
    date_zone = None

    def __init__(
        self,
        *,
        client: Optional[GeminiGroundingClient] = None,
        redirect_transport: Any = None,
    ) -> None:
        self._client = client
        self._redirect_transport = redirect_transport

    def _get_client(self) -> GeminiGroundingClient:
        if self._client is not None:
            return self._client
        return GeminiGroundingClient()

    async def search(
        self, req: SearchRequest, native_params: Dict[str, Any]
    ) -> SearchResponse:
        _ = native_params
        count = clamp_result_count(req.max_results)
        # Upstream build_request already validated and normalized dates/time_range.
        date_after = req.start_date or time_range_to_start_date(req.time_range, fmt="%Y-%m-%d")
        date_before = req.end_date or (today() if date_after else None)
        sites = site_operators(req.include_domains, req.exclude_domains)
        effective_query = f"{req.query} {sites}" if sites else req.query
        soft_date_hint = bool(date_after or date_before)

        api = self._get_client()
        model_name = api.model if isinstance(api.model, str) and api.model else configured_gemini_search_model()
        cache_key = search_cache_key(
            SEARCH_ENGINE,
            {
                "v": 3,
                "model": model_name,
                "query": effective_query,
                "count": count,
                "date_after": date_after,
                "date_before": date_before,
            },
        )
        cached = await get_cached_search(cache_key)
        if cached is not None and isinstance(cached[0], list):
            logger.info(
                "web search provider=%s model=%s status=hit elapsed_ms=0",
                PROVIDER_NAME,
                model_name,
            )
            return _build_search_response(
                cached[0], cached[1], soft_date_hint=soft_date_hint
            )

        async def _once() -> Dict[str, Any]:
            return await api.raw_results(
                query=effective_query,
                max_results=count,
                date_after=date_after,
                date_before=date_before,
            )

        try:
            try:
                raw = await _once()
            except OpenClawSearchEmptyGenerationError:
                logger.warning("gemini grounding empty generation; retrying once")
                raw = await _once()
            raw_citations = raw.get("citations")
            citations: List[Dict[str, Any]] = [
                dict(item) for item in raw_citations if isinstance(item, Mapping)
            ] if isinstance(raw_citations, list) else []
            answer = unwrap_untrusted_text(str(raw.get("answer") or ""))
            if not citations and not answer:
                logger.warning("gemini grounding returned empty results")
                return SearchResponse(
                    results=(),
                    provider=self.name,
                    ui={"provider": PROVIDER_NAME},
                    billed=False,
                )
            await resolve_grounding_redirects(
                citations,
                transport=self._redirect_transport,
            )
            meta: Dict[str, Any] = {}
            if answer:
                meta["answer"] = answer
            if isinstance(raw.get("request_id"), str) and raw["request_id"]:
                meta["request_id"] = raw["request_id"]
            await store_cached_search(cache_key, citations, meta)
            return _build_search_response(
                citations, meta, soft_date_hint=soft_date_hint
            )
        except OpenClawSearchEmptyGenerationError as exc:
            logger.warning("gemini grounding empty generation after retry")
            raise WebToolError(
                WebError(
                    type=WebErrorType.EMPTY,
                    message=str(exc),
                    native_kind="empty_generation",
                    retryable=True,
                )
            ) from exc
        except OpenClawSearchRequestError as exc:
            logger.warning(
                "web search provider=%s model=%s status=%s elapsed_ms=0",
                PROVIDER_NAME,
                model_name,
                exc.code,
            )
            if exc.code == "PROVIDER_RATE_LIMITED":
                raise WebToolError(
                    WebError(
                        type=WebErrorType.RATE_LIMITED,
                        message=str(exc),
                        http_status=429,
                    )
                ) from exc
            if exc.code == "INVALID_REQUEST":
                raise WebToolError(
                    WebError(
                        type=WebErrorType.PROVIDER_ERROR,
                        message=str(exc),
                        http_status=400,
                    )
                ) from exc
            raise WebToolError(
                WebError(type=WebErrorType.PROVIDER_ERROR, message=str(exc))
            ) from exc
        except GroundingUnavailable as exc:
            logger.error(
                "web search provider=%s model=%s status=unavailable elapsed_ms=0",
                PROVIDER_NAME,
                model_name,
            )
            if exc.missing_key:
                raise WebToolError(missing_key_error(str(exc))) from exc
            if exc.http_status in (401, 403):
                raise WebToolError(
                    http_status_error(exc.http_status, str(exc))
                ) from exc
            raise WebToolError(
                WebError(
                    type=WebErrorType.PROVIDER_ERROR,
                    message=str(exc) or UNAVAILABLE_MESSAGE,
                    http_status=exc.http_status,
                )
            ) from exc


search_adapter = GeminiGroundingSearchAdapter()
