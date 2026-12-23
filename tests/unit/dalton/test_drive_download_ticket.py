"""A large Drive file streams to disk through a 60-second ticket when only the server reaches the store."""

from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.dalton import download_ticket
from src.dalton.app import workspace_file_download
from src.dalton.log_redaction import strip_download_ticket_target
from src.server.app import drive as drive_app
from src.server.app.middleware import _SelectiveGZip

ROUTE = "/api/v1/dalton/workspace-files/download/drive"
BIG = download_ticket.DOWNLOAD_TICKET_MIN_BYTES + 1


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "internal-seed-12345")
    monkeypatch.setenv("STORAGE_BROWSER_ENDPOINT_URL", "")
    entry = SimpleNamespace(entry_id="e1", head_seq=3, name="big.bin")
    found = SimpleNamespace(
        size=BIG, sha256="a" * 64, content_type="application/octet-stream", is_text=False
    )

    async def body(_found, start, end):
        yield b"x" * (end - start)

    service = drive_app.drive
    opened = create_autospec(service.open, return_value=SimpleNamespace())
    content = create_autospec(service.content, return_value=(entry, found))
    monkeypatch.setattr(service, "open", opened)
    monkeypatch.setattr(service, "content", content)
    monkeypatch.setattr(service, "stream", create_autospec(service.stream, side_effect=body))
    admit = create_autospec(workspace_file_download.admit_caller, return_value=None)
    monkeypatch.setattr(workspace_file_download, "admit_caller", admit)
    app = FastAPI()
    app.add_middleware(_SelectiveGZip, minimum_size=1000)
    app.include_router(workspace_file_download.router)
    return SimpleNamespace(
        found=found, open=opened, content=content, admit=admit, client=TestClient(app)
    )


async def _link(auth="session"):
    principal = SimpleNamespace(user_id="u1", auth=auth)
    return await drive_app.content_link("team", principal, path=None, id="e1", seq=None)


@pytest.mark.asyncio
async def test_browser_streams_the_linked_version_as_the_ticket_holder(store):
    token = (await _link())["dl_token"]
    store.open.reset_mock()

    whole = store.client.get(ROUTE, params={"dl_token": token})
    part = store.client.get(ROUTE, params={"dl_token": token}, headers={"Range": "bytes=0-1999"})

    assert (whole.status_code, len(whole.content)) == (200, BIG)
    assert "attachment" in whole.headers["content-disposition"]
    assert (part.status_code, len(part.content)) == (206, 2000)
    # Never compressed: the browser shows progress and resumes by byte range.
    assert whole.headers["content-length"] == str(BIG)
    assert not {"content-encoding"} & (whole.headers.keys() | part.headers.keys())
    store.open.assert_awaited_with("u1", "team")
    assert store.content.await_args.kwargs == {"entry_id": "e1", "seq": 3}
    assert strip_download_ticket_target(f"{ROUTE}?dl_token={token}") == ROUTE


@pytest.mark.asyncio
async def test_no_ticket_for_a_small_file_or_a_computer(store):
    assert "dl_token" not in await _link("computer")
    store.found.size = BIG - 1
    assert "dl_token" not in await _link()


@pytest.mark.asyncio
async def test_expired_foreign_or_suspended_tickets_are_refused(store):
    good = {"user_id": "u1", "space": "team", "entry_id": "e1", "seq": 3, "size": BIG}
    expired = download_ticket.issue_drive_download_ticket(**good, now=1)
    workspace = download_ticket.issue_download_ticket(
        user_id="u1", workspace_id="w", path="a", backup_ok=False
    )
    for token in ("", expired, workspace):
        assert store.client.get(ROUTE, params={"dl_token": token}).status_code == 401
    store.admit.side_effect = HTTPException(status_code=403, detail="Account suspended")
    fresh = download_ticket.issue_drive_download_ticket(**good)
    assert store.client.get(ROUTE, params={"dl_token": fresh}).status_code == 403
    store.open.assert_not_awaited()
