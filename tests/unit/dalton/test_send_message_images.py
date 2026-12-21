"""Unit tests for ``src.dalton.send_message_images`` and ``collect_sandbox_paths`` hook."""

from __future__ import annotations

import copy
from unittest.mock import create_autospec, patch

from langchain_core.messages import AIMessage, ToolMessage

import src.dalton.send_message_images as smi
from harness.agent.middleware.image_capture import collect_sandbox_paths
from src.server.contracts.conversation_messages import CONVERSATION_MESSAGE, MESSAGE_TOOL


def _send_call(call_id: str, text: str, target: str | None = None) -> dict:
    args: dict = {"text": text}
    if target is not None:
        args["target"] = target
    return {"id": call_id, "name": MESSAGE_TOOL, "args": args}


def test_collects_untargeted_main_lane_send_message_images_without_mutating() -> None:
    msg = AIMessage(
        id="ai-1",
        content="",
        tool_calls=[
            _send_call("tc-1", "见图 ![走势](charts/trend.png)"),
            _send_call("tc-2", "空白 target ![汇总](/tmp/summary.png)", target="   "),
        ],
    )
    before = copy.deepcopy(msg.tool_calls)

    assert collect_sandbox_paths([msg]) == {"charts/trend.png", "/tmp/summary.png"}
    assert msg.tool_calls == before


def test_skips_targeted_and_rejected_send_message_calls() -> None:
    msg = AIMessage(
        id="ai-2",
        content="",
        tool_calls=[
            _send_call("tc-ok", "发布 ![ok](charts/ok.png)"),
            _send_call("tc-refused", "被拒 ![no](charts/refused.png)"),
            _send_call("tc-ext", "外发 ![ext](charts/ext.png)", target="channel:chat-1"),
            {"id": "tc-other", "name": "Write", "args": {"text": "![w](charts/w.png)"}},
        ],
    )
    ok_res = ToolMessage(
        content="status: sent",
        tool_call_id="tc-ok",
        artifact={"type": CONVERSATION_MESSAGE},
    )
    refused_res = ToolMessage(
        content="status: failed",
        tool_call_id="tc-refused",
        artifact=None,
    )

    assert collect_sandbox_paths([msg, ok_res, refused_res]) == {"charts/ok.png"}


def test_skips_send_message_on_subagent_lane() -> None:
    msg = AIMessage(
        id="ai-sub",
        content="正文 ![keep](charts/keep.png)",
        tool_calls=[_send_call("tc-sub", "![drop](charts/drop.png)")],
    )
    fake_get_config = create_autospec(
        smi.get_config,
        return_value={"configurable": {"checkpoint_ns": "task:worker-1|step"}},
    )

    with patch.object(smi, "get_config", fake_get_config):
        assert collect_sandbox_paths([msg]) == {"charts/keep.png"}


def test_plain_ai_message_content_collection_unchanged() -> None:
    str_msg = AIMessage(id="ai-s", content="![a](charts/a.png)")
    block_msg = AIMessage(
        id="ai-b",
        content=[
            {"type": "text", "text": "![b](charts/b.png)"},
            {"type": "thinking", "thinking": "![ignore](charts/ignore.png)"},
            "![c](work/c.webp)",
        ],
    )

    assert collect_sandbox_paths([str_msg, block_msg]) == {
        "charts/a.png",
        "charts/b.png",
        "work/c.webp",
    }
