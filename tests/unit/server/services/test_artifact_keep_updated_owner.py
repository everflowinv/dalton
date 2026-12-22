"""sync3 B11 r4 review fixes: the per-turn keep-updated cut runs as the
workspace's owner, and one link's failure never stops the others.

DALTON-HOOK(colleague-dispatch)
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

from src.server.database.artifacts import Artifact
from src.server.services.artifacts import following

_NOW = datetime(2026, 11, 3, tzinfo=timezone.utc)
_OWNER = "u-owner-richard"
_SENDER = "u-colleague-chao"


def _artifact(artifact_id: str) -> Artifact:
    return Artifact(
        artifact_id=artifact_id,
        kind="file",
        code="c0de" + artifact_id[-4:],
        workspace_id="ws-1",
        path="report.html",
        created_thread_id=None,
        bound_thread_id=None,
        keep_updated=True,
        latest_seq=3,
        shared_seq=3,
        shared_at=_NOW,
        files=("report.html",),
        revision=1,
        created_at=_NOW,
    )


def _captured(*paths: str) -> SimpleNamespace:
    return SimpleNamespace(
        files=[SimpleNamespace(path=p) for p in paths],
        entries=[SimpleNamespace(path=p, reason="page") for p in paths],
        left_out=[],
        total=10,
        blobs={},
        title=None,
        secrets_of=frozenset(),
    )


@pytest.fixture(autouse=True)
def _publishing_on(monkeypatch):
    """The per-turn cut sits behind dalton.artifact_publishing.enabled."""
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")


@pytest.fixture
def owners_workspace(monkeypatch):
    """The workspace row the cut reads: running, owned by _OWNER — the turn
    that just ended was started by somebody else (a colleague dispatch, the
    research director's dispatch, an rw colleague's own turn)."""
    monkeypatch.setattr(
        following,
        "db_get_workspace",
        create_autospec(
            following.db_get_workspace,
            return_value={
                "workspace_id": "ws-1",
                "user_id": _OWNER,
                "status": "running",
            },
        ),
    )


@pytest.mark.asyncio
async def test_a_colleague_turn_cuts_the_owners_link_as_the_owner(
    monkeypatch, owners_workspace
):
    """The record lock, the blob store and the redaction vault are all
    owner-scoped, so the sender's id must not reach them."""
    artifact = _artifact("00000000-0000-0000-0000-0000000000a1")
    monkeypatch.setattr(
        following.artifacts_db,
        "list_kept_updated",
        create_autospec(
            following.artifacts_db.list_kept_updated, return_value=[artifact]
        ),
    )
    capture = create_autospec(
        following.capture, return_value=_captured(*artifact.files)
    )
    store_blobs = create_autospec(following.store_blobs)
    turn_version = create_autospec(
        following.artifacts_db.turn_version,
        return_value=SimpleNamespace(cut=True, artifact=artifact),
    )
    monkeypatch.setattr(following, "capture", capture)
    monkeypatch.setattr(following, "store_blobs", store_blobs)
    monkeypatch.setattr(following.artifacts_db, "turn_version", turn_version)
    monkeypatch.setattr(following, "announce", create_autospec(following.announce))

    await following.keep_updated_after_turn(workspace_id="ws-1", user_id=_SENDER)

    capture.assert_awaited_once()
    assert capture.await_args.kwargs["user_id"] == _OWNER
    store_blobs.assert_awaited_once()
    assert store_blobs.await_args.args[0] == _OWNER
    turn_version.assert_awaited_once()
    assert turn_version.await_args.kwargs["user_id"] == _OWNER


@pytest.mark.asyncio
async def test_one_links_failure_never_stops_the_workspaces_others(
    monkeypatch, owners_workspace
):
    """A record deleted or refused mid-run is that link's own failure; the
    workspace's other links still get their versions."""
    first = _artifact("00000000-0000-0000-0000-0000000000a1")
    second = _artifact("00000000-0000-0000-0000-0000000000a2")
    monkeypatch.setattr(
        following.artifacts_db,
        "list_kept_updated",
        create_autospec(
            following.artifacts_db.list_kept_updated, return_value=[first, second]
        ),
    )
    cut = create_autospec(
        following._cut_after_turn, side_effect=[Exception("record gone"), None]
    )
    monkeypatch.setattr(following, "_cut_after_turn", cut)

    # Never raises: the failure is logged for the one link and the loop goes on.
    await following.keep_updated_after_turn(workspace_id="ws-1", user_id=_SENDER)

    assert cut.await_count == 2
    assert [c.args[0] for c in cut.await_args_list] == [first, second]
    assert cut.await_args_list[0].args[1] == _OWNER
