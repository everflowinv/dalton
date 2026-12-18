"""Unit tests for scheduled data-task Feishu mail attachment prefetch, scheduler lifecycle, and T58."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import httpx
import psycopg
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.data_jobs.container_runner import (
    ContainerInspectionOutcome,
    build_path_map,
)
from src.dalton.data_jobs.evaluators import TaskEvaluationResult
from src.dalton.data_jobs.host_runner import DataTaskHostBridgeClient, HostRunOutcome
from src.dalton.data_jobs.manifest import DataTaskManifestEntry, MailAttachmentsDecl
from src.dalton.data_jobs import scheduler as scheduler_mod
from src.dalton.data_jobs.scheduler import (
    ClaimedTaskRun,
    _cleanup_run_mail_dir,
    execute_claimed_host_run,
    finalize_task_run,
)
from src.dalton.integrations import feishu_mail_prefetch as prefetch_mod
from src.dalton.integrations.feishu_mail import FeishuPersonalMailClient
from src.dalton.integrations.feishu_mail_prefetch import (
    FeishuMailPrefetchError,
    prefetch_feishu_mail_attachments,
)
from src.dalton.notify.failure_receipts import normalize_data_task_failure_code
from src.dalton.services.user_integrations_oauth import FreshAccessToken, PersonalIntegrationError

REPO_ROOT = Path(__file__).resolve().parents[3]
GS_PB_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "gs_pb_weekly.py"


def _load_gs_pb_module(name: str):
    spec = importlib.util.spec_from_file_location(name, GS_PB_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _fresh_token() -> FreshAccessToken:
    return FreshAccessToken(
        access_token="feishu-u-tok",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_test",
        provider_account_id="ou_admin",
        auth_epoch=1,
        token_generation=1,
        granted_scopes="mail:user_mailbox.message:readonly",
        expires_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )


def _make_stream_http_client(
    chunks: list[bytes],
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    http_client = create_autospec(httpx.AsyncClient, instance=True)

    @asynccontextmanager
    async def _stream(*args: Any, **kwargs: Any):
        _ = args, kwargs
        resp = create_autospec(httpx.Response, instance=True)
        resp.status_code = status_code
        resp.headers = httpx.Headers(headers or {})

        async def _aiter_bytes(chunk_size: int | None = None):
            _ = chunk_size
            for ch in chunks:
                yield ch

        resp.aiter_bytes.side_effect = _aiter_bytes
        yield resp

    http_client.stream.side_effect = _stream
    return http_client


def _make_autospec_db(cursor_side_effects: list[dict[str, Any]] | None = None):
    """Create autospecced psycopg AsyncConnection and AsyncCursor matching test_data_jobs.py."""
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.closed = False
    steps = list(cursor_side_effects or [])

    @asynccontextmanager
    async def _transaction():
        yield

    conn.transaction.side_effect = _transaction

    @asynccontextmanager
    async def _cursor_ctx(*, binary: bool = False, row_factory: Any = None):
        _ = binary, row_factory
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        current_step: dict[str, Any] = {}

        async def _execute(
            query: Any,
            params: Any = None,
            *,
            prepare: bool | None = None,
            binary: bool | None = None,
        ):
            nonlocal current_step
            _ = query, params, prepare, binary
            current_step = steps.pop(0) if steps else {}
            cur.rowcount = current_step.get("rowcount", 1)

        async def _fetchone():
            return current_step.get("fetchone", None)

        async def _fetchall():
            return current_step.get("fetchall", [])

        cur.execute.side_effect = _execute
        cur.fetchone.side_effect = _fetchone
        cur.fetchall.side_effect = _fetchall
        yield cur

    conn.cursor.side_effect = _cursor_ctx
    return conn


def _claimed_host(
    *,
    job_key: str = "gs-pb-weekly-rundown",
    run_id: str | None = None,
) -> ClaimedTaskRun:
    now = datetime(2026, 12, 19, 14, 0, tzinfo=UTC)
    return ClaimedTaskRun(
        run_id=run_id or str(uuid4()),
        job_key=job_key,
        generation=1,
        runner="host",
        command_argv=["/opt/gs-pb/bin/python", "-I", "scripts/gs_pb_weekly.py", "run", "--json"],
        workdir="var/dalton/openclaw-data",
        timeout_seconds=600,
        no_output_timeout_seconds=300,
        required_secrets=[],
        notify_enabled=False,
        scheduled_slot_utc=now,
        deadline_utc=now + timedelta(minutes=30),
        timezone="America/New_York",
        host_mode="run",
    )


def _manifest_entry_with_mail(job_key: str = "sample-mail-host-task") -> DataTaskManifestEntry:
    return DataTaskManifestEntry.model_validate(
        {
            "task_code": "T999",
            "job_key": job_key,
            "title": "Sample mail host task",
            "batch_no": 1,
            "runner": "host",
            "host_mode": "run",
            "cron": "0 9 * * 6",
            "timezone": "America/New_York",
            "cwd": "var/dalton/openclaw-data",
            "command": "python3 scripts/demo.py",
            "command_argv": ["python3", "scripts/demo.py"],
            "mail_attachments": {
                "subject_contains": "Weekly Report",
                "filename_suffix": ".pdf",
                "since_days": 8,
            },
        }
    )


# ---------------------------------------------------------------------------
# 1. FeishuPersonalMailClient.batch_get_messages & prefetch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feishu_personal_mail_client_batch_get_messages_preserves_order() -> None:
    http_client = create_autospec(httpx.AsyncClient, instance=True)
    http_client.request.return_value = httpx.Response(
        status_code=200,
        json={
            "code": 0,
            "data": {
                "messages": [
                    {"message_id": "m2", "subject": "Second", "internal_date": "1732752000000"},
                    {"message_id": "m1", "subject": "First", "internal_date": "1732753000000"},
                ]
            },
        },
    )
    client = FeishuPersonalMailClient(http_client=http_client)
    msgs = await client.batch_get_messages(access_token="u-tok", message_ids=["m1", "m2"])
    assert [m["message_id"] for m in msgs] == ["m1", "m2"]
    http_client.request.assert_awaited_once()
    call_args = http_client.request.call_args
    assert call_args.args[0] == "POST"
    assert call_args.args[1].endswith("/user_mailboxes/me/messages/batch_get")
    assert call_args.kwargs["json"] == {"format": "full", "message_ids": ["m1", "m2"]}


@pytest.mark.asyncio
async def test_prefetch_fails_when_batch_get_misses_requested_message_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 14, 0, tzinfo=UTC)
    recent_ms = int((now - timedelta(days=1)).timestamp() * 1000)

    monkeypatch.setattr(
        prefetch_mod,
        "has_capability",
        create_autospec(prefetch_mod.has_capability, return_value=True),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(prefetch_mod.get_primary_admin_user_id_strict, return_value="admin-1"),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_personal_feishu_mail_token",
        create_autospec(prefetch_mod.get_personal_feishu_mail_token, return_value=_fresh_token()),
    )

    mail_client = create_autospec(FeishuPersonalMailClient, instance=True)
    mail_client.list_folders.return_value = [{"id": "INBOX", "name": "Inbox"}]
    mail_client.list_messages.return_value = {
        "items": ["m1", "m-dropped"],
        "has_more": False,
        "page_token": None,
    }
    mail_client.batch_get_messages.return_value = [
        {
            "message_id": "m1",
            "subject": "Other",
            "internal_date_ms": recent_ms,
            "attachments": [],
        }
    ]
    http_client = create_autospec(httpx.AsyncClient, instance=True)

    with pytest.raises(FeishuMailPrefetchError) as exc_info:
        await prefetch_feishu_mail_attachments(
            dest_dir=tmp_path / "mail",
            subject_contains="US Equities Weekly Rundown",
            filename_suffix=".pdf",
            since_days=8,
            mail_client=mail_client,
            http_client=http_client,
            now_utc=now,
        )
    assert exc_info.value.code == "feishu_mail_batch_get_incomplete"


@pytest.mark.asyncio
async def test_prefetch_batches_per_page_finishes_page_before_stopping_and_writes_0600(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 14, 0, tzinfo=UTC)
    recent_ms = int((now - timedelta(days=2)).timestamp() * 1000)
    recent_p2_ms = int((now - timedelta(days=5)).timestamp() * 1000)
    old_ms = int((now - timedelta(days=20)).timestamp() * 1000)

    monkeypatch.setattr(
        prefetch_mod,
        "has_capability",
        create_autospec(prefetch_mod.has_capability, return_value=True),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(prefetch_mod.get_primary_admin_user_id_strict, return_value="admin-1"),
    )
    token_spy = create_autospec(prefetch_mod.get_personal_feishu_mail_token, return_value=_fresh_token())
    monkeypatch.setattr(prefetch_mod, "get_personal_feishu_mail_token", token_spy)

    mail_client = create_autospec(FeishuPersonalMailClient, instance=True)
    mail_client.list_folders.return_value = [
        {"id": "INBOX", "name": "Inbox"},
        {"id": "RESEARCH", "name": "Research"},
    ]

    async def _fake_list_messages(
        *,
        access_token: str,
        folder_id: str | None = None,
        only_unread: bool = False,
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        assert access_token == "feishu-u-tok"
        assert only_unread is False
        assert page_size == 20
        if folder_id == "INBOX" and page_token is None:
            return {"items": ["m-other", "m-match-1"], "has_more": True, "page_token": "p2"}
        if folder_id == "INBOX" and page_token == "p2":
            return {"items": ["m-old-stop", "m-recent-same-page"], "has_more": True, "page_token": "p3"}
        if folder_id == "RESEARCH" and page_token is None:
            return {"items": ["m-match-inline"], "has_more": False, "page_token": None}
        raise AssertionError(f"Unexpected list_messages({folder_id=}, {page_token=})")

    inline_pdf = b"%PDF-1.4 inline"
    inline_b64 = base64.urlsafe_b64encode(inline_pdf).decode("ascii").rstrip("=")
    batch_calls: list[list[str]] = []

    msgs_by_id: dict[str, dict[str, Any]] = {
        "m-other": {
            "message_id": "m-other",
            "subject": "Unrelated Newsletter",
            "internal_date_ms": recent_ms,
            "attachments": [{"id": "a0", "filename": "x.pdf", "body": None}],
        },
        "m-match-1": {
            "message_id": "m-match-1",
            "subject": "GS Prime: US Equities Weekly Rundown - December 18, 2026",
            "internal_date_ms": recent_ms,
            "attachments": [
                {"id": "a-img", "filename": "logo.png", "body": None},
                {"id": "a-pdf", "filename": "US_Equities_Weekly_Rundown.pdf", "body": None},
            ],
        },
        "m-old-stop": {
            "message_id": "m-old-stop",
            "subject": "US Equities Weekly Rundown - November 20, 2026",
            "internal_date_ms": old_ms,
            "attachments": [{"id": "a-old", "filename": "old.pdf", "body": None}],
        },
        "m-recent-same-page": {
            "message_id": "m-recent-same-page",
            "subject": "Other Recent Note",
            "internal_date_ms": recent_p2_ms,
            "attachments": [],
        },
        "m-match-inline": {
            "message_id": "m-match-inline",
            "subject": "US Equities Weekly Rundown - December 12, 2026",
            "internal_date_ms": recent_p2_ms,
            "attachments": [
                {"id": "a-inline", "filename": "Rundown_Dec12.PDF", "body": inline_b64},
            ],
        },
    }

    async def _fake_batch_get(*, access_token: str, message_ids: list[str]) -> list[dict[str, Any]]:
        assert access_token == "feishu-u-tok"
        batch_calls.append(list(message_ids))
        return [msgs_by_id[mid] for mid in message_ids if mid in msgs_by_id]

    mail_client.list_messages.side_effect = _fake_list_messages
    mail_client.batch_get_messages.side_effect = _fake_batch_get
    mail_client.get_attachment_download_urls.return_value = [
        {"attachment_id": "a-pdf", "download_url": "https://cdn.example.invalid/signed-pdf"}
    ]

    http_client = _make_stream_http_client(
        [b"%PDF-1.4 ", b"downloaded"],
        headers={"Content-Length": str(len(b"%PDF-1.4 downloaded"))},
    )

    data_root = tmp_path / "openclaw-data"
    dest_dir = data_root / ".dalton-runs" / str(uuid4()) / "mail"
    written = await prefetch_feishu_mail_attachments(
        dest_dir=dest_dir,
        anchor_dir=data_root,
        subject_contains="US Equities Weekly Rundown",
        filename_suffix=".pdf",
        since_days=8,
        mail_client=mail_client,
        http_client=http_client,
        now_utc=now,
    )

    token_spy.assert_awaited_once_with("admin-1", min_remaining_seconds=1800)
    mail_client.get_message.assert_not_awaited()
    # One batch_get per page; page p3 of INBOX was never fetched after p2 hit cutoff.
    assert batch_calls == [
        ["m-other", "m-match-1"],
        ["m-old-stop", "m-recent-same-page"],
        ["m-match-inline"],
    ]
    assert [w["message_id"] for w in written] == ["m-match-1", "m-match-inline"]

    m1_dir = dest_dir / "m-match-1"
    pdf_file = m1_dir / "US_Equities_Weekly_Rundown.pdf"
    meta_file = m1_dir / "meta.json"
    assert pdf_file.read_bytes() == b"%PDF-1.4 downloaded"
    assert stat.S_IMODE(pdf_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(meta_file.stat().st_mode) == 0o600
    assert not (m1_dir / "logo.png").exists()
    m1_meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert m1_meta["message_id"] == "m-match-1"
    assert m1_meta["attachments"] == ["US_Equities_Weekly_Rundown.pdf"]

    assert (dest_dir / "m-match-inline" / "Rundown_Dec12.PDF").read_bytes() == inline_pdf


@pytest.mark.asyncio
async def test_prefetch_same_page_old_before_new_still_fetches_weekly_rundown_and_stops_next_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 14, 0, tzinfo=UTC)
    old_ms = int((now - timedelta(days=20)).timestamp() * 1000)
    recent_ms = int((now - timedelta(days=1)).timestamp() * 1000)

    monkeypatch.setattr(
        prefetch_mod,
        "has_capability",
        create_autospec(prefetch_mod.has_capability, return_value=True),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(prefetch_mod.get_primary_admin_user_id_strict, return_value="admin-1"),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_personal_feishu_mail_token",
        create_autospec(prefetch_mod.get_personal_feishu_mail_token, return_value=_fresh_token()),
    )

    mail_client = create_autospec(FeishuPersonalMailClient, instance=True)
    mail_client.list_folders.return_value = [{"id": "INBOX", "name": "Inbox"}]

    async def _list_messages(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("page_token") is None:
            return {"items": ["m-old-first", "m-new-rundown"], "has_more": True, "page_token": "p2"}
        raise AssertionError("Should not request page p2 after cutoff seen on page 1")

    mail_client.list_messages.side_effect = _list_messages
    mail_client.batch_get_messages.return_value = [
        {
            "message_id": "m-old-first",
            "subject": "US Equities Weekly Rundown - Old",
            "internal_date_ms": old_ms,
            "attachments": [{"id": "a-old", "filename": "old.pdf", "body": None}],
        },
        {
            "message_id": "m-new-rundown",
            "subject": "US Equities Weekly Rundown - December 18, 2026",
            "internal_date_ms": recent_ms,
            "attachments": [{"id": "a-new", "filename": "Rundown_New.pdf", "body": None}],
        },
    ]
    mail_client.get_attachment_download_urls.return_value = [
        {"attachment_id": "a-new", "download_url": "https://cdn.example.invalid/new-pdf"}
    ]
    http_client = _make_stream_http_client(
        [b"%PDF-1.4 new"],
        headers={"Content-Length": str(len(b"%PDF-1.4 new"))},
    )

    dest_dir = tmp_path / "mail"
    written = await prefetch_feishu_mail_attachments(
        dest_dir=dest_dir,
        subject_contains="US Equities Weekly Rundown",
        filename_suffix=".pdf",
        since_days=8,
        mail_client=mail_client,
        http_client=http_client,
        now_utc=now,
    )

    assert [w["message_id"] for w in written] == ["m-new-rundown"]
    assert (dest_dir / "m-new-rundown" / "Rundown_New.pdf").read_bytes() == b"%PDF-1.4 new"
    assert not (dest_dir / "m-old-first").exists()


@pytest.mark.asyncio
async def test_prefetch_timeout_covers_primary_admin_lookup_and_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        prefetch_mod,
        "has_capability",
        create_autospec(prefetch_mod.has_capability, return_value=True),
    )

    async def _slow_admin() -> str:
        await asyncio.sleep(1.0)
        return "admin-1"

    monkeypatch.setattr(
        prefetch_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(prefetch_mod.get_primary_admin_user_id_strict, side_effect=_slow_admin),
    )

    with pytest.raises(FeishuMailPrefetchError) as exc_info:
        await prefetch_feishu_mail_attachments(
            dest_dir=tmp_path / "mail",
            subject_contains="Weekly",
            filename_suffix=".pdf",
            since_days=8,
            timeout_seconds=0.05,
        )
    assert exc_info.value.code == "feishu_mail_prefetch_timeout"


@pytest.mark.asyncio
async def test_prefetch_rejects_oversized_attachment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 14, 0, tzinfo=UTC)
    recent_ms = int((now - timedelta(days=1)).timestamp() * 1000)

    monkeypatch.setattr(
        prefetch_mod,
        "has_capability",
        create_autospec(prefetch_mod.has_capability, return_value=True),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(prefetch_mod.get_primary_admin_user_id_strict, return_value="admin-1"),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_personal_feishu_mail_token",
        create_autospec(prefetch_mod.get_personal_feishu_mail_token, return_value=_fresh_token()),
    )

    mail_client = create_autospec(FeishuPersonalMailClient, instance=True)
    mail_client.list_folders.return_value = [{"id": "INBOX", "name": "Inbox"}]
    mail_client.list_messages.return_value = {"items": ["m-big"], "has_more": False, "page_token": None}
    mail_client.batch_get_messages.return_value = [
        {
            "message_id": "m-big",
            "subject": "Weekly Report",
            "internal_date_ms": recent_ms,
            "attachments": [{"id": "a-big", "filename": "huge.pdf", "body": None}],
        }
    ]
    mail_client.get_attachment_download_urls.return_value = [
        {"attachment_id": "a-big", "download_url": "https://cdn.example.invalid/huge"}
    ]
    http_client = _make_stream_http_client([b"x" * 16, b"y" * 16])
    monkeypatch.setattr(prefetch_mod, "FEISHU_MAIL_MAX_ATTACHMENT_BYTES", 20)

    with pytest.raises(FeishuMailPrefetchError) as exc_info:
        await prefetch_feishu_mail_attachments(
            dest_dir=tmp_path / "mail",
            subject_contains="Weekly Report",
            filename_suffix=".pdf",
            since_days=8,
            mail_client=mail_client,
            http_client=http_client,
            now_utc=now,
        )
    assert exc_info.value.code == "feishu_mail_attachment_too_large"


@pytest.mark.asyncio
async def test_prefetch_fails_when_capability_disabled_or_unauthorized_with_underscore_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_has_cap = prefetch_mod.has_capability
    cap_off = create_autospec(orig_has_cap, return_value=False)
    monkeypatch.setattr(prefetch_mod, "has_capability", cap_off)
    with pytest.raises(FeishuMailPrefetchError) as cap_exc:
        await prefetch_feishu_mail_attachments(
            dest_dir=tmp_path / "mail1",
            subject_contains="Weekly",
            filename_suffix=".pdf",
            since_days=8,
        )
    assert cap_exc.value.code == "feishu_mail_capability_disabled"
    cap_off.assert_called_once_with(CapabilityId.FEISHU_MAIL)

    monkeypatch.setattr(prefetch_mod, "has_capability", create_autospec(orig_has_cap, return_value=True))
    monkeypatch.setattr(
        prefetch_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(prefetch_mod.get_primary_admin_user_id_strict, return_value="admin-1"),
    )
    monkeypatch.setattr(
        prefetch_mod,
        "get_personal_feishu_mail_token",
        create_autospec(
            prefetch_mod.get_personal_feishu_mail_token,
            side_effect=PersonalIntegrationError("not connected", code="not_connected"),
        ),
    )
    with pytest.raises(FeishuMailPrefetchError) as auth_exc:
        await prefetch_feishu_mail_attachments(
            dest_dir=tmp_path / "mail2",
            subject_contains="Weekly",
            filename_suffix=".pdf",
            since_days=8,
        )
    assert auth_exc.value.code == "feishu_mail_auth_failed_not_connected"
    assert (
        normalize_data_task_failure_code(str(auth_exc.value), explicit_code=auth_exc.value.code)
        == "feishu_mail_auth_failed_not_connected"
    )


# ---------------------------------------------------------------------------
# 2. Scheduler integration: prefetch failure -> finalize_task_run; single cleanup path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_prefetch_failure_finalizes_without_raising_and_cleans_mail_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = _manifest_entry_with_mail("sample-mail-host-task")
    path_map = build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b")
    claimed = _claimed_host(job_key=entry.job_key)
    mail_dir = path_map.backend_run_artifacts_dir(claimed.run_id) / "mail"

    async def _failing_prefetch(
        spec: MailAttachmentsDecl,
        dest_dir: Path,
        *,
        anchor_dir: Path | None = None,
    ) -> list[dict[str, Any]]:
        assert spec == entry.mail_attachments
        assert dest_dir == mail_dir
        assert anchor_dir == path_map.backend_data_root
        (dest_dir / "partial").mkdir(parents=True, exist_ok=True)
        (dest_dir / "partial" / "tmp.pdf").write_bytes(b"partial")
        raise FeishuMailPrefetchError(
            "feishu_mail_auth_failed_not_connected",
            "主管理员飞书邮箱未授权",
        )

    finalized_calls: list[dict[str, Any]] = []

    async def _capture_finalize(*args: Any, **kwargs: Any) -> tuple[bool, int | None]:
        _ = args
        finalized_calls.append(kwargs)
        assert not mail_dir.exists()
        return True, 1

    monkeypatch.setattr(
        scheduler_mod,
        "start_claimed_host_run",
        create_autospec(scheduler_mod.start_claimed_host_run, return_value=True),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "find_manifest_entry",
        create_autospec(scheduler_mod.find_manifest_entry, return_value=entry),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "_prefetch_task_mail_attachments",
        create_autospec(scheduler_mod._prefetch_task_mail_attachments, side_effect=_failing_prefetch),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "finalize_task_run",
        create_autospec(scheduler_mod.finalize_task_run, side_effect=_capture_finalize),
    )

    host_client = create_autospec(DataTaskHostBridgeClient, instance=True)
    committed, cf = await execute_claimed_host_run(
        object(),
        lock_conn=object(),
        host_client=host_client,
        claimed=claimed,
        path_map=path_map,
    )

    assert committed is True
    assert cf == 1
    host_client.run_host_task.assert_not_awaited()
    assert len(finalized_calls) == 1
    ev: TaskEvaluationResult = finalized_calls[0]["evaluation"]
    assert ev.ok is False
    assert ev.status == "failed"
    assert ev.failure_code == "feishu_mail_auth_failed_not_connected"
    assert "主管理员飞书邮箱未授权" in (ev.failure_reason or "")
    assert not mail_dir.exists()


@pytest.mark.asyncio
async def test_scheduler_cleans_mail_dir_on_success_failure_and_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = _manifest_entry_with_mail("sample-mail-host-task")
    path_map = build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b")

    from src.dalton.notify import failure_receipts

    monkeypatch.setattr(
        scheduler_mod,
        "check_scheduler_lock",
        create_autospec(scheduler_mod.check_scheduler_lock, return_value=None),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "freeze_task_run_artifacts",
        create_autospec(scheduler_mod.freeze_task_run_artifacts, return_value=None),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "_enqueue_data_task_failure_notice_in_tx",
        create_autospec(scheduler_mod._enqueue_data_task_failure_notice_in_tx, return_value=None),
    )
    monkeypatch.setattr(
        failure_receipts,
        "bump_failure_notice_recovery_epoch_in_tx",
        create_autospec(failure_receipts.bump_failure_notice_recovery_epoch_in_tx, return_value=None),
    )
    monkeypatch.setattr(
        failure_receipts,
        "wake_failure_notice_dispatcher",
        create_autospec(failure_receipts.wake_failure_notice_dispatcher, return_value=None),
    )

    for status, ok in (("succeeded", True), ("failed", False)):
        claimed = _claimed_host(job_key=entry.job_key)
        mail_dir = path_map.backend_run_artifacts_dir(claimed.run_id) / "mail" / "m1"
        mail_dir.mkdir(parents=True, exist_ok=True)
        (mail_dir / "report.pdf").write_bytes(b"%PDF")

        conn = _make_autospec_db(
            [
                {"rowcount": 1},
                {"rowcount": 1, "fetchone": {"consecutive_failures": 0 if ok else 1}},
                {"rowcount": 1},
            ]
        )
        committed, _ = await finalize_task_run(
            conn,
            lock_conn=object(),
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id=f"host:{claimed.run_id}",
                running=False,
                exit_code=0 if ok else 1,
                oom_killed=False,
                log_tail="",
            ),
            evaluation=TaskEvaluationResult(
                ok=ok,
                status=status,
                failure_reason=None if ok else "boom",
            ),
            path_map=path_map,
        )
        assert committed is True
        assert not (path_map.backend_run_artifacts_dir(claimed.run_id) / "mail").exists()

    # Cancellation during host execution also deletes $DALTON_RUN_DIR/mail/
    claimed_cancel = _claimed_host(job_key=entry.job_key)
    cancel_mail_dir = path_map.backend_run_artifacts_dir(claimed_cancel.run_id) / "mail"

    async def _write_mail(
        _spec: MailAttachmentsDecl,
        dest_dir: Path,
        *,
        anchor_dir: Path | None = None,
    ) -> list[dict[str, Any]]:
        _ = anchor_dir
        (dest_dir / "m-cancel").mkdir(parents=True, exist_ok=True)
        (dest_dir / "m-cancel" / "file.pdf").write_bytes(b"%PDF")
        return [{"message_id": "m-cancel"}]

    async def _cancel_host_run(**kwargs: Any) -> HostRunOutcome:
        _ = kwargs
        raise asyncio.CancelledError()

    monkeypatch.setattr(
        scheduler_mod,
        "start_claimed_host_run",
        create_autospec(scheduler_mod.start_claimed_host_run, return_value=True),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "find_manifest_entry",
        create_autospec(scheduler_mod.find_manifest_entry, return_value=entry),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "_prefetch_task_mail_attachments",
        create_autospec(scheduler_mod._prefetch_task_mail_attachments, side_effect=_write_mail),
    )
    host_client = create_autospec(DataTaskHostBridgeClient, instance=True)
    host_client.run_host_task.side_effect = _cancel_host_run

    with pytest.raises(asyncio.CancelledError):
        await execute_claimed_host_run(
            object(),
            lock_conn=object(),
            host_client=host_client,
            claimed=claimed_cancel,
            path_map=path_map,
        )
    assert not cancel_mail_dir.exists()

    # Symlink placed as mail/ is unlinked without touching its target outside the run dir
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    outside_file = outside / "keep.txt"
    outside_file.write_text("keep", encoding="utf-8")
    sym_run_id = str(uuid4())
    sym_run_dir = path_map.backend_run_artifacts_dir(sym_run_id)
    sym_run_dir.mkdir(parents=True, exist_ok=True)
    (sym_run_dir / "mail").symlink_to(outside)
    _cleanup_run_mail_dir(sym_run_id, path_map=path_map)
    assert not (sym_run_dir / "mail").exists()
    assert not (sym_run_dir / "mail").is_symlink()
    assert outside_file.read_text(encoding="utf-8") == "keep"


# ---------------------------------------------------------------------------
# 3. T58 gs_pb_weekly.py: read $DALTON_RUN_DIR/mail, dedupe, and fail on missing handoff
# ---------------------------------------------------------------------------


def test_gs_pb_weekly_reads_prefetched_mail_dir_selects_rundown_and_dedupes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    run_dir = ws / ".dalton-runs" / str(uuid4())
    mail_dir = run_dir / "mail"
    msg_dir = mail_dir / "feishu_msg_101"
    msg_dir.mkdir(parents=True)

    (msg_dir / "appendix.pdf").write_bytes(b"%PDF-1.4 appendix")
    (msg_dir / "GS_US_Equities_Weekly_Rundown_2026-12-18.pdf").write_bytes(b"%PDF-1.4 rundown")
    (msg_dir / "meta.json").write_text(
        json.dumps(
            {
                "message_id": "feishu_msg_101",
                "subject": "US Equities Weekly Rundown - December 18, 2026",
                "received_at": "2026-12-18T19:00:00+00:00",
                "attachments": [
                    "appendix.pdf",
                    "GS_US_Equities_Weekly_Rundown_2026-12-18.pdf",
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("DALTON_DATA_TASK_WORKSPACE", str(ws))
    monkeypatch.setenv("DALTON_RUN_DIR", str(run_dir))

    mod = _load_gs_pb_module("gs_pb_weekly_feishu_test")
    assert not hasattr(mod, "gws")
    assert not hasattr(mod, "GMAIL_QUERY")
    assert not hasattr(mod, "pdf_parts")

    state_file = ws / "state" / "gs-pb-weekly" / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps(
            {
                "processed": {"legacy_gmail_hex_001": {"issue_date": "2026-12-11", "subject": "Old"}},
                "issues": {},
            }
        ),
        encoding="utf-8",
    )

    processed_calls: list[dict[str, Any]] = []

    def _fake_process_pdf(
        pdf_path: Path,
        *,
        subject: str = "",
        message_id: str = "",
        received_at: str = "",
    ) -> dict[str, Any]:
        processed_calls.append(
            {
                "pdf_path": pdf_path,
                "subject": subject,
                "message_id": message_id,
                "received_at": received_at,
            }
        )
        issue = {
            "issue_date": "2026-12-18",
            "subject": subject,
            "message_id": message_id,
            "received_at": received_at,
            "pdf": "research-outputs/gs-pb-weekly/pdfs/US_Equities_Weekly_Rundown_2026-12-18.pdf",
            "table": {"rows": {"current": {"gross": 210.0, "net": 45.0, "ls_ratio": 1.55}}},
            "charts": [],
            "errors": [],
        }
        mod.ISSUE_DIR.mkdir(parents=True, exist_ok=True)
        (mod.ISSUE_DIR / "2026-12-18.json").write_text(json.dumps(issue), encoding="utf-8")
        return issue

    monkeypatch.setattr(mod, "process_pdf", create_autospec(mod.process_pdf, side_effect=_fake_process_pdf))
    monkeypatch.setattr(mod, "rebuild", create_autospec(mod.rebuild, return_value={"issues": 1}))

    args = SimpleNamespace(no_fetch=False, expect="2026-12-18", json=True)
    rc1 = mod.cmd_run(args)
    assert rc1 == 0
    assert len(processed_calls) == 1
    assert processed_calls[0]["message_id"] == "feishu_msg_101"
    assert processed_calls[0]["pdf_path"].name == "GS_US_Equities_Weekly_Rundown_2026-12-18.pdf"
    assert processed_calls[0]["subject"] == "US Equities Weekly Rundown - December 18, 2026"
    assert processed_calls[0]["received_at"] == "2026-12-18T19:00:00+00:00"

    saved_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert "legacy_gmail_hex_001" in saved_state["processed"]
    assert saved_state["processed"]["feishu_msg_101"]["issue_date"] == "2026-12-18"

    # Second run skips already-processed Feishu message ID
    rc2 = mod.cmd_run(args)
    assert rc2 == 0
    assert len(processed_calls) == 1


def test_gs_pb_weekly_missing_pdf_fails_without_marking_processed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    run_dir = ws / ".dalton-runs" / str(uuid4())
    msg_dir = run_dir / "mail" / "feishu_msg_missing"
    msg_dir.mkdir(parents=True)
    (msg_dir / "meta.json").write_text(
        json.dumps(
            {
                "message_id": "feishu_msg_missing",
                "subject": "US Equities Weekly Rundown - December 18, 2026",
                "received_at": "2026-12-18T19:00:00+00:00",
                "attachments": ["GS_Rundown.pdf"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("DALTON_DATA_TASK_WORKSPACE", str(ws))
    monkeypatch.setenv("DALTON_RUN_DIR", str(run_dir))

    mod = _load_gs_pb_module("gs_pb_weekly_missing_test")
    state = {"processed": {}, "issues": {}}
    with pytest.raises(FileNotFoundError, match="GS_Rundown.pdf"):
        mod.fetch_new(state)
    assert "feishu_msg_missing" not in state["processed"]
