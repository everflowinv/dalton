"""Unit tests for ``general_purpose_tool_attacher``."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from langchain_core.tools import BaseTool

from harness.agent.backends.sandbox import SandboxBackend
from src.dalton.tools import publish_tools
from src.dalton.tools.workflow_subagent_tools import general_purpose_tool_attacher


def _NamedTool(name: str) -> Any:
    tool = create_autospec(BaseTool, instance=True)
    tool.name = name
    return tool


def _sandbox_backend() -> Any:
    return create_autospec(SandboxBackend, instance=True)


def test_analyst_attaches_both_tools_without_duplicates() -> None:
    attacher = general_purpose_tool_attacher("analyst", _sandbox_backend(), [])
    assert attacher is not None

    gp_spec: dict[str, Any] = {"name": "general-purpose", "tools": [_NamedTool("Read")]}
    other_spec: dict[str, Any] = {"name": "research", "tools": [_NamedTool("Read")]}

    attacher(gp_spec)
    attacher(other_spec)

    assert [getattr(t, "name", None) for t in gp_spec["tools"]] == [
        "Read",
        "check_language",
        "check_model_numbers",
    ]
    assert [getattr(t, "name", None) for t in other_spec["tools"]] == ["Read"]

    # Calling a second time must not append duplicate tools.
    attacher(gp_spec)
    assert [getattr(t, "name", None) for t in gp_spec["tools"]] == [
        "Read",
        "check_language",
        "check_model_numbers",
    ]


def test_analyst_attacher_initializes_missing_tools_list_and_skips_preexisting() -> None:
    attacher = general_purpose_tool_attacher("analyst", _sandbox_backend(), [])
    assert attacher is not None

    no_tools_spec: dict[str, Any] = {"name": "general-purpose"}
    attacher(no_tools_spec)
    assert [getattr(t, "name", None) for t in no_tools_spec["tools"]] == [
        "check_language",
        "check_model_numbers",
    ]

    existing = _NamedTool("check_language")
    partial_spec: dict[str, Any] = {"name": "general-purpose", "tools": [existing]}
    attacher(partial_spec)
    assert partial_spec["tools"][0] is existing
    assert [getattr(t, "name", None) for t in partial_spec["tools"]] == [
        "check_language",
        "check_model_numbers",
    ]


@pytest.mark.parametrize("role", ["chief_of_staff", "research", ""])
def test_non_analyst_role_returns_none(role: str) -> None:
    assert general_purpose_tool_attacher(role, _sandbox_backend(), []) is None


def test_tool_creation_error_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failing_factory = create_autospec(
        publish_tools.create_publish_tools,
        side_effect=RuntimeError("boom"),
    )
    monkeypatch.setattr(publish_tools, "create_publish_tools", failing_factory)

    result = general_purpose_tool_attacher("analyst", _sandbox_backend(), [])

    assert result is None
    failing_factory.assert_called_once()


def test_first_pass_binds_the_given_subagents() -> None:
    gp_spec: dict[str, Any] = {"name": "general-purpose", "tools": []}
    attacher = general_purpose_tool_attacher("analyst", _sandbox_backend(), [gp_spec])
    assert attacher is not None
    assert [getattr(t, "name", None) for t in gp_spec["tools"]] == [
        "check_language",
        "check_model_numbers",
    ]
