"""The ``dalton_web_push`` job a wakeup adds beside the APNs one."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.dalton.web_push import DALTON_WEB_PUSH_HOOK


def wakeup_web_push_jobs(job: Any, row: Mapping[str, Any]) -> list[Any]:
    """The web push for one wakeup notice, carrying what upstream's ``push`` job carries."""
    if not (row.get("push_run_id") and row.get("push_body")):
        return []
    workspace_id = row.get("push_workspace_id")
    return [
        type(job)(
            hook_type=DALTON_WEB_PUSH_HOOK,
            idempotency_key=f"{DALTON_WEB_PUSH_HOOK}:{job.idempotency_key}",
            ordering_key=f"{DALTON_WEB_PUSH_HOOK}:{row['conversation_thread_id']}",
            payload={
                **{k: v for k, v in job.payload.items() if k != "fire_snapshot"},
                "workspace_id": str(workspace_id) if workspace_id else None,
                "run_id": str(row["push_run_id"]),
                "wake_body": row["push_body"],
                "status": "wakeup",
            },
        )
    ]
