"""Per-user earnings calendar sync service.

Never logs OAuth tokens, calendar IDs, or event contents.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
import logging
import re
from typing import Any, Literal
import uuid
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row

from src.dalton.capabilities import (
    CapabilityId,
    has_capability,
    personal_integration_capability,
)
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import IntegrationStatus
from src.dalton.database.automation_execution_lock import (
    _clean_identity,
    _early_identity_code,
    check_execution_identity,
    lock_report_execution,
)
from src.dalton.integrations.constants import (
    GOOGLE_CALENDAR_MIN_SCOPES,
)
from src.dalton.integrations.feishu_calendar import (
    FEISHU_EARNINGS_REQUIRED_SCOPES,
    FeishuCalendarAPIError,
    FeishuCalendarClientProtocol,
    build_feishu_earnings_idempotency_key,
    classify_feishu_write_error,
    feishu_earnings_create_event,
    feishu_earnings_delete_event,
    feishu_earnings_get_event,
    feishu_earnings_list_events,
    get_feishu_calendar_client,
    verify_feishu_calendar_owner,
)
from src.dalton.integrations.google_calendar import (
    GoogleCalendarAPIError,
    GoogleCalendarClientProtocol,
    get_google_calendar_client,
    google_earnings_create_event,
    google_earnings_delete_event,
    google_earnings_get_event,
    google_earnings_list_events,
    verify_google_calendar_owner,
)
from src.dalton.integrations.oauth_clients import (
    FeishuOAuthClientProtocol,
    GoogleOAuthClientProtocol,
)
from src.dalton.report_skills import automation_writes_tracker_calendar
from src.dalton.services.user_integrations_oauth import (
    PersonalIntegrationError,
    ensure_fresh_access_token,
    is_calendar_write_authorized,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

TRACKER_DEFAULT_TIMEZONE = "America/New_York"

TRACKER_GCAL_MARKER = "Created by Dalton earnings tracker"
TRACKER_GCAL_SUMMARY_MAX = 300
TRACKER_GCAL_DESCRIPTION_MAX = 8000

TRACKER_GCAL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TRACKER_GCAL_TRACKER_SUMMARY_RE = re.compile(r"^.+ \([A-Z0-9.]+\) Earnings — ")
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Per-user earnings calendar sync, binding guard & dual-provider dispatch
# ---------------------------------------------------------------------------

EARNINGS_CALENDAR_AUTOMATION_NAME = "dalton-my-earnings-calendar"
EARNINGS_CALENDAR_METADATA_KEY = "earnings_calendar"
EARNINGS_CALENDAR_SKILL_NAME = "dalton-earnings-calendar-sync"
EARNINGS_CALENDAR_DEFAULT_CRON = "0 7 * * 6"
EARNINGS_CALENDAR_FIXED_INSTRUCTION = (
    f"读取并执行 {EARNINGS_CALENDAR_SKILL_NAME} 技能，按本周隔离名单核查官方财报披露日并同步至本人绑定的日历。"
)
EARNINGS_CALENDAR_PROVIDERS: frozenset[str] = frozenset({"google", "feishu"})
EARNINGS_CALENDAR_BINDING_PROTECTED_CODE = "earnings_calendar_binding_protected"
_FORBIDDEN_PLAN_CALENDAR_KEYS: frozenset[str] = frozenset(
    {
        "attendees",
        "addedAttendees",
        "removedAttendeeEmails",
        "need_notification",
        "notificationLevel",
        "send_updates",
        "sendUpdates",
        "reminders",
        "overrideReminders",
        "use_default_reminders",
        "useDefaultReminders",
        "location",
    }
)


def enabled_earnings_calendar_providers(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> list[str]:
    """Return enabled personal calendar providers via ``personal_integration_capability``."""
    enabled: list[str] = []
    for provider in ("google", "feishu"):
        cap = personal_integration_capability(provider, "calendar")
        if cap is not None and has_capability(cap, capabilities=capabilities):
            enabled.append(provider)
    return enabled


def earnings_calendar_marker_for(automation_id: str) -> str:
    """Return the per-automation managed marker line embedded in event descriptions."""
    cleaned = str(automation_id or "").strip().lower()
    if not cleaned:
        raise ValueError("automation_id is required for earnings calendar marker")
    return f"{TRACKER_GCAL_MARKER} | automation_id={cleaned}"


def with_earnings_calendar_marker(description: str, *, automation_id: str) -> str:
    """Append the per-automation managed marker line if absent."""
    marker = earnings_calendar_marker_for(automation_id)
    text = str(description or "").rstrip()
    if marker in text:
        return text
    if not text:
        return marker
    return f"{text}\n{marker}"


def is_earnings_calendar_event_for_automation(
    event: Mapping[str, Any],
    *,
    automation_id: str,
) -> bool:
    """Return True iff ``event`` carries the managed earnings title and exact ``automation_id`` marker."""
    cleaned_auto = str(automation_id or "").strip().lower()
    if not cleaned_auto:
        return False
    summary = event.get("summary") if isinstance(event.get("summary"), str) else ""
    description = event.get("description") if isinstance(event.get("description"), str) else ""
    if TRACKER_GCAL_TRACKER_SUMMARY_RE.match(summary) is None:
        return False
    return earnings_calendar_marker_for(cleaned_auto) in description


def has_earnings_calendar_binding(row_or_meta: Any) -> bool:
    """Return True if an automation row or metadata mapping holds a non-None ``earnings_calendar`` binding."""
    if not isinstance(row_or_meta, Mapping):
        return False
    meta = row_or_meta.get("metadata") if "metadata" in row_or_meta else row_or_meta
    if not isinstance(meta, Mapping):
        return False
    return meta.get(EARNINGS_CALENDAR_METADATA_KEY) is not None


def normalize_earnings_calendar_binding(raw: Any) -> dict[str, Any]:
    """Validate and normalize ``metadata.earnings_calendar`` to canonical ``{provider, calendar_id, tickers}``."""
    from src.dalton.watchlist.service import normalize_tickers_input

    if not isinstance(raw, Mapping):
        raise ValueError("earnings_calendar binding must be a mapping")
    provider = str(raw.get("provider") or "").strip().lower()
    if provider not in EARNINGS_CALENDAR_PROVIDERS:
        raise ValueError("earnings_calendar.provider must be 'google' or 'feishu'")
    calendar_id = str(raw.get("calendar_id") or "").strip()
    if not calendar_id:
        raise ValueError("earnings_calendar.calendar_id is required")
    tickers = normalize_tickers_input(raw.get("tickers"))
    return {
        "provider": provider,
        "calendar_id": calendar_id,
        "tickers": tickers,
    }


def extract_earnings_calendar_binding(metadata: Any) -> dict[str, Any] | None:
    """Extract and normalize ``metadata.earnings_calendar``, or return ``None`` if absent/invalid."""
    if not isinstance(metadata, Mapping):
        return None
    raw = metadata.get(EARNINGS_CALENDAR_METADATA_KEY)
    if raw is None:
        return None
    try:
        return normalize_earnings_calendar_binding(raw)
    except ValueError:
        return None


def _raw_ws_value(value: Any) -> Any:
    """Unwrap ``uuid.UUID`` to its string form without stripping or case-folding strings."""
    return str(value) if isinstance(value, uuid.UUID) else value


def _strict_json_equal(left: Any, right: Any) -> bool:
    """Strict structural & type equality (distinguishing ``bool`` vs ``int``, keys, order, whitespace)."""
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        if left.keys() != right.keys():
            return False
        return all(_strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_strict_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _make_binding_refusal(message: str, *, field: str) -> Any:
    from src.server.services.automations.lifecycle import AutomationRefusal

    exc = AutomationRefusal(message, field=field)
    exc.schedule_error_code = EARNINGS_CALENDAR_BINDING_PROTECTED_CODE  # type: ignore[attr-defined]
    return exc


def guard_earnings_calendar_binding_write(
    *,
    existing: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
    mode: Literal["write", "rollback"] = "write",
    raw_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Single guard protecting the 5 server-fixed fields of a personal earnings-calendar task.

    Protected fields: ``name``, ``instruction``, ``scope``, ``workspace_id``, and
    ``metadata.earnings_calendar`` (compared by raw values: no whitespace stripping,
    strict type/key equality on the binding object).

    - ``mode="write"`` (REST create/PATCH, LiveFS file sync, company writes, non-calendar Dalton schedule):
      - Rejects creating or adding ``metadata.earnings_calendar`` outside the server assembly path,
        and rejects writing/altering ``metadata.earnings_calendar`` on any non-personal task.
      - For an existing personal task with ``metadata.earnings_calendar``: any supplied protected
        field strictly identical to stored state is preserved (keeping ``scope="personal"``);
        any difference (or stripping ``earnings_calendar`` from ``metadata``) raises ``AutomationRefusal``.
    - ``mode="rollback"`` (``automation_recycle.rollback_automation``):
      - For a task with ``metadata.earnings_calendar``, returns the 5 current field values to
        preserve while letting all other fields roll back.
    """
    existing_meta = (
        existing.get("metadata")
        if isinstance(existing, Mapping) and isinstance(existing.get("metadata"), Mapping)
        else {}
    )
    existing_has_binding = has_earnings_calendar_binding(existing)

    if mode == "rollback":
        if not existing_has_binding:
            return {}
        assert existing is not None
        return {
            "name": existing.get("name"),
            "instruction": existing.get("instruction"),
            "scope": existing.get("scope") if existing.get("scope") is not None else "personal",
            "workspace_id": (
                str(existing["workspace_id"])
                if existing.get("workspace_id") is not None
                else None
            ),
            "metadata": dict(existing_meta),
        }

    cand_has_meta = "metadata" in candidate and candidate.get("metadata") is not None
    cand_meta = candidate.get("metadata") if cand_has_meta else None
    cand_sets_binding = (
        isinstance(cand_meta, Mapping)
        and cand_meta.get(EARNINGS_CALENDAR_METADATA_KEY) is not None
    )

    if existing is not None and existing.get("scope") not in (None, "personal"):
        if cand_sets_binding or existing_has_binding:
            raise _make_binding_refusal(
                "非个人任务不能写入或修改财报日历绑定（metadata.earnings_calendar）。",
                field="metadata",
            )
        return {}

    if not existing_has_binding:
        if cand_sets_binding:
            raise _make_binding_refusal(
                "个人财报日历绑定只能通过本人对话中的 dalton_schedule_automation 配置，不能直接创建或写入。",
                field="metadata",
            )
        return {}

    assert existing is not None
    existing_name = existing.get("name")
    existing_instruction = existing.get("instruction")
    existing_scope = existing.get("scope") if existing.get("scope") is not None else "personal"
    existing_ws = _raw_ws_value(existing.get("workspace_id"))
    existing_binding = existing_meta.get(EARNINGS_CALENDAR_METADATA_KEY)

    if "name" in candidate and candidate.get("name") is not None:
        if candidate.get("name") != existing_name:
            raise _make_binding_refusal(
                "个人财报日历任务的名称由服务端固定，不能修改。",
                field="name",
            )

    if "instruction" in candidate and candidate.get("instruction") is not None:
        if candidate.get("instruction") != existing_instruction:
            raise _make_binding_refusal(
                "个人财报日历任务的执行指令由服务端固定，不能修改。",
                field="instruction",
            )

    if "workspace_id" in candidate:
        if _raw_ws_value(candidate.get("workspace_id")) != existing_ws:
            raise _make_binding_refusal(
                "个人财报日历任务固定运行在本人 Home，不能修改 workspace_id。",
                field="workspace_id",
            )

    if raw_fields is not None:
        if "scope" in raw_fields and raw_fields.get("scope") is not None:
            if raw_fields.get("scope") != existing_scope:
                raise _make_binding_refusal(
                    "个人财报日历任务固定为 personal，不能修改 scope。",
                    field="scope",
                )
        elif isinstance(candidate, dict) and "scope" in candidate:
            if candidate.get("scope") != existing_scope:
                candidate.pop("scope", None)
    elif "scope" in candidate and candidate.get("scope") is not None:
        if candidate.get("scope") != existing_scope:
            raise _make_binding_refusal(
                "个人财报日历任务固定为 personal，不能修改 scope。",
                field="scope",
            )

    if cand_has_meta:
        if not isinstance(cand_meta, Mapping):
            raise _make_binding_refusal(
                "个人财报日历绑定由服务端受控维护，不能直接修改或移除。",
                field="metadata",
            )
        if not _strict_json_equal(
            cand_meta.get(EARNINGS_CALENDAR_METADATA_KEY), existing_binding
        ):
            raise _make_binding_refusal(
                "个人财报日历绑定（metadata.earnings_calendar）只能通过本人对话中的 dalton_schedule_automation 改绑，不能直接修改或移除。",
                field="metadata",
            )

    return {}


def guard_earnings_calendar_create(data: Any, workspace_id: Any, metadata: Any) -> None:
    """Thin lifecycle create hook delegating raw upstream arguments to ``guard_earnings_calendar_binding_write``."""
    guard_earnings_calendar_binding_write(
        existing=None,
        candidate={
            "name": getattr(data, "name", None),
            "instruction": getattr(data, "instruction", None),
            "workspace_id": workspace_id,
            "metadata": metadata,
        },
        mode="write",
    )


def guard_earnings_calendar_locked_update(
    locked_row: Mapping[str, Any],
    effective_kwargs: dict[str, Any],
    raw_fields: Mapping[str, Any] | None = None,
) -> None:
    """Thin lifecycle row-lock update hook delegating to ``guard_earnings_calendar_binding_write``."""
    guard_earnings_calendar_binding_write(
        existing=locked_row,
        candidate=effective_kwargs,
        mode="write",
        raw_fields=raw_fields,
    )


async def verify_user_calendar_binding_target(
    *,
    user_id: str,
    provider: str,
    calendar_id: str,
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    feishu_oauth_client: FeishuOAuthClientProtocol | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Verify capability, personal connection, write authorization, and calendar ``owner`` role."""
    prov = str(provider or "").strip().lower()
    cal_id = str(calendar_id or "").strip()
    if prov not in EARNINGS_CALENDAR_PROVIDERS:
        return None, {
            "ok": False,
            "error": "invalid_calendar_provider",
            "message": "calendar_provider 仅支持 'google' 或 'feishu'。",
        }
    if not cal_id:
        return None, {
            "ok": False,
            "error": "missing_calendar_id",
            "message": "请指定目标日历 calendar_id。",
        }
    cap = personal_integration_capability(prov, "calendar")
    if cap is None or not has_capability(cap):
        return None, {
            "ok": False,
            "error": "capability_disabled",
            "message": f"当前部署未开启 {prov} 日历能力。",
        }

    conn_row = await integrations_db.get_connection(
        user_id, prov, "calendar", decrypt_tokens=False
    )
    if conn_row is None:
        return None, {
            "ok": False,
            "error": "not_connected",
            "message": f"你尚未连接 {prov} 日历，请先在「设置 → 外部集成」完成连接并授予日历写入权限。",
        }
    if conn_row.status == IntegrationStatus.NEEDS_REAUTH:
        return None, {
            "ok": False,
            "error": "needs_reauth",
            "message": f"你的 {prov} 日历授权已失效，请前往「设置 → 外部集成」重新授权后再试。",
        }
    if conn_row.status != IntegrationStatus.CONNECTED:
        return None, {
            "ok": False,
            "error": "not_connected",
            "message": f"你的 {prov} 日历连接当前不可用，请先在「设置 → 外部集成」重新连接后再试。",
        }
    if not is_calendar_write_authorized(conn_row):
        return None, {
            "ok": False,
            "error": "calendar_write_scope_missing",
            "message": f"你的 {prov} 日历尚未授予写入权限，请先在「设置 → 外部集成」开启日历写入授权。",
        }

    req_scopes = (
        GOOGLE_CALENDAR_MIN_SCOPES
        if prov == "google"
        else FEISHU_EARNINGS_REQUIRED_SCOPES
    )
    try:
        fresh = await ensure_fresh_access_token(
            user_id,
            prov,
            "calendar",
            required_scopes=req_scopes,
            google_client=google_oauth_client,
            feishu_client=feishu_oauth_client,
        )
    except PersonalIntegrationError as exc:
        return None, {
            "ok": False,
            "error": exc.code,
            "message": str(exc),
        }

    bound_row = await integrations_db.get_connection(
        user_id, prov, "calendar", decrypt_tokens=False
    )
    if (
        bound_row is None
        or bound_row.status != IntegrationStatus.CONNECTED
        or bound_row.auth_epoch != fresh.auth_epoch
        or bound_row.provider_account_id != fresh.provider_account_id
    ):
        return None, {
            "ok": False,
            "error": "integration_epoch_revoked",
            "message": "日历连接身份或授权代次已变更，请重试。",
        }
    if not is_calendar_write_authorized(bound_row, granted_scopes=fresh.granted_scopes):
        return None, {
            "ok": False,
            "error": "calendar_write_scope_missing",
            "message": f"你的 {prov} 日历尚未授予写入权限，请先在「设置 → 外部集成」开启日历写入授权。",
        }

    try:
        if prov == "google":
            g_cli = google_client or get_google_calendar_client()
            owned_cal = await verify_google_calendar_owner(
                g_cli, access_token=fresh.access_token, calendar_id=cal_id
            )
        else:
            f_cli = feishu_client or get_feishu_calendar_client()
            owned_cal = await verify_feishu_calendar_owner(
                f_cli, access_token=fresh.access_token, calendar_id=cal_id
            )
    except (GoogleCalendarAPIError, FeishuCalendarAPIError) as exc:
        return None, {
            "ok": False,
            "error": "calendar_owner_check_failed",
            "message": f"核验日历所有权失败：{exc}",
        }

    if owned_cal is None:
        return None, {
            "ok": False,
            "error": "calendar_not_owned",
            "message": "只能选择你本人拥有的日历（owner），不支持写入共享或他人日历。",
        }

    return {
        "provider": prov,
        "calendar_id": str(owned_cal.get("calendar_id") or cal_id).strip(),
        "calendar": owned_cal,
        "provider_account_id": fresh.provider_account_id,
        "auth_epoch": fresh.auth_epoch,
        "access_token": fresh.access_token,
    }, None


def _earnings_event_times(day_str: str, timing: str) -> tuple[dict[str, str], dict[str, str]]:
    parsed_day = date.fromisoformat(day_str)
    if timing == "BMO":
        return (
            {"dateTime": f"{day_str}T08:00:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
            {"dateTime": f"{day_str}T08:30:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
        )
    if timing == "AMC":
        return (
            {"dateTime": f"{day_str}T16:00:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
            {"dateTime": f"{day_str}T16:30:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
        )
    nxt = (parsed_day + timedelta(days=1)).isoformat()
    return {"date": day_str}, {"date": nxt}


def _earnings_event_clock_et(value: Any) -> datetime | None:
    if not isinstance(value, Mapping):
        return None
    stamp = value.get("dateTime")
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    text = stamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        zone_name = str(value.get("timeZone") or TRACKER_DEFAULT_TIMEZONE).strip()
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(zone_name))
        except Exception:
            return None
    return parsed.astimezone(ZoneInfo(TRACKER_DEFAULT_TIMEZONE))


def _earnings_slot_matches(event: Mapping[str, Any], day_str: str, timing: str) -> bool:
    start = event.get("start")
    end = event.get("end")
    target = date.fromisoformat(day_str)
    et = ZoneInfo(TRACKER_DEFAULT_TIMEZONE)
    if timing in ("BMO", "AMC"):
        start_at = _earnings_event_clock_et(start)
        end_at = _earnings_event_clock_et(end)
        if start_at is None or end_at is None:
            return False
        hour = 8 if timing == "BMO" else 16
        exp_start = datetime.combine(target, datetime.min.time(), tzinfo=et).replace(hour=hour)
        exp_end = exp_start + timedelta(minutes=30)
        return start_at == exp_start and end_at == exp_end
    if not isinstance(start, Mapping) or not isinstance(end, Mapping):
        return False
    if start.get("dateTime") or end.get("dateTime"):
        return False
    nxt = (target + timedelta(days=1)).isoformat()
    return start.get("date") == day_str and end.get("date") == nxt


def _build_backend_earnings_event(
    item: Mapping[str, Any],
    *,
    scan_date: str,
    automation_id: str,
) -> dict[str, Any]:
    ticker = str(item.get("ticker") or "").strip().upper()
    name = str(item.get("name") or ticker).strip() or ticker
    day_str = str(item.get("date") or "").strip()
    if not ticker or TRACKER_GCAL_DATE_RE.fullmatch(day_str) is None:
        raise ValueError("invalid ticker or date")
    date.fromisoformat(day_str)
    raw_timing = str(item.get("timing") or "TBD").strip().upper()
    timing = raw_timing if raw_timing in ("BMO", "AMC") else "TBD"
    tag = timing if timing in ("BMO", "AMC") else "时间未定"
    quarter = str(item.get("quarter") or "").strip()
    source = str(item.get("source") or "").strip()
    confidence = str(item.get("confidence") or "").strip()
    summary = f"{name} ({ticker}) Earnings — {quarter} [{tag}]"
    if len(summary) > TRACKER_GCAL_SUMMARY_MAX or TRACKER_GCAL_TRACKER_SUMMARY_RE.match(summary) is None:
        raise ValueError("invalid generated summary")
    desc_lines = [line for line in (source, f"Scanned {scan_date}", f"Confidence: {confidence}" if confidence else "") if line]
    description = with_earnings_calendar_marker("\n".join(desc_lines), automation_id=automation_id)
    if len(description) > TRACKER_GCAL_DESCRIPTION_MAX:
        raise ValueError("description too long")
    start, end = _earnings_event_times(day_str, timing)
    return {
        "ticker": ticker,
        "name": name,
        "date": day_str,
        "timing": timing,
        "summary": summary,
        "description": description,
        "start": start,
        "end": end,
    }


def _has_forbidden_calendar_keys(obj: Any) -> str | None:
    if isinstance(obj, Mapping):
        for key in obj:
            if str(key) in _FORBIDDEN_PLAN_CALENDAR_KEYS and obj[key] is not None:
                return str(key)
    return None


def _validate_earnings_sync_plan(
    plan: Mapping[str, Any],
    *,
    expected_provider: str,
    expected_calendar_id: str,
    expected_automation_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    forbidden = _has_forbidden_calendar_keys(plan)
    if forbidden is not None:
        return None, {
            "ok": False,
            "status": "forbidden_calendar_parameter",
            "error": "forbidden_calendar_parameter",
            "message": f"财报日历同步不接受普通日历参数 '{forbidden}'。",
        }
    plan_binding = plan.get("binding")
    if not isinstance(plan_binding, Mapping):
        return None, {
            "ok": False,
            "status": "plan_binding_missing",
            "error": "plan_binding_missing",
            "message": "同步计划缺少生成时绑定信息（plan.binding），已拒绝写入。",
        }
    plan_provider = str(plan_binding.get("provider") or "").strip().lower()
    plan_cal_id = str(plan_binding.get("calendar_id") or "").strip()
    plan_auto_id = str(plan_binding.get("automation_id") or "").strip().lower()
    if (
        plan_provider != expected_provider
        or plan_cal_id != expected_calendar_id
        or (plan_auto_id and plan_auto_id != expected_automation_id.lower())
    ):
        return None, {
            "ok": False,
            "status": "plan_binding_mismatch",
            "error": "plan_binding_mismatch",
            "message": "同步计划中的日历绑定与任务当前绑定不一致，已拒绝本轮写入，请按新绑定重跑。",
        }

    scan_date = str(plan.get("scan_date") or "").strip()
    if scan_date:
        if TRACKER_GCAL_DATE_RE.fullmatch(scan_date) is None:
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.scan_date 必须为 YYYY-MM-DD。",
            }
        try:
            date.fromisoformat(scan_date)
        except ValueError:
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.scan_date 不是有效日期。",
            }
    else:
        scan_date = datetime.now(ZoneInfo(TRACKER_DEFAULT_TIMEZONE)).date().isoformat()

    raw_upserts = plan.get("upserts")
    if raw_upserts is None:
        raw_upserts = plan.get("items") or []
    if not isinstance(raw_upserts, list):
        return None, {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan.upserts 必须为列表。",
        }
    validated_upserts: list[dict[str, Any]] = []
    for item in raw_upserts:
        if not isinstance(item, Mapping):
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.upserts 每项必须为对象。",
            }
        bad_key = _has_forbidden_calendar_keys(item)
        if bad_key is not None:
            return None, {
                "ok": False,
                "status": "forbidden_calendar_parameter",
                "error": "forbidden_calendar_parameter",
                "message": f"财报日历同步不接受普通日历参数 '{bad_key}'。",
            }
        action = str(item.get("action") or "add").strip().lower()
        if action not in ("add", "replace"):
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.upserts[].action 仅支持 'add' 或 'replace'。",
            }
        try:
            ev_fields = _build_backend_earnings_event(
                item,
                scan_date=scan_date,
                automation_id=expected_automation_id,
            )
        except ValueError as exc:
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": f"计划条目参数无效：{exc}",
            }
        old_event_id = str(item.get("old_event_id") or "").strip() or None
        validated_upserts.append(
            {
                "action": action,
                "old_event_id": old_event_id,
                **ev_fields,
            }
        )

    raw_deletes = plan.get("deletes") or []
    if not isinstance(raw_deletes, list):
        return None, {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan.deletes 必须为字符串列表。",
        }
    validated_deletes: list[str] = []
    for raw_del in raw_deletes:
        if not isinstance(raw_del, str) or not raw_del.strip():
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.deletes 仅接受非空事件 ID 字符串。",
            }
        validated_deletes.append(raw_del.strip())

    return {
        "scan_date": scan_date,
        "upserts": validated_upserts,
        "deletes": validated_deletes,
    }, None


def _format_earnings_sync_upstream_error(
    exc: Exception,
    *,
    is_check_mode: bool,
) -> dict[str, Any]:
    extra_check = {"calendar_ok": False} if is_check_mode else {}
    if isinstance(exc, FeishuCalendarAPIError):
        classified = classify_feishu_write_error(exc)
        if classified is not None:
            err_code, err_msg, err_extra = classified
            return {
                "ok": False,
                "status": err_code,
                "error": err_code,
                "message": err_msg,
                **err_extra,
                **extra_check,
            }
        return {
            "ok": False,
            "status": "upstream_error",
            "error": "upstream_error",
            "message": f"飞书日历调用失败：{exc}",
            **extra_check,
        }
    status_code = getattr(exc, "status_code", None)
    err_code = "not_authorized" if status_code in (401, 403) else "upstream_error"
    return {
        "ok": False,
        "status": err_code,
        "error": err_code,
        "message": f"Google 日历调用失败：{exc}",
        **extra_check,
    }


def _validate_earnings_automation_row(
    automation: Mapping[str, Any],
    *,
    expected_user_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    row_scope = str(automation.get("scope") or "").strip().lower()
    if row_scope != "personal":
        return None, {
            "ok": False,
            "status": "forbidden_scope",
            "error": "forbidden_scope",
            "message": "earnings_sync 仅支持 scope=personal 的个人财报日历任务。",
        }
    if str(automation.get("user_id") or "").strip() != str(expected_user_id or "").strip():
        return None, {
            "ok": False,
            "status": "owner_mismatch",
            "error": "owner_mismatch",
            "message": "自动任务属主与当前调用者不一致。",
        }
    binding = extract_earnings_calendar_binding(automation.get("metadata"))
    if binding is None:
        return None, {
            "ok": False,
            "status": "earnings_calendar_not_bound",
            "error": "earnings_calendar_not_bound",
            "message": "该任务未携带有效的服务端财报日历绑定（metadata.earnings_calendar）。",
        }
    if not automation_writes_tracker_calendar(automation):
        return None, {
            "ok": False,
            "status": "skill_not_authorized",
            "error": "skill_not_authorized",
            "message": "该任务所属技能未声明 writes_tracker_calendar: true，已拒绝调用。",
        }
    provider = binding["provider"]
    cap = personal_integration_capability(provider, "calendar")
    if cap is None or not has_capability(cap):
        return None, {
            "ok": False,
            "status": "provider_capability_disabled",
            "error": "provider_capability_disabled",
            "message": f"当前部署未开启 {provider} 日历能力。",
        }
    return binding, None


async def check_earnings_calendar_sync_readonly(
    *,
    user_id: str,
    automation: Mapping[str, Any],
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    feishu_oauth_client: FeishuOAuthClientProtocol | None = None,
    now_et: datetime | None = None,
) -> dict[str, Any]:
    """Read-only plan-less connectivity, ownership, and 24h ``list_events`` check."""
    if not enabled_earnings_calendar_providers():
        return {
            "ok": False,
            "status": "capability_disabled",
            "error": "capability_disabled",
            "message": "当前部署未开启 Google 日历或飞书日历能力。",
        }

    binding, row_err = _validate_earnings_automation_row(
        automation, expected_user_id=user_id
    )
    if row_err is not None or binding is None:
        return row_err or {
            "ok": False,
            "status": "earnings_calendar_not_bound",
            "error": "earnings_calendar_not_bound",
            "message": "该任务未携带有效的服务端财报日历绑定（metadata.earnings_calendar）。",
        }

    provider = binding["provider"]
    calendar_id = binding["calendar_id"]
    row_auto = str(automation.get("automation_id") or "").strip()

    verified, verify_err = await verify_user_calendar_binding_target(
        user_id=str(user_id or "").strip(),
        provider=provider,
        calendar_id=calendar_id,
        google_client=google_client,
        feishu_client=feishu_client,
        google_oauth_client=google_oauth_client,
        feishu_oauth_client=feishu_oauth_client,
    )
    if verify_err is not None or verified is None:
        err_code = str((verify_err or {}).get("error") or "not_authorized")
        return {
            "ok": False,
            "status": err_code,
            "error": err_code,
            "message": str((verify_err or {}).get("message") or "日历校验未通过。"),
            "calendar_ok": False,
        }

    access_token = str(verified["access_token"])
    resolved_calendar_id = str(verified["calendar_id"])
    provider_account_id = verified.get("provider_account_id")
    et = ZoneInfo(TRACKER_DEFAULT_TIMEZONE)
    ref_now = now_et or datetime.now(et)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=et)
    else:
        ref_now = ref_now.astimezone(et)

    try:
        if provider == "google":
            g_cli = google_client or get_google_calendar_client()
            await google_earnings_list_events(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                time_min=ref_now.isoformat(),
                time_max=(ref_now + timedelta(hours=24)).isoformat(),
                tz_name=TRACKER_DEFAULT_TIMEZONE,
                limit=1,
            )
        else:
            f_cli = feishu_client or get_feishu_calendar_client()
            await feishu_earnings_list_events(
                f_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                time_min=ref_now.isoformat(),
                time_max=(ref_now + timedelta(hours=24)).isoformat(),
                tz_name=TRACKER_DEFAULT_TIMEZONE,
                limit=1,
            )
        return {
            "ok": True,
            "status": "ok",
            "mode": "check",
            "calendar_ok": True,
            "provider": provider,
            "calendar_id": resolved_calendar_id,
            "provider_account_id": provider_account_id,
            "automation_id": row_auto,
        }
    except (
        FeishuCalendarAPIError,
        GoogleCalendarAPIError,
    ) as exc:
        return _format_earnings_sync_upstream_error(exc, is_check_mode=True)


async def execute_earnings_calendar_sync(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    plan: Mapping[str, Any] | None = None,
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    feishu_oauth_client: FeishuOAuthClientProtocol | None = None,
    conn: Any = None,
    now_et: datetime | None = None,
) -> dict[str, Any]:
    """Per-user earnings calendar sync & check entry point (Google & Feishu).

    Verifies execution identity strictly via ``lock_report_execution`` +
    ``check_execution_identity`` (``continues_run_id=None``, ``status == 'running'``).
    """
    if not enabled_earnings_calendar_providers():
        return {
            "ok": False,
            "status": "capability_disabled",
            "error": "capability_disabled",
            "message": "当前部署未开启 Google 日历或飞书日历能力。",
        }

    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
        continues_run_id=None,
    )
    early = _early_identity_code(identity)
    if early:
        return {
            "ok": False,
            "status": early,
            "error": early,
            "message": "缺少合法的自动任务执行身份，已拒绝执行。",
        }
    if not _UUID_RE.fullmatch(identity["automation_id"]):
        return {
            "ok": False,
            "status": "not_automation_run",
            "error": "not_automation_run",
            "message": "仅限已绑定的个人财报日历自动任务运行期调用。",
        }

    # Short DB verification transaction — released strictly before any external HTTP call.
    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                row = await lock_report_execution(
                    cur,
                    identity["execution_id"],
                    for_update=False,
                )
                code = check_execution_identity(row, identity)
                if code:
                    return {
                        "ok": False,
                        "status": code,
                        "error": code,
                        "message": f"自动任务执行身份核验未通过（{code}）。",
                    }
                assert row is not None
                row_auto = str(row.get("automation_id") or "").strip()
                instruction = row.get("instruction")
                if instruction is None:
                    await cur.execute(
                        "SELECT instruction FROM automations WHERE automation_id = %s::uuid",
                        (row_auto,),
                    )
                    inst_row = await cur.fetchone()
                    if isinstance(inst_row, Mapping):
                        instruction = inst_row.get("instruction")
                automation_view = {**dict(row), "instruction": instruction or ""}

    if plan is None:
        return await check_earnings_calendar_sync_readonly(
            user_id=identity["user_id"],
            automation=automation_view,
            google_client=google_client,
            feishu_client=feishu_client,
            google_oauth_client=google_oauth_client,
            feishu_oauth_client=feishu_oauth_client,
            now_et=now_et,
        )

    binding, row_err = _validate_earnings_automation_row(
        automation_view, expected_user_id=identity["user_id"]
    )
    if row_err is not None or binding is None:
        return row_err or {
            "ok": False,
            "status": "earnings_calendar_not_bound",
            "error": "earnings_calendar_not_bound",
            "message": "该任务未携带有效的服务端财报日历绑定（metadata.earnings_calendar）。",
        }

    provider = binding["provider"]
    calendar_id = binding["calendar_id"]

    if not isinstance(plan, Mapping):
        return {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan 必须为 JSON 对象。",
        }
    validated_plan, plan_err = _validate_earnings_sync_plan(
        plan,
        expected_provider=provider,
        expected_calendar_id=calendar_id,
        expected_automation_id=row_auto,
    )
    if plan_err is not None or validated_plan is None:
        return plan_err or {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan 校验未通过。",
        }

    verified, verify_err = await verify_user_calendar_binding_target(
        user_id=identity["user_id"],
        provider=provider,
        calendar_id=calendar_id,
        google_client=google_client,
        feishu_client=feishu_client,
        google_oauth_client=google_oauth_client,
        feishu_oauth_client=feishu_oauth_client,
    )
    if verify_err is not None or verified is None:
        err_code = str((verify_err or {}).get("error") or "not_authorized")
        return {
            "ok": False,
            "status": err_code,
            "error": err_code,
            "message": str((verify_err or {}).get("message") or "日历校验未通过。"),
        }

    access_token = str(verified["access_token"])
    resolved_calendar_id = str(verified["calendar_id"])
    provider_account_id = verified.get("provider_account_id")
    g_cli = google_client or get_google_calendar_client()
    f_cli = feishu_client or get_feishu_calendar_client()

    async def _adapter_list_events(
        time_min: str, time_max: str, *, query: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if provider == "google":
            return await google_earnings_list_events(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                time_min=time_min,
                time_max=time_max,
                tz_name=TRACKER_DEFAULT_TIMEZONE,
                query=query,
                limit=limit,
            )
        return await feishu_earnings_list_events(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            time_min=time_min,
            time_max=time_max,
            tz_name=TRACKER_DEFAULT_TIMEZONE,
            query=query,
            limit=limit,
        )

    async def _adapter_get_event(event_id: str) -> dict[str, Any] | None:
        if provider == "google":
            return await google_earnings_get_event(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                event_id=event_id,
            )
        return await feishu_earnings_get_event(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            event_id=event_id,
            tz_name=TRACKER_DEFAULT_TIMEZONE,
        )

    async def _adapter_create_event(item: Mapping[str, Any]) -> dict[str, Any]:
        if provider == "google":
            return await google_earnings_create_event(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                summary=str(item["summary"]),
                description=str(item["description"]),
                start=item["start"],
                end=item["end"],
                tz_name=TRACKER_DEFAULT_TIMEZONE,
            )
        idem = build_feishu_earnings_idempotency_key(
            automation_id=row_auto,
            calendar_id=resolved_calendar_id,
            ticker=str(item["ticker"]),
            day_str=str(item["date"]),
            timing=str(item["timing"]),
        )
        return await feishu_earnings_create_event(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            summary=str(item["summary"]),
            description=str(item["description"]),
            start=item["start"],
            end=item["end"],
            tz_name=TRACKER_DEFAULT_TIMEZONE,
            idempotency_key=idem,
        )

    async def _adapter_delete_event(event_id: str) -> dict[str, Any]:
        if provider == "google":
            return await google_earnings_delete_event(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                event_id=event_id,
            )
        return await feishu_earnings_delete_event(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            event_id=event_id,
        )

    try:
        applied: list[dict[str, Any]] = []
        deleted_ids: list[str] = []
        remaining_pending_deletes: list[str] = []
        errors: list[dict[str, Any]] = []
        blocked_ids: set[str] = set(validated_plan["deletes"])
        for u in validated_plan["upserts"]:
            if u.get("old_event_id"):
                blocked_ids.add(str(u["old_event_id"]))

        async def _safe_delete_managed(target_event_id: str) -> tuple[bool, dict[str, Any] | None]:
            existing_ev = await _adapter_get_event(target_event_id)
            if existing_ev is None:
                return True, None
            if not is_earnings_calendar_event_for_automation(
                existing_ev, automation_id=row_auto
            ):
                return False, {
                    "code": "refused_not_owned_by_automation",
                    "event_id": target_event_id,
                    "message": "该事件不属于本财报日历任务（缺少匹配的 automation_id 标记），已拒绝删除。",
                }
            await _adapter_delete_event(target_event_id)
            return True, None

        for item in validated_plan["upserts"]:
            day_obj = date.fromisoformat(item["date"])
            et = ZoneInfo(TRACKER_DEFAULT_TIMEZONE)
            win_start = datetime.combine(day_obj - timedelta(days=1), datetime.min.time(), tzinfo=et)
            win_end = datetime.combine(day_obj + timedelta(days=2), datetime.min.time(), tzinfo=et)
            remote_events = await _adapter_list_events(
                win_start.isoformat(),
                win_end.isoformat(),
                query=item["ticker"],
                limit=50,
            )
            reused_id: str | None = None
            for ev in remote_events:
                cand_id = str(ev.get("event_id") or ev.get("id") or "").strip()
                if not cand_id or cand_id in blocked_ids:
                    continue
                if not is_earnings_calendar_event_for_automation(ev, automation_id=row_auto):
                    continue
                if f"({item['ticker']})" not in str(ev.get("summary") or ""):
                    continue
                if not _earnings_slot_matches(ev, item["date"], item["timing"]):
                    continue
                reused_id = cand_id
                break

            if reused_id is not None:
                event_id = reused_id
                reused = True
            else:
                created = await _adapter_create_event(item)
                event_id = str(created["event_id"])
                reused = False

            old_id = item.get("old_event_id")
            if item["action"] == "replace" and old_id and old_id != event_id:
                del_ok, del_err = await _safe_delete_managed(old_id)
                if del_ok:
                    deleted_ids.append(old_id)
                elif del_err is not None:
                    errors.append(del_err)
                    if del_err.get("code") != "refused_not_owned_by_automation":
                        remaining_pending_deletes.append(old_id)

            applied.append(
                {
                    "ticker": item["ticker"],
                    "action": item["action"],
                    "date": item["date"],
                    "timing": item["timing"],
                    "event_id": event_id,
                    "reused": reused,
                }
            )

        for del_id in validated_plan["deletes"]:
            del_ok, del_err = await _safe_delete_managed(del_id)
            if del_ok:
                deleted_ids.append(del_id)
            elif del_err is not None:
                errors.append(del_err)
                if del_err.get("code") != "refused_not_owned_by_automation":
                    remaining_pending_deletes.append(del_id)

        return {
            "ok": len(errors) == 0,
            "status": "ok" if not errors else "partial_error",
            "mode": "sync",
            "provider": provider,
            "calendar_id": resolved_calendar_id,
            "provider_account_id": provider_account_id,
            "automation_id": row_auto,
            "applied": applied,
            "deleted": deleted_ids,
            "pending_deletes": remaining_pending_deletes,
            "errors": errors,
        }
    except (
        FeishuCalendarAPIError,
        GoogleCalendarAPIError,
    ) as exc:
        return _format_earnings_sync_upstream_error(exc, is_check_mode=False)


__all__ = [
    "EARNINGS_CALENDAR_AUTOMATION_NAME",
    "EARNINGS_CALENDAR_BINDING_PROTECTED_CODE",
    "EARNINGS_CALENDAR_DEFAULT_CRON",
    "EARNINGS_CALENDAR_FIXED_INSTRUCTION",
    "EARNINGS_CALENDAR_METADATA_KEY",
    "EARNINGS_CALENDAR_PROVIDERS",
    "EARNINGS_CALENDAR_SKILL_NAME",
    "TRACKER_DEFAULT_TIMEZONE",
    "TRACKER_GCAL_MARKER",
    "TRACKER_GCAL_TRACKER_SUMMARY_RE",
    "check_earnings_calendar_sync_readonly",
    "earnings_calendar_marker_for",
    "enabled_earnings_calendar_providers",
    "execute_earnings_calendar_sync",
    "extract_earnings_calendar_binding",
    "guard_earnings_calendar_binding_write",
    "guard_earnings_calendar_create",
    "guard_earnings_calendar_locked_update",
    "has_earnings_calendar_binding",
    "is_earnings_calendar_event_for_automation",
    "normalize_earnings_calendar_binding",
    "verify_user_calendar_binding_target",
    "with_earnings_calendar_marker",
]
