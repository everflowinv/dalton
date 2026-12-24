"""Format confirmed executed subagent model tags for TaskOutput receipts."""

from __future__ import annotations

from typing import Any


def _tag_from_model_and_key(final_model: Any, final_model_key: Any) -> str:
    if isinstance(final_model, dict):
        name = str(final_model.get("display_name") or final_model.get("id") or "").strip()
        if name:
            return f" [model: {name}]"
    if isinstance(final_model_key, str) and final_model_key.strip():
        return f" [model: {final_model_key.strip()}]"
    return ""


def format_task_actual_model_tag(task: Any) -> str:
    """Return ``" [model: ...]"`` from a live task's confirmed executed model, else ``""``."""
    return _tag_from_model_and_key(
        getattr(task, "actual_model", None),
        getattr(task, "actual_model_key", None),
    )


def format_run_actual_model_tag(run: Any) -> str:
    """Return ``" [model: ...]"`` from a ledger run row's confirmed ``replay_facts.final_model(_key)``, else ``""``."""
    facts = run.get("replay_facts") if isinstance(run, dict) else None
    if not isinstance(facts, dict):
        return ""
    return _tag_from_model_and_key(
        facts.get("final_model"),
        facts.get("final_model_key"),
    )
