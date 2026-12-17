"""Unit tests for Step 1: internal card-media endpoint and Chain A/B claim attempts."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Any
from unittest.mock import create_autospec

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from harness.core.sandbox.file_version import FileStamp
from src.dalton import card_media as cm
from src.dalton import channel_deliverables as cd
from src.dalton.app import channels_router as cr
from src.dalton.capabilities import CapabilityId
from src.dalton.database import automation_notifications as auto_notify_db
from src.dalton.database import data_task_notifications as dtn_db
from src.dalton.database import weixin_multi_account as wx_db
from src.server.services.workspace_file_containment import (
    ContainedFile,
    FileTooLargeToServe,
    read_contained_sandbox_file_versioned,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 24
GIF_BYTES = b"GIF89a" + b"\x00" * 24
WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 16

RUN_UUID_1 = "11111111-1111-4111-8111-111111111111"
RUN_UUID_2 = "22222222-2222-4222-8222-222222222222"
AUTO_UUID_1 = "33333333-3333-4333-8333-333333333333"
AUTO_UUID_2 = "44444444-4444-4444-8444-444444444444"
EXEC_UUID_1 = "55555555-5555-4555-8555-555555555555"
DELIV_UUID_1 = "66666666-6666-4666-8666-666666666666"
THREAD_UUID_1 = "77777777-7777-4777-8777-777777777777"
THREAD_UUID_2 = "88888888-8888-4888-8888-888888888888"
WS_UUID_1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
WS_UUID_2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
SHA16_A = "abcdef0123456789"
SHA16_B = "9876543210fedcba"


class _InMemoryCardMediaDB:
    """Minimal in-memory relational store supporting the SQL queries used by ``card_media``."""

    def __init__(self) -> None:
        self.channel_deliveries: dict[str, dict[str, Any]] = {}
        self.notify_deliveries: list[dict[str, Any]] = []
        self.automations: dict[str, dict[str, Any]] = {}
        self.automation_executions: dict[str, dict[str, Any]] = {}
        self.conversation_threads: dict[str, dict[str, Any]] = {}
        self.conversation_responses: dict[str, dict[str, Any]] = {}
        self.lease_row: dict[str, Any] | None = None

    def make_conn(self) -> Any:
        db = self

        class _Cursor:
            def __init__(self) -> None:
                self._rows: list[dict[str, Any]] = []

            async def __aenter__(self) -> "_Cursor":
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
                norm = " ".join(sql.split())
                self._rows = []

                if "FROM dalton_channel_gateway_lease" in norm:
                    if db.lease_row is not None:
                        self._rows = [dict(db.lease_row)]
                    return

                if "FROM dalton_channel_deliveries WHERE delivery_key = %s" in norm:
                    row = db.channel_deliveries.get(str(params[0]))
                    if row is not None:
                        self._rows = [dict(row)]
                    return

                if "FROM dalton_notify_deliveries WHERE lower(execution_id) = lower(%s)" in norm:
                    target_eid = str(params[0]).lower()
                    self._rows = [
                        dict(r)
                        for r in db.notify_deliveries
                        if str(r.get("execution_id") or "").lower() == target_eid
                    ]
                    return

                if "FROM dalton_notify_deliveries d" in norm and "WHERE d.delivery_id = %s::uuid" in norm:
                    did = str(params[0]).lower()
                    for r in db.notify_deliveries:
                        if str(r.get("delivery_id") or "").lower() == did:
                            out = dict(r)
                            aid = str(r.get("automation_id") or "").lower()
                            eid = str(r.get("execution_id") or "").lower()
                            auto = db.automations.get(aid)
                            ae = db.automation_executions.get(eid)
                            out["workspace_id"] = auto.get("workspace_id") if auto else None
                            out["conversation_thread_id"] = (
                                ae.get("conversation_thread_id") if ae else None
                            )
                            self._rows = [out]
                            return
                    return

                if "FROM automations WHERE automation_id = %s::uuid" in norm:
                    auto = db.automations.get(str(params[0]).lower())
                    if auto is not None:
                        self._rows = [dict(auto)]
                    return

                if "FROM automation_executions WHERE automation_execution_id = %s::uuid" in norm:
                    ae = db.automation_executions.get(str(params[0]).lower())
                    if ae is not None:
                        self._rows = [dict(ae)]
                    return

                if "FROM conversation_threads WHERE conversation_thread_id = %s::uuid" in norm:
                    th = db.conversation_threads.get(str(params[0]).lower())
                    if th is not None:
                        self._rows = [dict(th)]
                    return

                if "FROM conversation_responses WHERE conversation_response_id = %s::uuid" in norm:
                    resp = db.conversation_responses.get(str(params[0]).lower())
                    if resp is not None:
                        self._rows = [dict(resp)]
                    return

                if "FROM conversation_responses WHERE conversation_thread_id = %s::uuid" in norm:
                    tid = str(params[0]).lower()
                    self._rows = [
                        {"replay_facts": r.get("replay_facts")}
                        for r in db.conversation_responses.values()
                        if str(r.get("thread_id") or "").lower() == tid
                        and r.get("replay_facts") is not None
                    ]
                    return

                raise AssertionError(f"Unhandled SQL in test DB: {norm}")

            async def fetchone(self) -> dict[str, Any] | None:
                return self._rows[0] if self._rows else None

            async def fetchall(self) -> list[dict[str, Any]]:
                return list(self._rows)

        class _Conn:
            def cursor(self, **kwargs: Any) -> _Cursor:
                return _Cursor()

            @asynccontextmanager
            async def transaction(self) -> Any:
                yield self

        return _Conn()


def _make_card(markdown_text: str) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "body": {
            "elements": [
                {"tag": "markdown", "content": markdown_text},
            ]
        },
    }


def _allow_all_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    req_cap = create_autospec(cm.require_channel_platform_capability, return_value=None)
    monkeypatch.setattr(cm, "require_channel_platform_capability", req_cap)
    outbound_ok = create_autospec(cm.outbound_refusal, return_value=None)
    monkeypatch.setattr(cm, "outbound_refusal", outbound_ok)


def _make_live_sandbox_stubs(
    files_by_ws: dict[str, dict[str, tuple[bytes, str | None, FileStamp | None]]],
    *,
    work_dir: str = "/home/workspace",
) -> tuple[Any, Any]:
    """Return autospec'd ``(get_live_sandbox_fn, versioned_reader_fn)``."""

    async def _get_live_sandbox(ws_id: str) -> tuple[Any | None, str | None]:
        if ws_id in files_by_ws:
            return ws_id, work_dir
        return None, None

    async def _read_versioned(
        sandbox: Any,
        absolute_path: str,
        *,
        work_dir: str,
        unless: Any = (),
    ) -> ContainedFile | None:
        ws_files = files_by_ws.get(str(sandbox), {})
        rel = absolute_path[len(work_dir.rstrip("/")) + 1 :]
        entry = ws_files.get(rel)
        if entry is None:
            return None
        data, canon_override, stamp = entry
        canonical = canon_override or f"{work_dir.rstrip('/')}/{rel}"
        return ContainedFile(
            canonical=canonical,
            size=len(data),
            content=data,
            stamp=stamp,
            settled=True,
        )

    get_sb_mock = create_autospec(_get_live_sandbox, side_effect=_get_live_sandbox)
    reader_mock = create_autospec(
        read_contained_sandbox_file_versioned, side_effect=_read_versioned
    )
    return get_sb_mock, reader_mock


# ---------------------------------------------------------------------------
# 1. Chain A & B first claim and re-claim delivery_attempt
# ---------------------------------------------------------------------------


def _parse_claim_insert_attempts(sql: str, params: tuple[Any, ...]) -> tuple[int, int]:
    """Extract ``(insert_attempt, conflict_update_attempt)`` from real INSERT SQL + bound params."""
    match = re.search(
        r"INSERT INTO dalton_channel_deliveries \(([^)]+)\)\s*VALUES \((.+?)\)\s*ON CONFLICT",
        sql,
        flags=re.IGNORECASE,
    )
    assert match is not None, f"Unexpected INSERT SQL: {sql}"
    cols = [c.strip() for c in match.group(1).split(",")]
    assert "delivery_attempt" in cols, f"Missing delivery_attempt column in INSERT: {sql}"
    attempt_idx = cols.index("delivery_attempt")

    vals: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in match.group(2):
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            vals.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        vals.append("".join(buf).strip())
    assert len(vals) == len(cols), f"Column/VALUES count mismatch: {len(cols)} vs {len(vals)}"

    attempt_expr = vals[attempt_idx]
    if attempt_expr == "%s":
        insert_attempt = int(params[sum(v.count("%s") for v in vals[:attempt_idx])])
    else:
        insert_attempt = int(attempt_expr)

    conflict_idx = sql.index("ON CONFLICT")
    update_part = sql[conflict_idx:]
    update_match = re.search(r"delivery_attempt\s*=\s*(%s|\d+)", update_part)
    assert update_match is not None, f"Missing delivery_attempt assignment in ON CONFLICT: {sql}"
    if update_match.group(1) == "%s":
        prefix_sql = sql[:conflict_idx] + update_part[: update_match.start(1)]
        update_attempt = int(params[prefix_sql.count("%s")])
    else:
        update_attempt = int(update_match.group(1))
    return insert_attempt, update_attempt


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["feishu", "weixin"])
async def test_chain_a_claim_first_and_reclaim_increments_delivery_attempt(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    """Chain A INSERT writes delivery_attempt=1; failed re-claim binds _delivery_attempt(existing)+1."""
    from src.dalton import access_tiers as access_tiers_mod
    from src.dalton import capabilities as cap_mod
    from src.config import encryption as enc_mod
    from src.dalton.data_jobs.notification_payloads import (
        DataTaskDeliveryItem,
        ResolvedDataTaskPlan,
    )

    delivery_key = dtn_db.build_data_task_item_delivery_key(
        run_id=RUN_UUID_1,
        platform=platform,
        recipient_id="ou_recipient_1",
        item_index=0,
    )
    stored_deliveries: dict[str, dict[str, Any]] = {}
    recorded_inserts: list[tuple[str, tuple[Any, ...]]] = []

    class _ClaimCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> "_ClaimCursor":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            norm = " ".join(sql.split())
            self._rows = []
            if "pg_advisory_xact_lock" in norm:
                return
            if "FROM dalton_channel_deliveries WHERE delivery_key = %s" in norm:
                row = stored_deliveries.get(str(params[0]))
                if row is not None:
                    self._rows = [dict(row)]
                return
            if "FROM dalton_channel_weixin_config" in norm:
                self._rows = [{"enabled": True, "allow_external": True}]
                return
            if "FROM dalton_channel_weixin_accounts" in norm:
                self._rows = [
                    {
                        "account_id": "99999999-9999-4999-8999-999999999999",
                        "ilink_bot_id": "bot-1",
                        "bot_generation": 1,
                        "ilink_user_id": "ou_recipient_1",
                        "status": "active",
                    }
                ]
                return
            if "INSERT INTO dalton_channel_deliveries" in norm:
                recorded_inserts.append((norm, params))
                insert_attempt, update_attempt = _parse_claim_insert_attempts(norm, params)
                dkey = str(params[0])
                if dkey in stored_deliveries:
                    stored_deliveries[dkey]["status"] = "in_flight"
                    stored_deliveries[dkey]["delivery_attempt"] = update_attempt
                    stored_deliveries[dkey]["error_code"] = None
                else:
                    stored_deliveries[dkey] = {
                        "delivery_key": dkey,
                        "kind": "data_task",
                        "user_id": str(params[1]),
                        "platform": platform,
                        "target_address": f"{platform}:@me",
                        "status": "in_flight",
                        "delivery_attempt": insert_attempt,
                        "error_code": None,
                        "weixin_account_id": "99999999-9999-4999-8999-999999999999"
                        if platform == "weixin"
                        else None,
                    }
                return

        async def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _ClaimConn:
        def cursor(self, **kwargs: Any) -> _ClaimCursor:
            return _ClaimCursor()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield self

    plan = ResolvedDataTaskPlan(
        run_id=RUN_UUID_1,
        job_key="auto:report",
        items=(
            DataTaskDeliveryItem(
                item_index=0,
                kind="feishu_card",
                text="report",
                card=_make_card("![c](charts/a.png)"),
            ),
        ),
    )
    auth_res = dtn_db.AuthorizedDataTaskTarget(
        allowed=True,
        run_id=RUN_UUID_1,
        job_key="auto:report",
        owner_user_id="user-alice",
        platform=platform,
        target_kind="dm",
        requested_target=f"{platform}:@me",
        canonical_target_address=f"{platform}:@me",
        recipient_id="ou_recipient_1",
        plan=plan,
    )

    monkeypatch.setattr(
        dtn_db,
        "_lock_saved_report_before_outer_identity",
        create_autospec(dtn_db._lock_saved_report_before_outer_identity, return_value=None),
    )
    monkeypatch.setattr(
        dtn_db,
        "_acquire_outer_identity_xact_lock",
        create_autospec(dtn_db._acquire_outer_identity_xact_lock, return_value=None),
    )
    monkeypatch.setattr(
        dtn_db,
        "_lock_weixin_account_for_key_share_in_tx",
        create_autospec(dtn_db._lock_weixin_account_for_key_share_in_tx, return_value=None),
    )
    monkeypatch.setattr(
        dtn_db,
        "_authorize_run_and_target_in_tx",
        create_autospec(dtn_db._authorize_run_and_target_in_tx, return_value=auth_res),
    )
    monkeypatch.setattr(
        dtn_db,
        "_persist_reconcile_identity_on_outer_delivery",
        create_autospec(
            dtn_db._persist_reconcile_identity_on_outer_delivery,
            return_value=dtn_db.OuterIdentityEnforcementResult(ok=True),
        ),
    )
    monkeypatch.setattr(
        cap_mod,
        "require_channel_platform_capability",
        create_autospec(cap_mod.require_channel_platform_capability, return_value=None),
    )
    monkeypatch.setattr(
        wx_db,
        "verify_gateway_epoch_in_tx",
        create_autospec(wx_db.verify_gateway_epoch_in_tx, return_value=1),
    )
    monkeypatch.setattr(
        wx_db,
        "resolve_weixin_account_context_token_in_tx",
        create_autospec(
            wx_db.resolve_weixin_account_context_token_in_tx,
            return_value=("ctx-tok", 1, False),
        ),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "check_team_member_status_live",
        create_autospec(access_tiers_mod.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "evaluate_weixin_member_access",
        create_autospec(
            access_tiers_mod.evaluate_weixin_member_access, return_value=(True, None)
        ),
    )
    monkeypatch.setattr(
        enc_mod,
        "get_encryption_key",
        create_autospec(enc_mod.get_encryption_key, return_value=b"k" * 32),
    )

    # First claim -> delivery_attempt == 1
    first = await dtn_db.authorize_and_claim_data_task_delivery(
        delivery_key=delivery_key,
        run_id=RUN_UUID_1,
        target=f"{platform}:@me",
        conn=_ClaimConn(),
    )
    assert first["claim_status"] == "claimed"
    assert first["delivery_attempt"] == 1
    assert stored_deliveries[delivery_key]["delivery_attempt"] == 1
    sql_first, params_first = recorded_inserts[0]
    first_ins, first_upd = _parse_claim_insert_attempts(sql_first, params_first)
    assert first_ins == 1
    assert first_upd == 1
    assert "delivery_attempt = %s" in sql_first
    assert "delivery_attempt + 1" not in sql_first

    # Simulate retryable failure, then re-claim -> delivery_attempt == 2
    stored_deliveries[delivery_key]["status"] = "failed"
    stored_deliveries[delivery_key]["error_code"] = "target_failed"
    second = await dtn_db.authorize_and_claim_data_task_delivery(
        delivery_key=delivery_key,
        run_id=RUN_UUID_1,
        target=f"{platform}:@me",
        conn=_ClaimConn(),
    )
    assert second["claim_status"] == "claimed"
    assert second["delivery_attempt"] == 2
    assert stored_deliveries[delivery_key]["delivery_attempt"] == 2
    sql_second, params_second = recorded_inserts[1]
    second_ins, second_upd = _parse_claim_insert_attempts(sql_second, params_second)
    assert second_ins == 1
    assert second_upd == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["feishu", "weixin"])
async def test_chain_b_claim_first_and_reclaim_increments_delivery_attempt(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    """Chain B INSERT writes delivery_attempt=1; failed re-claim binds _delivery_attempt(existing)+1."""
    from src.dalton import access_tiers as access_tiers_mod
    from src.dalton import capabilities as cap_mod
    from src.config import encryption as enc_mod

    delivery_key = auto_notify_db.automation_notify_delivery_key(DELIV_UUID_1)
    stored_deliveries: dict[str, dict[str, Any]] = {}
    recorded_inserts: list[tuple[str, tuple[Any, ...]]] = []

    class _ClaimCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> "_ClaimCursor":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            norm = " ".join(sql.split())
            self._rows = []
            if "pg_advisory_xact_lock" in norm:
                return
            if "FROM dalton_channel_deliveries WHERE delivery_key = %s" in norm:
                row = stored_deliveries.get(str(params[0]))
                if row is not None:
                    self._rows = [dict(row)]
                return
            if "FROM dalton_channel_weixin_config" in norm:
                self._rows = [{"enabled": True, "allow_external": True}]
                return
            if "FROM dalton_channel_weixin_accounts" in norm:
                self._rows = [
                    {
                        "account_id": "99999999-9999-4999-8999-999999999999",
                        "ilink_bot_id": "bot-1",
                        "bot_generation": 1,
                        "ilink_user_id": "ou_recipient_1",
                        "status": "active",
                    }
                ]
                return
            if "INSERT INTO dalton_channel_deliveries" in norm:
                recorded_inserts.append((norm, params))
                insert_attempt, update_attempt = _parse_claim_insert_attempts(norm, params)
                dkey = str(params[0])
                if dkey in stored_deliveries:
                    stored_deliveries[dkey]["status"] = "in_flight"
                    stored_deliveries[dkey]["delivery_attempt"] = update_attempt
                    stored_deliveries[dkey]["error_code"] = None
                else:
                    stored_deliveries[dkey] = {
                        "delivery_key": dkey,
                        "kind": "automation_notify",
                        "user_id": str(params[1]),
                        "platform": platform,
                        "target_address": f"{platform}:@me",
                        "status": "in_flight",
                        "delivery_attempt": insert_attempt,
                        "error_code": None,
                        "weixin_account_id": "99999999-9999-4999-8999-999999999999"
                        if platform == "weixin"
                        else None,
                    }
                return

        async def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _ClaimConn:
        def cursor(self, **kwargs: Any) -> _ClaimCursor:
            return _ClaimCursor()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield self

    plan_dict = {
        "authorized": True,
        "platform": platform,
        "requested_target": f"{platform}:@me",
        "canonical_target_address": f"{platform}:@me",
        "recipient_id": "ou_recipient_1",
        "owner_user_id": "user-alice",
    }

    monkeypatch.setattr(
        auto_notify_db,
        "_lock_weixin_account_for_key_share_in_tx",
        create_autospec(
            auto_notify_db._lock_weixin_account_for_key_share_in_tx, return_value=None
        ),
    )
    monkeypatch.setattr(
        auto_notify_db,
        "_load_delivery_row",
        create_autospec(auto_notify_db._load_delivery_row, return_value={"delivery_id": DELIV_UUID_1}),
    )
    monkeypatch.setattr(
        auto_notify_db,
        "decide_automation_notification_plan",
        create_autospec(
            auto_notify_db.decide_automation_notification_plan, return_value=plan_dict
        ),
    )
    monkeypatch.setattr(
        cap_mod,
        "require_channel_platform_capability",
        create_autospec(cap_mod.require_channel_platform_capability, return_value=None),
    )
    monkeypatch.setattr(
        wx_db,
        "verify_gateway_epoch_in_tx",
        create_autospec(wx_db.verify_gateway_epoch_in_tx, return_value=1),
    )
    monkeypatch.setattr(
        wx_db,
        "resolve_weixin_account_context_token_in_tx",
        create_autospec(
            wx_db.resolve_weixin_account_context_token_in_tx,
            return_value=("ctx-tok", 1, False),
        ),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "check_team_member_status_live",
        create_autospec(access_tiers_mod.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "evaluate_weixin_member_access",
        create_autospec(
            access_tiers_mod.evaluate_weixin_member_access, return_value=(True, None)
        ),
    )
    monkeypatch.setattr(
        enc_mod,
        "get_encryption_key",
        create_autospec(enc_mod.get_encryption_key, return_value=b"k" * 32),
    )

    first = await auto_notify_db.authorize_and_claim_automation_notify_delivery(
        delivery_key=delivery_key,
        conn=_ClaimConn(),
    )
    assert first["claim_status"] == "claimed"
    assert first["delivery_attempt"] == 1
    assert stored_deliveries[delivery_key]["delivery_attempt"] == 1
    sql_first, params_first = recorded_inserts[0]
    first_ins, first_upd = _parse_claim_insert_attempts(sql_first, params_first)
    assert first_ins == 1
    assert first_upd == 1
    assert "delivery_attempt = %s" in sql_first
    assert "delivery_attempt + 1" not in sql_first

    stored_deliveries[delivery_key]["status"] = "failed"
    stored_deliveries[delivery_key]["error_code"] = "target_failed"
    second = await auto_notify_db.authorize_and_claim_automation_notify_delivery(
        delivery_key=delivery_key,
        conn=_ClaimConn(),
    )
    assert second["claim_status"] == "claimed"
    assert second["delivery_attempt"] == 2
    assert stored_deliveries[delivery_key]["delivery_attempt"] == 2
    sql_second, params_second = recorded_inserts[1]
    second_ins, second_upd = _parse_claim_insert_attempts(sql_second, params_second)
    assert second_ins == 1
    assert second_upd == 2


# ---------------------------------------------------------------------------
# 2. Positive reads across Chains A, B, and C
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chain_a_automation_report_reads_workspace_and_response_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chain A (automation_report) reads workspace images (inline/deeplink/ref/HTML) and response images."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = dtn_db.build_data_task_item_delivery_key(
        run_id=EXEC_UUID_1, platform="feishu", recipient_id="oc_group_1", item_index=0
    )
    resp_key = f"private-media/response-images/{THREAD_UUID_1}/{SHA16_A}/plot.png"
    md = (
        "![inline](charts/rev_(Q3).png)\n"
        f"![deep](https://app.example.com/chat/t/{THREAD_UUID_1}?file=charts%2Fdeep.webp)\n"
        "![refimg][fig1]\n"
        '<img alt="同比 > 20%" src="charts/html.jpg">\n'
        f"![sess]({resp_key})\n\n"
        "[fig1]: charts/ref.gif\n"
    )
    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": "data_task",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": EXEC_UUID_1,
        "execution_id": EXEC_UUID_1,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_group_1",
        "status": "in_flight",
        "delivery_attempt": 2,
    }
    db.notify_deliveries.append(
        {
            "delivery_id": DELIV_UUID_1,
            "execution_id": EXEC_UUID_1,
            "automation_id": AUTO_UUID_1,
            "user_id": "user-alice",
            "channel": "feishu",
            "target": "feishu:chat:oc_group_1",
            "payload_json": {
                "source": "automation_report",
                "first_execution_id": EXEC_UUID_1,
                "automation_id": AUTO_UUID_1,
                "reconcile_delivery_keys": [dkey],
                "cards": [_make_card(md)],
            },
        }
    )
    db.automations[AUTO_UUID_1] = {"automation_id": AUTO_UUID_1, "workspace_id": WS_UUID_1}
    db.automation_executions[EXEC_UUID_1] = {
        "automation_execution_id": EXEC_UUID_1,
        "conversation_thread_id": THREAD_UUID_1,
    }
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "replay_facts": {"images": {"plot": resp_key}},
    }

    get_sb, reader = _make_live_sandbox_stubs(
        {
            WS_UUID_1: {
                "charts/rev_(Q3).png": (PNG_BYTES, None, None),
                "charts/deep.webp": (WEBP_BYTES, None, None),
                "charts/ref.gif": (GIF_BYTES, None, None),
                "charts/html.jpg": (JPG_BYTES, None, None),
            }
        }
    )
    read_priv = create_autospec(
        cm.read_controlled_object_bytes,
        side_effect=lambda k: PNG_BYTES if k == resp_key else None,
    )

    for req_path, expected_bytes, expected_mime in [
        ("charts/rev_(Q3).png?v=1#top", PNG_BYTES, "image/png"),
        ("charts/deep.webp", WEBP_BYTES, "image/webp"),
        ("charts/ref.gif", GIF_BYTES, "image/gif"),
        ("charts/html.jpg", JPG_BYTES, "image/jpeg"),
        (f"{resp_key}?ignored=1", PNG_BYTES, "image/png"),
    ]:
        data, mime, _fname = await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=2,
            path=req_path,
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
            read_private_media_fn=read_priv,
        )
        assert data == expected_bytes
        assert mime == expected_mime


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["regular", "home", "origin_automation"])
async def test_chain_a_card_push_resolves_workspace_from_db_authority(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Chain A (card_push) handles regular thread, Home thread, and origin_automation_id resume."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = dtn_db.build_data_task_item_delivery_key(
        run_id=RUN_UUID_1, platform="feishu", recipient_id="oc_group_1", item_index=0
    )
    home_ws_id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    monkeypatch.setattr(
        cm,
        "get_home_workspace_id",
        create_autospec(cm.get_home_workspace_id, return_value=home_ws_id),
    )

    payload: dict[str, Any] = {
        "source": "card_push",
        "push_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "sender_user_id": "user-alice",
        # Spoofed workspace_id in payload must be ignored in favor of DB authority.
        "workspace_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        "reconcile_delivery_keys": [dkey],
        "cards": [_make_card("![chart](charts/push.png)")],
    }
    outer_auto_id: str | None = None
    if mode == "regular":
        db.conversation_threads[THREAD_UUID_1] = {
            "workspace_id": WS_UUID_1,
            "user_id": "user-alice",
        }
        expected_ws = WS_UUID_1
    elif mode == "home":
        db.conversation_threads[THREAD_UUID_1] = {
            "workspace_id": None,
            "user_id": "user-alice",
        }
        expected_ws = home_ws_id
    else:
        outer_auto_id = AUTO_UUID_1
        payload["origin_automation_id"] = AUTO_UUID_1
        db.automations[AUTO_UUID_1] = {
            "automation_id": AUTO_UUID_1,
            "workspace_id": WS_UUID_2,
        }
        expected_ws = WS_UUID_2

    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": "data_task",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": RUN_UUID_1,
        "execution_id": RUN_UUID_1,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_group_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.notify_deliveries.append(
        {
            "delivery_id": DELIV_UUID_1,
            "execution_id": RUN_UUID_1,
            "automation_id": outer_auto_id,
            "user_id": "user-alice",
            "channel": "feishu",
            "target": "feishu:chat:oc_group_1",
            "payload_json": payload,
        }
    )

    get_sb, reader = _make_live_sandbox_stubs(
        {expected_ws: {"charts/push.png": (PNG_BYTES, None, None)}}
    )
    data, mime, fname = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=1,
        path="charts/push.png",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
    )
    assert data == PNG_BYTES
    assert mime == "image/png"
    assert fname == "push.png"
    get_sb.assert_awaited_once_with(expected_ws)


@pytest.mark.asyncio
async def test_chain_b_automation_completion_two_stage_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chain B resolves notify row via delivery_id=claim.execution_id, then execution & workspace."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = auto_notify_db.automation_notify_delivery_key(DELIV_UUID_1)
    resp_key = f"private-media/response-images/{THREAD_UUID_1}/{SHA16_A}/summary.png"
    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": "automation_notify",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": DELIV_UUID_1,
        "execution_id": DELIV_UUID_1,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_group_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.notify_deliveries.append(
        {
            "delivery_id": DELIV_UUID_1,
            "execution_id": EXEC_UUID_1,
            "automation_id": AUTO_UUID_1,
            "user_id": "user-alice",
            "payload_json": {
                "source": "automation_completion",
                "card": _make_card(f"![ws](charts/out.png)\n![resp]({resp_key})"),
            },
        }
    )
    db.automations[AUTO_UUID_1] = {"automation_id": AUTO_UUID_1, "workspace_id": WS_UUID_1}
    db.automation_executions[EXEC_UUID_1] = {
        "automation_execution_id": EXEC_UUID_1,
        "conversation_thread_id": THREAD_UUID_1,
    }
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "replay_facts": {"images_by_message": {"m1": {"summary": resp_key}}},
    }

    get_sb, reader = _make_live_sandbox_stubs(
        {WS_UUID_1: {"charts/out.png": (PNG_BYTES, None, None)}}
    )
    read_priv = create_autospec(
        cm.read_controlled_object_bytes,
        side_effect=lambda k: PNG_BYTES if k == resp_key else None,
    )

    ws_data, ws_mime, _ = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=1,
        path="charts/out.png",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
        read_private_media_fn=read_priv,
    )
    assert ws_data == PNG_BYTES
    assert ws_mime == "image/png"

    resp_data, resp_mime, _ = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=1,
        path=resp_key,
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
        read_private_media_fn=read_priv,
    )
    assert resp_data == PNG_BYTES
    assert resp_mime == "image/png"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent_send", "fallback"])
async def test_chain_c_reads_unregistered_workspace_chart_and_verifies_filestamp_when_present(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """Chain C serves unregistered ExecuteCode charts and enforces FileStamp/sha256 when recorded."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = f"{RUN_UUID_1}:tc_1" if kind == "agent_send" else f"fallback:{RUN_UUID_1}:imgfix"
    good_stamp = FileStamp(size=len(PNG_BYTES), mtime="1700000000.123456", ctime="1700000000.123456", inode="42")
    bad_stamp = FileStamp(size=len(PNG_BYTES), mtime="1700000999.000000", ctime="1700000999.000000", inode="99")
    good_sha = hashlib.sha256(PNG_BYTES).hexdigest()

    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": kind,
        "user_id": "user-alice",
        "thread_id": THREAD_UUID_1,
        "run_id": RUN_UUID_1,
        "execution_id": None,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_group_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.conversation_threads[THREAD_UUID_1] = {
        "workspace_id": WS_UUID_1,
        "user_id": "user-alice",
    }
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "metadata": {
            "turn_deliverables": [
                {
                    "workspace_id": WS_UUID_1,
                    "path": "charts/stamped.png",
                    "size": len(PNG_BYTES),
                    "sha256": good_sha,
                    "stamp": {
                        "size": good_stamp.size,
                        "mtime": good_stamp.mtime,
                        "ctime": good_stamp.ctime,
                        "inode": good_stamp.inode,
                    },
                },
                {
                    "workspace_id": WS_UUID_1,
                    "path": "charts/tampered.png",
                    "size": len(PNG_BYTES),
                    "sha256": good_sha,
                    "stamp": {
                        "size": good_stamp.size,
                        "mtime": good_stamp.mtime,
                        "ctime": good_stamp.ctime,
                        "inode": good_stamp.inode,
                    },
                },
            ]
        },
        "replay_facts": {
            "images": {
                "a": f"private-media/response-images/{THREAD_UUID_1}/{SHA16_A}/cap.png"
            }
        },
    }

    get_sb, reader = _make_live_sandbox_stubs(
        {
            WS_UUID_1: {
                "charts/exec_only.png": (PNG_BYTES, None, None),
                "charts/stamped.png": (PNG_BYTES, None, good_stamp),
                "charts/tampered.png": (PNG_BYTES, None, bad_stamp),
            }
        }
    )

    # Unregistered workspace chart succeeds.
    data, mime, _ = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=1,
        path="charts/exec_only.png",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
    )
    assert data == PNG_BYTES
    assert mime == "image/png"

    # Matching FileStamp succeeds.
    data_s, _, _ = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=1,
        path="charts/stamped.png",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
    )
    assert data_s == PNG_BYTES

    # Tampered FileStamp raises 409.
    with pytest.raises(HTTPException) as exc_info:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/tampered.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_chain_c_offline_backup_when_stopped_verifies_filestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When sandbox is confirmed stopped, offline backup serves valid image and blocks mtime tamper."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = f"{RUN_UUID_1}:tc_off"
    good_sha = hashlib.sha256(PNG_BYTES).hexdigest()
    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": "agent_send",
        "user_id": "user-alice",
        "thread_id": THREAD_UUID_1,
        "run_id": RUN_UUID_1,
        "execution_id": None,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_group_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.conversation_threads[THREAD_UUID_1] = {"workspace_id": WS_UUID_1, "user_id": "user-alice"}
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "metadata": {
            "turn_deliverables": [
                {
                    "workspace_id": WS_UUID_1,
                    "path": "charts/off.png",
                    "size": len(PNG_BYTES),
                    "sha256": good_sha,
                    "stamp": {"size": len(PNG_BYTES), "mtime": "1700000000.500000", "ctime": "1", "inode": "1"},
                }
            ]
        },
        "replay_facts": None,
    }

    async def _stopped_sandbox(ws_id: str) -> tuple[Any | None, str | None]:
        return None, None

    get_sb = create_autospec(_stopped_sandbox, side_effect=_stopped_sandbox)

    # Matching offline backup succeeds.
    ok_backup = create_autospec(
        cd.read_offline_backup,
        return_value={
            "file_size": len(PNG_BYTES),
            "content_hash": good_sha,
            "mtime_ns": 1700000000_500000_000,
            "content": PNG_BYTES,
        },
    )
    data, _, _ = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=1,
        path="charts/off.png",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        offline_backup_reader_fn=ok_backup,
    )
    assert data == PNG_BYTES

    # Mismatched offline mtime raises 409.
    bad_backup = create_autospec(
        cd.read_offline_backup,
        return_value={
            "file_size": len(PNG_BYTES),
            "content_hash": good_sha,
            "mtime_ns": 1700000999_000000_000,
            "content": PNG_BYTES,
        },
    )
    with pytest.raises(HTTPException) as exc_info:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/off.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            offline_backup_reader_fn=bad_backup,
        )
    assert exc_info.value.status_code == 409


# ---------------------------------------------------------------------------
# 3. Authorization & Rejection Matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rejection_matrix_substituted_delivery_keys_and_non_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matrix ①: substituting another in_flight delivery_key or a completed delivery_key is rejected."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    # Delivery 1 owns WS_UUID_1 + THREAD_UUID_1 + charts/secret.png
    dkey_1 = dtn_db.build_data_task_item_delivery_key(
        run_id=RUN_UUID_1, platform="feishu", recipient_id="oc_1", item_index=0
    )
    # Delivery 2 is ANOTHER active in_flight delivery owning WS_UUID_2 + THREAD_UUID_2 + charts/other.png
    dkey_2 = dtn_db.build_data_task_item_delivery_key(
        run_id=RUN_UUID_2, platform="feishu", recipient_id="oc_2", item_index=0
    )
    # Delivery 3 is already sent (not in_flight)
    dkey_sent = f"{RUN_UUID_1}:done"

    resp_key_1 = f"private-media/response-images/{THREAD_UUID_1}/{SHA16_A}/priv.png"
    db.channel_deliveries[dkey_1] = {
        "delivery_key": dkey_1,
        "kind": "data_task",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": RUN_UUID_1,
        "execution_id": RUN_UUID_1,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.channel_deliveries[dkey_2] = {
        "delivery_key": dkey_2,
        "kind": "data_task",
        "user_id": "user-bob",
        "thread_id": None,
        "run_id": RUN_UUID_2,
        "execution_id": RUN_UUID_2,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_2",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.channel_deliveries[dkey_sent] = {
        "delivery_key": dkey_sent,
        "kind": "agent_send",
        "user_id": "user-alice",
        "thread_id": THREAD_UUID_1,
        "run_id": RUN_UUID_1,
        "execution_id": None,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "sent",
        "delivery_attempt": 1,
    }
    db.notify_deliveries.extend(
        [
            {
                "delivery_id": DELIV_UUID_1,
                "execution_id": RUN_UUID_1,
                "automation_id": AUTO_UUID_1,
                "user_id": "user-alice",
                "payload_json": {
                    "source": "automation_report",
                    "reconcile_delivery_keys": [dkey_1],
                    "cards": [_make_card(f"![a](charts/secret.png)\n![b]({resp_key_1})")],
                },
            },
            {
                "delivery_id": "66666666-6666-4666-8666-666666666662",
                "execution_id": RUN_UUID_2,
                "automation_id": AUTO_UUID_2,
                "user_id": "user-bob",
                "payload_json": {
                    "source": "automation_report",
                    "reconcile_delivery_keys": [dkey_2],
                    "cards": [_make_card("![other](charts/other.png)")],
                },
            },
        ]
    )
    db.automations[AUTO_UUID_1] = {"automation_id": AUTO_UUID_1, "workspace_id": WS_UUID_1}
    db.automations[AUTO_UUID_2] = {"automation_id": AUTO_UUID_2, "workspace_id": WS_UUID_2}
    db.automation_executions[RUN_UUID_1] = {
        "automation_execution_id": RUN_UUID_1,
        "conversation_thread_id": THREAD_UUID_1,
    }
    db.automation_executions[RUN_UUID_2] = {
        "automation_execution_id": RUN_UUID_2,
        "conversation_thread_id": THREAD_UUID_2,
    }

    get_sb, reader = _make_live_sandbox_stubs(
        {WS_UUID_1: {"charts/secret.png": (PNG_BYTES, None, None)}}
    )

    # Using dkey_2 to read dkey_1's workspace image -> rejected (404 unreferenced in dkey_2's card)
    with pytest.raises(HTTPException) as exc_ws:
        await cm.download_card_media(
            delivery_key=dkey_2,
            delivery_attempt=1,
            path="charts/secret.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_ws.value.status_code == 404

    # Using dkey_2 to read dkey_1's session image -> rejected (403 thread mismatch)
    with pytest.raises(HTTPException) as exc_resp:
        await cm.download_card_media(
            delivery_key=dkey_2,
            delivery_attempt=1,
            path=resp_key_1,
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_resp.value.status_code == 403

    # Completed (sent) delivery_key -> 403
    with pytest.raises(HTTPException) as exc_sent:
        await cm.download_card_media(
            delivery_key=dkey_sent,
            delivery_attempt=1,
            path="charts/secret.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_sent.value.status_code == 403


@pytest.mark.asyncio
async def test_rejection_matrix_unreferenced_file_in_same_workspace_returns_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matrix ②: Chain A/B same-workspace file not referenced as an image in persisted card -> 404."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey_b = auto_notify_db.automation_notify_delivery_key(DELIV_UUID_1)
    # Plain text link (no `!`) and fenced code example must NOT grant image access.
    card_md = (
        "![allowed](charts/shown.png)\n"
        "[plain link](charts/plain_link.png)\n"
        "```\n![in_code](charts/in_code.png)\n```\n"
    )
    db.channel_deliveries[dkey_b] = {
        "delivery_key": dkey_b,
        "kind": "automation_notify",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": DELIV_UUID_1,
        "execution_id": DELIV_UUID_1,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.notify_deliveries.append(
        {
            "delivery_id": DELIV_UUID_1,
            "execution_id": EXEC_UUID_1,
            "automation_id": AUTO_UUID_1,
            "user_id": "user-alice",
            "payload_json": {
                "source": "automation_completion",
                "card": _make_card(card_md),
            },
        }
    )
    db.automations[AUTO_UUID_1] = {"automation_id": AUTO_UUID_1, "workspace_id": WS_UUID_1}
    db.automation_executions[EXEC_UUID_1] = {
        "automation_execution_id": EXEC_UUID_1,
        "conversation_thread_id": THREAD_UUID_1,
    }
    get_sb, reader = _make_live_sandbox_stubs(
        {
            WS_UUID_1: {
                "charts/shown.png": (PNG_BYTES, None, None),
                "charts/unreferenced.png": (PNG_BYTES, None, None),
                "charts/plain_link.png": (PNG_BYTES, None, None),
                "charts/in_code.png": (PNG_BYTES, None, None),
            }
        }
    )

    for unref in ("charts/unreferenced.png", "charts/plain_link.png", "charts/in_code.png"):
        with pytest.raises(HTTPException) as exc_info:
            await cm.download_card_media(
                delivery_key=dkey_b,
                delivery_attempt=1,
                path=unref,
                conn=db.make_conn(),
                get_live_sandbox_fn=get_sb,
                versioned_reader_fn=reader,
            )
        assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_rejection_matrix_stale_attempt_and_gateway_epoch_compatibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matrix ③④: old attempt -> 409; outgoing without X-Gateway-Epoch -> 200; stale epoch -> 409."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = f"{RUN_UUID_1}:tc_epoch"
    now = datetime.now(timezone.utc)
    db.lease_row = {
        "epoch": 7,
        "expires_at": now + timedelta(minutes=5),
        "db_now": now,
    }
    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": "agent_send",
        "user_id": "user-alice",
        "thread_id": THREAD_UUID_1,
        "run_id": RUN_UUID_1,
        "execution_id": None,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 2,
    }
    db.conversation_threads[THREAD_UUID_1] = {"workspace_id": WS_UUID_1, "user_id": "user-alice"}
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "metadata": {},
        "replay_facts": None,
    }
    get_sb, reader = _make_live_sandbox_stubs(
        {WS_UUID_1: {"charts/a.png": (PNG_BYTES, None, None)}}
    )

    # Stale attempt (1 vs current 2) -> 409
    with pytest.raises(HTTPException) as exc_old:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/a.png",
            gateway_epoch=None,
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_old.value.status_code == 409

    # Outgoing gateway omitting X-Gateway-Epoch -> succeeds
    data_out, _, _ = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=2,
        path="charts/a.png",
        gateway_epoch=None,
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
    )
    assert data_out == PNG_BYTES

    # Explicit matching X-Gateway-Epoch -> succeeds
    data_ep, _, _ = await cm.download_card_media(
        delivery_key=dkey,
        delivery_attempt=2,
        path="charts/a.png",
        gateway_epoch="7",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
    )
    assert data_ep == PNG_BYTES

    # Explicit stale X-Gateway-Epoch -> 409
    with pytest.raises(HTTPException) as exc_stale:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=2,
            path="charts/a.png",
            gateway_epoch="6",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_stale.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_path",
    [
        "../other_ws/a.png",
        "/home/workspace/charts/a.png",
        "/api/v1/dalton/workspace-files/download?dl_token=tok123",
        "https://app.example.com/api/v1/dalton/workspace-files/download?dl_token=tok123",
        "/api/v1/public/shared/sharetok123/media/a.png",
        "https://app.example.com/api/v1/public/shared/sharetok123/media/a.png",
        f"/api/v1/threads/{THREAD_UUID_1}/media/mediatok123",
        f"https://app.example.com/api/v1/threads/{THREAD_UUID_1}/media/mediatok123",
        "https://evil.example.com/a.png",
        "charts/a.tiff",
        "charts/a.tif",
        "charts/a.ico",
        "charts/a.bmp",
        "charts/a.svg",
        "charts/a.pdf",
        ".git/config.png",
        "private-media/attachments/u1/a.png",
        "//[",
        "http://[invalid",
    ],
)
async def test_rejection_matrix_paths_tickets_and_disallowed_extensions(
    monkeypatch: pytest.MonkeyPatch,
    bad_path: str,
) -> None:
    """Matrix ⑤: traversal, absolute paths, ticket URLs, third-party URLs, disallowed exts -> 403."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    with pytest.raises(HTTPException) as exc_info:
        await cm.download_card_media(
            delivery_key=f"{RUN_UUID_1}:tc",
            delivery_attempt=1,
            path=bad_path,
            conn=db.make_conn(),
        )
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_rejection_matrix_symlink_escape_size_limit_magic_bytes_and_thread_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matrix ⑤: symlink escape/ext -> 403, >10 MiB -> 413, magic mismatch -> 409, thread mismatch -> 403."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = f"{RUN_UUID_1}:tc_sec"
    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": "agent_send",
        "user_id": "user-alice",
        "thread_id": THREAD_UUID_1,
        "run_id": RUN_UUID_1,
        "execution_id": None,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.conversation_threads[THREAD_UUID_1] = {"workspace_id": WS_UUID_1, "user_id": "user-alice"}
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "metadata": {},
        "replay_facts": {
            "images": {
                "big": f"private-media/response-images/{THREAD_UUID_1}/{SHA16_A}/huge.png"
            }
        },
    }

    oversized = b"\x89PNG\r\n\x1a\n" + b"\x00" * (cm.CARD_MEDIA_MAX_BYTES + 1)
    get_sb, reader = _make_live_sandbox_stubs(
        {
            WS_UUID_1: {
                "charts/escape.png": (PNG_BYTES, "/etc/passwd", None),
                "charts/ok.png": (PNG_BYTES, "/home/workspace/private/salary.png", None),
                "charts/space.png": (PNG_BYTES, "/home/workspace/charts/space.png ", None),
                "charts/symlink_svg.png": (PNG_BYTES, "/home/workspace/charts/real.svg", None),
                "charts/huge.png": (oversized, None, None),
                "charts/fake.png": (b"<html>not a png</html>", None, None),
            }
        }
    )

    # Symlink escaping workspace -> 403
    with pytest.raises(HTTPException) as exc_esc:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/escape.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_esc.value.status_code == 403

    # Symlink to another image in same workspace (charts/ok.png -> private/salary.png) -> 403
    with pytest.raises(HTTPException) as exc_same_ws_symlink:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/ok.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_same_ws_symlink.value.status_code == 403

    # Symlink to a sibling whose name differs only by trailing whitespace -> 403
    with pytest.raises(HTTPException) as exc_ws_suffix:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/space.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_ws_suffix.value.status_code == 403

    # Symlink resolving to disallowed extension (.svg) -> 403
    with pytest.raises(HTTPException) as exc_svg:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/symlink_svg.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_svg.value.status_code == 403

    # Workspace file > 10 MiB -> 413
    with pytest.raises(HTTPException) as exc_big:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/huge.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_big.value.status_code == 413

    # FileTooLargeToServe from sandbox reader -> 413
    too_large_reader = create_autospec(
        read_contained_sandbox_file_versioned,
        side_effect=FileTooLargeToServe("/home/workspace/charts/huge.png", 99_999_999),
    )
    with pytest.raises(HTTPException) as exc_exec_big:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/huge.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=too_large_reader,
        )
    assert exc_exec_big.value.status_code == 413

    # Private media > 10 MiB detected via HEAD/object_size before download -> 413 without reading bytes
    big_priv_size = create_autospec(
        cm._controlled_object_size, return_value=cm.CARD_MEDIA_MAX_BYTES + 1
    )
    big_priv_reader = create_autospec(cm.read_controlled_object_bytes, return_value=oversized)
    with pytest.raises(HTTPException) as exc_priv_head_big:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path=f"private-media/response-images/{THREAD_UUID_1}/{SHA16_A}/huge.png",
            conn=db.make_conn(),
            read_private_media_fn=big_priv_reader,
            private_media_size_fn=big_priv_size,
        )
    assert exc_priv_head_big.value.status_code == 413
    big_priv_reader.assert_not_called()

    # Private media > 10 MiB when object_size unavailable (e.g. OSS) -> 413 after read
    unknown_priv_size = create_autospec(cm._controlled_object_size, return_value=None)
    with pytest.raises(HTTPException) as exc_priv_big:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path=f"private-media/response-images/{THREAD_UUID_1}/{SHA16_A}/huge.png",
            conn=db.make_conn(),
            read_private_media_fn=big_priv_reader,
            private_media_size_fn=unknown_priv_size,
        )
    assert exc_priv_big.value.status_code == 413

    # Magic bytes mismatch -> 409
    with pytest.raises(HTTPException) as exc_magic:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/fake.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_magic.value.status_code == 409

    # Mismatched thread_id in private-media -> 403
    with pytest.raises(HTTPException) as exc_tid:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path=f"private-media/response-images/{THREAD_UUID_2}/{SHA16_B}/other.png",
            conn=db.make_conn(),
        )
    assert exc_tid.value.status_code == 403


@pytest.mark.asyncio
async def test_rejection_matrix_outbound_guards_and_private_group_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outbound refusal on Chain A/B and colleague_outbound_guard on Chain C both return 403."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()

    # Chain B personal_private_group_notice -> 403
    dkey_notice = auto_notify_db.automation_notify_delivery_key(DELIV_UUID_1)
    db.channel_deliveries[dkey_notice] = {
        "delivery_key": dkey_notice,
        "kind": "automation_notify",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": DELIV_UUID_1,
        "execution_id": DELIV_UUID_1,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.notify_deliveries.append(
        {
            "delivery_id": DELIV_UUID_1,
            "execution_id": EXEC_UUID_1,
            "automation_id": AUTO_UUID_1,
            "user_id": "user-alice",
            "payload_json": {
                "source": "automation_completion",
                "personal_private_group_notice": True,
                "card": _make_card("![x](charts/a.png)"),
            },
        }
    )
    with pytest.raises(HTTPException) as exc_notice:
        await cm.download_card_media(
            delivery_key=dkey_notice,
            delivery_attempt=1,
            path="charts/a.png",
            conn=db.make_conn(),
        )
    assert exc_notice.value.status_code == 403

    # Chain C colleague_outbound_guard -> 403
    dkey_c = f"{RUN_UUID_1}:tc_blocked"
    db.channel_deliveries[dkey_c] = {
        "delivery_key": dkey_c,
        "kind": "agent_send",
        "user_id": "user-alice",
        "thread_id": THREAD_UUID_1,
        "run_id": RUN_UUID_1,
        "execution_id": None,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "metadata": {"colleague_outbound_blocked": True},
        "replay_facts": None,
    }
    with pytest.raises(HTTPException) as exc_blocked:
        await cm.download_card_media(
            delivery_key=dkey_c,
            delivery_attempt=1,
            path="charts/a.png",
            conn=db.make_conn(),
        )
    assert exc_blocked.value.status_code == 403


@pytest.mark.asyncio
async def test_deep_link_non_uuid_segment_or_missing_bound_thread_is_skipped_without_failing_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-UUID /chat/t/<seg>?file= and reports without a bound thread skip that link but keep valid images."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey_handle = dtn_db.build_data_task_item_delivery_key(
        run_id=EXEC_UUID_1, platform="feishu", recipient_id="oc_1", item_index=0
    )
    dkey_no_tid = dtn_db.build_data_task_item_delivery_key(
        run_id=RUN_UUID_2, platform="feishu", recipient_id="oc_2", item_index=0
    )

    db.channel_deliveries[dkey_handle] = {
        "delivery_key": dkey_handle,
        "kind": "data_task",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": EXEC_UUID_1,
        "execution_id": EXEC_UUID_1,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.channel_deliveries[dkey_no_tid] = {
        "delivery_key": dkey_no_tid,
        "kind": "data_task",
        "user_id": "user-alice",
        "thread_id": None,
        "run_id": RUN_UUID_2,
        "execution_id": RUN_UUID_2,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_2",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.notify_deliveries.extend(
        [
            {
                "delivery_id": DELIV_UUID_1,
                "execution_id": EXEC_UUID_1,
                "automation_id": AUTO_UUID_1,
                "user_id": "user-alice",
                "payload_json": {
                    "source": "automation_report",
                    "reconcile_delivery_keys": [dkey_handle],
                    "cards": [
                        _make_card(
                            "![handle](https://app.example.com/chat/t/not-a-uuid-handle?file=charts%2Fhandle.png)\n"
                            "![valid](charts/ok.png)"
                        )
                    ],
                },
            },
            {
                "delivery_id": "66666666-6666-4666-8666-666666666669",
                "execution_id": RUN_UUID_2,
                "automation_id": AUTO_UUID_1,
                "user_id": "user-alice",
                "payload_json": {
                    "source": "automation_report",
                    "reconcile_delivery_keys": [dkey_no_tid],
                    "cards": [
                        _make_card(
                            f"![no_tid](https://app.example.com/chat/t/{THREAD_UUID_1}?file=charts%2Fno_tid.png)\n"
                            "![valid](charts/ok.png)"
                        )
                    ],
                },
            },
        ]
    )
    db.automations[AUTO_UUID_1] = {"automation_id": AUTO_UUID_1, "workspace_id": WS_UUID_1}
    db.automation_executions[EXEC_UUID_1] = {
        "automation_execution_id": EXEC_UUID_1,
        "conversation_thread_id": THREAD_UUID_1,
    }
    db.automation_executions[RUN_UUID_2] = {
        "automation_execution_id": RUN_UUID_2,
        "conversation_thread_id": None,
    }

    get_sb, reader = _make_live_sandbox_stubs(
        {
            WS_UUID_1: {
                "charts/handle.png": (PNG_BYTES, None, None),
                "charts/no_tid.png": (PNG_BYTES, None, None),
                "charts/ok.png": (PNG_BYTES, None, None),
            }
        }
    )

    # Non-UUID segment link is skipped -> 404; valid sibling image in same card -> 200.
    with pytest.raises(HTTPException) as exc_handle:
        await cm.download_card_media(
            delivery_key=dkey_handle,
            delivery_attempt=1,
            path="charts/handle.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_handle.value.status_code == 404
    ok_bytes_1, _, _ = await cm.download_card_media(
        delivery_key=dkey_handle,
        delivery_attempt=1,
        path="charts/ok.png",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
    )
    assert ok_bytes_1 == PNG_BYTES

    # Missing bound_thread_id skips /chat/t/<uuid>?file= -> 404; valid sibling image -> 200.
    with pytest.raises(HTTPException) as exc_no_tid:
        await cm.download_card_media(
            delivery_key=dkey_no_tid,
            delivery_attempt=1,
            path="charts/no_tid.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_no_tid.value.status_code == 404
    ok_bytes_2, _, _ = await cm.download_card_media(
        delivery_key=dkey_no_tid,
        delivery_attempt=1,
        path="charts/ok.png",
        conn=db.make_conn(),
        get_live_sandbox_fn=get_sb,
        versioned_reader_fn=reader,
    )
    assert ok_bytes_2 == PNG_BYTES


@pytest.mark.asyncio
async def test_chain_c_turn_deliverables_workspace_id_case_insensitive_and_offline_size_precheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_find_turn_deliverable_entry matches workspace_id case-insensitively; offline max_bytes raises 413."""
    _allow_all_capabilities(monkeypatch)
    db = _InMemoryCardMediaDB()
    dkey = f"{RUN_UUID_1}:tc_ci"
    bad_stamp = FileStamp(size=len(PNG_BYTES), mtime="1700000999.000000", ctime="1", inode="9")
    db.channel_deliveries[dkey] = {
        "delivery_key": dkey,
        "kind": "agent_send",
        "user_id": "user-alice",
        "thread_id": THREAD_UUID_1,
        "run_id": RUN_UUID_1,
        "execution_id": None,
        "platform": "feishu",
        "target_address": "feishu:chat:oc_1",
        "status": "in_flight",
        "delivery_attempt": 1,
    }
    db.conversation_threads[THREAD_UUID_1] = {"workspace_id": WS_UUID_1, "user_id": "user-alice"}
    db.conversation_responses[RUN_UUID_1] = {
        "conversation_response_id": RUN_UUID_1,
        "thread_id": THREAD_UUID_1,
        "metadata": {
            "turn_deliverables": [
                {
                    "workspace_id": WS_UUID_1.upper(),
                    "path": "charts/ci.png",
                    "size": len(PNG_BYTES),
                    "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
                    "stamp": {"size": len(PNG_BYTES), "mtime": "1700000000.000000", "ctime": "1", "inode": "1"},
                }
            ]
        },
        "replay_facts": None,
    }
    get_sb, reader = _make_live_sandbox_stubs(
        {WS_UUID_1: {"charts/ci.png": (PNG_BYTES, None, bad_stamp)}}
    )
    with pytest.raises(HTTPException) as exc_ci:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/ci.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=get_sb,
            versioned_reader_fn=reader,
        )
    assert exc_ci.value.status_code == 409

    # Offline backup FileTooLargeToServe pre-check -> 413
    async def _stopped_sandbox(ws_id: str) -> tuple[Any | None, str | None]:
        return None, None

    stopped_sb = create_autospec(_stopped_sandbox, side_effect=_stopped_sandbox)
    oversized_backup = create_autospec(
        cd.read_offline_backup,
        side_effect=FileTooLargeToServe("charts/big.png", cm.CARD_MEDIA_MAX_BYTES + 1),
    )
    with pytest.raises(HTTPException) as exc_off_big:
        await cm.download_card_media(
            delivery_key=dkey,
            delivery_attempt=1,
            path="charts/big.png",
            conn=db.make_conn(),
            get_live_sandbox_fn=stopped_sb,
            offline_backup_reader_fn=oversized_backup,
        )
    assert exc_off_big.value.status_code == 413
    assert oversized_backup.await_args.kwargs["max_bytes"] == cm.CARD_MEDIA_MAX_BYTES


# ---------------------------------------------------------------------------
# 4. Router endpoint: service token auth, query rejection, and response headers
# ---------------------------------------------------------------------------


def test_router_internal_card_media_auth_and_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/v1/dalton/channels/internal/card-media enforces service token and rejects workspace_id."""
    token = "test-internal-service-token-0123456789abcdef"
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", token)
    monkeypatch.setattr(
        cr,
        "has_capability",
        create_autospec(cr.has_capability, return_value=True),
    )
    from src.dalton import capabilities as cap_mod

    monkeypatch.setattr(
        cap_mod,
        "has_capability",
        create_autospec(cap_mod.has_capability, side_effect=lambda cid: cid == CapabilityId.CHANNEL_GATEWAY),
    )

    dl_mock = create_autospec(
        cm.download_card_media,
        return_value=(PNG_BYTES, "image/png", "chart.png"),
    )
    monkeypatch.setattr(cm, "download_card_media", dl_mock)

    app = FastAPI()
    app.include_router(cr.channels_router, prefix="/api/v1/dalton")
    client = TestClient(app)

    # Missing service token -> 401
    r_unauth = client.get(
        "/api/v1/dalton/channels/internal/card-media",
        params={"delivery_key": "k1", "delivery_attempt": 1, "path": "charts/chart.png"},
    )
    assert r_unauth.status_code == 401

    # Caller-supplied workspace_id -> 400
    r_ws = client.get(
        "/api/v1/dalton/channels/internal/card-media",
        params={
            "delivery_key": "k1",
            "delivery_attempt": 1,
            "path": "charts/chart.png",
            "workspace_id": WS_UUID_1,
        },
        headers={"X-Service-Token": token},
    )
    assert r_ws.status_code == 400
    assert r_ws.json()["code"] == "invalid_card_media_request"

    # Valid call -> 200 with binary image and security headers
    r_ok = client.get(
        "/api/v1/dalton/channels/internal/card-media",
        params={"delivery_key": "k1", "delivery_attempt": 2, "path": "charts/chart.png"},
        headers={"X-Service-Token": token, "X-Gateway-Epoch": "5"},
    )
    assert r_ok.status_code == 200
    assert r_ok.content == PNG_BYTES
    assert r_ok.headers["content-type"] == "image/png"
    assert r_ok.headers["cache-control"] == "no-store"
    assert r_ok.headers["x-content-type-options"] == "nosniff"
    dl_mock.assert_awaited_once_with(
        delivery_key="k1",
        delivery_attempt=2,
        path="charts/chart.png",
        gateway_epoch="5",
    )
