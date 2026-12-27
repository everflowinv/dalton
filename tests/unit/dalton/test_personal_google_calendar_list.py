"""Unit tests for GoogleCalendarMCPClient (list_calendars pagination and MCP tool calls)."""

from __future__ import annotations

from collections.abc import Callable
import json
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.integrations import google_calendar as google_calendar_mod
from src.dalton.integrations.google_calendar import (
    GOOGLE_MCP_PROTOCOL_VERSION,
    GoogleCalendarAPIError,
    GoogleCalendarMCPClient,
)


@pytest.mark.asyncio
async def test_client_follows_next_page_token_up_to_the_page_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("pageToken")
        seen_tokens.append(token)
        page = int(token or 0)
        return httpx.Response(
            200,
            json={
                "items": [{"id": f"cal-{page}", "summary": f"C{page}", "accessRole": "owner"}],
                "nextPageToken": str(page + 1),
            },
        )

    real_client = httpx.AsyncClient

    def _client_with_mock(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(google_calendar_mod.httpx, "AsyncClient", _client_with_mock)
    calendars = await GoogleCalendarMCPClient().list_calendars(access_token="tok")
    cap = google_calendar_mod._CALENDAR_LIST_MAX_PAGES
    assert seen_tokens == [None, *[str(i) for i in range(1, cap)]]
    assert [c["calendar_id"] for c in calendars] == [f"cal-{i}" for i in range(cap)]
    assert calendars[0]["access_role"] == "owner"


@pytest.mark.asyncio
async def test_client_stops_when_no_next_page_token(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("pageToken")
        calls.append(token)
        if token is None:
            return httpx.Response(
                200, json={"items": [{"id": "a", "accessRole": "owner"}], "nextPageToken": "p2"}
            )
        return httpx.Response(200, json={"items": [{"id": "b", "accessRole": "writer"}]})

    real_client = httpx.AsyncClient

    def _client_with_mock(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(google_calendar_mod.httpx, "AsyncClient", _client_with_mock)
    calendars = await GoogleCalendarMCPClient().list_calendars(access_token="tok")
    assert calls == [None, "p2"]
    assert [c["calendar_id"] for c in calendars] == ["a", "b"]


def _patch_mock_http_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    real_client = httpx.AsyncClient
    client_factory = create_autospec(
        real_client,
        side_effect=lambda *args, **kwargs: real_client(
            *args, transport=httpx.MockTransport(handler), **kwargs
        ),
    )
    monkeypatch.setattr(google_calendar_mod.httpx, "AsyncClient", client_factory)


@pytest.mark.asyncio
async def test_google_calendar_mcp_call_sends_spec_headers_and_parses_sse_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_headers: dict[str, str] = {}
    captured_body: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        captured_body.update(json.loads(request.content))
        sse_body = (
            ": keep-alive\n\n"
            "event: message\n"
            'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n\n'
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":"1","result":{"structuredContent":{"event":{"id":"ev-42","summary":"Q4 Earnings"}}}}\n\n'
        )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
            content=sse_body.encode("utf-8"),
        )

    _patch_mock_http_client(monkeypatch, handler)
    result = await GoogleCalendarMCPClient().call_mcp_tool(
        access_token="tok-123",
        tool_name="get_event",
        arguments={"calendarId": "primary", "eventId": "ev-42"},
    )
    assert captured_headers["accept"] == "application/json, text/event-stream"
    assert (
        captured_headers["mcp-protocol-version"]
        == captured_body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"]
        == GOOGLE_MCP_PROTOCOL_VERSION
    )
    assert captured_headers["mcp-method"] == captured_body["method"] == "tools/call"
    assert captured_headers["mcp-name"] == captured_body["params"]["name"] == "get_event"
    assert result == {"event": {"id": "ev-42", "summary": "Q4 Earnings"}}


@pytest.mark.asyncio
async def test_google_calendar_mcp_sse_matches_request_id_before_trailing_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
            content=(
                "event: message\n"
                'data: {"jsonrpc":"2.0","id":"1","result":{"structuredContent":{"event":{"id":"ev-99","summary":"Earnings Call"}}}}\n\n'
                "event: message\n"
                'data: {"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"done"}}\n\n'
            ).encode("utf-8"),
        ),
        httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
            content=(
                "event: message\n"
                'data: {"jsonrpc":"2.0","id":"other-id","result":{"structuredContent":{"event":{"id":"wrong"}}}}\n\n'
                "event: message\n"
                'data: {"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"done"}}\n\n'
            ).encode("utf-8"),
        ),
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    _patch_mock_http_client(monkeypatch, handler)
    cli = GoogleCalendarMCPClient()
    result = await cli.call_mcp_tool(
        access_token="tok-123",
        tool_name="get_event",
        arguments={"calendarId": "primary", "eventId": "ev-99"},
    )
    assert result == {"event": {"id": "ev-99", "summary": "Earnings Call"}}

    with pytest.raises(GoogleCalendarAPIError) as exc:
        await cli.call_mcp_tool(
            access_token="tok-123",
            tool_name="get_event",
            arguments={"calendarId": "primary", "eventId": "ev-99"},
        )
    assert exc.value.error_code == "invalid_json"


@pytest.mark.asyncio
async def test_google_calendar_mcp_http_400_includes_redacted_and_truncated_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        httpx.Response(
            400,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "error": {
                    "code": -32600,
                    "message": "Invalid Accept header for alice@example.com with Bearer ya29.secret_token_987654321",
                },
            },
        ),
        httpx.Response(
            400,
            json={
                "error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "message": "Invalid calendar argument: " + ("detail word " * 25),
                }
            },
        ),
        httpx.Response(400, text="<html>Bad Request</html>"),
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    _patch_mock_http_client(monkeypatch, handler)
    cli = GoogleCalendarMCPClient()

    with pytest.raises(GoogleCalendarAPIError) as exc_rpc:
        await cli.call_mcp_tool(access_token="tok", tool_name="get_event", arguments={})
    msg_rpc = str(exc_rpc.value)
    assert exc_rpc.value.status_code == 400
    assert "Invalid Accept header" in msg_rpc
    assert "alice@example.com" not in msg_rpc
    assert "ya29.secret_token_987654321" not in msg_rpc

    with pytest.raises(GoogleCalendarAPIError) as exc_google:
        await cli.call_mcp_tool(access_token="tok", tool_name="get_event", arguments={})
    msg_google = str(exc_google.value)
    prefix = "Google Calendar MCP returned HTTP 400: "
    assert msg_google.startswith(prefix + "Invalid calendar argument: ")
    assert len(msg_google) - len(prefix) == 200

    with pytest.raises(GoogleCalendarAPIError) as exc_plain:
        await cli.call_mcp_tool(access_token="tok", tool_name="get_event", arguments={})
    assert str(exc_plain.value) == "Google Calendar MCP returned HTTP 400."


@pytest.mark.asyncio
async def test_google_calendar_mcp_http_400_header_mismatch_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"code": -32020, "message": "Header mismatch"}},
        )

    _patch_mock_http_client(monkeypatch, handler)
    with pytest.raises(GoogleCalendarAPIError) as exc:
        await GoogleCalendarMCPClient().call_mcp_tool(
            access_token="tok",
            tool_name="get_event",
            arguments={"calendarId": "primary", "eventId": "ev-1"},
        )
    assert exc.value.status_code == 400
    assert "Header mismatch" in str(exc.value)
