"""Unit tests for Dalton Web Push (validation, VAPID, DB, executor, enqueue)."""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, create_autospec

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg import AsyncConnection, AsyncCursor

from src.config.product import get_product
from src.dalton.database import member_purge_sql
from src.dalton.web_push import DALTON_WEB_PUSH_HOOK, db as web_push_db, notify, validation, vapid
from src.server.contracts.notices import Notice, SettleNews
from src.server.database.runs import outbox as outbox_db
from src.server.database.runs.hook_jobs import (
    SETTLE_NEWS_GRACE_SECONDS,
    USER_NOTIFICATION_HOOK,
    build_finalize_jobs,
    build_finalize_jobs_from_run_row,
)
from src.server.database.sql_fences import advisory_key
from src.server.database.wakeups import fire as wakeups_fire
from src.server.services.account import NO_ORG, Standing
from src.server.services.hook_outbox import _INFLIGHT_QUOTAS, PUSH_INFLIGHT_QUOTA


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sample_keys() -> tuple[str, str]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _b64u(pub), _b64u(b"\x01" * 16)


def _sample_sub(sub_id: str, endpoint: str, updated_at: datetime | None = None) -> dict:
    p256dh, auth = _sample_keys()
    return {
        "id": sub_id,
        "user_id": "u-1",
        "endpoint": endpoint,
        "p256dh": p256dh,
        "auth": auth,
        "created_at": updated_at or datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
        "updated_at": updated_at or datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
    }


def _make_autospec_db(*, prior_owner: str | None = None, returned_row: dict | None = None):
    queries: list[tuple[str, object]] = []
    last_sql = ""

    cur = create_autospec(AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    cur.rowcount = 1

    async def fake_execute(sql, params=None):
        nonlocal last_sql
        last_sql = str(sql)
        queries.append((last_sql, params))

    async def fake_fetchone():
        if "SELECT user_id FROM dalton_web_push_subscriptions" in last_sql:
            return {"user_id": prior_owner} if prior_owner else None
        if "RETURNING" in last_sql:
            return returned_row
        return None

    cur.execute.side_effect = fake_execute
    cur.fetchone.side_effect = fake_fetchone

    conn = create_autospec(AsyncConnection, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = False

    @asynccontextmanager
    async def fake_tx():
        yield

    conn.transaction.side_effect = fake_tx
    conn.cursor.return_value = cur
    return conn, queries


# ---------------------------------------------------------------------------
# Endpoint & key allowlist validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://web.push.apple.com/QABCD123",
        "https://sg-1.push.apple.com:443/token/abc",
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://wns2-sg2p.notify.windows.com/w/?token=abc",
    ],
)
def test_validate_endpoint_allows_supported_push_services(endpoint: str) -> None:
    assert validation.validate_endpoint(endpoint) == endpoint


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://web.push.apple.com/abc",
        "https://web.push.apple.com:8443/abc",
        "https://user:pass@web.push.apple.com/abc",
        "https://web.push.apple.com/abc#frag",
        "https://push.apple.com/abc",
        "https://evil.push.apple.com.attacker.com/abc",
        "https://attacker-fcm.googleapis.com/fcm/send/abc",
        "https://push.services.mozilla.com/abc",
        "https://notify.windows.com/abc",
        "https://app.example.com/push",
        "",
    ],
)
def test_validate_endpoint_rejects_disallowed_urls(endpoint: str) -> None:
    with pytest.raises(ValueError):
        validation.validate_endpoint(endpoint)


def test_validate_subscription_keys_checks_lengths_and_prefix() -> None:
    p256dh, auth = _sample_keys()
    assert validation.validate_subscription_keys(p256dh, auth) == (p256dh, auth)

    with pytest.raises(ValueError):
        validation.validate_subscription_keys(_b64u(b"\x04" + b"\x00" * 63), auth)
    with pytest.raises(ValueError):
        validation.validate_subscription_keys(_b64u(b"\x02" + b"\x00" * 64), auth)
    with pytest.raises(ValueError):
        validation.validate_subscription_keys(p256dh, _b64u(b"\x01" * 15))
    with pytest.raises(ValueError):
        validation.validate_subscription_keys("not base64!", auth)


# ---------------------------------------------------------------------------
# VAPID key generation, single-key read, cache & subject
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vapid_private_key_generated_once_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vapid, "_cached_private_key", None)
    store: dict[str, str] = {}
    add_calls: list[tuple[str, str]] = []
    initial_reads = 0
    both_saw_empty = asyncio.Event()

    async def fake_read() -> str | None:
        nonlocal initial_reads
        snapshot = store.get(vapid.VAPID_PRIVATE_KEY_SETTING)
        if not snapshot:
            initial_reads += 1
            if initial_reads == 2:
                both_saw_empty.set()
            await both_saw_empty.wait()
        return snapshot

    async def fake_add(name: str, value: str) -> None:
        add_calls.append((name, value))
        if name not in store:
            store[name] = value

    read_mock = create_autospec(vapid.read_vapid_private_key_setting, side_effect=fake_read)
    add_mock = create_autospec(vapid.add_deployment_setting, side_effect=fake_add)
    monkeypatch.setattr(vapid, "read_vapid_private_key_setting", read_mock)
    monkeypatch.setattr(vapid, "add_deployment_setting", add_mock)

    first, second = await asyncio.gather(
        vapid.get_or_create_vapid_private_key(),
        vapid.get_or_create_vapid_private_key(),
    )
    assert first == second
    assert first == store[vapid.VAPID_PRIVATE_KEY_SETTING]
    assert len(add_calls) == 2

    # Third call hits the in-process cache without querying Postgres again.
    reads_before = read_mock.await_count
    third = await vapid.get_or_create_vapid_private_key()
    assert third == first
    assert read_mock.await_count == reads_before

    pub_raw = vapid.b64url_decode(vapid.derive_vapid_public_key(first))
    assert len(pub_raw) == 65 and pub_raw[0] == 0x04


def test_vapid_subject_uses_https_public_url_or_generic_mailto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vapid, "get_dalton_public_app_url", lambda: "https://app.example.com/")
    assert vapid.get_vapid_subject() == "https://app.example.com"

    monkeypatch.setattr(vapid, "get_dalton_public_app_url", lambda: "http://localhost:5173")
    sub = vapid.get_vapid_subject()
    assert sub.startswith("mailto:")
    assert sub == vapid.FALLBACK_VAPID_SUBJECT


# ---------------------------------------------------------------------------
# DB ownership reassignment, sorted lock keys & purge registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upsert_subscription_locks_endpoint_then_sorted_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    returned = _sample_sub("sub-1", "https://fcm.googleapis.com/fcm/send/1")
    returned["user_id"] = "u-z"
    # Prior owner "u-a" sorts before new owner "u-z".
    conn, queries = _make_autospec_db(prior_owner="u-a", returned_row=returned)

    @asynccontextmanager
    async def fake_conn():
        yield conn

    monkeypatch.setattr(web_push_db, "get_db_connection", fake_conn)
    row = await web_push_db.upsert_subscription(
        user_id="u-z",
        endpoint=returned["endpoint"],
        p256dh=returned["p256dh"],
        auth=returned["auth"],
    )
    assert row["user_id"] == "u-z"
    lock_params = [params[0] for sql, params in queries if "pg_advisory_xact_lock" in sql]
    assert lock_params == [
        advisory_key("DALTON_WEB_PUSH_ENDPOINT", returned["endpoint"]),
        advisory_key("DALTON_WEB_PUSH_USER", "u-a"),
        advisory_key("DALTON_WEB_PUSH_USER", "u-z"),
    ]
    upsert_sql = next(sql for sql, _ in queries if "ON CONFLICT (endpoint)" in sql)
    assert "user_id = EXCLUDED.user_id" in upsert_sql
    assert "p256dh = EXCLUDED.p256dh" in upsert_sql
    assert "auth = EXCLUDED.auth" in upsert_sql
    assert "last_sent_at" not in upsert_sql
    trim_sql, trim_params = queries[-1]
    assert "DELETE FROM dalton_web_push_subscriptions" in trim_sql
    assert trim_params == {"user_id": "u-z", "keep": 10}


def test_member_purge_includes_web_push_subscriptions() -> None:
    assert (
        "dalton_web_push_subscriptions",
        "user_id",
    ) in member_purge_sql._PERSONAL_IDENTITY_AND_CONFIG_TABLES_IN_ORDER


# ---------------------------------------------------------------------------
# Executor behavior
# ---------------------------------------------------------------------------


def _make_job(payload_extra: dict | None = None) -> dict:
    return {
        "hook_outbox_id": "job-1",
        "hook_type": DALTON_WEB_PUSH_HOOK,
        "attempts": 1,
        "payload": {
            "user_id": "u-1",
            "thread_id": "11111111-1111-1111-1111-111111111111",
            "workspace_id": "ws-1",
            "run_id": "run-1",
            "run_seq": 3,
            "status": "completed",
            **(payload_extra or {}),
        },
    }


def _mock_active_user(
    monkeypatch: pytest.MonkeyPatch,
    *,
    suspended: bool = False,
    unknown_account: bool = False,
    revoked: bool = False,
    member_status: str = "active",
) -> None:
    account = None if unknown_account else (NO_ORG if not suspended else None)
    standing = create_autospec(Standing, instance=True)
    standing.suspended = suspended
    standing.account = account
    monkeypatch.setattr(
        notify,
        "read_standing",
        create_autospec(notify.read_standing, side_effect=AsyncMock(return_value=standing)),
    )
    monkeypatch.setattr(
        notify,
        "is_user_access_revoked",
        create_autospec(notify.is_user_access_revoked, side_effect=AsyncMock(return_value=revoked)),
    )
    monkeypatch.setattr(
        notify,
        "check_team_member_status_live",
        create_autospec(notify.check_team_member_status_live, side_effect=AsyncMock(return_value=member_status)),
    )


def _mock_owner_matches(monkeypatch: pytest.MonkeyPatch, owner: str | None = "u-1") -> None:
    monkeypatch.setattr(
        web_push_db,
        "get_subscription_owner",
        create_autospec(web_push_db.get_subscription_owner, side_effect=AsyncMock(return_value=owner)),
    )


@pytest.mark.asyncio
async def test_execute_web_push_retry_only_resends_unsent_and_records_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub1 = _sample_sub("sub-1", "https://web.push.apple.com/1")
    sub2 = _sample_sub("sub-2", "https://fcm.googleapis.com/fcm/send/2")
    sub3 = _sample_sub("sub-3", "https://updates.push.services.mozilla.com/wpush/v2/3")

    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=[sub1, sub2, sub3])),
    )
    _mock_active_user(monkeypatch)
    _mock_owner_matches(monkeypatch, "u-1")
    monkeypatch.setattr(
        notify,
        "settle_news",
        create_autospec(
            notify.settle_news,
            side_effect=AsyncMock(
                return_value=SettleNews(notice=Notice("turn", get_product().name, "Finished"), origin="turn")
            ),
        ),
    )
    monkeypatch.setattr(notify, "get_brand_name", lambda: "Acme Research")
    creds = vapid.VapidCredentials(private_key="priv", public_key="pub", subject="https://app.example.com")
    monkeypatch.setattr(
        notify,
        "get_vapid_credentials",
        create_autospec(notify.get_vapid_credentials, side_effect=AsyncMock(return_value=creds)),
    )

    attempted: list[tuple[str, str, int]] = []

    def fake_send(*, subscription, data, vapid, ttl, topic, timeout):  # noqa: ARG001
        attempted.append((str(subscription["id"]), data, ttl))
        if subscription["id"] == "sub-2":
            return notify.WebPushOutcome.SENT, 201
        return notify.WebPushOutcome.RETRY, 503

    monkeypatch.setattr(notify, "_send_one_sync", create_autospec(notify._send_one_sync, side_effect=fake_send))
    extend_mock = create_autospec(outbox_db.extend_job_lease, side_effect=AsyncMock(return_value=True))
    add_list_mock = create_autospec(outbox_db.add_to_job_payload_list, side_effect=AsyncMock())
    monkeypatch.setattr(outbox_db, "extend_job_lease", extend_mock)
    monkeypatch.setattr(outbox_db, "add_to_job_payload_list", add_list_mock)

    with pytest.raises(notify.WebPushRetry):
        await notify.execute_web_push(_make_job({"sent_subscription_ids": ["sub-1"]}))

    assert [a[0] for a in attempted] == ["sub-2", "sub-3"]
    payload_obj = json.loads(attempted[0][1])
    assert set(payload_obj.keys()) == {"title", "body", "tag", "url"}
    assert payload_obj["title"] == "Acme Research"
    assert attempted[0][2] == notify.TTL_DEFAULT_SECONDS
    extend_mock.assert_awaited_once()
    add_list_mock.assert_awaited_once_with("job-1", "sent_subscription_ids", ["sub-2"])


@pytest.mark.asyncio
async def test_execute_web_push_records_sent_when_all_succeed_and_caps_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subs = [_sample_sub(f"sub-{i}", f"https://web.push.apple.com/{i}") for i in range(6)]
    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=subs)),
    )
    _mock_active_user(monkeypatch)
    _mock_owner_matches(monkeypatch, "u-1")
    monkeypatch.setattr(
        notify,
        "settle_news",
        create_autospec(
            notify.settle_news,
            side_effect=AsyncMock(
                return_value=SettleNews(notice=Notice("turn", "Thread", "Finished"), origin="turn")
            ),
        ),
    )
    creds = vapid.VapidCredentials(private_key="priv", public_key="pub", subject="https://app.example.com")
    monkeypatch.setattr(
        notify,
        "get_vapid_credentials",
        create_autospec(notify.get_vapid_credentials, side_effect=AsyncMock(return_value=creds)),
    )

    in_flight = 0
    max_in_flight = 0
    lock = __import__("threading").Lock()

    def fake_send(*, subscription, data, vapid, ttl, topic, timeout):  # noqa: ARG001
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            __import__("time").sleep(0.02)
            return notify.WebPushOutcome.SENT, 201
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(notify, "_send_one_sync", create_autospec(notify._send_one_sync, side_effect=fake_send))
    extend_mock = create_autospec(outbox_db.extend_job_lease, side_effect=AsyncMock(return_value=True))
    add_list_mock = create_autospec(outbox_db.add_to_job_payload_list, side_effect=AsyncMock())
    monkeypatch.setattr(outbox_db, "extend_job_lease", extend_mock)
    monkeypatch.setattr(outbox_db, "add_to_job_payload_list", add_list_mock)

    await notify.execute_web_push(_make_job())
    assert max_in_flight <= notify.MAX_CONCURRENT_SENDS == 4
    assert add_list_mock.await_count == 6


@pytest.mark.asyncio
async def test_execute_web_push_410_deletes_conditionally_and_400_does_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ts = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
    sub_gone = _sample_sub("sub-gone", "https://web.push.apple.com/gone", updated_at=ts)
    sub_bad = _sample_sub("sub-bad", "https://fcm.googleapis.com/fcm/send/bad", updated_at=ts)

    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=[sub_gone, sub_bad])),
    )
    _mock_active_user(monkeypatch)
    _mock_owner_matches(monkeypatch, "u-1")
    monkeypatch.setattr(
        notify,
        "settle_news",
        create_autospec(
            notify.settle_news,
            side_effect=AsyncMock(
                return_value=SettleNews(notice=Notice("wakeup", get_product().name, "Alert"), origin="wakeup")
            ),
        ),
    )
    creds = vapid.VapidCredentials(private_key="priv", public_key="pub", subject="https://app.example.com")
    monkeypatch.setattr(
        notify,
        "get_vapid_credentials",
        create_autospec(notify.get_vapid_credentials, side_effect=AsyncMock(return_value=creds)),
    )

    ttls: list[int] = []

    def fake_send(*, subscription, data, vapid, ttl, topic, timeout):  # noqa: ARG001
        ttls.append(ttl)
        if subscription["id"] == "sub-gone":
            return notify.WebPushOutcome.GONE, 410
        return notify.WebPushOutcome.DROP, 400

    monkeypatch.setattr(notify, "_send_one_sync", create_autospec(notify._send_one_sync, side_effect=fake_send))
    prune_mock = create_autospec(web_push_db.delete_subscription_if_unchanged, side_effect=AsyncMock(return_value=True))
    monkeypatch.setattr(web_push_db, "delete_subscription_if_unchanged", prune_mock)

    await notify.execute_web_push(_make_job({"status": "wakeup", "wakeup_id": "wake-1"}))
    assert ttls == [notify.TTL_WAKEUP_SECONDS, notify.TTL_WAKEUP_SECONDS]
    prune_mock.assert_awaited_once_with(sub_gone["endpoint"], ts)


@pytest.mark.asyncio
async def test_execute_web_push_skips_when_owner_changed_before_send(monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sample_sub("sub-1", "https://web.push.apple.com/1")
    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=[sub])),
    )
    _mock_active_user(monkeypatch)
    _mock_owner_matches(monkeypatch, "u-other")
    monkeypatch.setattr(
        notify,
        "settle_news",
        create_autospec(
            notify.settle_news,
            side_effect=AsyncMock(
                return_value=SettleNews(notice=Notice("turn", "Thread", "Finished"), origin="turn")
            ),
        ),
    )
    creds = vapid.VapidCredentials(private_key="priv", public_key="pub", subject="https://app.example.com")
    monkeypatch.setattr(
        notify,
        "get_vapid_credentials",
        create_autospec(notify.get_vapid_credentials, side_effect=AsyncMock(return_value=creds)),
    )
    send_mock = create_autospec(notify._send_one_sync)
    monkeypatch.setattr(notify, "_send_one_sync", send_mock)

    await notify.execute_web_push(_make_job())
    send_mock.assert_not_called()


@pytest.mark.asyncio
async def test_execute_web_push_retries_on_unknown_standing(monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sample_sub("sub-1", "https://web.push.apple.com/1")
    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=[sub])),
    )
    _mock_active_user(monkeypatch, unknown_account=True)
    settle_mock = create_autospec(notify.settle_news, side_effect=AsyncMock())
    monkeypatch.setattr(notify, "settle_news", settle_mock)

    with pytest.raises(notify.WebPushRetry):
        await notify.execute_web_push(_make_job())
    settle_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_web_push_skips_revoked_and_removed_user(monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sample_sub("sub-1", "https://web.push.apple.com/1")
    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=[sub])),
    )
    _mock_active_user(monkeypatch, revoked=True)
    settle_mock = create_autospec(notify.settle_news, side_effect=AsyncMock())
    monkeypatch.setattr(notify, "settle_news", settle_mock)

    await notify.execute_web_push(_make_job())
    settle_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_web_push_skips_removed_team_member(monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sample_sub("sub-1", "https://web.push.apple.com/1")
    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=[sub])),
    )
    _mock_active_user(monkeypatch, member_status="removed")
    settle_mock = create_autospec(notify.settle_news, side_effect=AsyncMock())
    monkeypatch.setattr(notify, "settle_news", settle_mock)

    await notify.execute_web_push(_make_job())
    settle_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_web_push_skips_empty_subscriptions(monkeypatch: pytest.MonkeyPatch) -> None:
    settle_mock = create_autospec(notify.settle_news, side_effect=AsyncMock())
    monkeypatch.setattr(notify, "settle_news", settle_mock)
    monkeypatch.setattr(
        web_push_db,
        "list_subscriptions",
        create_autospec(web_push_db.list_subscriptions, side_effect=AsyncMock(return_value=[])),
    )
    await notify.execute_web_push(_make_job())
    settle_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# Enqueue parity & outbox quota
# ---------------------------------------------------------------------------


def test_hook_jobs_enqueues_dalton_web_push_with_user_notification_rules() -> None:
    assert _INFLIGHT_QUOTAS[DALTON_WEB_PUSH_HOOK] == PUSH_INFLIGHT_QUOTA == 3

    jobs = build_finalize_jobs(
        run_id="run-1",
        thread_id="thread-1",
        user_id="u-1",
        workspace_id="ws-1",
        run_seq=4,
        push_enabled=False,
    )("completed")
    by_type = {j.hook_type: j for j in jobs}
    notice = by_type[USER_NOTIFICATION_HOOK]
    web = by_type[DALTON_WEB_PUSH_HOOK]
    assert web.idempotency_key == "run-1:dalton_web_push"
    assert web.ordering_key == "dalton_web_push:thread-1"
    assert web.delay_seconds == notice.delay_seconds == SETTLE_NEWS_GRACE_SECONDS
    assert web.payload == notice.payload
    assert web.payload is not notice.payload

    interrupted = {
        j.hook_type: j
        for j in build_finalize_jobs_from_run_row(
            {
                "conversation_response_id": "run-2",
                "conversation_thread_id": "thread-2",
                "run_seq": 5,
                "interrupt_reason": "approval_required",
                "metadata": {"user_id": "u-1", "workspace_id": "ws-1"},
            }
        )("interrupted")
    }
    assert interrupted[DALTON_WEB_PUSH_HOOK].delay_seconds is None
    assert interrupted[DALTON_WEB_PUSH_HOOK].payload["interrupt_reason"] == "approval_required"

    cancelled = build_finalize_jobs(
        run_id="run-3", thread_id="thread-3", user_id="u-1"
    )("cancelled")
    assert all(j.hook_type != DALTON_WEB_PUSH_HOOK for j in cancelled)

    superseded = build_finalize_jobs(
        run_id="run-4", thread_id="thread-4", user_id="u-1", superseded=True
    )("completed")
    assert all(j.hook_type != DALTON_WEB_PUSH_HOOK for j in superseded)


@pytest.mark.asyncio
async def test_wakeup_enqueue_notices_derives_dalton_web_push(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list = []

    async def fake_enqueue(conn, *, thread_id, jobs):  # noqa: ARG001
        captured.extend(jobs)

    monkeypatch.setattr(wakeups_fire, "enqueue_hooks", create_autospec(wakeups_fire.enqueue_hooks, side_effect=fake_enqueue))
    row = {
        "wakeup_id": "w-1",
        "conversation_thread_id": "thread-1",
        "user_id": "u-1",
        "created_at": datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
        "push_run_id": "run-1",
        "push_workspace_id": "ws-1",
        "push_body": "Time to check NVDA",
    }
    await wakeups_fire.enqueue_notices(None, [(row, "fire", 1)])
    web_jobs = [j for j in captured if j.hook_type == DALTON_WEB_PUSH_HOOK]
    assert len(web_jobs) == 1
    assert web_jobs[0].ordering_key == "dalton_web_push:thread-1"
    assert web_jobs[0].payload["status"] == "wakeup"
    assert web_jobs[0].payload["wake_body"] == "Time to check NVDA"
    assert "fire_snapshot" not in web_jobs[0].payload
