"""Shared test helper for unit tests whose files are neither shared documents nor dashboards."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest


def stub_no_shared_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the Dalton sharing lookups with "no row" so pool-less tests need no database."""
    from src.dalton.monitors import db as monitor_db
    from src.dalton.monitors import shared_documents

    for module, name, empty in (
        (shared_documents, "get_shared_document_by_artifact_id", None),
        (shared_documents, "is_artifact_managed_by_shared_document_in_cur", False),
        (shared_documents, "resolve_monitor_redirect_for_share_code", None),
        (shared_documents, "resolve_commentable_shared_document", None),
        (monitor_db, "get_monitor_by_artifact_id", None),
    ):
        monkeypatch.setattr(
            module, name, create_autospec(getattr(module, name), return_value=empty)
        )
