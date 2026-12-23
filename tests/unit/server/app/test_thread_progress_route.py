"""A thread's progress read: every job of the thread still followed, in its
call or handed off, each with its slots and each slot's server time and age,
from one snapshot read; refused before anything is read to a caller who may
not see the thread."""

from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from harness.agent.host import JobAddress
from harness.core.sandbox.jobs.protocol import ProgressRecord
from src.server.services.job_progress import registry, snapshot
from tests.conftest import create_test_app
from tests.unit.server.access_stub import owned_thread

THREAD_ID = "11111111-1111-1111-1111-111111111111"
CALLER = "test-user-123"  # create_test_app's auth override


@pytest_asyncio.fixture
async def client():
    from src.server.app.threads import router as threads_router

    app = create_test_app(threads_router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def _followed(command_id, agent="main"):
    return JobAddress(
        command_id=command_id,
        computer_id="c1",
        job_ref={"command_id": command_id},
        thread_id=THREAD_ID,
        tool_call_id=f"call_{command_id}",
        agent=agent,
    )


@pytest.mark.asyncio
async def test_a_threads_progress_is_every_followed_job_with_its_slots(client):
    followed = [_followed("bg-1"), _followed("bg-2", agent="task:abc")]
    kept = {"bg-1": [snapshot.Kept(ProgressRecord(done=2, total=5), at=990.0, first=980.0)]}
    with (
        owned_thread(CALLER),
        patch.object(registry, "thread_jobs", new=AsyncMock(return_value=followed)),
        patch.object(snapshot, "read_kept", new=AsyncMock(return_value=kept)) as read,
        patch.object(registry, "thread_job_ids", new=AsyncMock(return_value={"bg-1", "bg-2"})),
        patch.object(snapshot.time, "time", return_value=1000.0),
    ):
        r = await client.get(f"/api/v1/threads/{THREAD_ID}/progress")
    assert r.status_code == 200
    # bg-2 is followed but has written nothing yet.
    assert r.json() == {
        "jobs": [
            {
                "command_id": "bg-1",
                "tool_call_id": "call_bg-1",
                "agent": "main",
                "records": [
                    {"kind": "progress", "id": "", "done": 2, "total": 5, "at": 990.0, "age_s": 10.0}
                ],
            },
            {"command_id": "bg-2", "tool_call_id": "call_bg-2", "agent": "task:abc", "records": []},
        ],
    }
    read.assert_awaited_once_with(["bg-1", "bg-2"])


@pytest.mark.asyncio
async def test_someone_elses_threads_progress_is_refused_before_anything_is_read(client):
    with (
        owned_thread("someone-else"),
        patch.object(registry, "thread_jobs", new=AsyncMock()) as jobs,
    ):
        r = await client.get(f"/api/v1/threads/{THREAD_ID}/progress")
    assert r.status_code in (403, 404)
    jobs.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("unread", ["registry", "snapshot", "registry again"])
async def test_a_progress_read_that_fails_is_503_never_no_jobs(client, unread):
    # An empty answer would end every job the page shows. Only the read named
    # fails, so each failure is the one that makes the 503.
    failing = AsyncMock(side_effect=registry.ProgressUnavailable("redis down"))
    followed = AsyncMock(return_value=[_followed("bg-1")])
    with (
        owned_thread(CALLER),
        patch.object(registry, "thread_jobs", new=failing if unread == "registry" else followed),
        patch.object(
            snapshot, "read_kept", new=failing if unread == "snapshot" else AsyncMock(return_value={})
        ),
        patch.object(
            registry,
            "thread_job_ids",
            new=failing if unread == "registry again" else AsyncMock(return_value={"bg-1"}),
        ),
    ):
        r = await client.get(f"/api/v1/threads/{THREAD_ID}/progress")
    assert r.status_code == 503


def test_the_progress_reads_schema_names_every_record_field():
    from src.server.models.command import ThreadProgressResponse

    schema = ThreadProgressResponse.model_json_schema()
    record = schema["$defs"]["ProgressRecordOut"]["properties"]
    assert {"kind", "id", "label", "done", "total", "percent", "message", "state", "data",
            "at", "age_s"} <= set(record)


# DALTON-HOOK(colleague-dispatch): GET /threads/{id}/progress follows existing Dalton thread read permissions
@pytest.mark.asyncio
async def test_colleague_with_workspace_read_only_access_reads_threads_progress(
    client, monkeypatch: pytest.MonkeyPatch
):
    from unittest.mock import create_autospec

    from src.dalton import settings as dalton_settings
    from src.dalton import sharing as dalton_sharing
    from src.dalton.services import personal_integration_guard as pi_guard
    from src.server.database import conversation as conv_db

    meta = {
        "user_id": "owner-1",
        "thread_user_id": "owner-1",
        "workspace_owner_id": "owner-1",
        "workspace_id": "ws-shared",
        "is_shareable_thread": True,  # DALTON-HOOK(colleague-dispatch): sharing reads fail closed without the upstream shareable flag
    }
    ws_row = {
        "workspace_id": "ws-shared",
        "user_id": "owner-1",
        "status": "running",
        "is_home": False,
        "config": {},
    }
    followed = [_followed("bg-colleague")]
    kept = {"bg-colleague": [snapshot.Kept(ProgressRecord(done=1, total=4), at=995.0, first=990.0)]}

    # DALTON-HOOK(colleague-dispatch): patch multiuser auth guard instead of supabase-only flag
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(dalton_sharing, "_multiuser_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_sharing, "_sharing_auth_enabled", lambda: True)
    monkeypatch.setattr(
        conv_db,
        "get_thread_auth_meta",
        create_autospec(conv_db.get_thread_auth_meta, return_value=meta),
    )
    monkeypatch.setattr(
        dalton_sharing.ws_db,
        "get_workspace",
        create_autospec(dalton_sharing.ws_db.get_workspace, return_value=ws_row),
    )
    monkeypatch.setattr(
        pi_guard,
        "enforce_personal_thread_owner_only",
        create_autospec(pi_guard.enforce_personal_thread_owner_only, return_value=None),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(dalton_sharing.require_team_reader, return_value=None),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "classify_owner_tier",
        create_autospec(dalton_sharing.classify_owner_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(
            dalton_sharing.get_workspace_sharing,
            return_value={"shared": True, "web_access": "rw", "cos_access": "rw"},  # DALTON-HOOK(colleague-sharing)
        ),
    )
    monkeypatch.setattr(
        registry,
        "thread_jobs",
        create_autospec(registry.thread_jobs, return_value=followed),
    )
    monkeypatch.setattr(
        snapshot,
        "read_kept",
        create_autospec(snapshot.read_kept, return_value=kept),
    )
    monkeypatch.setattr(
        registry,
        "thread_job_ids",
        create_autospec(registry.thread_job_ids, return_value={"bg-colleague"}),
    )
    monkeypatch.setattr(snapshot.time, "time", lambda: 1000.0)

    r = await client.get(f"/api/v1/threads/{THREAD_ID}/progress")
    assert r.status_code == 200
    assert r.json() == {
        "jobs": [
            {
                "command_id": "bg-colleague",
                "tool_call_id": "call_bg-colleague",
                "agent": "main",
                "records": [
                    {"kind": "progress", "id": "", "done": 1, "total": 4, "at": 995.0, "age_s": 5.0}
                ],
            }
        ]
    }


@pytest.mark.asyncio
async def test_unauthorized_user_is_refused_threads_progress_under_dalton_sharing(
    client, monkeypatch: pytest.MonkeyPatch
):
    from unittest.mock import create_autospec

    from src.dalton import settings as dalton_settings
    from src.dalton import sharing as dalton_sharing
    from src.dalton.services import personal_integration_guard as pi_guard
    from src.server.database import conversation as conv_db

    meta = {
        "user_id": "owner-1",
        "thread_user_id": "owner-1",
        "workspace_owner_id": "owner-1",
        "workspace_id": "ws-private",
    }
    ws_row = {
        "workspace_id": "ws-private",
        "user_id": "owner-1",
        "status": "running",
        "is_home": False,
        "config": {},
    }
    jobs_stub = create_autospec(registry.thread_jobs, return_value=[])

    # DALTON-HOOK(colleague-dispatch): patch multiuser auth guard instead of supabase-only flag
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(dalton_sharing, "_multiuser_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_sharing, "_sharing_auth_enabled", lambda: True)
    monkeypatch.setattr(
        conv_db,
        "get_thread_auth_meta",
        create_autospec(conv_db.get_thread_auth_meta, return_value=meta),
    )
    monkeypatch.setattr(
        dalton_sharing.ws_db,
        "get_workspace",
        create_autospec(dalton_sharing.ws_db.get_workspace, return_value=ws_row),
    )
    monkeypatch.setattr(
        pi_guard,
        "enforce_personal_thread_owner_only",
        create_autospec(pi_guard.enforce_personal_thread_owner_only, return_value=None),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(dalton_sharing.require_team_reader, return_value=None),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "classify_owner_tier",
        create_autospec(dalton_sharing.classify_owner_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(
            dalton_sharing.get_workspace_sharing,
            return_value={"web_access": "hidden", "cos_access": "hidden"},
        ),
    )
    monkeypatch.setattr(registry, "thread_jobs", jobs_stub)

    r = await client.get(f"/api/v1/threads/{THREAD_ID}/progress")
    assert r.status_code == 404
    jobs_stub.assert_not_awaited()
