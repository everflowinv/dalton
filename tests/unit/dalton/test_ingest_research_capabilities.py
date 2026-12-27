"""Tests for capability-gated routing on `ingest_research`."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.capabilities import CAPABILITY_SPECS, CapabilityId
from src.dalton.tools import ingest_tools

pytestmark = pytest.mark.asyncio


def _run_config() -> dict[str, Any]:
    return {
        "configurable": {
            "user_id": "u-internal-1",
            "workspace_id": "ws-1",
            "thread_id": "th-1",
            "run_id": "r-1",
        },
        "metadata": {},
        "tags": [],
        "callbacks": None,
    }


def _set_caps(
    monkeypatch: pytest.MonkeyPatch, *, sales_notes: bool, company_wiki: bool
) -> None:
    monkeypatch.setenv(
        CAPABILITY_SPECS[CapabilityId.SALES_NOTES].env_var,
        "true" if sales_notes else "false",
    )
    monkeypatch.setenv(
        CAPABILITY_SPECS[CapabilityId.COMPANY_WIKI].env_var,
        "true" if company_wiki else "false",
    )


@pytest.fixture(autouse=True)
def _internal_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ingest_tools,
        "get_user_tier",
        create_autospec(ingest_tools.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        ingest_tools,
        "get_workspace_auto_ingest",
        create_autospec(ingest_tools.get_workspace_auto_ingest, return_value=False),
    )
    monkeypatch.setattr(
        ingest_tools,
        "verify_workspace_access",
        create_autospec(ingest_tools.verify_workspace_access, return_value=None),
    )


def _spies(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    load = create_autospec(ingest_tools._load_ingest_payload)
    rate = create_autospec(ingest_tools._check_ingest_rate_limit)
    monkeypatch.setattr(ingest_tools, "_load_ingest_payload", load)
    monkeypatch.setattr(ingest_tools, "_check_ingest_rate_limit", rate)
    return load, rate


@pytest.mark.parametrize(
    ("sales_notes", "company_wiki", "enabled", "other"),
    [
        (False, True, "expert_or_company", "sell_side"),
        (True, False, "sell_side", "expert_or_company"),
    ],
)
async def test_one_library_enabled_refuses_explicit_disabled_destination_before_reading_or_counting(
    monkeypatch: pytest.MonkeyPatch,
    sales_notes: bool,
    company_wiki: bool,
    enabled: str,
    other: str,
) -> None:
    _set_caps(monkeypatch, sales_notes=sales_notes, company_wiki=company_wiki)
    load, rate = _spies(monkeypatch)
    research = ingest_tools.build_ingest_research_tool()

    out = json.loads(
        await research.ainvoke(
            {"speaker": other, "content": "x", "confirm": True},
            config=_run_config(),
        )
    )

    assert out["ok"] is False
    assert out["status"] == "destination_disabled"
    assert enabled in out["error"]
    assert other not in out["error"]
    load.assert_not_called()
    rate.assert_not_called()


@pytest.mark.parametrize(
    ("sales_notes", "company_wiki"),
    [(False, True), (True, False), (True, True)],
)
async def test_missing_speaker_still_asks_clarification_question(
    monkeypatch: pytest.MonkeyPatch,
    sales_notes: bool,
    company_wiki: bool,
) -> None:
    _set_caps(monkeypatch, sales_notes=sales_notes, company_wiki=company_wiki)
    load, rate = _spies(monkeypatch)
    research = ingest_tools.build_ingest_research_tool()

    out = json.loads(await research.ainvoke({"content": "x"}, config=_run_config()))

    assert out["ok"] is False
    assert out["status"] == "speaker_unknown"
    assert out.get("question")
    assert "sell_side" in out["question"] and "expert_or_company" in out["question"]
    load.assert_not_called()
    rate.assert_not_called()
