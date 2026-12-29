"""Unit tests for AU1 strict share redaction pure functions, phase splitting, and storage target dedup.

Covers §6.2.1 and B2/B3/B4/B9 edge regressions:
- Mixed-phase AIMessage splitting via ``src.dalton.history_phase.split_content_blocks_by_phase``
- Pre-filtering of adjacent ``reasoning`` / ``reasoning_signal`` chunks (S08)
- Full-text ``strip_inline_thinking_markers`` (>3000 chars, nested, whitespace, truncated, NEED MORE THINKING, code literal preservation) (S08, B2)
- Turn status gating (completed vs error / cancelled / stopped / in_progress / open_runs / pure-tools) (S09)
- Main-channel whitelist blocking ``task:*`` and ``subagent:*`` fallback frames (S07, B9)
- Artifact/preview grant URLs, all 3 bucket sensitive prefixes, standalone ``/a/{code}`` preservation (S03, S16, B4)
- ``mermaid`` / ``~~~mermaid`` / ``MERMAID`` / nested fences downgraded to ``text`` with image URLs scrubbed (S13, B3)
- Markdown link ``title``, reference definitions, dangling definitions, fence extra ``info``, HTML resource attrs & CSS ``url()`` stripped (S14, S15, S16, S18)
- Safe share title ignoring ``thread.title`` after Turn 0 edit (S01)
- Org library fixed generic title & ``summary`` grant scrubbing (S01)
- Nested notification 9-key whitelist (S06)
- Top-level JSON scalar scanner on 16 MiB tool frame
- Three-backend physical bucket deduplication ``resolve_active_storage_targets()``
- Migration ``d059_share_redaction_meta`` schema contract
"""

from __future__ import annotations

import json
from unittest.mock import create_autospec
import uuid

from langchain_core.messages import AIMessage
import pytest

from src.dalton.history_phase import split_content_blocks_by_phase
from src.dalton.migrations.versions import d059_share_redaction_meta as d059
from src.dalton.migrations.versions import d090_drop_org_library_title_meta as d090
from src.dalton.share_media import (
    candidate_upstream_keys,
    is_public_avatar_key,
    resolve_active_storage_targets,
    storage_private_acl_kwargs,
)
from src.dalton.share_redaction import (
    CANCELLED_TURN_NOTICE,
    FAILED_TURN_NOTICE,
    IN_PROGRESS_TURN_NOTICE,
    MARKET_ALERT_FIXED_NOTICE,
    REPLAY_UNAVAILABLE_TURN_NOTICE,
    SAFE_NOTIFICATION_FIELDS,
    TOOLS_ONLY_TURN_NOTICE,
    WAKEUP_FIXED_NOTICE,
    StrictNoFilesShareRedactor,
    extract_tool_line_meta,
    rebuild_user_message_metadata,
    resolve_safe_share_title,
    sanitize_shared_markdown,
    strip_inline_thinking_markers,
)
from src.server.services.history.projector import _project_ai_message
from src.server.services.history.replay.lines import line_of
from src.server.services.preview_base import PreviewBase


def test_split_content_blocks_by_phase_mixed_and_uniform() -> None:
    uniform_content = [
        {"type": "thinking", "thinking": "plan step"},
        {"type": "text", "text": "Part 1. ", "phase": "final_answer"},
        {"type": "text", "text": "Part 2.", "phase": "final_answer"},
    ]
    segs, reasoning = split_content_blocks_by_phase(uniform_content, followed_by_tool_call=False)
    assert reasoning == "plan step"
    assert segs == [("Part 1. Part 2.", "final_answer")]

    mixed_content = [
        {"type": "text", "text": "SECRET_COMMENTARY_09", "phase": "commentary"},
        {"type": "text", "text": "Final thesis.", "phase": "final_answer"},
    ]
    segs2, reasoning2 = split_content_blocks_by_phase(mixed_content, followed_by_tool_call=False)
    assert reasoning2 is None
    assert segs2 == [
        ("SECRET_COMMENTARY_09", "commentary"),
        ("Final thesis.", "final_answer"),
    ]

    # Verify projector emits two separate text HistoryEvents with finish_reason=None on first, "stop" on last
    ai = AIMessage(id="m-mixed", content=mixed_content)
    projected = _project_ai_message(ai, {}, "main")
    text_evs = [e for e in projected if e.kind == "text"]
    assert len(text_evs) == 2
    assert text_evs[0].data["phase"] == "commentary"
    assert text_evs[0].data["finish_reason"] is None
    assert text_evs[1].data["phase"] == "final_answer"
    assert text_evs[1].data["finish_reason"] == "stop"


def test_strip_inline_thinking_markers_s08_and_b2() -> None:
    filler = "A" * 2600
    long_cot = "SECRET_COT_LONG_08 " * 200  # > 3000 chars
    raw = (
        f"Intro {filler} "
        "<thinking>SECRET_COT_MID_08</thinking> "
        f"<thinking_mode>{long_cot}</thinking_mode>\n\n"
        "NEED MORE THINKING\nSECRET_COT_NEED_08\n\n"
        "Formal conclusion with inline `<thinking>` literal.\n"
        "```python\n# <thinking>kept inside fence</thinking>\n```\n"
        "<thinking><thinking>INNER_NESTED</thinking>OUTER_NESTED</thinking>"
        "< Thinking_Mode >WHITESPACE_TAG</ thinking_mode >"
        "<thinking>SECRET_COT_TAIL_08"
    )
    cleaned = strip_inline_thinking_markers(raw)
    for secret in (
        "SECRET_COT_MID_08",
        "SECRET_COT_LONG_08",
        "SECRET_COT_NEED_08",
        "SECRET_COT_TAIL_08",
        "INNER_NESTED",
        "OUTER_NESTED",
        "WHITESPACE_TAG",
    ):
        assert secret not in cleaned
    assert "Formal conclusion with inline `<thinking>` literal." in cleaned
    assert "# <thinking>kept inside fence</thinking>" in cleaned

    # Half-written truncated tag at tail (B2)
    assert strip_inline_thinking_markers("Answer complete.<thinking") == "Answer complete."
    assert strip_inline_thinking_markers("Answer complete.<thinking_mo") == "Answer complete."


def test_strict_redactor_adjacent_reasoning_subagent_fallback_and_turn_statuses() -> None:
    tid = str(uuid.uuid4())
    lines = [
        # Turn 0: completed, with adjacent reasoning chunk (no tool call between reasoning & final text)
        # + subagent task:* user_message + subagent:call_07 fallback text frame (B9)
        # + commentary + html_widget + credit_usage + legacy_debug
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "content": "Summarize thesis <file-comments>SECRET_FILE_QUOTE_02</file-comments>",
                    "metadata": {
                        "chart_selections": [{"comment": "SECRET_CHART_COMMENT_04", "bars": [98765.43]}],
                        "widget_contexts": [{"html": "SECRET_WIDGET_SNAP_05"}],
                        "attachments": [{"name": "a.pdf", "url": "https://cdn.example/attachments/a.pdf"}],
                    },
                },
            }
        ),
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "agent": "task:sub1",
                    "content": "SECRET_SUB_INPUT_07",
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "agent": "subagent:call_07",
                    "role": "assistant",
                    "content": "SECRET_SUBAGENT_FALLBACK_07",
                    "content_type": "text",
                    "finish_reason": "stop",
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "agent": "main",
                    "role": "assistant",
                    "content": "SECRET_COT_ADJ_08",
                    "content_type": "reasoning",
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "agent": "main",
                    "role": "assistant",
                    "content": "SECRET_COMMENTARY_09",
                    "content_type": "text",
                    "phase": "commentary",
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "agent": "main",
                    "role": "assistant",
                    "content": "Visible conclusion.<thinking>SECRET_COT_MID_08</thinking>",
                    "content_type": "text",
                    "phase": "final_answer",
                    "finish_reason": "stop",
                },
            }
        ),
        line_of(
            {
                "event": "artifact",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "agent": "main",
                    "artifact_type": "html_widget",
                    "artifact_id": "w-11",
                    "payload": {
                        "title": "SECRET_WIDGET_TITLE_11",
                        "html": "<div>SECRET_WIDGET_HTML_11</div>",
                        "data": {"x": "SECRET_WIDGET_DATA_11"},
                    },
                },
            }
        ),
        line_of({"event": "credit_usage", "data": {"thread_id": tid, "turn_index": 0, "total_credits": 99}}),
        line_of({"event": "legacy_debug", "data": {"thread_id": tid, "turn_index": 0, "dump": "SECRET_VERBATIM_17"}}),
        # Turn 1: failed turn with partial draft
        line_of({"event": "user_message", "data": {"thread_id": tid, "turn_index": 1, "content": "Run failing check"}}),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 1,
                    "agent": "main",
                    "role": "assistant",
                    "content": "SECRET_FAILED_ARCHIVE_09",
                    "content_type": "text",
                },
            }
        ),
        line_of({"event": "error", "data": {"thread_id": tid, "turn_index": 1, "agent": "main", "error": "boom"}}),
        # Turn 2: cancelled/stopped turn
        line_of({"event": "user_message", "data": {"thread_id": tid, "turn_index": 2, "content": "Run stopped check"}}),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 2,
                    "agent": "main",
                    "role": "assistant",
                    "content": "SECRET_STOPPED_TAIL_09",
                    "content_type": "text",
                    "finish_reason": "stopped",
                },
            }
        ),
        # Turn 3: in-progress turn
        line_of({"event": "user_message", "data": {"thread_id": tid, "turn_index": 3, "content": "Still running"}}),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 3,
                    "agent": "main",
                    "role": "assistant",
                    "content": "SECRET_IN_PROGRESS_DRAFT",
                    "content_type": "text",
                },
            }
        ),
        # Turn 4: completed pure-tool turn
        line_of({"event": "user_message", "data": {"thread_id": tid, "turn_index": 4, "content": "Only run tools"}}),
        line_of(
            {
                "event": "tool_calls",
                "data": {
                    "thread_id": tid,
                    "turn_index": 4,
                    "agent": "main",
                    "tool_calls": [{"id": "c1", "name": "Read", "args": {"file_path": "SECRET_TOOL_10"}}],
                },
            }
        ),
    ]

    redactor = StrictNoFilesShareRedactor(
        thread_id=tid,
        responses_by_turn={
            0: {"status": "completed"},
            1: {"status": "error"},
            2: {"status": "cancelled"},
            4: {"status": "completed"},
        },
        open_runs={3: "run-3"},
    )
    out = list(redactor.iter_redacted_events(lines))
    dumped = json.dumps(out, ensure_ascii=False)

    for forbidden in (
        "SECRET_FILE_QUOTE_02",
        "SECRET_CHART_COMMENT_04",
        "98765.43",
        "SECRET_WIDGET_SNAP_05",
        "SECRET_SUB_INPUT_07",
        "SECRET_SUBAGENT_FALLBACK_07",
        "SECRET_COT_ADJ_08",
        "SECRET_COT_MID_08",
        "SECRET_COMMENTARY_09",
        "SECRET_WIDGET_TITLE_11",
        "SECRET_WIDGET_HTML_11",
        "SECRET_WIDGET_DATA_11",
        "SECRET_VERBATIM_17",
        "SECRET_FAILED_ARCHIVE_09",
        "SECRET_STOPPED_TAIL_09",
        "SECRET_IN_PROGRESS_DRAFT",
        "SECRET_TOOL_10",
    ):
        assert forbidden not in dumped

    # Turn 0 output checks
    t0_chunks = [e["data"] for e in out if e["event"] == "message_chunk" and e["data"]["turn_index"] == 0]
    assert len(t0_chunks) == 1
    assert t0_chunks[0]["content"] == "Visible conclusion."
    t0_widgets = [e["data"] for e in out if e["event"] == "artifact" and e["data"]["turn_index"] == 0]
    assert len(t0_widgets) == 1
    assert t0_widgets[0]["payload"] == {"redacted": True}

    # Turn 1/2/3/4 fixed notices
    by_turn = {
        e["data"]["turn_index"]: e["data"]["content"]
        for e in out
        if e["event"] == "message_chunk"
    }
    assert by_turn[1] == FAILED_TURN_NOTICE
    assert by_turn[2] == CANCELLED_TURN_NOTICE
    assert by_turn[3] == IN_PROGRESS_TURN_NOTICE
    assert by_turn[4] == TOOLS_ONLY_TURN_NOTICE


def test_markdown_grants_mermaid_fences_html_and_b3_b4(monkeypatch: pytest.MonkeyPatch) -> None:
    art_id = str(uuid.uuid4())
    base = PreviewBase("https", "preview.example.com")
    monkeypatch.setattr("src.server.services.preview_base.preview_base", lambda: base)
    monkeypatch.setattr("src.server.services.preview_base.artifact_base", lambda: base)

    grant_tok = "v1.grant_token_secret_16"
    cap_tok = "a2345672345672345672345672345672"
    art_url = base.artifact_url(art_id, grant_tok) + "v/1/index.html"
    cap_url = base.url(8080, cap_tok)
    api_grant_url = f"https://app.example.com/api/v1/artifacts/g/{grant_tok}/v/1/index.html"
    mon_grant_url = f"https://app.example.com/api/v1/dalton/monitors/g/{grant_tok}/board.html"
    owner_media_url = f"https://app.example.com/api/v1/threads/{art_id}/media/tok_secret_19"
    pub_short = "https://app.example.com/a/AbCdEf123456"

    # B4 variants: uppercase host, explicit :443, percent-encoded %67, Chinese punctuation adjacency
    b4_url = f"HTTPS://ARTIFACT-{art_id.upper()}.PREVIEW.EXAMPLE.COM:443/%67/{grant_tok}/v/1/index.html"

    md = (
        f"See [Report]({art_url} \"SECRET_LINK_TITLE_16\") and [Cap]({cap_url}) and [API]({api_grant_url}) "
        f"and [Mon]({mon_grant_url}) and [Media]({owner_media_url}) and [Public]({pub_short} \"SECRET_PUB_TITLE\").\n\n"
        f"Punctuation test：（{b4_url}）与「8080-{cap_tok}.preview.example.com」。\n\n"
        "Storage URLs: https://cdn.example/provenance/abc123 "
        "https://cdn.example/memo/u1/doc.pdf "
        "https://cdn.example/user-skills/u1/h.zip "
        "https://cdn.example/org-library/o1/h.zip "
        "https://cdn.example/channel-snapshots/t1/1234567890abcdef/chart_a.png "
        "https://cdn.example/transcriptions/ws1/job1/source/a.wav\n\n"
        "![https://cdn.custom-domain.example/charts/SECRET_ALT_URL_13.png](https://cdn.custom-domain.example/charts/SECRET_CDN_IMG_13.png \"SECRET_IMG_TITLE\")\n\n"
        "![Matrix][ref14]\n\n"
        "[ref14]: https://cdn.custom-domain.example/SECRET_REF_IMG_14.png \"SECRET_REF_TITLE_14\"\n"
        "[unused]: https://example.com/public \"SECRET_UNUSED_DEF_16\"\n\n"
        "```mermaid\nA[\"<img src='https://cdn.custom-domain.example/charts/SECRET_MERMAID_IMG_13.png'/>\"] --> B[\"Done\"]\n```\n\n"
        "~~~MERMAID\nX[\"https://cdn.custom-domain.example/b3_img.webp\"] --> Y\n~~~\n\n"
        "````mermaid\nM[\"inner\"] --> N\n```\ninner ticks\n```\n````\n\n"
        "````python title=\"/Users/secret_alice_01/ws/SECRET_FENCE_INFO_18.py\"\n"
        "url = \"https://cdn.example/blobs/u1/SECRET_CODE_URL_18\"\n"
        "````\n\n"
        "<span style=\"background-image: url('https://cdn.custom-domain.example/SECRET_CSS_URL_15.png')\" title=\"SECRET_SPAN_TITLE\">SafeText</span> "
        "<a href=\"https://example.com/ok\" title=\"SECRET_HTML_A_TITLE_16\">OKLink</a> "
        "<svg><foreignObject><img src=\"https://cdn.custom-domain.example/SECRET_FO_15.png\"/></foreignObject></svg>"
    )

    out = sanitize_shared_markdown(md, roots=("/Users/secret_alice_01/ws",))

    for forbidden in (
        grant_tok,
        cap_tok,
        "tok_secret_19",
        "SECRET_LINK_TITLE_16",
        "SECRET_PUB_TITLE",
        "SECRET_ALT_URL_13.png",
        "SECRET_CDN_IMG_13.png",
        "SECRET_IMG_TITLE",
        "SECRET_REF_IMG_14.png",
        "SECRET_REF_TITLE_14",
        "SECRET_UNUSED_DEF_16",
        "SECRET_MERMAID_IMG_13.png",
        "b3_img.webp",
        "SECRET_FENCE_INFO_18.py",
        "SECRET_CODE_URL_18",
        "SECRET_CSS_URL_15.png",
        "SECRET_SPAN_TITLE",
        "SECRET_HTML_A_TITLE_16",
        "SECRET_FO_15.png",
        "```mermaid",
        "~~~MERMAID",
        "foreignObject",
        "provenance/abc123",
        "memo/u1/doc.pdf",
        "user-skills/u1/h.zip",
        "org-library/o1/h.zip",
        "channel-snapshots/t1",
        "transcriptions/ws1",
    ):
        assert forbidden not in out, f"Leaked: {forbidden!r}\nOUTPUT:\n{out}"

    # Standalone /a/{code} short link MUST be preserved without title
    assert f"[Public]({pub_short})" in out
    # Images converted to <redacted-image>
    assert '<redacted-image alt=""></redacted-image>' in out
    assert '<redacted-image alt="Matrix"></redacted-image>' in out
    # Mermaid downgraded to ```text
    assert "```text" in out
    # Chinese outer punctuation preserved (B4)
    assert "（[redacted-url]）" in out
    assert "「[redacted-url]」" in out
    # Safe HTML text & href preserved without title/style
    assert "SafeText" in out
    assert '<a href="https://example.com/ok">OKLink</a>' in out


def test_safe_title_summary_and_nested_notifications_9_keys() -> None:
    # S01: Turn 0 edited from comment to ordinary query while thread.title kept SECRET_COMMENT_TITLE_01
    queries = [{"turn_index": 0, "type": "initial", "content": "请总结核心结论"}]
    assert resolve_safe_share_title(queries) == "请总结核心结论"
    # Notification or pure comment -> empty string (frontend localizes defaultTitle)
    assert resolve_safe_share_title([{"turn_index": 0, "type": "wakeup", "content": "SECRET"}]) == ""
    assert (
        resolve_safe_share_title(
            [{"turn_index": 0, "type": "initial", "content": "<file-comments>SECRET_ONLY</file-comments>"}]
        )
        == ""
    )

    # S06 nested notification 9-key whitelist
    raw_meta = {
        "msg_type": "wakeup",
        "chart_selections": [{"secret": 1}],
        "attachments": [{"url": "https://x/a.png"}],
        "wakeup": {
            "v": 1,
            "notices": [
                {
                    "wakeup_id": "w-1",
                    "short_id": "s1",
                    "label": "SECRET_WAKE_LABEL_06",
                    "cron": "17 4 * * 3",
                    "kind": "time",
                    "notice": "fired",
                    "seq": 2,
                    "total": 5,
                    "last": False,
                    "skipped": 0,
                    "fired_at": "2026-11-26T10:00:00Z",
                    "timezone": "UTC",
                    "target_id": "t-wake-1",
                    "price": {"symbol": "SECRET_WAKE_SYM_06", "target": 987.65},
                    "order": {"order_id": "SECRET_ORD_06"},
                }
            ],
        },
        "market_target": {
            "notices": [
                {
                    "target_id": "t-1",
                    "kind": "price",
                    "notice": "hit",
                    "seq": 1,
                    "total": 3,
                    "last": False,
                    "skipped": 0,
                    "fired_at": "2026-11-26T10:05:00Z",
                    "timezone": "UTC",
                    "symbol": "SECRET_TICKER_06",
                    "armed_price": 950.01,
                    "fired_price": 988.12,
                }
            ]
        },
    }
    safe_meta = rebuild_user_message_metadata(raw_meta)
    dumped = json.dumps(safe_meta)
    for forbidden in (
        "SECRET_WAKE_LABEL_06",
        "17 4 * * 3",
        "SECRET_WAKE_SYM_06",
        "987.65",
        "SECRET_ORD_06",
        "SECRET_TICKER_06",
        "950.01",
        "988.12",
        "wakeup_id",
        "chart_selections",
        "attachments",
    ):
        assert forbidden not in dumped
    assert set(safe_meta["wakeup"]["notices"][0].keys()) == SAFE_NOTIFICATION_FIELDS
    assert set(safe_meta["market_target"]["notices"][0].keys()) == SAFE_NOTIFICATION_FIELDS

    # Steering notification fixed notices
    red = StrictNoFilesShareRedactor(thread_id="t1", responses_by_turn={0: {"status": "completed"}})
    rebuilt_steer = red._rebuild_steering(
        {
            "agent": "main",
            "timestamp": "2026-11-26T10:00:00Z",
            "messages": [
                {"content": "SECRET_REPORT", "report_source": {"thread_id": "other"}},
                {
                    "content": "SECRET_WAKE_BODY_06",
                    "timestamp": "2026-11-26T10:01:00Z",
                    "wakeup": {"kind": "order", "notice": "filled", "label": "SECRET_WAKE_LABEL_06", "order": {"id": "SECRET_ORD_06"}},
                },
                {
                    "content": "SECRET_ALERT_BODY_06",
                    "timestamp": "2026-11-26T10:02:00Z",
                    "market_alert": {"target_id": "mt1", "kind": "price", "notice": "hit", "symbol": "SECRET_TICKER_06"},
                },
            ],
        },
        turn_index=0,
    )
    assert rebuilt_steer is not None
    assert len(rebuilt_steer["messages"]) == 2
    assert rebuilt_steer["messages"][0]["content"] == WAKEUP_FIXED_NOTICE
    assert rebuilt_steer["messages"][1]["content"] == MARKET_ALERT_FIXED_NOTICE
    assert "SECRET_" not in json.dumps(rebuilt_steer)


def test_top_level_tool_scanner_on_16mib_payload() -> None:
    huge = "x" * (16 * 1024 * 1024)
    line_json = (
        '{"thread_id":"t1","turn_index":7,"agent":"main",'
        f'"content":"{huge}",'
        '"tool_calls":[{"id":"1","args":{}},{"id":"2","args":{}}]}'
    )
    agent, turn_index, count = extract_tool_line_meta(line_json, include_call_count=True)
    assert agent == "main"
    assert turn_index == 7
    assert count == 2


def test_resolve_active_storage_targets_dedup_topologies(monkeypatch: pytest.MonkeyPatch) -> None:
    # Clean all storage env vars first
    for key in (
        "STORAGE_PROVIDER",
        "STORAGE_BUCKET_NAME",
        "STORAGE_REGION",
        "STORAGE_ENDPOINT_URL",
        "STORAGE_PUBLIC_URL_BASE",
        "STORAGE_KEY_PREFIX",
        "STORAGE_ACCESS_KEY_ID",
        "STORAGE_SECRET_ACCESS_KEY",
        "S3_BUCKET_NAME",
        "S3_REGION",
        "S3_ENDPOINT_URL",
        "S3_PUBLIC_URL_BASE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "OSS_BUCKET_NAME",
        "OSS_ENDPOINT",
        "OSS_REGION",
        "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL",
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME",
        "DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID",
        "DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY",
        "DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX",
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
        "DALTON_ASR_STORAGE_KEY_PREFIX",
    ):
        monkeypatch.delenv(key, raising=False)

    # Topology 1: 3 distinct physical buckets (legacy S3_* primary + dedicated chat upload + independent ASR)
    monkeypatch.setenv("S3_BUCKET_NAME", "primary-legacy-bucket")
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("S3_PUBLIC_URL_BASE", "https://cdn-primary.example.com")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ak1")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sk1")

    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-bucket")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID", "ak2")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY", "sk2")

    monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "asr-bucket")
    monkeypatch.setenv("DALTON_ASR_STORAGE_ACCESS_KEY_ID", "ak3")
    monkeypatch.setenv("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY", "sk3")

    targets = resolve_active_storage_targets()
    assert len(targets) == 3
    by_bucket = {t.bucket_name: t for t in targets}
    assert "provenance/" in by_bucket["primary-legacy-bucket"].sensitive_prefixes
    assert "memo/" in by_bucket["primary-legacy-bucket"].sensitive_prefixes
    assert "user-skills/" in by_bucket["primary-legacy-bucket"].sensitive_prefixes
    assert "org-library/" in by_bucket["primary-legacy-bucket"].sensitive_prefixes
    assert "org-catalog/" in by_bucket["primary-legacy-bucket"].sensitive_prefixes
    assert "https://cdn-primary.example.com" in by_bucket["primary-legacy-bucket"].public_url_bases
    assert "channel-snapshots/" in by_bucket["chat-bucket"].sensitive_prefixes
    assert "transcriptions/" in by_bucket["asr-bucket"].sensitive_prefixes

    # Topology 2: chat_upload falls back to ASR bucket -> deduplicates to 2 physical buckets
    monkeypatch.delenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME")
    targets2 = resolve_active_storage_targets()
    assert len(targets2) == 2
    by_bucket2 = {t.bucket_name: t for t in targets2}
    assert set(by_bucket2["asr-bucket"].roles) == {"chat_upload", "transcription"}
    assert "channel-snapshots/" in by_bucket2["asr-bucket"].sensitive_prefixes
    assert "transcriptions/" in by_bucket2["asr-bucket"].sensitive_prefixes

    # Private ACL skips avatars/ only
    assert is_public_avatar_key("avatars/u1.png") is True
    assert storage_private_acl_kwargs("avatars/u1.png") == {}
    assert storage_private_acl_kwargs("blobs/u1/abc") == {"ACL": "private"}
    assert storage_private_acl_kwargs("provenance/abc", provider="oss") == {"acl": "private"}
    assert candidate_upstream_keys("widgets/t1/sha.json") == (
        "private-media/widgets/t1/sha.json",
        "widgets/t1/sha.json",
    )


def test_d059_migration_contract() -> None:
    assert d059.revision == "d059"
    assert d059.down_revision == "d058"
    executed: list[str] = []
    fake_op = create_autospec(d059.op, instance=False)
    fake_op.execute.side_effect = lambda sql: executed.append(str(sql))
    orig_op = d059.op
    try:
        d059.op = fake_op  # type: ignore[assignment]
        d059.upgrade()
        joined = "\n".join(executed)
        assert "dalton_org_library_title_meta" in joined
        assert "dalton_storage_key_migrations" in joined
        executed.clear()
        d059.downgrade()
        joined_down = "\n".join(executed)
        assert "DROP TABLE IF EXISTS dalton_storage_key_migrations" in joined_down
        assert "DROP TABLE IF EXISTS dalton_org_library_title_meta" in joined_down
    finally:
        d059.op = orig_op


def test_d090_migration_contract() -> None:
    assert d090.revision == "d090"
    assert d090.down_revision == "d089"
    executed: list[str] = []
    fake_op = create_autospec(d090.op, instance=False)
    fake_op.execute.side_effect = lambda sql: executed.append(str(sql))
    orig_op = d090.op
    try:
        d090.op = fake_op  # type: ignore[assignment]
        d090.upgrade()
        joined = "\n".join(executed)
        assert "DROP TABLE IF EXISTS dalton_org_library_title_meta" in joined
        executed.clear()
        d090.downgrade()
        joined_down = "\n".join(executed)
        assert "CREATE TABLE IF NOT EXISTS dalton_org_library_title_meta" in joined_down
        assert "item_id" in joined_down
        assert "custom_title" in joined_down
        assert "updated_at" in joined_down
    finally:
        d090.op = orig_op


def test_need_more_thinking_with_inline_code_strips_entire_paragraph() -> None:
    """Codex High: NEED MORE THINKING paragraphs containing inline code must be stripped completely."""
    raw = (
        "NEED MORE THINKING\n"
        "Check `secret_model.py` and verify SECRET_AFTER_CODE_01 before answering.\n\n"
        "正式回答：保留这段内容。\n\n"
        "NEED MORE THINKING: inspect `a/b.csv` then `c/d.json` and SECRET_TAIL_02."
    )
    cleaned = strip_inline_thinking_markers(raw)
    assert "NEED MORE THINKING" not in cleaned
    assert "secret_model.py" not in cleaned
    assert "SECRET_AFTER_CODE_01" not in cleaned
    assert "a/b.csv" not in cleaned
    assert "SECRET_TAIL_02" not in cleaned
    assert "正式回答：保留这段内容。" in cleaned

    # Literal inline code mid-paragraph and fenced code remain untouched
    safe = (
        "Mentioning `NEED MORE THINKING` inside a sentence stays.\n\n"
        "```text\nNEED MORE THINKING\nin fence\n```"
    )
    cleaned_safe = strip_inline_thinking_markers(safe)
    assert "`NEED MORE THINKING`" in cleaned_safe
    assert "in fence" in cleaned_safe


def test_markdown_reassembly_prevents_escaped_image_and_html_injection() -> None:
    """Codex High: Escaped Markdown images / HTML must not become active nodes after AST serialization."""
    from src.dalton.share_redaction import _MD_PARSER

    payloads = [
        r"\![secret alt](https://evil.example/leak.png)",
        r"\<img src='https://evil.example/leak2.png' onerror='alert(1)'>",
        r"&lt;img src=&quot;https://evil.example/leak3.png&quot;&gt;",
        r"\[click](https://evil.example/secret.png)",
        r"\<svg onload='alert(1)'><image href='https://evil.example/s.svg'/></svg>",
    ]
    for payload in payloads:
        sanitized = sanitize_shared_markdown(payload)
        assert "leak.png" not in sanitized
        assert "leak2.png" not in sanitized
        assert "leak3.png" not in sanitized
        assert "secret.png" not in sanitized
        assert "s.svg" not in sanitized
        # Re-parse serialized Markdown and assert zero active image / html / link nodes
        tokens = _MD_PARSER.parse(sanitized)
        stack = list(tokens)
        while stack:
            tok = stack.pop()
            if tok.children:
                stack.extend(tok.children)
            assert tok.type != "image", f"Unexpected image token from {payload!r} -> {sanitized!r}"
            if tok.type in ("html_inline", "html_block"):
                assert tok.content.startswith("<redacted-image") or tok.content == "</redacted-image>", (
                    f"Unexpected HTML token {tok.content!r} from {payload!r} -> {sanitized!r}"
                )
            assert tok.type != "link_open", f"Unexpected link token from {payload!r} -> {sanitized!r}"


def test_workspace_relative_paths_scrubbed_consistently_across_markdown_and_code() -> None:
    """Grok/Codex Medium: Workspace-relative paths (incl. CJK & extensionless) scrubbed everywhere."""
    md = (
        "详见 reports/q3.pdf、reports/财报.pdf、reports/README、报告/季度总结、"
        "docs/Makefile、`out/memo.md` 以及 ./charts/fig1.png。\n\n"
        "指标 P/E 为 18.5，EV/EBITDA 为 12.3，日期 2025/11/26，保留 [短链](https://app.local/a/AbCdEf123456) "
        "和 https://example.com/docs/guide.html。\n\n"
        "```python\n"
        "df = read_csv('data/q3/metrics.csv')\n"
        "open('reports/财报.pdf')\n"
        "```\n"
    )
    sanitized = sanitize_shared_markdown(md)
    for leaked in (
        "reports/q3.pdf",
        "reports/财报.pdf",
        "reports/README",
        "报告/季度总结",
        "docs/Makefile",
        "out/memo.md",
        "./charts/fig1.png",
        "data/q3/metrics.csv",
    ):
        assert leaked not in sanitized, f"Leaked relative path {leaked!r} in {sanitized!r}"
    assert "[redacted-path]" in sanitized
    # Benign ratios, dates, and public URLs / short links preserved
    assert "P/E" in sanitized
    assert "EV/EBITDA" in sanitized
    assert "2025/11/26" in sanitized
    assert "https://app.local/a/AbCdEf123456" in sanitized
    assert "https://example.com/docs/guide.html" in sanitized


def test_nested_thinking_blocks_stripped_by_depth_in_cold_projection() -> None:
    """Codex High #1: Cold projection strips nested <thinking>/<thinking_mode> by depth before turn_slices write."""
    from langchain_core.messages import AIMessage, HumanMessage
    from src.server.services.history import projector as projector_mod
    from src.server.services.history.replay.lines import line_of

    ai_nested = AIMessage(
        id="ai-nested-1",
        content=(
            "<thinking>outer_before <thinking>inner_thought</thinking> "
            "OUTER_NESTED_LEAK_01</thinking>"
            "<thinking_mode>mode_before <thinking>mode_inner</thinking> "
            "OUTER_MODE_LEAK_02</thinking_mode>"
            "最终安全结论：营收同比增长 20%。"
        ),
    )
    ai_tool_nested = AIMessage(
        id="ai-nested-tool",
        content="<thinking>tool_a <thinking>tool_b</thinking> TOOL_LEAK_03</thinking>pretool text",
        tool_calls=[{"id": "tc-1", "name": "Read", "args": {"path": "x.py"}}],
    )
    events = projector_mod.messages_to_history_events(
        [HumanMessage(id="h-1", content="请给出结论"), ai_tool_nested, ai_nested],
        agent="main",
    )
    sse_items = projector_mod.history_events_to_sse(events, thread_id="t-nested")
    # Projected lines (what gets written to turn_slices) MUST already be free of nested outer text
    projected_dump = "\n".join(str(it) for it in sse_items)
    assert "OUTER_NESTED_LEAK_01" not in projected_dump
    assert "OUTER_MODE_LEAK_02" not in projected_dump
    assert "TOOL_LEAK_03" not in projected_dump
    assert "最终安全结论：营收同比增长 20%。" in projected_dump

    # Feeding those projected lines through StrictNoFilesShareRedactor keeps only the clean answer
    lines = [line_of({"event": it["event"], "data": {**it["data"], "turn_index": 0}}) for it in sse_items]
    redactor = StrictNoFilesShareRedactor(
        thread_id="t-nested",
        responses_by_turn={0: {"turn_index": 0, "status": "completed", "conversation_response_id": "r0"}},
    )
    out = list(redactor.iter_redacted_events(lines))
    out_dump = "\n".join(str(ev) for ev in out)
    assert "OUTER_NESTED_LEAK_01" not in out_dump
    assert "OUTER_MODE_LEAK_02" not in out_dump
    assert "TOOL_LEAK_03" not in out_dump
    assert "最终安全结论：营收同比增长 20%。" in out_dump


def test_strict_redactor_emits_redacted_user_message_for_system_report_back_turns() -> None:
    """Report-back (query_type='system') turns emit a redacted user_message so replay pairs render."""
    tid = str(uuid.uuid4())
    lines = [
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "content": "请调研中国消费细分领域",
                    "timestamp": "2026-12-03T01:00:00Z",
                    "metadata": {"msg_type": "ptc", "workspace_id": "SECRET_WS_00"},
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "agent": "main",
                    "id": "m-0",
                    "role": "assistant",
                    "content": "已派发子任务，完成后汇报。",
                    "content_type": "text",
                    "phase": "final_answer",
                },
            }
        ),
        # Turn 1: completed report-back turn (query_type='system') with sensitive prompt/metadata
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 1,
                    "query_type": "system",
                    "content": (
                        "<system>Background subagent task-SECRET_TASK_01 in workspace "
                        "SECRET_WS_01 (thread SECRET_DISPATCHED_THREAD_01) finished.</system>"
                    ),
                    "timestamp": "2026-12-03T01:10:00Z",
                    "run_id": "SECRET_RUN_ID_01",
                    "report_run_id": "SECRET_REPORT_RUN_01",
                    "run_started_at": "2026-12-03T01:10:05Z",
                    "run_completed_at": "2026-12-03T01:11:30Z",
                    "metadata": {
                        "msg_type": "ptc",
                        "workspace_id": "SECRET_WS_01",
                        "user_id": "SECRET_USER_01",
                        "order_decisions": [{"attempt_id": "SECRET_ORDER_01"}],
                        "report_source": {
                            "kind": "task",
                            "task_id": "SECRET_TASK_01",
                            "display_id": "Task-SECRET",
                            "description": "SECRET_TASK_DESC_01",
                            "workspace_name": "SECRET_WS_NAME_01",
                            "failed": False,
                        },
                    },
                },
            }
        ),
        line_of(
            {
                "event": "tool_calls",
                "data": {
                    "thread_id": tid,
                    "turn_index": 1,
                    "agent": "main",
                    "tool_calls": [{"id": "c-rb-1", "name": "Read", "args": {"file_path": "SECRET_FILE_01"}}],
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 1,
                    "agent": "main",
                    "id": "m-1",
                    "role": "assistant",
                    "content": "第二版定稿已完成，见 [完整报告](/api/v1/workspaces/SECRET_WS_01/files/report.md)。",
                    "content_type": "text",
                    "phase": "final_answer",
                },
            }
        ),
        # Turn 2: completed tools-only / quiet system turn (no final_answer text)
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 2,
                    "query_type": "system",
                    "content": "<system>SECRET_QUIET_SYSTEM_PROMPT_02</system>",
                    "timestamp": "2026-12-03T01:12:00Z",
                    "metadata": {"workspace_id": "SECRET_WS_02"},
                },
            }
        ),
        line_of(
            {
                "event": "tool_calls",
                "data": {
                    "thread_id": tid,
                    "turn_index": 2,
                    "agent": "main",
                    "tool_calls": [{"id": "c-rb-2", "name": "Read", "args": {"file_path": "SECRET_FILE_02"}}],
                },
            }
        ),
    ]

    redactor = StrictNoFilesShareRedactor(
        thread_id=tid,
        responses_by_turn={
            0: {"status": "completed"},
            1: {"status": "completed"},
            2: {"status": "completed"},
        },
    )
    out = list(redactor.iter_redacted_events(lines))
    dumped = json.dumps(out, ensure_ascii=False)

    for forbidden in (
        "SECRET_WS_00",
        "SECRET_WS_01",
        "SECRET_WS_02",
        "SECRET_WS_NAME_01",
        "SECRET_USER_01",
        "SECRET_TASK_01",
        "SECRET_TASK_DESC_01",
        "SECRET_DISPATCHED_THREAD_01",
        "SECRET_ORDER_01",
        "SECRET_RUN_ID_01",
        "SECRET_REPORT_RUN_01",
        "SECRET_FILE_01",
        "SECRET_FILE_02",
        "SECRET_QUIET_SYSTEM_PROMPT_02",
        "report_source",
        "report_run_id",
        "run_id",
    ):
        assert forbidden not in dumped

    t1_events = [e for e in out if e["data"].get("turn_index") == 1]
    assert [e["event"] for e in t1_events] == ["user_message", "message_chunk"]
    t1_user = t1_events[0]["data"]
    assert t1_user["query_type"] == "system"
    assert t1_user["content"] == ""
    assert t1_user["metadata"] == {"msg_type": "ptc"}
    assert t1_user["run_started_at"] == "2026-12-03T01:10:05Z"
    assert t1_user["run_completed_at"] == "2026-12-03T01:11:30Z"
    assert "第二版定稿已完成" in t1_events[1]["data"]["content"]
    assert "完整报告" in t1_events[1]["data"]["content"]

    # Turn 2 (empty system turn) emits only its redacted user_message and no TOOLS_ONLY_TURN_NOTICE
    t2_events = [e for e in out if e["data"].get("turn_index") == 2]
    assert [e["event"] for e in t2_events] == ["user_message"]
    assert t2_events[0]["data"]["query_type"] == "system"
    assert t2_events[0]["data"]["content"] == ""
    assert TOOLS_ONLY_TURN_NOTICE not in dumped


def test_strict_redactor_distinguishes_replay_unavailable_from_failed_turn() -> None:
    """Completed silent report-back turns hitting replay_unavailable emit no failure notice."""
    from src.server.services.history.replay import items as replay_items
    from src.server.services.history.replay import stubs as replay_stubs

    tid = str(uuid.uuid4())

    unavailable_t0 = replay_stubs.unavailable_item(tid)
    replay_items._enrich(unavailable_t0, tid, 0, "resp-0")
    unavailable_t1 = replay_stubs.unavailable_item(tid)
    replay_items._enrich(unavailable_t1, tid, 1, "resp-1")

    lines = [
        # Turn 0: completed silent report-back turn falling back to replay_unavailable
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 0,
                    "query_type": "system",
                    "content": "<system>Quiet report-back SECRET_RB_UNAVAIL_00</system>",
                    "timestamp": "2026-12-03T01:20:00Z",
                    "metadata": {
                        "msg_type": "ptc",
                        "workspace_id": "SECRET_WS_UNAVAIL_00",
                        "report_source": {"kind": "task", "task_id": "SECRET_TASK_UNAVAIL_00"},
                    },
                },
            }
        ),
        line_of(unavailable_t0),
        # Turn 1: completed normal user turn falling back to replay_unavailable
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 1,
                    "content": "请总结最新财报要点",
                    "timestamp": "2026-12-03T01:25:00Z",
                    "metadata": {"msg_type": "ptc"},
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "thread_id": tid,
                    "turn_index": 1,
                    "agent": "main",
                    "role": "assistant",
                    "content": "SECRET_PARTIAL_UNAVAIL_01",
                    "content_type": "text",
                    "phase": "final_answer",
                },
            }
        ),
        line_of(unavailable_t1),
        # Turn 2: real runtime failure still emits FAILED_TURN_NOTICE
        line_of(
            {
                "event": "user_message",
                "data": {
                    "thread_id": tid,
                    "turn_index": 2,
                    "content": "执行失败的请求",
                    "timestamp": "2026-12-03T01:30:00Z",
                    "metadata": {"msg_type": "ptc"},
                },
            }
        ),
        line_of(
            {
                "event": "error",
                "data": {
                    "thread_id": tid,
                    "turn_index": 2,
                    "agent": "main",
                    "type": "workflow_error",
                    "error": "model execution failed",
                },
            }
        ),
    ]

    redactor = StrictNoFilesShareRedactor(
        thread_id=tid,
        responses_by_turn={
            0: {"status": "completed"},
            1: {"status": "completed"},
            2: {"status": "error"},
        },
    )
    out = list(redactor.iter_redacted_events(lines))
    dumped = json.dumps(out, ensure_ascii=False)

    for forbidden in (
        "SECRET_RB_UNAVAIL_00",
        "SECRET_WS_UNAVAIL_00",
        "SECRET_TASK_UNAVAIL_00",
        "SECRET_PARTIAL_UNAVAIL_01",
    ):
        assert forbidden not in dumped

    # Turn 0 (completed silent report-back + replay_unavailable): only redacted system user_message, no failure/status chunk
    t0_events = [e for e in out if e["data"].get("turn_index") == 0]
    assert [e["event"] for e in t0_events] == ["user_message"]
    assert t0_events[0]["data"]["query_type"] == "system"
    assert t0_events[0]["data"]["content"] == ""

    # Turn 1 (completed normal user turn + replay_unavailable): neutral replay-unavailable notice, NOT FAILED_TURN_NOTICE
    t1_events = [e for e in out if e["data"].get("turn_index") == 1]
    assert [e["event"] for e in t1_events] == ["user_message", "message_chunk"]
    assert t1_events[1]["data"]["content"] == REPLAY_UNAVAILABLE_TURN_NOTICE
    assert t1_events[1]["data"]["content"] != FAILED_TURN_NOTICE

    # Turn 2 (real error): still emits FAILED_TURN_NOTICE
    t2_events = [e for e in out if e["data"].get("turn_index") == 2]
    assert [e["event"] for e in t2_events] == ["user_message", "message_chunk"]
    assert t2_events[1]["data"]["content"] == FAILED_TURN_NOTICE


def test_strict_redactor_renders_confirmed_bot_bubbles_in_call_order_and_hides_closing_prose() -> None:
    """allow_files=False renders confirmed untargeted send_message bubbles in call order,
    sanitizes them, ignores hidden closing prose, and excludes confirmed bubbles from tool counts."""
    from src.server.contracts.conversation_messages import CONVERSATION_MESSAGE, MESSAGE_TOOL

    tid = str(uuid.uuid4())
    raw_items = [
        # Turn 0: completed, with Read + 2 confirmed bubbles (results out of order) +
        # refused untargeted send_message + outbound send_message(target=...) + hidden closing prose + subagent post
        {
            "event": "user_message",
            "data": {"thread_id": tid, "turn_index": 0, "content": "发一下季度结论"},
        },
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_calls": [
                    {"id": "c-read", "name": "Read", "args": {"file_path": "reports/secret.pdf"}},
                    {
                        "id": "c-post-1",
                        "name": MESSAGE_TOOL,
                        "args": {
                            "text": (
                                "第一条结论，详见 reports/secret.pdf 和 "
                                "![收入图](https://cdn.example/charts/rev.png)"
                                "<thinking>SECRET_BUBBLE_COT</thinking>"
                            )
                        },
                    },
                    {
                        "id": "c-post-2",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "第二条结论：利润率提升 200bps。"},
                    },
                ],
            },
        },
        # Out-of-order results: c-post-2 lands before c-post-1
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-post-2",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-read",
                "content": "SECRET_READ_BODY",
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-post-1",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_calls": [
                    {
                        "id": "c-refused",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "SECRET_REFUSED_BUBBLE"},
                    },
                    {
                        "id": "c-outbound",
                        "name": MESSAGE_TOOL,
                        "args": {
                            "text": "SECRET_OUTBOUND_BUBBLE",
                            "target": "feishu:oc_secret_group_99",
                        },
                    },
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-refused",
                "content": "status: failed",
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-outbound",
                "content": "status: sent",
            },
        },
        # Subagent send_message must never leak into main bubbles
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "task:sub1",
                "tool_calls": [
                    {"id": "c-sub", "name": MESSAGE_TOOL, "args": {"text": "SECRET_SUBAGENT_POST"}}
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "task:sub1",
                "tool_call_id": "c-sub",
                "content": "status: sent",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
        # Hidden closing prose after bubbles
        {
            "event": "message_chunk",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "id": "m-closing",
                "role": "assistant",
                "content": "SECRET_HIDDEN_CLOSING_PROSE",
                "content_type": "text",
                "phase": "final_answer",
                "finish_reason": "stop",
            },
        },
        # Turn 1: completed bubble-only turn (zero hidden tools)
        {
            "event": "user_message",
            "data": {"thread_id": tid, "turn_index": 1, "content": "再确认一下"},
        },
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 1,
                "agent": "main",
                "tool_calls": [
                    {"id": "c-t1-post", "name": MESSAGE_TOOL, "args": {"text": "已确认无误。"}}
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 1,
                "agent": "main",
                "tool_call_id": "c-t1-post",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
        # Turn 2: failed turn with a confirmed bubble must still fail closed
        {
            "event": "user_message",
            "data": {"thread_id": tid, "turn_index": 2, "content": "失败回合"},
        },
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 2,
                "agent": "main",
                "tool_calls": [
                    {
                        "id": "c-t2-post",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "SECRET_FAILED_BUBBLE"},
                    }
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 2,
                "agent": "main",
                "tool_call_id": "c-t2-post",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
    ]

    responses_by_turn = {
        0: {"status": "completed"},
        1: {"status": "completed"},
        2: {"status": "error"},
    }

    for stream_input in ([line_of(item) for item in raw_items], raw_items):
        redactor = StrictNoFilesShareRedactor(
            thread_id=tid,
            responses_by_turn=responses_by_turn,
        )
        out = list(redactor.iter_redacted_events(stream_input))
        dumped = json.dumps(out, ensure_ascii=False)

        for forbidden in (
            "SECRET_BUBBLE_COT",
            "SECRET_READ_BODY",
            "SECRET_REFUSED_BUBBLE",
            "SECRET_OUTBOUND_BUBBLE",
            "oc_secret_group_99",
            "SECRET_SUBAGENT_POST",
            "SECRET_HIDDEN_CLOSING_PROSE",
            "SECRET_FAILED_BUBBLE",
            "reports/secret.pdf",
            "https://cdn.example/charts/rev.png",
            TOOLS_ONLY_TURN_NOTICE,
        ):
            assert forbidden not in dumped

        t0_chunks = [
            e["data"]["content"]
            for e in out
            if e["event"] == "message_chunk" and e["data"]["turn_index"] == 0
        ]
        assert len(t0_chunks) == 1
        t0_text = t0_chunks[0]
        assert "第一条结论" in t0_text
        assert "第二条结论：利润率提升 200bps。" in t0_text
        assert t0_text.index("第一条结论") < t0_text.index("第二条结论")
        assert "[redacted-path]" in t0_text
        assert '<redacted-image alt="收入图"></redacted-image>' in t0_text

        t1_chunks = [
            e["data"]["content"]
            for e in out
            if e["event"] == "message_chunk" and e["data"]["turn_index"] == 1
        ]
        assert t1_chunks == ["已确认无误。"]

        t2_chunks = [
            e["data"]["content"]
            for e in out
            if e["event"] == "message_chunk" and e["data"]["turn_index"] == 2
        ]
        assert t2_chunks == [FAILED_TURN_NOTICE]


def test_strict_redactor_hides_post_steer_closing_prose_in_turn_with_confirmed_bubble() -> None:
    """Turn-level bubble visibility: once a turn has a confirmed bubble, ordinary assistant
    closing prose after a steering_delivered event in the same turn is hidden too."""
    from src.dalton.share_redaction import (
        _summarize_replay_facts,
        _summarize_turn_lines_text,
    )
    from src.server.contracts.conversation_messages import CONVERSATION_MESSAGE, MESSAGE_TOOL
    from src.server.services.history.replay import lines as replay_lines

    tid = str(uuid.uuid4())
    raw_items = [
        {
            "event": "user_message",
            "data": {"thread_id": tid, "turn_index": 0, "content": "发第一版结论"},
        },
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_calls": [
                    {
                        "id": "c-b1",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "第一条正式气泡：营收增长 15%。"},
                    }
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-b1",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
        {
            "event": "steering_delivered",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "timestamp": "2026-12-15T01:00:00Z",
                "messages": [
                    {
                        "content": "收到，不用再补发了",
                        "timestamp": "2026-12-15T01:00:00Z",
                    }
                ],
            },
        },
        {
            "event": "message_chunk",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "id": "m-after-steer",
                "role": "assistant",
                "content": "SECRET_POST_STEER_CLOSING ![隐藏图](charts/hidden_steer.png)",
                "content_type": "text",
                "phase": "final_answer",
                "finish_reason": "stop",
            },
        },
    ]

    for stream_input in ([line_of(item) for item in raw_items], raw_items):
        redactor = StrictNoFilesShareRedactor(
            thread_id=tid,
            responses_by_turn={0: {"status": "completed"}},
        )
        out = list(redactor.iter_redacted_events(stream_input))
        dumped = json.dumps(out, ensure_ascii=False)

        assert "SECRET_POST_STEER_CLOSING" not in dumped
        assert "hidden_steer.png" not in dumped
        assert TOOLS_ONLY_TURN_NOTICE not in dumped
        assert [e["event"] for e in out] == [
            "user_message",
            "message_chunk",
            "steering_delivered",
        ]
        assert out[1]["data"]["content"] == "第一条正式气泡：营收增长 15%。"
        assert out[2]["data"]["messages"][0]["content"] == "收到，不用再补发了"

    # Both DB summary paths also apply the turn-level rule and ignore post-steer closing images
    blob = replay_lines.encode([line_of(item) for item in raw_items])
    assert _summarize_turn_lines_text(blob, status="completed") == (0, 0, 0)
    assert _summarize_replay_facts({"legacy": {"verbatim": raw_items}}, status="completed") == (0, 0, 0)


def test_share_redaction_summary_paths_exclude_confirmed_bot_bubbles_from_tool_counts() -> None:
    """Both persisted summary paths (turn_slices.lines and replay_facts) exclude confirmed
    untargeted send_message bubbles from hidden tool counts and count images from visible bubbles."""
    from src.dalton.share_redaction import (
        _summarize_replay_facts,
        _summarize_turn_lines_text,
    )
    from src.server.contracts.conversation_messages import CONVERSATION_MESSAGE, MESSAGE_TOOL
    from src.server.services.history.replay import lines as replay_lines

    tid = str(uuid.uuid4())
    mixed_events = [
        {"event": "user_message", "data": {"thread_id": tid, "turn_index": 0, "content": "总结"}},
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_calls": [
                    {"id": "c-read", "name": "Read", "args": {"file_path": "a.md"}},
                    {
                        "id": "c-p1",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "气泡一 ![图1](charts/c1.png)"},
                    },
                    {
                        "id": "c-p2",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "气泡二纯文字"},
                    },
                    {
                        "id": "c-refused",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "被拒 ![图X](charts/refused.png)"},
                    },
                    {
                        "id": "c-out",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "外发", "target": "feishu:oc_grp1"},
                    },
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-p2",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-p1",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-refused",
                "content": "status: failed",
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-out",
                "content": "status: sent",
            },
        },
        {
            "event": "message_chunk",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "id": "m-closing",
                "role": "assistant",
                "content": "隐藏收尾 ![隐藏1](charts/h1.png) ![隐藏2](charts/h2.png)",
                "content_type": "text",
                "phase": "final_answer",
            },
        },
    ]

    bubble_only_events = [
        {"event": "user_message", "data": {"thread_id": tid, "turn_index": 0, "content": "你好"}},
        {
            "event": "tool_calls",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_calls": [
                    {"id": "c-only", "name": MESSAGE_TOOL, "args": {"text": "收到！"}}
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "thread_id": tid,
                "turn_index": 0,
                "agent": "main",
                "tool_call_id": "c-only",
                "content": "status: sent\nto: this conversation",
                "artifact": {"type": CONVERSATION_MESSAGE},
            },
        },
    ]

    # Path 1: turn_slices.lines summary
    mixed_blob = replay_lines.encode([line_of(e) for e in mixed_events])
    assert _summarize_turn_lines_text(mixed_blob, status="completed") == (0, 3, 1)

    only_blob = replay_lines.encode([line_of(e) for e in bubble_only_events])
    assert _summarize_turn_lines_text(only_blob, status="completed") == (0, 0, 0)

    # Path 2: legacy replay_facts fallback summary
    assert _summarize_replay_facts({"legacy": {"verbatim": mixed_events}}, status="completed") == (0, 3, 1)
    assert _summarize_replay_facts({"legacy": {"verbatim": bubble_only_events}}, status="completed") == (0, 0, 0)


@pytest.mark.asyncio
async def test_rich_share_replay_shows_bot_bubbles_and_strips_outbound_send_message_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allow_files=True full replay preserves untargeted conversation bubbles (args.text +
    CONVERSATION_MESSAGE artifact) and strips outbound destinations from both args.target
    and real format_send_result / send_artifact success & failure receipts."""
    import copy

    from src.server.contracts.conversation_messages import CONVERSATION_MESSAGE, MESSAGE_TOOL
    from src.server.contracts.message_refs import OwnChat
    from src.server.services.bots import own_chat as own_chat_svc
    from src.server.services.share_redaction import ShareRedaction
    from src.tools.messaging.conversation import post_here
    from src.tools.messaging.tools import format_send_result, send_artifact

    monkeypatch.setattr(
        own_chat_svc,
        "post",
        create_autospec(own_chat_svc.post, return_value=(None, None)),
    )
    bubble_content, bubble_artifact = await post_here(
        OwnChat("thread-1", "bot-chat-1"), "完整分享可见的 Bot 气泡回复", key="call-bubble-1"
    )

    success_receipt = {
        "status": "sent",
        "code": None,
        "address": "feishu:oc_internal_group_888",
        "current": False,
        "duplicate": False,
        "message": "Delivered to feishu:oc_internal_group_888.",
        "files": [{"path": "results/q3.pdf", "status": "sent", "reason": None}],
    }
    failure_receipt = {
        "status": "failed",
        "code": "unavailable",
        "address": "discord:9988776655",
        "current": False,
        "duplicate": False,
        "message": "Gateway startup recovery is still in progress.",
        "files": [],
    }
    multiline_failure_receipt = {
        "status": "failed",
        "code": "unavailable",
        "address": "feishu:\noc_demo_group",
        "current": False,
        "duplicate": False,
        "message": "Gateway startup recovery is still in progress.",
        "files": [],
    }
    resolved_receipt = {
        "status": "sent",
        "code": None,
        "address": "feishu:oc_resolved_chat_777",
        "current": True,
        "duplicate": False,
        "message": "Delivered to feishu:oc_resolved_chat_777.",
        "files": [],
    }
    orphan_receipt = {
        "status": "sent",
        "code": None,
        "address": "slack:C01ORPHAN99",
        "current": False,
        "duplicate": False,
        "message": "Delivered to slack:C01ORPHAN99.",
        "files": [],
    }

    events = [
        {
            "event": "tool_calls",
            "data": {
                "id": "msg-bot-1",
                "agent": "main",
                "tool_calls": [
                    {
                        "id": "call-bubble-1",
                        "name": MESSAGE_TOOL,
                        "args": {"text": "完整分享可见的 Bot 气泡回复"},
                        "type": "tool_call",
                    },
                    {
                        "id": "call-outbound-ok",
                        "name": MESSAGE_TOOL,
                        "args": {
                            "text": "推送到外部群的摘要",
                            "target": "feishu:oc_internal_group_888",
                            "files": ["results/q3.pdf"],
                        },
                        "type": "tool_call",
                    },
                    {
                        "id": "call-outbound-fail",
                        "name": MESSAGE_TOOL,
                        "args": {
                            "text": "启动恢复期发送失败",
                            "target": "discord:9988776655",
                        },
                        "type": "tool_call",
                    },
                    {
                        "id": "call-outbound-multiline-fail",
                        "name": MESSAGE_TOOL,
                        "args": {
                            "text": "换行目标失败回执",
                            "target": "feishu:\noc_demo_group",
                        },
                        "type": "tool_call",
                    },
                    {
                        "id": "call-outbound-bare",
                        "name": MESSAGE_TOOL,
                        "args": {
                            "text": "仅写平台名由网关解析",
                            "target": "feishu",
                        },
                        "type": "tool_call",
                    },
                    {
                        "id": "call-outbound-fallback",
                        "name": MESSAGE_TOOL,
                        "args": {
                            "text": "残缺 artifact 回退整段替换",
                            "target": "feishu:\noc_fallback_group",
                        },
                        "type": "tool_call",
                    },
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "agent": "main",
                "tool_call_id": "call-bubble-1",
                "content": bubble_content,
                "artifact": bubble_artifact,
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "agent": "main",
                "tool_call_id": "call-outbound-ok",
                "content": format_send_result(success_receipt),
                "artifact": send_artifact(success_receipt),
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "agent": "main",
                "tool_call_id": "call-outbound-fail",
                "content": format_send_result(failure_receipt),
                "artifact": send_artifact(failure_receipt),
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "agent": "main",
                "tool_call_id": "call-outbound-multiline-fail",
                "content": format_send_result(multiline_failure_receipt),
                "artifact": send_artifact(multiline_failure_receipt),
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "agent": "main",
                "tool_call_id": "call-outbound-bare",
                "content": format_send_result(resolved_receipt),
                "artifact": send_artifact(resolved_receipt),
            },
        },
        # Incomplete artifact (missing status) falls back to whole-string address replacement
        {
            "event": "tool_call_result",
            "data": {
                "agent": "main",
                "tool_call_id": "call-outbound-fallback",
                "content": "status: failed\nto: feishu:\noc_fallback_group\nerror",
                "artifact": {
                    "type": "message_delivery",
                    "address": "feishu:\noc_fallback_group",
                    "platform": "feishu",
                },
            },
        },
        # Orphan message_delivery result (no matching tool_calls frame)
        {
            "event": "tool_call_result",
            "data": {
                "agent": "main",
                "tool_call_id": "call-orphan",
                "content": format_send_result(orphan_receipt),
                "artifact": send_artifact(orphan_receipt),
            },
        },
    ]
    snapshot = copy.deepcopy(events)

    redaction = ShareRedaction(events)
    shown = []
    for item in events:
        redacted = redaction.event(item["event"], item["data"])
        if redacted is not None:
            shown.append({"event": item["event"], "data": redacted})

    # Original stored events must remain unmutated
    assert events == snapshot

    dumped = json.dumps(shown, ensure_ascii=False)
    for secret_dest in (
        "oc_internal_group_888",
        "9988776655",
        "oc_demo_group",
        "oc_resolved_chat_777",
        "oc_fallback_group",
        "C01ORPHAN99",
    ):
        assert secret_dest not in dumped, f"Leaked destination {secret_dest!r} in {dumped}"

    calls_by_id = {
        c["id"]: c
        for ev in shown
        if ev["event"] == "tool_calls"
        for c in ev["data"]["tool_calls"]
    }
    assert calls_by_id["call-bubble-1"]["args"] == {"text": "完整分享可见的 Bot 气泡回复"}
    assert calls_by_id["call-outbound-ok"]["args"] == {
        "text": "推送到外部群的摘要",
        "files": ["results/q3.pdf"],
    }
    for cid in (
        "call-outbound-ok",
        "call-outbound-fail",
        "call-outbound-multiline-fail",
        "call-outbound-bare",
        "call-outbound-fallback",
    ):
        assert "target" not in calls_by_id[cid]["args"]

    results_by_id = {
        ev["data"]["tool_call_id"]: ev["data"]
        for ev in shown
        if ev["event"] == "tool_call_result"
    }
    # In-conversation bot bubble remains intact
    assert results_by_id["call-bubble-1"]["artifact"] == {"type": CONVERSATION_MESSAGE}
    assert results_by_id["call-bubble-1"]["content"] == "status: sent\nto: this conversation"

    # Real outbound success receipt re-rendered via format_send_result without to:/address/platform
    ok_res = results_by_id["call-outbound-ok"]
    assert "to:" not in ok_res["content"]
    assert "status: sent" in ok_res["content"]
    assert "Delivered to [redacted-target]." in ok_res["content"]
    assert "- results/q3.pdf: sent" in ok_res["content"]
    assert ok_res["artifact"]["type"] == "message_delivery"
    assert ok_res["artifact"]["status"] == "sent"
    assert ok_res["artifact"]["message"] == "Delivered to [redacted-target]."
    assert "address" not in ok_res["artifact"]
    assert "platform" not in ok_res["artifact"]

    # Real outbound failure receipts (including multi-line target) drop to:/address/platform
    for cid in ("call-outbound-fail", "call-outbound-multiline-fail"):
        fail_res = results_by_id[cid]
        assert "to:" not in fail_res["content"]
        assert "status: failed" in fail_res["content"]
        assert "code: unavailable" in fail_res["content"]
        assert "Gateway startup recovery is still in progress." in fail_res["content"]
        assert fail_res["artifact"]["status"] == "failed"
        assert fail_res["artifact"]["code"] == "unavailable"
        assert fail_res["artifact"]["message"] == "Gateway startup recovery is still in progress."
        assert "address" not in fail_res["artifact"]
        assert "platform" not in fail_res["artifact"]

    # Bare-target resolved receipt & orphan receipt also drop address/platform/destination
    for cid in ("call-outbound-bare", "call-orphan"):
        res = results_by_id[cid]
        assert "to:" not in res["content"]
        assert "address" not in res["artifact"]
        assert "platform" not in res["artifact"]
        assert res["artifact"]["message"] == "Delivered to [redacted-target]."

    # Incomplete-artifact fallback scrubs multi-line address across whole content string
    fb_res = results_by_id["call-outbound-fallback"]
    assert "oc_fallback_group" not in fb_res["content"]
    assert "[redacted-target]" in fb_res["content"]
    assert "address" not in fb_res["artifact"]
    assert "platform" not in fb_res["artifact"]


def test_rich_share_send_message_result_without_receipt_shows_no_body() -> None:
    from src.dalton.share_redaction import redact_outbound_send_message_result

    data = {"tool_call_id": "c1", "content": "status: sent\nto: feishu:oc_secret_group"}
    redact_outbound_send_message_result(data, "send_message")
    assert data["content"] == ""
