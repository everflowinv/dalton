"""Fixtures the upstream test directories share for members' own computers."""

from __future__ import annotations

from unittest.mock import create_autospec, patch

import pytest


@pytest.fixture(autouse=True)
def workspaces_are_on_provided_computers():
    """A share's file access reads its workspace's computer, a row pool-less tests cannot read."""
    from src.dalton import sharing

    with patch.object(
        sharing,
        "get_workspace_computer_kind",
        create_autospec(sharing.get_workspace_computer_kind, return_value="docker"),
    ):
        yield
