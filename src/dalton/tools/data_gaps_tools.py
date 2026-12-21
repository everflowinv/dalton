"""`report_data_gaps`: record missing data gaps for a running automation execution.

Server identity comes from the turn config. Only a running execution whose
current run id matches the caller can be appended to; settled executions stay
immutable.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from src.dalton.automations.report_continuation import (
    extract_automation_turn_identity,
)
from src.dalton.database.automation_execution_lock import (
    is_automation_execution_account_allowed,
)
from src.dalton.database.execution_data_gaps import (
    append_automation_execution_data_gaps,
)

logger = logging.getLogger(__name__)


def create_data_gaps_tools() -> list[BaseTool]:
    """Build `[report_data_gaps]` for internal and admin members."""

    @tool("report_data_gaps")
    async def report_data_gaps(
        gaps: list[dict[str, Any]],
        *,
        config: RunnableConfig,
    ) -> str:
        """Record missing data gaps for this server-started automation run.
        某个数据源或其中部分条目没取到时，用本工具记下来，任务照常继续。

        Args:
            gaps: List of `{item, reason, source?}` missing-data entries to append to this execution.

        Returns:
            JSON with `ok`, `execution_id`, `count`, `added`, `truncated`, and recorded `data_gaps`.
        """
        identity = extract_automation_turn_identity(config)
        if identity is None:
            return _refuse(
                "not_automation_run",
                "This turn is not a server-started automation run.",
            )
        if not await is_automation_execution_account_allowed(identity["user_id"]):
            return _refuse(
                "not_allowed",
                "This account cannot report data gaps.",
            )
        try:
            result = await append_automation_execution_data_gaps(
                user_id=identity["user_id"],
                workspace_id=identity["workspace_id"],
                thread_id=identity["thread_id"],
                run_id=identity["run_id"],
                automation_id=identity["turn_origin_automation_id"],
                execution_id=identity["automation_execution_id"],
                gaps=gaps,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("report_data_gaps failed: %s", type(exc).__name__)
            return _refuse(
                "gaps_unavailable",
                "The data gaps could not be recorded.",
            )
        return _dump(result)

    return [report_data_gaps]


def _refuse(code: str, error: str) -> str:
    return json.dumps(
        {
            "ok": False,
            "action": "gaps",
            "code": code,
            "error": error,
        },
        ensure_ascii=False,
    )


def _dump(result: Any) -> str:
    if not isinstance(result, Mapping):
        return _refuse("gaps_unavailable", "The data gaps result could not be read.")
    try:
        return json.dumps(dict(result), ensure_ascii=False)
    except (TypeError, ValueError):
        logger.warning("report_data_gaps result was not JSON")
        return _refuse("gaps_unavailable", "The data gaps result could not be read.")


__all__ = ["create_data_gaps_tools"]
