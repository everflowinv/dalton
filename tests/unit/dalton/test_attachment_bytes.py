"""Tests for stripping inline attachment bytes from stored slices and digest v3."""

from __future__ import annotations

import copy
from dataclasses import replace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from harness.agent.transcript.identity import DIGEST_VERSION, Window, _call_ordered, _chain, extend
from harness.agent.transcript.render import render_segment, split_runs, visible_text
from src.dalton.attachment_bytes import strip_attachment_bytes
from src.llms.content_normalizer import normalize_text_content
from src.server.services.history import slices
from src.server.services.history.slices import SpanDelta


def _make_multimodal_tool_message() -> ToolMessage:
    return ToolMessage(
        id="t-img-1",
        tool_call_id="c-img-1",
        name="Read",
        status="success",
        additional_kwargs={"read_thumbnail": "data:image/jpeg;base64,THUMBNAIL"},
        content=[
            {"type": "text", "text": "Page 1 extracted"},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,AAAA1111", "detail": "high"},
            },
            {
                "type": "image_url",
                "image_url": {"url": "https://example.com/chart.png", "detail": "low"},
            },
            {
                "type": "image",
                "base64": "BBBB2222",
                "mime_type": "image/webp",
                "extras": {"width": 800},
            },
            {
                "type": "file",
                "base64": "CCCC3333",
                "mime_type": "application/pdf",
                "filename": "report.pdf",
                "pages": 12,
            },
            {
                "type": "document",
                "source": {
                    "type": "base64",
                    "media_type": "application/pdf",
                    "data": "DDDD4444",
                },
                "title": "deck.pdf",
                "page": 3,
            },
            {
                "type": "image",
                "source": {
                    "type": "url",
                    "url": "https://example.com/ref.png",
                },
            },
        ],
    )


def _make_parallel_with_attachment(turn_num: int) -> list:
    ids = [f"c-{turn_num}-b", f"c-{turn_num}-a"]
    return [
        HumanMessage(f"Analyze {turn_num}", id=f"h-{turn_num}"),
        AIMessage(
            "",
            id=f"ai-{turn_num}",
            tool_calls=[{"name": "Read", "id": cid, "args": {}} for cid in ids],
        ),
        ToolMessage(
            id=f"t-{turn_num}-b",
            tool_call_id=ids[0],
            name="Read",
            content=[
                {"type": "text", "text": f"chart {turn_num}"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,IMGDATA"}},
            ],
        ),
        ToolMessage(
            id=f"t-{turn_num}-a",
            tool_call_id=ids[1],
            name="Read",
            content=[
                {
                    "type": "document",
                    "filename": "filing.pdf",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": "PDFDATA",
                    },
                }
            ],
        ),
        AIMessage(f"Done {turn_num}", id=f"ai-{turn_num}-end"),
    ]


def _swap_tool_answers(messages: list) -> list:
    out: list = []
    for run in split_runs(messages):
        out.extend([run[0], run[1], run[3], run[2], run[4]])
    return out


def test_strip_attachment_bytes_clears_three_shapes_and_preserves_metadata() -> None:
    msg = _make_multimodal_tool_message()
    snapshot = copy.deepcopy(msg.model_dump())

    stripped = strip_attachment_bytes(msg)

    assert stripped is not msg
    # Original message and nested structures remain untouched.
    assert msg.model_dump() == snapshot
    assert stripped.additional_kwargs == {"read_thumbnail": "data:image/jpeg;base64,THUMBNAIL"}

    blocks = stripped.content
    assert isinstance(blocks, list)
    assert all(b["type"] != "text" for b in blocks[1:])

    assert blocks[0] == {"type": "text", "text": "Page 1 extracted"}
    assert blocks[1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,", "detail": "high"},
    }
    assert blocks[2] == {
        "type": "image_url",
        "image_url": {"url": "https://example.com/chart.png", "detail": "low"},
    }
    assert blocks[3] == {
        "type": "image",
        "base64": "",
        "mime_type": "image/webp",
        "extras": {"width": 800},
    }
    assert blocks[4] == {
        "type": "file",
        "base64": "",
        "mime_type": "application/pdf",
        "filename": "report.pdf",
        "pages": 12,
    }
    assert blocks[5] == {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": "",
        },
        "title": "deck.pdf",
        "page": 3,
    }
    assert blocks[6] == {
        "type": "image",
        "source": {"type": "url", "url": "https://example.com/ref.png"},
    }

    # Idempotent: already stripped message returns the exact same object.
    assert strip_attachment_bytes(stripped) is stripped


def test_strip_attachment_bytes_returns_same_object_without_inline_data() -> None:
    plain = HumanMessage("hello", id="h-1")
    url_only = HumanMessage(
        id="h-2",
        content=[
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
            {"type": "image_url", "image_url": "https://example.com/search-hit.png"},
            {"type": "file", "filename": "empty.pdf", "base64": ""},
        ],
    )
    assert strip_attachment_bytes(plain) is plain
    assert strip_attachment_bytes(url_only) is url_only


def test_strip_attachment_bytes_keeps_projection_text_and_transcript_identical() -> None:
    original = _make_multimodal_tool_message()
    stripped = strip_attachment_bytes(original)

    assert normalize_text_content(stripped.content) == normalize_text_content(original.content)
    assert visible_text(stripped.content) == visible_text(original.content)

    orig_run = [HumanMessage("check", id="h-1"), original]
    stripped_run = [HumanMessage("check", id="h-1"), stripped]
    assert render_segment(1, stripped_run).lines == render_segment(1, orig_run).lines


def test_a_window_trims_over_slices_without_attachment_data() -> None:
    assert DIGEST_VERSION == 3

    turn1 = _make_parallel_with_attachment(1)
    turn2 = _make_parallel_with_attachment(2)
    full = [*turn1, *turn2]
    stripped_turn1 = [strip_attachment_bytes(m) for m in turn1]
    stripped_turn2 = [strip_attachment_bytes(m) for m in turn2]
    stripped_full = [*stripped_turn1, *stripped_turn2]

    # v3: full messages and stripped slices produce identical digest and pass extend_held.
    w3 = Window().extend(turn1)
    assert w3.version == 3
    assert w3.holds(stripped_turn1)
    assert w3.holds(_swap_tool_answers(stripped_turn1))
    assert w3.extend_held(turn2, stripped_full) == Window().extend(full)

    # A window trimmed under 2 hashed the data its slices no longer hold.
    old = replace(Window(version=2).extend(turn1), digest=_chain("", _call_ordered(turn1)))
    assert old.digest != w3.digest
    # Counted from the first message, its next trim rehashes it under 3.
    assert old.extend_held(turn2, stripped_full) == Window().extend(full)
    # As the window a snapshot fork starts from, it carries on over the fork's own slices.
    forked = old.extend_held(turn2, stripped_turn2, old)
    assert forked == old.extend(turn2)
    assert forked.version == 2

    # v1: still uses load order without stripping.
    w1_a = Window(version=1).extend(turn1)
    w1_b = Window(version=1).extend(_swap_tool_answers(turn1))
    assert w1_a.digest != w1_b.digest


def test_an_encoded_slice_holds_no_attachment_data() -> None:
    serde = JsonPlusSerializer()
    msg = _make_multimodal_tool_message()

    codec, data = slices.encode(serde, SpanDelta(messages=[HumanMessage("hi", id="h-1"), msg]))

    for payload in (b"AAAA1111", b"BBBB2222", b"CCCC3333", b"DDDD4444"):
        assert payload not in data
    held = slices.decode(serde, codec, data).messages[1]
    assert held.content == strip_attachment_bytes(msg).content
    assert held.additional_kwargs == msg.additional_kwargs
    # The read that cut the slice goes on with the message as it was.
    assert msg.content[1]["image_url"]["url"] == "data:image/png;base64,AAAA1111"


def test_a_live_save_on_an_older_window_verifies_against_the_checkpoint() -> None:
    """The transcript hashes every segment under the current digest, and the
    check of a live save goes on from the window's own."""
    turn1, turn2 = _make_parallel_with_attachment(1), _make_parallel_with_attachment(2)
    window = Window(version=2).extend(turn1)
    assert window.extend(turn2).digest == extend(window.digest, turn2)
