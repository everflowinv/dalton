"""Report delivery follow-ups: a retried or resumed automation turn reports for
its execution, and a company task's report is judged as the company."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.access_tiers import is_internal_or_admin
from src.dalton.automations.report_continuation import (
    REPORT_CONTINUATION_KEY,
    carried_report_continuation,
)
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import automation_execution_lock as lock_db
from src.dalton.database import automation_reports as reports_db
from src.dalton.database import channel_gateway as channel_gateway_db
from src.dalton.database.automation_reports import (
    read_automation_report_status,
    submit_automation_report,
)
from src.dalton.notify.dispatch import dispatch_automation_report
from src.dalton.services import report_delivery as rd_svc
from src.dalton.tools import automation_report_tools as report_tools
from src.dalton.tools import is_automation_tool_mount_turn

_EXEC = "11111111-1111-4111-8111-111111111111"
_AUTO = "22222222-2222-4222-8222-222222222222"
_ROOT_RUN = "33333333-3333-4333-8333-333333333333"
_RETRY_RUN = "44444444-4444-4444-8444-444444444444"
_THREAD = "55555555-5555-4555-8555-555555555555"
_WS = "66666666-6666-4666-8666-666666666666"
_USER = "user-1"


def _automation_attempt(status: str) -> dict[str, Any]:
    return {
        "conversation_response_id": _ROOT_RUN,
        "status": status,
        "metadata": {"automation_execution_id": _EXEC, "automation_id": _AUTO},
    }


_EXPECTED = {"execution_id": _EXEC, "automation_id": _AUTO, "run_id": _ROOT_RUN}


# --- carried_report_continuation -------------------------------------------


def test_retry_of_a_failed_automation_turn_carries_its_execution() -> None:
    request = SimpleNamespace(retry_of_run_id=_ROOT_RUN, hitl_response=None)
    prior = SimpleNamespace(retried=_automation_attempt("error"), latest=None)
    assert carried_report_continuation(request, prior) == _EXPECTED


def test_approval_resume_of_an_interrupted_automation_turn_carries_its_execution() -> None:
    request = SimpleNamespace(retry_of_run_id=None, hitl_response={"decisions": []})
    prior = SimpleNamespace(retried=None, latest=_automation_attempt("interrupted"))
    assert carried_report_continuation(request, prior) == _EXPECTED


def test_retry_of_a_retry_carries_the_stamped_execution() -> None:
    request = SimpleNamespace(retry_of_run_id=_RETRY_RUN, hitl_response=None)
    retried = {
        "conversation_response_id": _RETRY_RUN,
        "status": "error",
        "metadata": {REPORT_CONTINUATION_KEY: dict(_EXPECTED)},
    }
    prior = SimpleNamespace(retried=retried, latest=retried)
    assert carried_report_continuation(request, prior) == _EXPECTED


def test_retry_from_an_explicit_checkpoint_carries_nothing() -> None:
    request = SimpleNamespace(
        retry_of_run_id=_ROOT_RUN, retry_checkpoint_explicit=True, hitl_response=None
    )
    prior = SimpleNamespace(retried=_automation_attempt("error"), latest=None)
    assert carried_report_continuation(request, prior) is None


def test_a_continued_report_run_keeps_the_automation_tools_mounted() -> None:
    # The approval resume failed; its run names no automation, only the marker.
    resumed = {
        "conversation_response_id": _RETRY_RUN,
        "status": "interrupted",
        "metadata": {REPORT_CONTINUATION_KEY: dict(_EXPECTED)},
    }
    assert is_automation_tool_mount_turn(hitl_resume=True, latest_attempt=resumed)
    assert is_automation_tool_mount_turn(latest_attempt=resumed, between_turns=True)
    assert not is_automation_tool_mount_turn(
        latest_attempt={**resumed, "metadata": {}}, between_turns=True
    )


@pytest.mark.parametrize(
    ("request_ns", "prior_ns"),
    [
        # A plain message after the turn is a turn of its own.
        (
            SimpleNamespace(retry_of_run_id=None, hitl_response=None),
            SimpleNamespace(retried=None, latest=_automation_attempt("interrupted")),
        ),
        # Regenerating a completed turn reports nothing new.
        (
            SimpleNamespace(retry_of_run_id=_ROOT_RUN, hitl_response=None),
            SimpleNamespace(retried=_automation_attempt("completed"), latest=None),
        ),
        # A person's own turn names no execution.
        (
            SimpleNamespace(retry_of_run_id=_ROOT_RUN, hitl_response=None),
            SimpleNamespace(
                retried={"conversation_response_id": _ROOT_RUN, "status": "error", "metadata": {}},
                latest=None,
            ),
        ),
    ],
)
def test_other_turns_carry_nothing(request_ns: Any, prior_ns: Any) -> None:
    assert carried_report_continuation(request_ns, prior_ns) is None


# --- check_execution_identity --------------------------------------------------


def _settled_row(status: str = "failed") -> dict[str, Any]:
    return {
        "user_id": _USER,
        "workspace_id": _WS,
        "automation_id": _AUTO,
        "conversation_thread_id": _THREAD,
        "conversation_response_id": _ROOT_RUN,
        "status": status,
    }


def _identity(continues: str | None) -> dict[str, str]:
    return lock_db._clean_identity(
        user_id=_USER,
        workspace_id=_WS,
        thread_id=_THREAD,
        run_id=_RETRY_RUN,
        automation_id=_AUTO,
        execution_id=_EXEC,
        continues_run_id=continues,
    )


def test_continuation_reports_for_the_settled_execution_it_continues() -> None:
    assert lock_db.check_execution_identity(_settled_row(), _identity(_ROOT_RUN)) is None


def test_continuation_of_another_run_is_refused() -> None:
    assert lock_db.check_execution_identity(_settled_row(), _identity(_RETRY_RUN)) == "run_mismatch"


def test_without_continuation_a_settled_execution_is_still_refused() -> None:
    row = _settled_row()
    row["conversation_response_id"] = _RETRY_RUN
    assert lock_db.check_execution_identity(row, _identity(None)) == "execution_not_running"


# --- automation_report tool ------------------------------------------------------


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    submit = create_autospec(
        submit_automation_report,
        return_value={"ok": True, "quiet": True, "delivery_confirmed": False},
    )
    status = create_autospec(read_automation_report_status, return_value={"ok": True})
    sender = create_autospec(dispatch_automation_report, return_value={})
    allowed = create_autospec(is_internal_or_admin, return_value=True)
    monkeypatch.setattr(report_tools, "submit_automation_report", submit)
    monkeypatch.setattr(report_tools, "read_automation_report_status", status)
    monkeypatch.setattr(report_tools, "dispatch_automation_report", sender)
    monkeypatch.setattr(lock_db, "is_internal_or_admin", allowed)
    return SimpleNamespace(submit=submit, status=status, sender=sender, allowed=allowed)


async def _invoke(configurable: dict[str, Any], **args: Any) -> dict[str, Any]:
    tool = report_tools.create_automation_report_tools()[0]
    payload = {"action": "submit", "report_run_id": "r-1", "material": "no", **args}
    return json.loads(await tool.ainvoke(payload, config={"configurable": configurable}))


@pytest.mark.asyncio
async def test_tool_submits_a_continuation_for_the_carried_execution(
    storage: SimpleNamespace,
) -> None:
    await _invoke(
        {
            "user_id": _USER,
            "workspace_id": _WS,
            "thread_id": _THREAD,
            "run_id": _RETRY_RUN,
            REPORT_CONTINUATION_KEY: dict(_EXPECTED),
        }
    )
    kwargs = storage.submit.await_args.kwargs
    assert kwargs["execution_id"] == _EXEC
    assert kwargs["automation_id"] == _AUTO
    assert kwargs["run_id"] == _RETRY_RUN
    assert kwargs["continues_run_id"] == _ROOT_RUN


@pytest.mark.asyncio
async def test_tool_lets_a_company_task_report_as_the_company(
    storage: SimpleNamespace,
) -> None:
    storage.allowed.return_value = False
    payload = await _invoke(
        {
            "user_id": COMPANY_SYSTEM_USER_ID,
            "workspace_id": _WS,
            "thread_id": _THREAD,
            "run_id": _ROOT_RUN,
            "turn_origin_automation_id": _AUTO,
            "automation_execution_id": _EXEC,
        }
    )
    assert payload.get("code") != "not_allowed"
    storage.allowed.assert_not_awaited()
    kwargs = storage.submit.await_args.kwargs
    assert kwargs["user_id"] == COMPANY_SYSTEM_USER_ID
    assert "continues_run_id" not in kwargs


# --- company task targets ------------------------------------------------------


@pytest.mark.asyncio
async def test_company_report_targets_are_granted_by_the_task_row_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = "feishu:chat:oc_company_report_grp"
    new_group = "feishu:chat:oc_company_report_new"
    stale_dm = "feishu:user:ou_stale_dm"
    dm = "feishu:user:ou_admin_dm"
    discord_ch = "discord:channel:1234567890"
    monkeypatch.setattr(
        channel_gateway_db,
        "get_user_tier",
        create_autospec(channel_gateway_db.get_user_tier, return_value="company"),
    )
    verify = create_autospec(
        channel_gateway_db._verify_group_target_deliverable,
        return_value=(False, "Group chat is not bound in channel settings.", None),
    )
    monkeypatch.setattr(channel_gateway_db, "_verify_group_target_deliverable", verify)
    bound = create_autospec(reports_db._fetch_bound_dm_platform_user_id_in_tx, return_value=None)
    monkeypatch.setattr(reports_db, "_fetch_bound_dm_platform_user_id_in_tx", bound)
    # Residual report_targets in metadata is ignored for company tasks.
    profile = {"profile": "ai-finance-daily", "report_targets": [stale_dm], "failure_targets": []}
    automation = {
        "automation_id": _AUTO,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "公司日报",
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [group, dm],
        "metadata": {"report_profile": profile},
    }
    targets, err = await reports_db._authorize_all_targets(
        object(),
        object(),
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        automation=automation,
        profile=profile,
        content_kind="cards",
        resolve_enabled_fn=None,
        resolve_overrides_fn=None,
        resolve_targets_fn=None,
        resolve_routes_fn=None,
        is_admin_fn=None,
    )
    assert err is None
    assert targets == [group, dm]
    verify.assert_not_awaited()
    bound.assert_not_awaited()

    # Updating notify_routes immediately updates card targets (non-card channels are filtered out).
    automation["notify_routes"] = [new_group, discord_ch]
    targets, err = await reports_db._authorize_all_targets(
        object(),
        object(),
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        automation=automation,
        profile=profile,
        content_kind="cards",
        resolve_enabled_fn=None,
        resolve_overrides_fn=None,
        resolve_targets_fn=None,
        resolve_routes_fn=None,
        is_admin_fn=None,
    )
    assert err is None
    assert targets == [new_group]

    # Gateway claim check follows the same updated notify_routes.
    payload = {
        "source": reports_db.REPORT_SOURCE,
        "profile": "ai-finance-daily",
        "content_kind": "cards",
        "target_snapshot": [group, new_group],
    }
    assert reports_db.saved_report_target_still_configured(automation, payload, new_group) == (True, "")
    assert reports_db.saved_report_target_still_configured(automation, payload, group) == (
        False,
        "target_removed",
    )

    # Residual report_targets no longer raises a false company_route_unsynced warning.
    item = SimpleNamespace(
        engine_kind="agent",
        automation_id=_AUTO,
        user_id=COMPANY_SYSTEM_USER_ID,
        name="公司日报",
        scope="company",
        metadata={"report_profile": profile},
        notify_enabled=True,
        notify_routes=[new_group],
        dalton_notify_effective=True,
        dalton_notify_route_targets=[new_group],
        route_warning=None,
    )
    await rd_svc.populate_route_warnings([item])
    assert item.route_warning is None

    # Empty notify_routes still refuses submission.
    automation["notify_routes"] = []
    targets, err = await reports_db._authorize_all_targets(
        object(),
        object(),
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        automation=automation,
        profile=profile,
        content_kind="cards",
        resolve_enabled_fn=None,
        resolve_overrides_fn=None,
        resolve_targets_fn=None,
        resolve_routes_fn=None,
        is_admin_fn=None,
    )
    assert targets is None
    assert err == "no_authorized_target"


@pytest.mark.asyncio
async def test_personal_task_keeps_using_profile_report_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_group = "feishu:chat:oc_personal_profile_grp"
    other_group = "feishu:chat:oc_other_route_grp"
    profile = {"profile": "ai-finance-daily", "report_targets": [profile_group], "failure_targets": []}
    personal_auto = {
        "automation_id": _AUTO,
        "user_id": _USER,
        "name": "个人日报",
        "scope": "personal",
        "notify_routes": [other_group],
        "metadata": {"report_profile": profile},
    }
    assert reports_db.resolve_report_card_targets(personal_auto) == [profile_group]

    monkeypatch.setattr(
        channel_gateway_db,
        "get_user_tier",
        create_autospec(channel_gateway_db.get_user_tier, return_value="internal"),
    )
    verify = create_autospec(
        channel_gateway_db._verify_group_target_deliverable,
        return_value=(True, None, "个人报告群"),
    )
    monkeypatch.setattr(channel_gateway_db, "_verify_group_target_deliverable", verify)

    async def _enabled(_uid: str | None) -> bool:
        return True

    async def _overrides(_uid: str | None) -> dict[str, bool]:
        return {f"automation:{_AUTO}": True}

    async def _targets(_uid: str | None) -> list[str]:
        return []

    async def _routes(_uid: str | None) -> dict[str, list[str]]:
        return {f"automation:{_AUTO}": [profile_group, other_group]}

    async def _is_admin(_uid: str | None) -> bool:
        return True

    targets, err = await reports_db._authorize_all_targets(
        object(),
        object(),
        owner_user_id=_USER,
        automation=personal_auto,
        profile=profile,
        content_kind="cards",
        resolve_enabled_fn=_enabled,
        resolve_overrides_fn=_overrides,
        resolve_targets_fn=_targets,
        resolve_routes_fn=_routes,
        is_admin_fn=_is_admin,
    )
    assert err is None
    assert targets == [profile_group]


@pytest.mark.asyncio
async def test_company_task_refuses_independent_report_targets_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = "feishu:chat:oc_company_report_grp"
    company_auto = {
        "automation_id": _AUTO,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "公司日报",
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [group],
        "config_version": 2,
        "metadata": {"report_profile": {"profile": "ai-finance-daily"}},
    }
    monkeypatch.setattr(
        rd_svc,
        "get_user_tier",
        create_autospec(rd_svc.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        rd_svc,
        "_load_automation_for_actor",
        create_autospec(rd_svc._load_automation_for_actor, return_value=company_auto),
    )
    with pytest.raises(rd_svc.ReportDeliveryError) as exc_info:
        await rd_svc.precheck_report_profile_change(
            "admin-1",
            company_auto,
            {"profile": "ai-finance-daily", "report_targets": [group]},
        )
    assert exc_info.value.code == "invalid_request"

    with pytest.raises(rd_svc.ReportDeliveryError) as exc_set:
        await rd_svc.precheck_report_delivery_set(
            caller_user_id="admin-1",
            automation_id=_AUTO,
            profile="ai-finance-daily",
            report_targets=[group],
        )
    assert exc_set.value.code == "invalid_request"


@pytest.mark.asyncio
async def test_admin_may_set_a_group_target_on_a_company_task() -> None:
    group = "feishu:chat:oc_company_report_grp"

    async def _tier(uid: str) -> str:
        return "company" if uid == COMPANY_SYSTEM_USER_ID else "admin"

    get_tier = create_autospec(rd_svc.get_user_tier, side_effect=_tier)
    ctx = rd_svc.TargetCheckContext(
        caller_tier="admin",
        caller_dm_set=set(),
        owner_dm_set=set(),
        bindings_by_target={group: {"target": group, "chat_name": "公司报告群"}},
    )
    checked = await rd_svc.check_target_for_sender(
        "admin-1",
        group,
        COMPANY_SYSTEM_USER_ID,
        context=ctx,
        get_tier_fn=get_tier,
    )
    assert checked.kind == "group"
    assert ctx.owner_tier == "company"


# --- round 2 review fixes ------------------------------------------------------


@pytest.mark.asyncio
async def test_company_notify_update_checks_report_group_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from fastapi import HTTPException
    from psycopg import AsyncConnection, AsyncCursor

    from src.dalton import access_tiers
    from src.dalton.database import company_automations as company_auto_db
    from src.dalton.services import company_automations as company_svc
    from src.server.database import pool as db_pool

    old_group = "feishu:chat:oc_existing_group"
    unauthorized_group = "feishu:chat:oc_unopened_group"
    authorized_group = "feishu:chat:oc_opened_group"

    locked_row = {
        "automation_id": _AUTO,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "公司日报",
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [old_group],
        "config_version": 3,
        "active_version": 3,
        "metadata": {"report_profile": {"profile": "ai-finance-daily"}},
        "audit_history": [],
    }

    @asynccontextmanager
    async def _tx_cm(*_args: Any, **_kwargs: Any):
        yield None

    def _make_cursor(*_args: Any, **_kwargs: Any) -> Any:
        cur = create_autospec(AsyncCursor, instance=True)
        cur.rowcount = 1
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = False
        cur.fetchone.side_effect = lambda: dict(locked_row)
        return cur

    @asynccontextmanager
    async def _fake_get_conn(_conn: Any = None):
        conn = create_autospec(AsyncConnection, instance=True)
        conn.cursor.side_effect = _make_cursor
        conn.transaction.side_effect = _tx_cm
        yield conn

    monkeypatch.setattr(
        db_pool,
        "get_db_connection",
        create_autospec(db_pool.get_db_connection, side_effect=_fake_get_conn),
    )
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="admin"),
    )
    bindings_mock = create_autospec(
        rd_svc.list_authorized_group_bindings,
        return_value=[{"target": authorized_group, "chat_name": "已授权群", "workspace_id": None}],
    )
    monkeypatch.setattr(rd_svc, "list_authorized_group_bindings", bindings_mock)
    monkeypatch.setattr(
        company_auto_db,
        "prepare_update_history_columns",
        create_autospec(
            company_auto_db.prepare_update_history_columns,
            return_value=({"config_version": 4, "active_version": 4, "audit_history": []}, False),
        ),
    )

    principal = SimpleNamespace(user_id="admin-1", computer_id=None)

    with pytest.raises(HTTPException) as exc_info:
        await company_svc.update_company_automation_notify(
            principal,  # type: ignore[arg-type]
            _AUTO,
            notify_routes=[old_group, unauthorized_group],
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == rd_svc.UNAUTHORIZED_GROUP_MESSAGE

    ok_res = await company_svc.update_company_automation_notify(
        principal,  # type: ignore[arg-type]
        _AUTO,
        notify_routes=[old_group, authorized_group],
    )
    assert ok_res["ok"] is True
    assert ok_res["dalton_notify_route_targets"] == [old_group, authorized_group]


@pytest.mark.asyncio
async def test_plugin_and_warning_validators_accept_company_profile_without_report_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime
    from psycopg import AsyncConnection, AsyncCursor

    from plugins.dalton_data.backend.database import ai_finance, market_digest
    from src.dalton.services import company_automations as company_svc
    from src.server.database import pool as db_pool

    group = "feishu:chat:oc_company_report_grp"
    now = datetime.now(UTC)
    base_company_row = {
        "automation_id": _AUTO,
        "automation_execution_id": _EXEC,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "workspace_id": _WS,
        "name": "公司日报",
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [group],
        "status": "running",
        "conversation_thread_id": _THREAD,
        "conversation_response_id": _ROOT_RUN,
        "cron_expression": "0 8 * * 1-5",
        "timezone": "Asia/Hong_Kong",
        "metadata": {"report_profile": {"profile": "ai-finance-daily"}},
    }

    # 1. build_missing_report_profile_warning & populate_report_delivery_warnings
    assert (
        rd_svc.build_missing_report_profile_warning(
            "使用 dalton-ai-finance-daily 生成日报并调用 automation_report",
            base_company_row["metadata"],
            automation=base_company_row,
        )
        is None
    )
    item = SimpleNamespace(
        engine_kind="agent",
        user_id=COMPANY_SYSTEM_USER_ID,
        scope="company",
        instruction="使用 dalton-ai-finance-daily 生成日报并调用 automation_report",
        metadata=base_company_row["metadata"],
        notify_routes=[group],
        dalton_notify_route_targets=[group],
        report_delivery_warning=None,
    )
    company_svc.populate_report_delivery_warnings([item])
    assert item.report_delivery_warning is None

    # 2. ai_finance.authorize_ai_finance_execution accepts company task without report_targets
    @asynccontextmanager
    async def _tx_cm(*_args: Any, **_kwargs: Any):
        yield None

    def _make_clock_cursor(*_args: Any, **_kwargs: Any) -> Any:
        cur = create_autospec(AsyncCursor, instance=True)
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = False
        cur.fetchone.return_value = {"scheduled_at": now, "started_at": now}
        cur.fetchall.return_value = []
        return cur

    @asynccontextmanager
    async def _fake_conn(_conn: Any = None):
        conn = create_autospec(AsyncConnection, instance=True)
        conn.cursor.side_effect = _make_clock_cursor
        conn.transaction.side_effect = _tx_cm
        yield conn

    monkeypatch.setattr(
        ai_finance,
        "get_db_connection",
        create_autospec(ai_finance.get_db_connection, side_effect=_fake_conn),
    )
    monkeypatch.setattr(
        ai_finance,
        "lock_report_execution",
        create_autospec(ai_finance.lock_report_execution, return_value=dict(base_company_row)),
    )
    ai_res = await ai_finance.authorize_ai_finance_execution(
        user_id=COMPANY_SYSTEM_USER_ID,
        workspace_id=_WS,
        thread_id=_THREAD,
        run_id=_ROOT_RUN,
        automation_id=_AUTO,
        execution_id=_EXEC,
    )
    assert ai_res["ok"] is True

    # 3. market_digest.authorize_market_digest_execution & shift schedules accept company task
    digest_row = {
        **base_company_row,
        "metadata": {"report_profile": {"profile": "market-digest-am"}},
    }
    monkeypatch.setattr(
        market_digest,
        "get_db_connection",
        create_autospec(market_digest.get_db_connection, side_effect=_fake_conn),
    )
    monkeypatch.setattr(
        market_digest,
        "lock_report_execution",
        create_autospec(market_digest.lock_report_execution, return_value=dict(digest_row)),
    )
    md_res = await market_digest.authorize_market_digest_execution(
        user_id=COMPANY_SYSTEM_USER_ID,
        workspace_id=_WS,
        thread_id=_THREAD,
        run_id=_ROOT_RUN,
        automation_id=_AUTO,
        execution_id=_EXEC,
        period="AM",
    )
    assert md_res["ok"] is True

    def _make_shift_cursor(*_args: Any, **_kwargs: Any) -> Any:
        cur = create_autospec(AsyncCursor, instance=True)
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = False
        rows_holder: list[list[dict[str, Any]]] = [[]]

        async def _exec(sql: str, _params: Any = None) -> None:
            rows_holder[0] = [dict(digest_row)] if "FROM automations" in sql else []

        cur.execute.side_effect = _exec
        cur.fetchall.side_effect = lambda: list(rows_holder[0])
        return cur

    @asynccontextmanager
    async def _fake_shift_conn(_conn: Any = None):
        conn = create_autospec(AsyncConnection, instance=True)
        conn.cursor.side_effect = _make_shift_cursor
        yield conn

    monkeypatch.setattr(
        market_digest,
        "get_db_connection",
        create_autospec(db_pool.get_db_connection, side_effect=_fake_shift_conn),
    )
    schedules, _outcomes = await market_digest.load_market_digest_shift_schedules_and_outcomes()
    assert len(schedules) == 1
    assert schedules[0]["automation_id"] == _AUTO
    assert schedules[0]["period"] == "AM"


@pytest.mark.asyncio
async def test_company_precheck_separates_submitted_and_effective_report_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.tools.report_delivery_tools import _build_confirm_card_payload

    group = "feishu:chat:oc_company_report_grp"
    discord_ch = "discord:channel:1234567890"
    company_auto = {
        "automation_id": _AUTO,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "公司日报",
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [group, discord_ch],
        "config_version": 2,
        "metadata": {"report_profile": {"profile": "ai-finance-daily"}},
    }
    monkeypatch.setattr(
        rd_svc,
        "get_user_tier",
        create_autospec(
            rd_svc.get_user_tier,
            side_effect=lambda uid: "company" if uid == COMPANY_SYSTEM_USER_ID else "admin",
        ),
    )
    monkeypatch.setattr(
        rd_svc,
        "_load_automation_for_actor",
        create_autospec(rd_svc._load_automation_for_actor, return_value=company_auto),
    )
    monkeypatch.setattr(
        rd_svc,
        "list_caller_dm_identities",
        create_autospec(rd_svc.list_caller_dm_identities, return_value=[]),
    )
    monkeypatch.setattr(
        rd_svc,
        "list_authorized_group_bindings",
        create_autospec(
            rd_svc.list_authorized_group_bindings,
            return_value=[
                {"target": group, "chat_name": "公司报告群", "workspace_id": None},
                {"target": discord_ch, "chat_name": "Discord文字频道", "workspace_id": None},
            ],
        ),
    )
    monkeypatch.setattr(
        rd_svc,
        "assert_no_automation_delivery_notify_conflict",
        create_autospec(rd_svc.assert_no_automation_delivery_notify_conflict, return_value=None),
    )

    # Setting text_targets keeps report_targets=[] (submitted) and effective_report_targets=[group]
    precheck = await rd_svc.precheck_report_delivery_set(
        caller_user_id="admin-1",
        automation_id=_AUTO,
        profile="ai-finance-daily",
        report_targets=[],
        text_targets=[discord_ch],
    )
    assert precheck.report_targets == []
    assert precheck.effective_report_targets == [group]
    assert precheck.stored_profile is not None
    assert "report_targets" not in precheck.stored_profile
    assert precheck.report_targets == list(precheck.stored_profile.get("report_targets") or [])

    # Replay during HITL resume feeds precheck.report_targets ([]) back in and succeeds
    precheck_resume = await rd_svc.precheck_report_delivery_set(
        caller_user_id="admin-1",
        automation_id=_AUTO,
        profile="ai-finance-daily",
        report_targets=precheck.report_targets,
        text_targets=precheck.text_targets,
    )
    assert precheck_resume.report_targets == []
    assert precheck_resume.effective_report_targets == [group]

    # Confirm card shows derived effective_report_targets while payload.report_targets stays []
    card = _build_confirm_card_payload(
        {
            "automation_id": _AUTO,
            "automation_name": "公司日报",
            "profile": "ai-finance-daily",
            "report_targets": precheck.report_targets,
            "effective_report_targets": precheck.effective_report_targets,
            "text_targets": precheck.text_targets,
            "failure_targets": precheck.failure_targets,
            "target_labels": precheck.target_labels,
            "confirm_token": "tok",
        }
    )
    assert card["report_targets"] == []
    assert card["effective_report_targets"] == [group]
    assert any("公司报告群" in label for label in card["args"]["报告卡片目标"])

    # Changing only failure_targets compares derived groups on both sides -> no false "groups cleared" notice
    precheck_fail_only = await rd_svc.precheck_report_profile_change(
        "admin-1",
        company_auto,
        {"profile": "ai-finance-daily", "failure_targets": []},
    )
    assert precheck_fail_only.change.previous_groups == [group]
    assert precheck_fail_only.change.new_groups == [group]
    assert precheck_fail_only.change.requires_admin_group_notice is False


@pytest.mark.asyncio
async def test_populate_route_warnings_flags_company_report_without_card_targets() -> None:
    empty_item = SimpleNamespace(
        engine_kind="agent",
        automation_id=_AUTO,
        user_id=COMPANY_SYSTEM_USER_ID,
        name="公司日报",
        scope="company",
        metadata={"report_profile": {"profile": "ai-finance-daily"}},
        notify_enabled=True,
        notify_routes=[],
        dalton_notify_effective=True,
        dalton_notify_route_targets=[],
        route_warning=None,
    )
    discord_only_item = SimpleNamespace(
        engine_kind="agent",
        automation_id=_AUTO,
        user_id=COMPANY_SYSTEM_USER_ID,
        name="公司日报Discord",
        scope="company",
        metadata={"report_profile": {"profile": "ai-finance-daily"}},
        notify_enabled=True,
        notify_routes=["discord:channel:1234567890"],
        dalton_notify_effective=True,
        dalton_notify_route_targets=["discord:channel:1234567890"],
        route_warning=None,
    )
    healthy_item = SimpleNamespace(
        engine_kind="agent",
        automation_id=_AUTO,
        user_id=COMPANY_SYSTEM_USER_ID,
        name="公司日报正常",
        scope="company",
        metadata={"report_profile": {"profile": "ai-finance-daily"}},
        notify_enabled=True,
        notify_routes=["feishu:chat:oc_company_report_grp"],
        dalton_notify_effective=True,
        dalton_notify_route_targets=["feishu:chat:oc_company_report_grp"],
        route_warning=None,
    )

    await rd_svc.populate_route_warnings([empty_item, discord_only_item, healthy_item])
    assert empty_item.route_warning == rd_svc.COMPANY_MISSING_REPORT_CARD_TARGETS_WARNING
    assert discord_only_item.route_warning == rd_svc.COMPANY_MISSING_REPORT_CARD_TARGETS_WARNING
    assert healthy_item.route_warning is None


@pytest.mark.asyncio
async def test_patch_company_automation_accepts_text_only_report_profile_without_report_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException
    from starlette.requests import Request

    from src.server.app import automations as auto_router
    from src.server.database import automation as auto_db
    from src.server.dependencies import cli_approval
    from src.server.dependencies.principal import Principal

    discord_ch = "discord:channel:1234567890"
    company_row = {
        "automation_id": _AUTO,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "公司日报",
        "scope": "company",
        "trigger_type": "cron",
        "cron_expression": "0 8 * * 1-5",
        "timezone": "Asia/Hong_Kong",
        "instruction": "生成日报",
        "workspace_id": _WS,
        "thread_strategy": "new",
        "status": "active",
        "max_failures": 3,
        "failure_count": 0,
        "delivery_config": {},
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": ["feishu:chat:oc_company_report_grp", discord_ch],
        "config_version": 2,
        "active_version": 2,
        "metadata": {"report_profile": {"profile": "ai-finance-daily"}},
    }
    personal_row = {
        **company_row,
        "user_id": _USER,
        "scope": "personal",
        "notify_storage_mode": "legacy",
    }

    async def _get_auto(aid: str, uid: str, **_kw: Any) -> dict[str, Any] | None:
        if aid == _AUTO and uid == COMPANY_SYSTEM_USER_ID:
            return dict(company_row)
        if aid == _AUTO and uid == _USER:
            return dict(personal_row)
        return None

    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(auto_db.get_automation, side_effect=_get_auto),
    )
    monkeypatch.setattr(
        cli_approval,
        "automation_runs",
        create_autospec(cli_approval.automation_runs, return_value=None),
    )

    prepare_spy = create_autospec(
        rd_svc.prepare_rest_report_profile_write,
        side_effect=rd_svc.ReportDeliveryError("confirm required", code="confirmation_required"),
    )
    monkeypatch.setattr(rd_svc, "prepare_rest_report_profile_write", prepare_spy)

    req = Request({"type": "http", "method": "PATCH", "path": f"/api/v1/automations/{_AUTO}", "headers": []})
    body = {
        "metadata": {
            "report_profile": {
                "profile": "ai-finance-daily",
                "text_targets": [discord_ch],
            }
        },
        "expected_config_version": 2,
    }

    # Company task without report_targets passes model validation and reaches prepare_rest_report_profile_write
    with pytest.raises(HTTPException) as company_exc:
        await auto_router.update_automation(
            automation_id=_AUTO,
            http_request=req,
            body=body,
            principal=Principal(user_id="admin-1", auth="session", computer_id=None),
        )
    assert company_exc.value.status_code == 403
    prepare_spy.assert_awaited_once()

    # Personal task with the same missing-report_targets body is still rejected with 422
    prepare_spy.reset_mock()
    with pytest.raises(HTTPException) as personal_exc:
        await auto_router.update_automation(
            automation_id=_AUTO,
            http_request=req,
            body=body,
            principal=Principal(user_id=_USER, auth="session", computer_id=None),
        )
    assert personal_exc.value.status_code == 422
    prepare_spy.assert_not_awaited()
