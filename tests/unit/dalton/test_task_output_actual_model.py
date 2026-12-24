"""TaskOutput receipts surface confirmed executed subagent model on live and ledger paths."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

from harness.agent.middleware.background_subagent.registry import (
    BackgroundTask,
    BackgroundTaskRegistry,
)
from harness.agent.middleware.background_subagent.tools import (
    _settled_text,
    create_task_output_tool,
)
from src.server.services.subagent_run_coordinator import SubagentRunCoordinator


@pytest.mark.asyncio
async def test_live_settled_text_surfaces_confirmed_actual_model_only() -> None:
    """Live TaskOutput uses actual_model / actual_model_key and never falls back to runs_on."""
    registry = BackgroundTaskRegistry()

    demoted_task = BackgroundTask(
        task_id="dem1",
        tool_call_id="tc-dem-1",
        description="Research pinned to Muse, served by main model",
        prompt="compare",
        subagent_type="research",
        terminal_status="completed",
        result={"success": True, "result": "finding"},
        runs_on=SimpleNamespace(name="muse-spark-1.3-oauth"),
        actual_model_key="gemini-4-neon-high-oauth",
        actual_model={
            "id": "gemini-4-neon-high-oauth",
            "provider": "antigravity-oauth",
            "display_name": "Gemini Neon (High)",
        },
    )
    receipt = await _settled_text(registry, demoted_task)
    assert receipt.startswith("**Task-dem1** (research) [model: Gemini Neon (High)] completed:")
    assert "Muse" not in receipt

    key_only_task = BackgroundTask(
        task_id="dem2",
        tool_call_id="tc-dem-2",
        description="Research key-only",
        prompt="compare",
        subagent_type="research",
        terminal_status="completed",
        result={"success": True, "result": "finding"},
        actual_model_key="gpt-6.2-sol-oauth",
    )
    key_receipt = await _settled_text(registry, key_only_task)
    assert key_receipt.startswith("**Task-dem2** (research) [model: gpt-6.2-sol-oauth] completed:")

    unconfirmed_task = BackgroundTask(
        task_id="dem3",
        tool_call_id="tc-dem-3",
        description="No confirmed model",
        prompt="compare",
        subagent_type="research",
        terminal_status="completed",
        result={"success": True, "result": "finding"},
        runs_on=SimpleNamespace(name="muse-spark-1.3-oauth"),
    )
    unconfirmed_receipt = await _settled_text(registry, unconfirmed_task)
    assert unconfirmed_receipt.startswith("**Task-dem3** (research) completed:")
    assert "[model:" not in unconfirmed_receipt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_status", "replay_facts", "expected_prefix"),
    [
        (
            "completed",
            {
                "model": {"id": "muse-spark-1.3-oauth", "display_name": "Muse Spark 1.3"},
                "final_model_key": "gemini-4-neon-high-oauth",
                "final_model": {
                    "id": "gemini-4-neon-high-oauth",
                    "display_name": "Gemini Neon (High)",
                },
            },
            "**Task-arch1** [model: Gemini Neon (High)] completed (result recovered from the durable archive):",
        ),
        (
            "completed",
            {
                "model": {"id": "muse-spark-1.3-oauth"},
                "final_model_key": "gpt-6.2-sol-oauth",
            },
            "**Task-arch1** [model: gpt-6.2-sol-oauth] completed (result recovered from the durable archive):",
        ),
        (
            "completed",
            {
                # Admission model only — never confirmed as executed.
                "model": {"id": "muse-spark-1.3-oauth", "display_name": "Muse Spark 1.3"},
                "actual_model_key": "muse-spark-1.3-oauth",
            },
            "**Task-arch1** completed (result recovered from the durable archive):",
        ),
        (
            "error",
            {
                "model": {"id": "muse-spark-1.3-oauth"},
                "final_model_key": "gemini-4-neon-high-oauth",
                "final_model": {
                    "id": "gemini-4-neon-high-oauth",
                    "display_name": "Gemini Neon (High)",
                },
            },
            "**Task-arch1** [model: Gemini Neon (High)] completed (result recovered from the durable archive):",
        ),
    ],
)
async def test_task_output_tool_ledger_archived_reply_uses_confirmed_final_model(
    run_status: str,
    replay_facts: dict,
    expected_prefix: str,
) -> None:
    """End-to-end TaskOutput via run_ledger uses replay_facts.final_model(_key) only."""
    run_row = {
        "task_run_id": "run-1",
        "task_id": "arch1",
        "status": run_status,
        "subagent_type": "research",
        "replay_facts": replay_facts,
    }
    ledger = create_autospec(SubagentRunCoordinator, instance=True)
    ledger.get_latest_run.return_value = run_row

    registry = create_autospec(BackgroundTaskRegistry, instance=True)
    registry.run_ledger = ledger
    registry.thread_id = "t-1"
    registry.get_by_task_id.return_value = None
    registry.resolve_result_text.return_value = "archived finding"
    registry.resolve_archived_result_text.return_value = "archived finding"

    tool = create_task_output_tool(SimpleNamespace(registry=registry))
    reply, pending = await tool.coroutine(task_id="arch1")

    assert pending is None
    assert reply.startswith(expected_prefix)
    assert "archived finding" in reply
    assert "Muse" not in reply
