"""Regression tests for lane 622:
1. Pre-SSE HTTP 429 on Antigravity is recorded as ``failed`` (not ``indeterminate``)
   and does not trigger ``journal_resend_indeterminate``; HTTP 200 SSE 429 error frames
   and post-output interruptions remain ``indeterminate``; post-output 400 keeps base
   classification unchanged.
2. Cross-model OpenAI Responses ``function_call`` raw blocks are deduplicated against
   ``message.tool_calls`` by ``call_id`` or folded into the ``tool_calls`` path in
   their original order without emitting placeholder text.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
import json
import logging
from typing import Any
from unittest.mock import create_autospec

import httpx
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
import pytest

from harness.config.agent import CredentialSource
from src.dalton.llm import complete as complete_mod
from src.dalton.llm.complete import _classify_exception, dalton_complete
from src.dalton.llm.providers.antigravity.client import (
    _CALL_SIGNATURES_KEY,
    _SIGNATURE_FAMILY_KEY,
    _SKIP_SIGNATURE,
    _THOUGHT_SIGNATURES_KEY,
    AntigravityApiError,
    ChatAntigravity,
    _messages_to_gemini,
)
from src.llms.error_classification import is_retryable_error
from tests.unit.dalton.test_complete_parse_failure_billing import (
    _InMemoryJournalStore,
    _make_real_llm_service,
    _wire_journal_and_budget,
)

_QUOTA_429_BODY = json.dumps(
    {
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "message": "Individual quota reached. Resets in 6h49m18s.",
        }
    }
)


class _AsyncLineStream(httpx.AsyncByteStream):
    """Async SSE byte stream for ``httpx.MockTransport``."""

    def __init__(self, lines: Sequence[str | BaseException]) -> None:
        self._lines = list(lines)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for item in self._lines:
            if isinstance(item, BaseException):
                raise item
            yield (item + "\n").encode("utf-8")


def _mock_antigravity_http_stream(
    monkeypatch: pytest.MonkeyPatch,
    client: ChatAntigravity,
    responses: list[dict[str, Any]],
) -> None:
    """Stub ``ChatAntigravity._make_async_http_client`` with a real ``httpx.AsyncClient``
    backed by ``httpx.MockTransport`` via ``create_autospec``."""
    call_idx = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        spec = responses[call_idx]
        call_idx += 1
        if "lines" in spec:
            resolved_lines: list[str | BaseException] = [
                item(request) if callable(item) else item for item in spec["lines"]
            ]
            return httpx.Response(
                spec["status_code"],
                stream=_AsyncLineStream(resolved_lines),
                request=request,
            )
        return httpx.Response(
            spec["status_code"],
            content=spec.get("body", "").encode("utf-8"),
            request=request,
        )

    transport = httpx.MockTransport(_handler)

    def _make_client() -> httpx.AsyncClient:
        http_client = httpx.AsyncClient(transport=transport, timeout=client.timeout)
        http_client.headers.clear()
        return http_client

    monkeypatch.setattr(
        client,
        "_make_async_http_client",
        create_autospec(client._make_async_http_client, side_effect=_make_client),
    )


@pytest.mark.asyncio
async def test_antigravity_pre_stream_429_recorded_as_failed_without_indeterminate_resend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit HTTP 429 received before reading SSE settles as ``failed``,
    keeps ``unknown_usage_calls=0``, preserves retryability for recoverable 429s,
    and does NOT emit ``journal_resend_indeterminate`` when retried."""
    store = _InMemoryJournalStore()
    _wire_journal_and_budget(monkeypatch, store)
    event_spy = complete_mod.record_provider_event

    ag_client = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
    ok_frame = json.dumps(
        {
            "response": {
                "candidates": [
                    {
                        "content": {"parts": [{"text": '{"verdict":"ok"}'}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 120,
                    "candidatesTokenCount": 20,
                    "totalTokenCount": 140,
                },
            }
        }
    )
    _mock_antigravity_http_stream(
        monkeypatch,
        ag_client,
        [
            {"status_code": 429, "body": _QUOTA_429_BODY},
            {"status_code": 200, "lines": [f"data: {ok_frame}", "data: [DONE]"]},
        ],
    )

    svc = _make_real_llm_service(
        monkeypatch,
        chat_model=ag_client,
        model_key="gemini-4-neon-high-oauth",
        credential_source=CredentialSource.OAUTH,
        max_parsing_retries=1,
    )

    # Attempt 1: HTTP 429 before SSE reading -> failed (not indeterminate)
    res1 = await dalton_complete(
        svc,
        user_id="u1",
        user_prompt="check pre-stream 429",
        scope_ref="assist:lane622-pre-stream-429",
        purpose="assist.classify",
        request_model="gemini-4-neon-high-oauth",
        resend_indeterminate=True,
    )
    assert res1.ok is False
    assert res1.status == "failed"
    assert res1.error_kind == "http_429"
    assert res1.stream_started is False
    assert res1.chunks_received == 0
    assert store.rows[res1.invocation_id]["state"] == "failed"
    assert store.attempts[(res1.invocation_id, 1, 1)]["usage_known"] is True
    assert store.attempts[(res1.invocation_id, 1, 1)]["unknown_usage_calls"] == 0

    # Plain recoverable 429 keeps existing retryable classification.
    plain_429 = ag_client._error_from_status(429, '{"error":{"message":"Too many requests"}}')
    assert is_retryable_error(plain_429) is True

    # Attempt 2: same invocation retried with resend_indeterminate=True succeeds
    # cleanly without logging journal_resend_indeterminate.
    res2 = await dalton_complete(
        svc,
        user_id="u1",
        user_prompt="check pre-stream 429",
        scope_ref="assist:lane622-pre-stream-429",
        purpose="assist.classify",
        request_model="gemini-4-neon-high-oauth",
        resend_indeterminate=True,
    )
    assert res2.ok is True
    assert res2.status == "done"
    assert res2.attempt == 2
    assert store.rows[res2.invocation_id]["state"] == "done"

    event_kinds = [call.args[1] for call in event_spy.call_args_list]
    assert "journal_resend_indeterminate" not in event_kinds
    assert "journal_fail" in event_kinds
    fail_call = next(c for c in event_spy.call_args_list if c.args[1] == "journal_fail")
    assert fail_call.kwargs["detail"]["state"] == "failed"
    assert fail_call.kwargs["detail"]["error_kind"] == "http_429"


@pytest.mark.asyncio
async def test_antigravity_http_200_sse_429_and_post_output_interruption_remain_indeterminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 200 SSE 429 error frames (both before and after text output) and
    post-output stream cuts remain ``indeterminate``."""
    store = _InMemoryJournalStore()
    _wire_journal_and_budget(monkeypatch, store)

    partial_frame = json.dumps(
        {
            "response": {
                "candidates": [
                    {"content": {"parts": [{"text": "partial answer"}]}}
                ]
            }
        }
    )
    sse_429_frame = json.dumps(
        {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Rate limit hit inside SSE stream",
            }
        }
    )

    # Case A: HTTP 200 SSE 429 error frame BEFORE any text chunk -> still indeterminate
    ag_sse_429_zero = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
    _mock_antigravity_http_stream(
        monkeypatch,
        ag_sse_429_zero,
        [{"status_code": 200, "lines": [f"data: {sse_429_frame}"]}],
    )
    svc_sse_429_zero = _make_real_llm_service(
        monkeypatch,
        chat_model=ag_sse_429_zero,
        model_key="gemini-4-neon-high-oauth",
        credential_source=CredentialSource.OAUTH,
        max_parsing_retries=1,
    )
    res_sse_429_zero = await dalton_complete(
        svc_sse_429_zero,
        user_id="u1",
        user_prompt="check http 200 sse 429 before chunks",
        scope_ref="assist:lane622-http200-sse-429-zero",
        purpose="assist.classify",
        request_model="gemini-4-neon-high-oauth",
    )
    assert res_sse_429_zero.ok is False
    assert res_sse_429_zero.status == "indeterminate"
    assert res_sse_429_zero.error_kind == "http_429"
    assert store.rows[res_sse_429_zero.invocation_id]["state"] == "indeterminate"
    assert store.attempts[(res_sse_429_zero.invocation_id, 1, 1)]["usage_known"] is False
    assert store.attempts[(res_sse_429_zero.invocation_id, 1, 1)]["unknown_usage_calls"] == 1

    # Case B: HTTP 200 SSE 429 error frame AFTER emitting an output chunk -> indeterminate
    ag_mid_429 = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
    _mock_antigravity_http_stream(
        monkeypatch,
        ag_mid_429,
        [
            {
                "status_code": 200,
                "lines": [
                    f"data: {partial_frame}",
                    f"data: {sse_429_frame}",
                ],
            }
        ],
    )
    svc_mid_429 = _make_real_llm_service(
        monkeypatch,
        chat_model=ag_mid_429,
        model_key="gemini-4-neon-high-oauth",
        credential_source=CredentialSource.OAUTH,
        max_parsing_retries=1,
    )
    res_mid_429 = await dalton_complete(
        svc_mid_429,
        user_id="u1",
        user_prompt="check mid-stream 429",
        scope_ref="assist:lane622-post-output-429",
        purpose="assist.classify",
        request_model="gemini-4-neon-high-oauth",
    )
    assert res_mid_429.ok is False
    assert res_mid_429.status == "indeterminate"
    assert res_mid_429.error_kind == "http_429"
    assert store.rows[res_mid_429.invocation_id]["state"] == "indeterminate"
    assert store.attempts[(res_mid_429.invocation_id, 1, 1)]["usage_known"] is False
    assert store.attempts[(res_mid_429.invocation_id, 1, 1)]["unknown_usage_calls"] == 1

    # Case C: stream cut after emitting an output chunk -> indeterminate
    ag_cut = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
    _mock_antigravity_http_stream(
        monkeypatch,
        ag_cut,
        [
            {
                "status_code": 200,
                "lines": [
                    f"data: {partial_frame}",
                    lambda req: httpx.ReadError("peer reset connection", request=req),
                ],
            }
        ],
    )
    svc_cut = _make_real_llm_service(
        monkeypatch,
        chat_model=ag_cut,
        model_key="gemini-4-neon-high-oauth",
        credential_source=CredentialSource.OAUTH,
        max_parsing_retries=1,
    )
    res_cut = await dalton_complete(
        svc_cut,
        user_id="u1",
        user_prompt="check mid-stream cut",
        scope_ref="assist:lane622-post-output-cut",
        purpose="assist.classify",
        request_model="gemini-4-neon-high-oauth",
    )
    assert res_cut.ok is False
    assert res_cut.status == "indeterminate"
    assert store.rows[res_cut.invocation_id]["state"] == "indeterminate"
    assert store.attempts[(res_cut.invocation_id, 1, 1)]["usage_known"] is False
    assert store.attempts[(res_cut.invocation_id, 1, 1)]["unknown_usage_calls"] == 1


@pytest.mark.asyncio
async def test_antigravity_post_output_400_keeps_base_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-output 400 preserves the base classification ``('failed', 'http_400')``
    and keeps ``mid_stream=False`` unchanged."""
    partial_frame = json.dumps(
        {
            "response": {
                "candidates": [
                    {"content": {"parts": [{"text": "partial before 400"}]}}
                ]
            }
        }
    )
    sse_400_frame = json.dumps(
        {
            "error": {
                "code": 400,
                "status": "INVALID_ARGUMENT",
                "message": "Invalid argument in history",
            }
        }
    )

    ag_client = ChatAntigravity(model="gemini-4-neon-high", api_key="test-token")
    _mock_antigravity_http_stream(
        monkeypatch,
        ag_client,
        [
            {
                "status_code": 200,
                "lines": [
                    f"data: {partial_frame}",
                    f"data: {sse_400_frame}",
                ],
            }
        ],
    )

    with pytest.raises(AntigravityApiError) as exc_info:
        async for _chunk in ag_client._astream([HumanMessage(content="go")]):
            pass

    exc = exc_info.value
    assert exc.status_code == 400
    assert exc.mid_stream is False
    assert _classify_exception(exc, provider="antigravity") == ("failed", "http_400")


def test_function_call_block_already_in_tool_calls_is_deduped_without_placeholder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """OpenAI Responses ``function_call`` raw blocks whose ``call_id`` is already in
    ``message.tool_calls`` are skipped cleanly without placeholders or duplicate calls."""
    messages = [
        HumanMessage(content="Read the file"),
        AIMessage(
            content=[
                {"type": "output_text", "text": "Reading it now."},
                {
                    "type": "function_call",
                    "id": "fc_item_001",
                    "call_id": "call_read_1",
                    "name": "Read",
                    "arguments": '{"file_path": "/work/report.md"}',
                    "status": "completed",
                },
            ],
            tool_calls=[
                {
                    "id": "call_read_1",
                    "name": "Read",
                    "args": {"file_path": "/work/report.md"},
                }
            ],
        ),
        ToolMessage(content="file body", tool_call_id="call_read_1", name="Read"),
    ]

    with caplog.at_level(logging.WARNING):
        _, contents = _messages_to_gemini(messages, gemini_target=True)

    model_parts = contents[1]["parts"]
    fn_calls = [p for p in model_parts if "functionCall" in p]
    text_parts = [p["text"] for p in model_parts if "text" in p]

    assert text_parts == ["Reading it now."]
    assert not any("附件未能送达" in t for t in text_parts)
    assert len(fn_calls) == 1
    assert fn_calls[0]["functionCall"] == {
        "name": "Read",
        "args": {"file_path": "/work/report.md"},
        "id": "call_read_1",
    }
    assert fn_calls[0]["thoughtSignature"] == _SKIP_SIGNATURE
    assert not any("Unsupported content block" in r.message for r in caplog.records)


def test_raw_only_function_call_blocks_reuse_tool_calls_path_without_placeholder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When history carries only raw ``function_call`` blocks (empty ``tool_calls``),
    their ``arguments`` are parsed and folded into the existing ``tool_calls`` loop,
    reusing call ordering, ``ToolMessage`` pairing, and Gemini signature handling."""
    messages = [
        HumanMessage(content="Inspect both files"),
        AIMessage(
            content=[
                {"type": "output_text", "text": "Checking both."},
                {
                    "type": "function_call",
                    "id": "fc_item_1",
                    "call_id": "call_first",
                    "name": "Read",
                    "arguments": '{"file_path": "/work/a.py"}',
                },
                {
                    "type": "function_call",
                    "id": "fc_item_2",
                    "call_id": "call_second",
                    "name": "Grep",
                    "arguments": '{"pattern": "alpha"}',
                },
            ],
            tool_calls=[],
            additional_kwargs={
                _SIGNATURE_FAMILY_KEY: "gemini",
                _THOUGHT_SIGNATURES_KEY: ["sig-first"],
                _CALL_SIGNATURES_KEY: {"call_first": "sig-first"},
            },
        ),
        # Deliberately reversed and without explicit .name to verify pairing & ordering
        ToolMessage(content="grep hit", tool_call_id="call_second"),
        ToolMessage(content="file body", tool_call_id="call_first"),
    ]

    with caplog.at_level(logging.WARNING):
        _, contents = _messages_to_gemini(
            messages,
            gemini_target=True,
            target_model="gemini-4-neon-high",
        )

    model_parts = contents[1]["parts"]
    text_parts = [p["text"] for p in model_parts if "text" in p]
    fn_calls = [p for p in model_parts if "functionCall" in p]

    assert text_parts == ["Checking both."]
    assert not any("附件未能送达" in t for t in text_parts)
    assert len(fn_calls) == 2
    assert fn_calls[0] == {
        "functionCall": {
            "name": "Read",
            "args": {"file_path": "/work/a.py"},
            "id": "call_first",
        },
        "thoughtSignature": "sig-first",
    }
    assert fn_calls[1] == {
        "functionCall": {
            "name": "Grep",
            "args": {"pattern": "alpha"},
            "id": "call_second",
        },
        "thoughtSignature": _SKIP_SIGNATURE,
    }

    # Tool results are paired by call_id -> function name and ordered by call order.
    tool_parts = contents[2]["parts"]
    assert [p["functionResponse"]["id"] for p in tool_parts] == ["call_first", "call_second"]
    assert [p["functionResponse"]["name"] for p in tool_parts] == ["Read", "Grep"]
    assert not any("Unsupported content block" in r.message for r in caplog.records)


def test_mixed_tool_calls_and_raw_function_call_blocks_preserve_original_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When one assistant turn mixes raw-only ``function_call`` blocks and calls
    already present in ``message.tool_calls``, outgoing ``functionCall`` parts and
    paired ``ToolMessage`` responses preserve the original call order."""
    messages = [
        HumanMessage(content="Run mixed batch"),
        AIMessage(
            content=[
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "FirstRaw",
                    "arguments": '{"step": 1}',
                },
                {
                    "type": "function_call",
                    "id": "fc_2",
                    "call_id": "call_2",
                    "name": "SecondListed",
                    "arguments": '{"step": 2}',
                },
                {
                    "type": "function_call",
                    "id": "fc_3",
                    "call_id": "call_3",
                    "name": "ThirdRaw",
                    "arguments": '{"step": 3}',
                },
            ],
            tool_calls=[
                {"id": "call_2", "name": "SecondListed", "args": {"step": 2}},
                {"id": "call_4", "name": "FourthToolOnly", "args": {"step": 4}},
            ],
        ),
        ToolMessage(content="r4", tool_call_id="call_4"),
        ToolMessage(content="r3", tool_call_id="call_3"),
        ToolMessage(content="r2", tool_call_id="call_2"),
        ToolMessage(content="r1", tool_call_id="call_1"),
    ]

    with caplog.at_level(logging.WARNING):
        _, contents = _messages_to_gemini(messages, gemini_target=True)

    fn_calls = [p for p in contents[1]["parts"] if "functionCall" in p]
    assert [p["functionCall"]["id"] for p in fn_calls] == [
        "call_1",
        "call_2",
        "call_3",
        "call_4",
    ]
    assert [p["functionCall"]["name"] for p in fn_calls] == [
        "FirstRaw",
        "SecondListed",
        "ThirdRaw",
        "FourthToolOnly",
    ]
    assert [p["thoughtSignature"] for p in fn_calls] == [_SKIP_SIGNATURE] * 4

    tool_parts = contents[2]["parts"]
    assert [p["functionResponse"]["id"] for p in tool_parts] == [
        "call_1",
        "call_2",
        "call_3",
        "call_4",
    ]
    assert [p["functionResponse"]["name"] for p in tool_parts] == [
        "FirstRaw",
        "SecondListed",
        "ThirdRaw",
        "FourthToolOnly",
    ]
    assert not any("Unsupported content block" in r.message for r in caplog.records)
