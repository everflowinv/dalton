"""Tests for user-facing Chinese quota / rate-limit formatting on subagent failures.

Verifies:
1. Raw provider errors from `.agy/subagents_failed.csv` stay intact in persisted
   ``subagent_runs.failure`` (``Outcome.as_failure()``, ``sanitize_subagent_failure``).
2. Both user-facing display hooks (history/status ``resolve_task_details`` and
   main-agent ``TaskOutput`` ``_compose_missing_reply``) surface Dalton's Chinese
   quota / rate-limit notice instead of raw English SDK errors.
3. Non-quota errors, torn-stream ``transport_lost`` payloads carrying transcript
   recovery paths, and already-formatted Chinese quota notices stay unchanged.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import create_autospec, patch

import pytest

from harness.agent.middleware.background_subagent.outcomes import (
    _TRANSPORT_LOST,
    Outcome,
)
from harness.agent.middleware.background_subagent.registry import BackgroundTaskRegistry
from harness.agent.middleware.background_subagent.tools import _compose_missing_reply
from src.dalton.llm.subagent_quota_message import (
    _TRANSPORT_LOST_ERROR_TYPE,
    classify_subagent_quota_refusal,
    format_subagent_failure_for_display,
)
from src.dalton.log_redaction import sanitize_subagent_failure
from src.server.database.runs import subagent_runs as sr_db
from src.server.services.history import task_status
from src.server.services.history.task_status import resolve_task_details

# Exact raw failure payloads from `.agy/subagents_failed.csv`
CSV_RAW_429_ERROR = (
    "Error code: 429 - {'type': 'error', 'error': {'type': 'rate_limit_error', "
    "'message': \"This request would exceed your account's rate limit. Please try again later.\"}, "
    "'request_id': 'req_011Ci4uJxo9CgWm7wXJXW6ax'}"
)
CSV_RAW_429_ERROR_TYPE = "AnthropicRateLimitError"

CSV_ALREADY_ZH_ERROR = (
    "claude-opus-5-5-oauth 的订阅额度已用完，预计 2026-12-16 21:00 HKT 恢复；"
    "可以换用其他模型派发，或等恢复后再派"
)
CSV_ALREADY_ZH_ERROR_TYPE = "_RemoteQuotaExhaustedError"


class AnthropicRateLimitError(Exception):
    """Test exception matching the Anthropic SDK rate-limit class name."""


def _make_registry_autospec() -> BackgroundTaskRegistry:
    registry = create_autospec(BackgroundTaskRegistry, instance=True)
    registry.resolve_archived_result_text.return_value = None
    return registry


class TestRawFailurePreservation:
    """Persisted failure payload must retain the original English error verbatim."""

    def test_outcome_and_db_sanitizer_preserve_raw_csv_error(self) -> None:
        exc = AnthropicRateLimitError(CSV_RAW_429_ERROR)
        failure = Outcome.from_exception(exc).as_failure()

        assert failure == {
            "error": CSV_RAW_429_ERROR,
            "error_type": CSV_RAW_429_ERROR_TYPE,
        }
        assert sanitize_subagent_failure(failure) == failure


class TestClassificationAndFormatting:
    """Classifier/formatter behavior on CSV samples, quota variants, and non-quota errors."""

    def test_csv_raw_429_maps_to_chinese_rate_limit_notice(self) -> None:
        shown = format_subagent_failure_for_display(
            CSV_RAW_429_ERROR,
            error_type=CSV_RAW_429_ERROR_TYPE,
        )
        assert shown is not None
        assert "请求频率限制" in shown
        assert "换用其他模型" in shown
        assert "稍后再" in shown
        assert "Error code: 429" not in shown
        assert "req_011Ci4uJxo9CgWm7wXJXW6ax" not in shown

    def test_csv_already_chinese_quota_message_is_preserved_verbatim(self) -> None:
        shown = format_subagent_failure_for_display(
            CSV_ALREADY_ZH_ERROR,
            error_type=CSV_ALREADY_ZH_ERROR_TYPE,
        )
        assert shown == CSV_ALREADY_ZH_ERROR

    def test_transport_lost_with_quota_text_and_transcript_path_is_preserved(
        self,
    ) -> None:
        assert _TRANSPORT_LOST_ERROR_TYPE == _TRANSPORT_LOST
        torn = Outcome.torn_stream(
            "Last written output: quota exhausted during report draft. "
            "Transcript saved at /workspace/.transcripts/task-k7Xm2p.md"
        ).as_failure()
        assert torn["error_type"] == _TRANSPORT_LOST
        assert (
            classify_subagent_quota_refusal(
                torn["error"], error_type=torn["error_type"]
            )
            is None
        )
        shown = format_subagent_failure_for_display(
            torn["error"], error_type=torn["error_type"]
        )
        assert shown == torn["error"]
        assert "/workspace/.transcripts/task-k7Xm2p.md" in shown

    @pytest.mark.parametrize(
        ("raw_error", "error_type", "expected_reason", "expected_zh"),
        [
            (
                "Error code: 429 - {'error': {'type': 'usage_limit_reached', 'plan_type': 'plus'}}",
                "RateLimitError",
                "plan_limit",
                "订阅额度已用完",
            ),
            (
                "Error code: 429 - {'error': {'code': 'insufficient_quota', 'message': 'You exceeded your current quota'}}",
                "RateLimitError",
                "out_of_credit",
                "账户余额已用完",
            ),
            (
                "Error code: 400 - {'error': {'message': 'Your credit balance is too low to access the API'}}",
                "BadRequestError",
                "out_of_credit",
                "账户余额已用完",
            ),
            (
                "Error code: 429 - {'error': {'message': 'You exceeded your current quota, per day limit reached'}}",
                "RateLimitError",
                "quota_exceeded",
                "配额已用完",
            ),
        ],
    )
    def test_provider_quota_and_rate_limit_variants(
        self,
        raw_error: str,
        error_type: str,
        expected_reason: str,
        expected_zh: str,
    ) -> None:
        refusal = classify_subagent_quota_refusal(raw_error, error_type=error_type)
        assert refusal is not None
        assert refusal.reason == expected_reason

        shown = format_subagent_failure_for_display(raw_error, error_type=error_type)
        assert shown is not None
        assert expected_zh in shown
        assert "换用其他模型" in shown

    @pytest.mark.parametrize(
        ("raw_error", "error_type"),
        [
            ("ValueError: missing required column 'revenue'", "ValueError"),
            ("AssertionError: expected 429 rows, got 402 on line 1113", "AssertionError"),
            (
                "Error code: 401 - {'error': {'type': 'authentication_error', 'message': 'invalid x-api-key'}}",
                "AuthenticationError",
            ),
            (
                "Error code: 500 - {'error': {'type': 'api_error', 'message': 'Internal server error'}}",
                "InternalServerError",
            ),
            ("Timed out after 600s", "SubagentTimeLimitError"),
            ("out of credits", "credit_stop"),
        ],
    )
    def test_non_quota_errors_remain_unchanged(
        self, raw_error: str, error_type: str
    ) -> None:
        assert classify_subagent_quota_refusal(raw_error, error_type=error_type) is None
        assert (
            format_subagent_failure_for_display(raw_error, error_type=error_type)
            == raw_error
        )


class TestDisplaySurfaces:
    """Verify the two user-facing display hooks format quota errors and keep raw failure intact."""

    @pytest.mark.asyncio
    async def test_task_status_returns_chinese_while_db_row_stays_raw(self) -> None:
        raw_db_row = {
            "status": "error",
            "error": CSV_RAW_429_ERROR,
            "error_type": CSV_RAW_429_ERROR_TYPE,
            "last_activity_at": datetime(2026, 12, 16, 6, 6, 34, tzinfo=timezone.utc),
            "latest_run_id": "run-1",
            "started_at": datetime(2026, 12, 16, 6, 5, 26, tzinfo=timezone.utc),
            "finalized_at": datetime(2026, 12, 16, 6, 6, 34, tzinfo=timezone.utc),
            "model": {"id": "claude-opus-5-5-oauth", "provider": "anthropic"},
            "final_model_key": None,
            "final_model": None,
        }
        non_quota_row = {
            **raw_db_row,
            "latest_run_id": "run-2",
            "error": "ValueError: missing ticker column",
            "error_type": "ValueError",
        }

        get_details_mock = create_autospec(sr_db.get_latest_run_details)
        get_details_mock.return_value = {"t1": raw_db_row, "t2": non_quota_row}
        load_mc_mock = create_autospec(task_status._load_replay_model_config)
        load_mc_mock.return_value = {}

        with (
            patch.object(sr_db, "get_latest_run_details", get_details_mock),
            patch.object(task_status, "_load_replay_model_config", load_mc_mock),
        ):
            details = await resolve_task_details("thread-1", ["t1", "t2"])

        assert details["t1"]["status"] == "error"
        assert "请求频率限制" in details["t1"]["error"]
        assert "换用其他模型" in details["t1"]["error"]
        assert "Error code: 429" not in details["t1"]["error"]
        assert details["t1"]["error_type"] == CSV_RAW_429_ERROR_TYPE

        # Persisted DB row value was not mutated
        assert raw_db_row["error"] == CSV_RAW_429_ERROR

        # Non-quota error display is unchanged
        assert details["t2"]["error"] == "ValueError: missing ticker column"
        assert details["t2"]["error_type"] == "ValueError"

    @pytest.mark.asyncio
    async def test_task_output_compose_missing_reply_formats_quota_error(self) -> None:
        registry = _make_registry_autospec()
        run_row = {
            "task_run_id": "run-429",
            "status": "error",
            "failure": {
                "error": CSV_RAW_429_ERROR,
                "error_type": CSV_RAW_429_ERROR_TYPE,
            },
        }
        reply = await _compose_missing_reply(registry, "k7Xm2p", run_row)
        assert "请求频率限制" in reply
        assert "换用其他模型" in reply
        assert "Error code: 429" not in reply
        assert "req_011Ci4uJxo9CgWm7wXJXW6ax" not in reply
        # Ledger failure dict stays untouched
        assert run_row["failure"]["error"] == CSV_RAW_429_ERROR

        non_quota_row = {
            "task_run_id": "run-val",
            "status": "error",
            "failure": {
                "error": "FileNotFoundError: report.csv",
                "error_type": "FileNotFoundError",
            },
        }
        non_quota_reply = await _compose_missing_reply(
            registry, "k7Xm2p", non_quota_row
        )
        assert "FileNotFoundError: report.csv" in non_quota_reply
