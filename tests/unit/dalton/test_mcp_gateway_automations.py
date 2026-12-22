"""Unit tests for MCP gateway personal automation tools (automation:write)."""

from __future__ import annotations

import contextlib
import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import psycopg
import pytest
from mcp.types import CallToolResult

from src.dalton.autonomy import sector as sector_mod
from src.dalton.database import company_automations as company_auto_db
from src.dalton.database import team_model_catalog
from src.dalton.mcp_gateway import automation_tools, cli_client, guards, oauth, pats
from src.dalton.mcp_gateway import server as mcp_server_mod
from src.dalton.services import report_delivery
from src.dalton.services.company_automations import get_current_history_context
from src.server.database import automation as auto_db
from src.server.database import pool as pool_mod
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import get_home_stand_in_id, get_home_workspace_id
from src.server.dependencies.principal import Principal
from src.server.models.automation import AutomationCreate
from src.server.services.automations import lifecycle as automation_lifecycle
from src.server.services.llm import user_models

EXPECTED_AUTOMATION_TOOLS: frozenset[str] = frozenset(
    {
        "create_automation",
        "pause_automation",
        "resume_automation",
    }
)


def _bind_principal(
    *,
    user_id: str,
    scopes: tuple[str, ...],
    auth: str = "oauth",
    client_id: str | None = "test-client",
) -> tuple[Any, Any, Any]:
    principal = Principal(
        user_id=user_id,
        auth=auth,  # type: ignore[arg-type]
        client_id=client_id,
        scopes=scopes,
    )
    t1 = mcp_server_mod._current_principal.set(principal)
    t2 = mcp_server_mod._current_grant_id.set(str(uuid4()))
    t3 = mcp_server_mod._current_caller_ip.set("127.0.0.1")
    return t1, t2, t3


def _reset_principal(tokens: tuple[Any, Any, Any]) -> None:
    mcp_server_mod._current_principal.reset(tokens[0])
    mcp_server_mod._current_grant_id.reset(tokens[1])
    mcp_server_mod._current_caller_ip.reset(tokens[2])


def _decode_result(result: Any) -> dict[str, Any]:
    assert isinstance(result, CallToolResult)
    return json.loads(result.content[0].text)  # type: ignore[union-attr]


def _parse_error(result: Any) -> dict[str, Any]:
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    return json.loads(result.content[0].text)  # type: ignore[union-attr]


def _make_automation_row(
    *,
    automation_id: str | None = None,
    user_id: str = "user-1",
    scope: str = "personal",
    status: str = "active",
    name: str = "Daily Brief",
    cron_expression: str = "0 9 * * 1-5",
    tz: str = "Asia/Shanghai",
    workspace_id: str | None = None,
    instruction: str = "Summarize market news.",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "automation_id": automation_id or str(uuid4()),
        "user_id": user_id,
        "scope": scope,
        "status": status,
        "name": name,
        "cron_expression": cron_expression,
        "timezone": tz,
        "workspace_id": workspace_id or get_home_workspace_id(user_id),
        "instruction": instruction,
        "next_run_at": datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
        "metadata": {},
    }
    if extra:
        row.update(extra)
    return row


def _patch_common(
    monkeypatch: pytest.MonkeyPatch,
    *,
    audit_records: list[dict[str, Any]] | None = None,
    run_tool_kinds: list[str] | None = None,
) -> None:
    def _fake_schedule_audit(record: dict[str, Any]) -> None:
        if audit_records is not None:
            audit_records.append(record)

    async def _fake_get_user_tier(_uid: str) -> str:
        return "internal"

    async def _fake_enforce_rate_limits(**kw: Any) -> None:
        if run_tool_kinds is not None:
            run_tool_kinds.append(str(kw.get("kind")))

    monkeypatch.setattr(
        guards,
        "_schedule_audit",
        create_autospec(guards._schedule_audit, side_effect=_fake_schedule_audit),
    )
    monkeypatch.setattr(
        guards,
        "get_user_tier",
        create_autospec(guards.get_user_tier, side_effect=_fake_get_user_tier),
    )
    monkeypatch.setattr(
        guards,
        "_enforce_rate_limits",
        create_autospec(guards._enforce_rate_limits, side_effect=_fake_enforce_rate_limits),
    )


def _patch_create_tx(
    monkeypatch: pytest.MonkeyPatch,
    *,
    events: list[str] | None = None,
    scope_result: str = "personal",
    pref_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @contextlib.asynccontextmanager
    async def _tx_cm():
        if events is not None:
            events.append("tx_enter")
        try:
            yield conn
        except BaseException:
            if events is not None:
                events.append("tx_rollback")
            raise
        else:
            if events is not None:
                events.append("tx_commit")

    conn.transaction.side_effect = _tx_cm

    @contextlib.asynccontextmanager
    async def _conn_cm(*_a: Any, **_kw: Any):
        if events is not None:
            events.append("open_tx")
        yield conn

    get_db_spy = create_autospec(pool_mod.get_db_connection, side_effect=_conn_cm)

    async def _fake_catalog_lock(c: Any) -> None:
        assert c is conn
        if events is not None:
            events.append("catalog_shared_lock")

    async def _fake_user_lock(uid: str, *, conn: Any) -> None:
        assert conn is conn_ref
        if events is not None:
            events.append(f"user_lock:{uid}")

    async def _fake_pref(_uid: str) -> dict[str, Any]:
        if events is not None:
            events.append("read_model_pref")
        return pref_result if pref_result is not None else {"default_model": "m1"}

    async def _fake_resolve_scope(*_a: Any, conn: Any = None, **_kw: Any) -> str:
        assert conn is conn_ref
        if events is not None:
            events.append("resolve_scope")
        return scope_result

    conn_ref = conn
    catalog_spy = create_autospec(
        team_model_catalog.acquire_catalog_shared_lock,
        side_effect=_fake_catalog_lock,
    )
    user_lock_spy = create_autospec(
        auto_db.lock_user_automations,
        side_effect=_fake_user_lock,
    )
    pref_spy = create_autospec(
        user_models.get_model_preference,
        side_effect=_fake_pref,
    )
    scope_spy = create_autospec(
        company_auto_db.resolve_automation_scope_for_write,
        side_effect=_fake_resolve_scope,
    )
    monkeypatch.setattr(automation_tools, "get_db_connection", get_db_spy)
    monkeypatch.setattr(automation_tools, "acquire_catalog_shared_lock", catalog_spy)
    monkeypatch.setattr(auto_db, "lock_user_automations", user_lock_spy)
    monkeypatch.setattr(user_models, "get_model_preference", pref_spy)
    monkeypatch.setattr(automation_tools, "resolve_automation_scope_for_write", scope_spy)
    return {
        "conn": conn,
        "get_db_spy": get_db_spy,
        "catalog_spy": catalog_spy,
        "user_lock_spy": user_lock_spy,
        "pref_spy": pref_spy,
        "scope_spy": scope_spy,
    }


def test_automation_write_scope_catalog_and_cli_exclusion() -> None:
    assert "automation:write" in oauth.MCP_RESOURCE_SCOPES
    assert "automation:write" in oauth.MCP_SUPPORTED_SCOPES
    assert "automation:write" in pats.MCP_PAT_SCOPES
    assert "automation:write" in oauth.SCOPE_DESCRIPTIONS
    assert (
        "创建、暂停、恢复你的个人定时任务"
        in oauth.SCOPE_DESCRIPTIONS["automation:write"]["description"]
    )
    assert "automation:write" not in cli_client.cli_scopes()


def test_name_length_limits_derived_from_automation_create_model() -> None:
    model_min = next(
        int(m.min_length)
        for m in AutomationCreate.model_fields["name"].metadata
        if getattr(m, "min_length", None) is not None
    )
    model_max = next(
        int(m.max_length)
        for m in AutomationCreate.model_fields["name"].metadata
        if getattr(m, "max_length", None) is not None
    )
    assert automation_tools._MIN_NAME_CHARS == model_min
    assert automation_tools._MAX_NAME_CHARS == model_max


@pytest.mark.asyncio
async def test_automation_tools_registered_with_expected_annotations() -> None:
    server = mcp_server_mod.create_mcp_server()
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}
    assert EXPECTED_AUTOMATION_TOOLS.issubset(by_name.keys())
    for name in EXPECTED_AUTOMATION_TOOLS:
        tool = by_name[name]
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        (
            "create_automation",
            {
                "name": "Test",
                "instruction": "Run report",
                "cron_expression": "0 9 * * *",
            },
        ),
        ("pause_automation", {"automation_id": str(uuid4())}),
        ("resume_automation", {"automation_id": str(uuid4())}),
    ],
)
async def test_missing_scope_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    kwargs: dict[str, Any],
) -> None:
    audits: list[dict[str, Any]] = []
    _patch_common(monkeypatch, audit_records=audits)
    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(
        user_id="user-1", scopes=("agent:read", "agent:run", "workspace:write")
    )
    try:
        res = await server.call_tool(tool_name, kwargs)
    finally:
        _reset_principal(tokens)

    err = _parse_error(res)
    assert err["error"] == "insufficient_scope"
    assert audits and audits[0]["error_code"] == "insufficient_scope"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_cron", "tz_name"),
    [
        ("0,30 * * * *", "UTC"),
        ("*/15 * * * *", "UTC"),
        ("*/59 * * * *", "UTC"),
        ("0,59 9 * * *", "UTC"),
        ("0 0 9 * * 5", "UTC"),
        ("@hourly", "UTC"),
        ("*/90 * * * *", "UTC"),
        ("", "UTC"),
        ("0 0 31 2 *", "UTC"),
        ("30 1,2 * * *", "Australia/Lord_Howe"),
        ("R * * * *", "UTC"),
        ("H * * * *", "UTC"),
    ],
)
async def test_create_automation_rejects_sub_hourly_dst_and_invalid_cron(
    monkeypatch: pytest.MonkeyPatch,
    bad_cron: str,
    tz_name: str,
) -> None:
    _patch_common(monkeypatch)
    create_spy = create_autospec(automation_lifecycle.create_automation)
    monkeypatch.setattr(automation_lifecycle, "create_automation", create_spy)

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(
            "create_automation",
            {
                "name": "Too Frequent",
                "instruction": "Check prices",
                "cron_expression": bad_cron,
                "timezone": tz_name,
            },
        )
    finally:
        _reset_principal(tokens)

    err = _parse_error(res)
    assert err["error"] == "invalid_argument"
    create_spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("good_cron", "tz_override", "expected_tz"),
    [
        ("0 * * * *", "UTC", "UTC"),
        ("*/60 * * * *", None, "Asia/Shanghai"),
        ("0 9,10 * * *", None, "Asia/Shanghai"),
        ("0 9 * * 1-5", None, "Asia/Shanghai"),
        ("0 9 * * FRI", "UTC", "UTC"),
        ("0 9 1 MAR *", "UTC", "UTC"),
    ],
)
async def test_create_automation_accepts_hourly_or_slower_cron_with_lock_order(
    monkeypatch: pytest.MonkeyPatch,
    good_cron: str,
    tz_override: str | None,
    expected_tz: str,
) -> None:
    captured_kinds: list[str] = []
    events: list[str] = []
    _patch_common(monkeypatch, run_tool_kinds=captured_kinds)
    tx_mocks = _patch_create_tx(monkeypatch, events=events, pref_result={"default_model": "m1"})

    tz_spy = create_autospec(
        sector_mod.resolve_user_timezone_name,
        return_value=("Asia/Shanghai", "user"),
    )

    async def _fake_list_count(**kw: Any) -> tuple[list[dict[str, Any]], int]:
        assert kw["conn"] is tx_mocks["conn"]
        events.append("count_personal")
        return ([], 49)

    list_spy = create_autospec(
        company_auto_db.list_automations_for_scope_db,
        side_effect=_fake_list_count,
    )
    captured_ctx: list[tuple[str | None, str | None]] = []

    async def _fake_create(
        *, user_id: str, data: Any, conn: Any = None, model_pref: Any = None, **_kw: Any
    ) -> dict[str, Any]:
        assert conn is tx_mocks["conn"]
        assert model_pref == {"default_model": "m1"}
        events.append("create")
        ctx = get_current_history_context()
        captured_ctx.append((ctx.actor_user_id if ctx else None, ctx.action if ctx else None))
        assert data.timezone == expected_tz
        assert str(data.workspace_id) == get_home_workspace_id(user_id)
        return _make_automation_row(
            user_id=user_id,
            name=data.name,
            cron_expression=data.cron_expression,
            tz=data.timezone,
            workspace_id=str(data.workspace_id),
            instruction=data.instruction,
        )

    create_spy = create_autospec(automation_lifecycle.create_automation, side_effect=_fake_create)
    warn_spy = create_autospec(
        report_delivery.build_missing_report_profile_warning, return_value=None
    )

    monkeypatch.setattr(automation_tools, "resolve_user_timezone_name", tz_spy)
    monkeypatch.setattr(automation_tools, "list_automations_for_scope_db", list_spy)
    monkeypatch.setattr(automation_lifecycle, "create_automation", create_spy)
    monkeypatch.setattr(automation_tools, "build_missing_report_profile_warning", warn_spy)

    args: dict[str, Any] = {
        "name": "Hourly Check",
        "instruction": "Summarize key developments.",
        "cron_expression": good_cron,
    }
    if tz_override is not None:
        args["timezone"] = tz_override

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool("create_automation", args)
    finally:
        _reset_principal(tokens)

    assert res.is_error is False
    body = _decode_result(res)
    assert body["cron_expression"] == good_cron
    assert body["timezone"] == expected_tz
    assert body["workspace_id"] == get_home_workspace_id("user-1")
    assert "report_delivery_warning" not in body
    assert captured_ctx == [("user-1", "create")]
    # Scheduled runs are billed by the scheduler, not MCP daily task submission quota.
    assert captured_kinds == ["read"]
    assert events == [
        "read_model_pref",
        "open_tx",
        "tx_enter",
        "catalog_shared_lock",
        "user_lock:user-1",
        "count_personal",
        "resolve_scope",
        "create",
        "tx_commit",
    ]
    tx_mocks["conn"].transaction.assert_called_once()
    tx_mocks["get_db_spy"].assert_called_once()
    if tz_override is None:
        tz_spy.assert_awaited_once_with("user-1")
    else:
        tz_spy.assert_not_awaited()
    create_spy.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_automation_recounts_under_lock_and_rejects_second_at_50(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch)
    tx_mocks = _patch_create_tx(monkeypatch)
    monkeypatch.setattr(
        automation_tools,
        "resolve_user_timezone_name",
        create_autospec(sector_mod.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    # First call sees 49 (succeeds), second call under lock sees 50 (rejected).
    list_spy = create_autospec(
        company_auto_db.list_automations_for_scope_db,
        side_effect=[([], 49), ([], 50)],
    )
    monkeypatch.setattr(automation_tools, "list_automations_for_scope_db", list_spy)
    create_spy = create_autospec(
        automation_lifecycle.create_automation,
        return_value=_make_automation_row(user_id="user-1", tz="UTC"),
    )
    monkeypatch.setattr(automation_lifecycle, "create_automation", create_spy)

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        first = await server.call_tool(
            "create_automation",
            {
                "name": "Number 50",
                "instruction": "Should succeed",
                "cron_expression": "0 9 * * *",
            },
        )
        second = await server.call_tool(
            "create_automation",
            {
                "name": "Number 51",
                "instruction": "Should fail",
                "cron_expression": "0 9 * * *",
            },
        )
    finally:
        _reset_principal(tokens)

    assert first.is_error is False
    err = _parse_error(second)
    assert err["error"] == "limit_reached"
    assert "50" in err["message"]
    assert list_spy.await_count == 2
    assert all(call.kwargs["conn"] is tx_mocks["conn"] for call in list_spy.await_args_list)
    assert create_spy.await_count == 1


@pytest.mark.asyncio
async def test_create_automation_rejects_non_personal_classified_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _patch_common(monkeypatch)
    tx_mocks = _patch_create_tx(monkeypatch, events=events, scope_result="research_tracking")
    monkeypatch.setattr(
        automation_tools,
        "resolve_user_timezone_name",
        create_autospec(sector_mod.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    monkeypatch.setattr(
        automation_tools,
        "list_automations_for_scope_db",
        create_autospec(company_auto_db.list_automations_for_scope_db, return_value=([], 0)),
    )
    create_spy = create_autospec(automation_lifecycle.create_automation)
    monkeypatch.setattr(automation_lifecycle, "create_automation", create_spy)

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(
            "create_automation",
            {
                "name": "Tracked Company Earnings",
                "instruction": "Watch earnings",
                "cron_expression": "0 9 * * *",
            },
        )
    finally:
        _reset_principal(tokens)

    err = _parse_error(res)
    assert err["error"] == "invalid_argument"
    assert "研究跟踪任务" in err["message"]
    assert "tx_rollback" in events
    assert "tx_commit" not in events
    tx_mocks["conn"].transaction.assert_called_once()
    create_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_automation_rolls_back_when_persisted_row_scope_is_not_personal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _patch_common(monkeypatch)
    tx_mocks = _patch_create_tx(monkeypatch, events=events, scope_result="personal")
    monkeypatch.setattr(
        automation_tools,
        "resolve_user_timezone_name",
        create_autospec(sector_mod.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    monkeypatch.setattr(
        automation_tools,
        "list_automations_for_scope_db",
        create_autospec(company_auto_db.list_automations_for_scope_db, return_value=([], 0)),
    )
    create_spy = create_autospec(
        automation_lifecycle.create_automation,
        return_value=_make_automation_row(user_id="user-1", scope="research_tracking", tz="UTC"),
    )
    monkeypatch.setattr(automation_lifecycle, "create_automation", create_spy)

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(
            "create_automation",
            {
                "name": "Looks Personal Until Write",
                "instruction": "Watch earnings",
                "cron_expression": "0 9 * * *",
            },
        )
    finally:
        _reset_principal(tokens)

    err = _parse_error(res)
    assert err["error"] == "invalid_argument"
    assert "研究跟踪任务" in err["message"]
    create_spy.assert_awaited_once()
    tx_mocks["conn"].transaction.assert_called_once()
    assert "tx_rollback" in events
    assert "tx_commit" not in events


@pytest.mark.asyncio
async def test_create_automation_rejects_colleague_or_missing_workspace_with_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch)
    monkeypatch.setattr(
        automation_tools,
        "resolve_user_timezone_name",
        create_autospec(sector_mod.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    create_spy = create_autospec(automation_lifecycle.create_automation)
    monkeypatch.setattr(automation_lifecycle, "create_automation", create_spy)

    colleague_ws_id = str(uuid4())
    missing_ws_id = str(uuid4())
    stand_in_ws_id = get_home_stand_in_id("user-1")

    async def _fake_get_ws(ws_id: str, **_kw: Any) -> dict[str, Any] | None:
        if ws_id == colleague_ws_id:
            return {"workspace_id": colleague_ws_id, "user_id": "colleague-2", "name": "Shared"}
        return None

    monkeypatch.setattr(
        ws_db, "get_workspace", create_autospec(ws_db.get_workspace, side_effect=_fake_get_ws)
    )

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        for ws_id in (colleague_ws_id, missing_ws_id, stand_in_ws_id):
            res = await server.call_tool(
                "create_automation",
                {
                    "name": "Bad WS",
                    "instruction": "Check workspace",
                    "cron_expression": "0 9 * * *",
                    "workspace_id": ws_id,
                },
            )
            assert _parse_error(res)["error"] == "not_found"
    finally:
        _reset_principal(tokens)

    create_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_automation_hashes_instruction_in_audit_and_passes_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audits: list[dict[str, Any]] = []
    _patch_common(monkeypatch, audit_records=audits)
    _patch_create_tx(monkeypatch)

    secret_instruction = "SECRET_PORTFOLIO_INSTRUCTION_XYZ_987654"
    expected_sha16 = hashlib.sha256(secret_instruction.encode("utf-8")).hexdigest()[:16]
    warning_text = "该定时任务涉及报告生成，请先配置 report_profile。"

    monkeypatch.setattr(
        automation_tools,
        "list_automations_for_scope_db",
        create_autospec(company_auto_db.list_automations_for_scope_db, return_value=([], 0)),
    )
    monkeypatch.setattr(
        automation_lifecycle,
        "create_automation",
        create_autospec(
            automation_lifecycle.create_automation,
            return_value=_make_automation_row(
                user_id="user-1",
                instruction=secret_instruction,
                tz="America/New_York",
                extra={"report_delivery_warning": warning_text},
            ),
        ),
    )

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(
            "create_automation",
            {
                "name": "Weekly Report",
                "instruction": secret_instruction,
                "cron_expression": "0 8 * * 1",
                "timezone": "America/New_York",
            },
        )
    finally:
        _reset_principal(tokens)

    assert res.is_error is False
    body = _decode_result(res)
    assert body["report_delivery_warning"] == warning_text
    assert len(audits) == 1
    args_summary = audits[0]["args_summary"]
    assert secret_instruction not in json.dumps(args_summary, ensure_ascii=False)
    assert args_summary["instruction_summary"]["sha256"] == expected_sha16
    assert args_summary["instruction_summary"]["chars"] == len(secret_instruction)


@pytest.mark.asyncio
async def test_create_automation_populates_warning_from_report_delivery_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch)
    _patch_create_tx(monkeypatch)
    warning_text = "缺少报告投递配置"

    monkeypatch.setattr(
        automation_tools,
        "resolve_user_timezone_name",
        create_autospec(sector_mod.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    monkeypatch.setattr(
        automation_tools,
        "list_automations_for_scope_db",
        create_autospec(company_auto_db.list_automations_for_scope_db, return_value=([], 0)),
    )
    monkeypatch.setattr(
        automation_lifecycle,
        "create_automation",
        create_autospec(
            automation_lifecycle.create_automation,
            return_value=_make_automation_row(user_id="user-1", instruction="生成周报"),
        ),
    )
    monkeypatch.setattr(
        automation_tools,
        "build_missing_report_profile_warning",
        create_autospec(
            report_delivery.build_missing_report_profile_warning, return_value=warning_text
        ),
    )

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(
            "create_automation",
            {
                "name": "Weekly Report",
                "instruction": "生成周报",
                "cron_expression": "0 9 * * 1",
            },
        )
    finally:
        _reset_principal(tokens)

    assert res.is_error is False
    assert _decode_result(res)["report_delivery_warning"] == warning_text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["pause_automation", "resume_automation"])
@pytest.mark.parametrize(
    ("case", "row_factory"),
    [
        ("missing", lambda _aid: None),
        (
            "company",
            lambda aid: _make_automation_row(automation_id=aid, user_id="user-1", scope="company"),
        ),
        (
            "research_tracking",
            lambda aid: _make_automation_row(
                automation_id=aid, user_id="user-1", scope="research_tracking"
            ),
        ),
        (
            "other_user",
            lambda aid: _make_automation_row(
                automation_id=aid, user_id="other-user", scope="personal"
            ),
        ),
    ],
)
async def test_pause_resume_return_not_found_for_non_personal_or_unowned(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    case: str,
    row_factory: Any,
) -> None:
    _patch_common(monkeypatch)
    aid = str(uuid4())
    row = row_factory(aid)

    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(auto_db.get_automation, return_value=row),
    )
    pause_spy = create_autospec(automation_lifecycle.pause_automation)
    resume_spy = create_autospec(automation_lifecycle.resume_automation)
    monkeypatch.setattr(automation_lifecycle, "pause_automation", pause_spy)
    monkeypatch.setattr(automation_lifecycle, "resume_automation", resume_spy)

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(tool_name, {"automation_id": aid})
    finally:
        _reset_principal(tokens)

    assert _parse_error(res)["error"] == "not_found", f"case={case} must return not_found"
    pause_spy.assert_not_awaited()
    resume_spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["pause_automation", "resume_automation"])
async def test_pause_resume_reject_colleague_workspace_automation_with_not_found(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    _patch_common(monkeypatch)
    aid = str(uuid4())
    colleague_ws_id = str(uuid4())
    row = _make_automation_row(
        automation_id=aid,
        user_id="user-1",
        scope="personal",
        workspace_id=colleague_ws_id,
    )
    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(auto_db.get_automation, return_value=row),
    )
    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(
            ws_db.get_workspace,
            return_value={"workspace_id": colleague_ws_id, "user_id": "colleague-2"},
        ),
    )
    pause_spy = create_autospec(automation_lifecycle.pause_automation)
    resume_spy = create_autospec(automation_lifecycle.resume_automation)
    monkeypatch.setattr(automation_lifecycle, "pause_automation", pause_spy)
    monkeypatch.setattr(automation_lifecycle, "resume_automation", resume_spy)

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(tool_name, {"automation_id": aid})
    finally:
        _reset_principal(tokens)

    assert _parse_error(res)["error"] == "not_found"
    pause_spy.assert_not_awaited()
    resume_spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "exc"),
    [
        ("pause_automation", automation_lifecycle.AutomationRefusal("Already paused")),
        ("resume_automation", automation_lifecycle.AutomationRefusal("Cannot resume now")),
        ("pause_automation", ValueError("State conflict")),
        ("resume_automation", ValueError("State conflict")),
    ],
)
async def test_pause_resume_map_refusal_and_value_error_to_conflict(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    exc: Exception,
) -> None:
    _patch_common(monkeypatch)
    aid = str(uuid4())
    row = _make_automation_row(automation_id=aid, user_id="user-1", scope="personal")
    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(auto_db.get_automation, return_value=row),
    )
    target_attr = tool_name
    monkeypatch.setattr(
        automation_lifecycle,
        target_attr,
        create_autospec(getattr(automation_lifecycle, target_attr), side_effect=exc),
    )

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        res = await server.call_tool(tool_name, {"automation_id": aid})
    finally:
        _reset_principal(tokens)

    err = _parse_error(res)
    assert err["error"] == "conflict"
    assert err["retryable"] is False


@pytest.mark.asyncio
async def test_pause_and_resume_call_lifecycle_with_history_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kinds: list[str] = []
    _patch_common(monkeypatch, run_tool_kinds=captured_kinds)

    aid = str(UUID("11111111-1111-1111-1111-111111111111"))
    personal_row = _make_automation_row(
        automation_id=aid, user_id="user-1", scope="personal", status="active"
    )
    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(auto_db.get_automation, return_value=personal_row),
    )

    seen_contexts: list[tuple[str, str | None, str | None]] = []

    async def _fake_pause(automation_id: str, user_id: str, **_kw: Any) -> dict[str, Any]:
        ctx = get_current_history_context()
        seen_contexts.append(
            ("pause", ctx.actor_user_id if ctx else None, ctx.action if ctx else None)
        )
        return _make_automation_row(automation_id=automation_id, user_id=user_id, status="paused")

    async def _fake_resume(automation_id: str, user_id: str, **_kw: Any) -> dict[str, Any]:
        ctx = get_current_history_context()
        seen_contexts.append(
            ("resume", ctx.actor_user_id if ctx else None, ctx.action if ctx else None)
        )
        return _make_automation_row(automation_id=automation_id, user_id=user_id, status="active")

    pause_spy = create_autospec(automation_lifecycle.pause_automation, side_effect=_fake_pause)
    resume_spy = create_autospec(automation_lifecycle.resume_automation, side_effect=_fake_resume)
    monkeypatch.setattr(automation_lifecycle, "pause_automation", pause_spy)
    monkeypatch.setattr(automation_lifecycle, "resume_automation", resume_spy)

    server = mcp_server_mod.create_mcp_server()
    tokens = _bind_principal(user_id="user-1", scopes=("automation:write",))
    try:
        paused = await server.call_tool("pause_automation", {"automation_id": aid})
        resumed = await server.call_tool("resume_automation", {"automation_id": aid})
    finally:
        _reset_principal(tokens)

    assert paused.is_error is False
    paused_body = _decode_result(paused)
    assert resumed.is_error is False
    resumed_body = _decode_result(resumed)
    assert paused_body["automation_id"] == aid
    assert paused_body["status"] == "paused"
    assert resumed_body["automation_id"] == aid
    assert resumed_body["status"] == "active"
    assert seen_contexts == [
        ("pause", "user-1", "pause"),
        ("resume", "user-1", "resume"),
    ]
    assert captured_kinds == ["read", "read"]
    pause_spy.assert_awaited_once_with(aid, "user-1")
    resume_spy.assert_awaited_once_with(aid, "user-1")
