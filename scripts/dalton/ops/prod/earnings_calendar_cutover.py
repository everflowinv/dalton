#!/usr/bin/env python3
"""Everflow production cutover CLI: migrate legacy earnings tracker to per-user task.

Runs inside the backend container (initializes the shared DB pool via
``open_probe_db_pool``). Never mutates the legacy task in place: always disables
the legacy task (preserving all other fields and its ledger in the original
workspace) and creates or reuses the member's single personal
``dalton-my-earnings-calendar`` task in Home.

Subcommands:
  - ``plan --user-id <id>`` (read-only; may run while the legacy task is still
    active; token refresh may update the OAuth connection row if expired).
  - ``apply --user-id <id> --confirm``: idempotently execute the 5 cutover
    steps in order (requires Home workspace running), stopping on first failure.
  - ``verify --user-id <id>`` (read-only; requires Home running; token refresh
    may update OAuth row): run ``check_earnings_calendar_sync_readonly`` and
    emit pass criteria for both normal first-run outcomes.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping, Sequence
import copy
from datetime import date, datetime
import importlib.util
import json
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.dalton.ops import gws_migration_probe as probe_mod  # noqa: E402

if TYPE_CHECKING:
    from src.dalton.integrations.feishu_calendar import FeishuCalendarClientProtocol
    from src.dalton.integrations.google_calendar import GoogleCalendarClientProtocol
    from src.dalton.integrations.oauth_clients import (
        FeishuOAuthClientProtocol,
        GoogleOAuthClientProtocol,
    )

LEGACY_SKILL_NAME = "dalton-richard-earnings"
LEGACY_REPORT_PROFILE = "richard-earnings"
LEGACY_MIGRATED_DISABLE_REASON = "migrated_to_personal_earnings_calendar"
HOME_NOT_RUNNING_MESSAGE = "先在网页打开 Home 让它运行后再执行"
REQUIRED_LEGACY_LEDGER_KEYS: tuple[str, ...] = ("confirmed", "pending", "reported")
OPTIONAL_LEGACY_LEDGER_LIST_KEYS: tuple[str, ...] = ("pending_delete_event_ids",)
ALL_LEDGER_LIST_KEYS: tuple[str, ...] = (
    *REQUIRED_LEGACY_LEDGER_KEYS,
    *OPTIONAL_LEGACY_LEDGER_LIST_KEYS,
)

_SYNC_SKILL_SCRIPT = (
    REPO_ROOT
    / "plugins"
    / "dalton"
    / "skills"
    / "dalton-earnings-calendar-sync"
    / "scripts"
    / "earnings_calendar_sync.py"
)
_LEGACY_SKILL_SCRIPT = (
    REPO_ROOT
    / "plugins"
    / "dalton"
    / "skills"
    / "dalton-richard-earnings"
    / "scripts"
    / "richard_earnings.py"
)
_SYNC_SKILL_MOD: Any = None
_LEGACY_SKILL_MOD: Any = None


def _load_script_module(mod_name: str, script_path: Path) -> Any:
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load skill module: {script_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_sync_skill_module() -> Any:
    """Import the per-user skill script once so ledger path & ET date rules have one source."""
    global _SYNC_SKILL_MOD
    if _SYNC_SKILL_MOD is None:
        _SYNC_SKILL_MOD = _load_script_module(
            "_dalton_earnings_calendar_sync_skill_shared",
            _SYNC_SKILL_SCRIPT,
        )
    return _SYNC_SKILL_MOD


def _load_legacy_skill_module() -> Any:
    """Import the legacy skill script once to reuse its ``WATCHLIST_REL`` constant."""
    global _LEGACY_SKILL_MOD
    if _LEGACY_SKILL_MOD is None:
        _LEGACY_SKILL_MOD = _load_script_module(
            "_dalton_richard_earnings_skill_shared",
            _LEGACY_SKILL_SCRIPT,
        )
    return _LEGACY_SKILL_MOD


def legacy_watchlist_rel() -> str:
    return str(_load_legacy_skill_module().WATCHLIST_REL)


def target_watchlist_rel(automation_id: str) -> str:
    sync_mod = _load_sync_skill_module()
    return str(sync_mod._watchlist_rel(sync_mod.require_automation_id(automation_id)))


def target_state_root(automation_id: str) -> str:
    sync_mod = _load_sync_skill_module()
    return str(sync_mod._state_root(sync_mod.require_automation_id(automation_id)))


def _resolve_as_of_date(as_of_date: date | None = None) -> date:
    if as_of_date is not None:
        return as_of_date
    return _load_sync_skill_module().today_et()


def _is_workspace_running(workspace: Mapping[str, Any] | None) -> bool:
    from src.server.models.workspace import WorkspaceStatus

    if not isinstance(workspace, Mapping):
        return False
    return (
        str(workspace.get("status") or "").strip().lower()
        == WorkspaceStatus.RUNNING.value
    )


def _is_legacy_earnings_automation(row: Mapping[str, Any]) -> bool:
    name = str(row.get("name") or "").strip().lower()
    instruction = str(row.get("instruction") or "").lower()
    if LEGACY_SKILL_NAME in name or LEGACY_SKILL_NAME in instruction:
        return True
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        rp = meta.get("report_profile")
        if isinstance(rp, str) and rp.strip().lower() == LEGACY_REPORT_PROFILE:
            return True
        if (
            isinstance(rp, Mapping)
            and str(rp.get("profile") or "").strip().lower() == LEGACY_REPORT_PROFILE
        ):
            return True
    return False


def _validate_legacy_watchlist_structure(raw_ledger: Any) -> None:
    """Require top-level object with confirmed/pending/reported lists; pending_delete optional list."""
    if not isinstance(raw_ledger, Mapping):
        raise ValueError("legacy_watchlist_not_object")
    for key in REQUIRED_LEGACY_LEDGER_KEYS:
        if key not in raw_ledger:
            raise ValueError(f"legacy_watchlist_missing_key:{key}")
        if not isinstance(raw_ledger[key], list):
            raise ValueError(f"legacy_watchlist_invalid_type:{key}")
    for key in OPTIONAL_LEGACY_LEDGER_LIST_KEYS:
        if key in raw_ledger and not isinstance(raw_ledger[key], list):
            raise ValueError(f"legacy_watchlist_invalid_type:{key}")


def parse_legacy_watchlist(
    raw_ledger: Any,
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """Validate legacy ``watchlist.json`` and extract future confirmed + optional pending_delete IDs."""
    _validate_legacy_watchlist_structure(raw_ledger)
    sync_mod = _load_sync_skill_module()
    today = _resolve_as_of_date(as_of_date)

    future_confirmed_event_ids: list[str] = []
    future_confirmed_missing_event_id: list[dict[str, Any]] = []
    expired_confirmed_count = 0
    seen_future: set[str] = set()

    for idx, entry in enumerate(raw_ledger["confirmed"]):
        if not isinstance(entry, Mapping):
            raise ValueError(f"legacy_watchlist_invalid_confirmed_entry:{idx}")
        parsed_day = sync_mod.parse_iso_date(entry.get("date"))
        if parsed_day is None:
            raise ValueError(f"legacy_watchlist_invalid_confirmed_date:{idx}")
        if parsed_day < today:
            expired_confirmed_count += 1
            continue
        event_id = str(entry.get("calendar_event_id") or "").strip()
        if not event_id:
            future_confirmed_missing_event_id.append(
                {
                    "ticker": str(entry.get("ticker") or ""),
                    "date": str(entry.get("date") or ""),
                }
            )
            continue
        if event_id not in seen_future:
            seen_future.add(event_id)
            future_confirmed_event_ids.append(event_id)

    pending_delete_event_ids: list[str] = []
    seen_pending_del: set[str] = set()
    for idx, raw_eid in enumerate(raw_ledger.get("pending_delete_event_ids") or []):
        if not isinstance(raw_eid, str) or not raw_eid.strip():
            raise ValueError(f"legacy_watchlist_invalid_pending_delete_item:{idx}")
        eid = raw_eid.strip()
        if eid not in seen_pending_del:
            seen_pending_del.add(eid)
            pending_delete_event_ids.append(eid)

    combined_event_ids: list[str] = list(
        dict.fromkeys([*future_confirmed_event_ids, *pending_delete_event_ids])
    )
    return {
        "as_of_date": today.isoformat(),
        "future_confirmed_count": len(future_confirmed_event_ids),
        "expired_confirmed_count": expired_confirmed_count,
        "future_confirmed_missing_event_id": future_confirmed_missing_event_id,
        "future_confirmed_event_ids": future_confirmed_event_ids,
        "pending_delete_event_ids": pending_delete_event_ids,
        "target_event_ids": combined_event_ids,
    }


def _ledger_entry_counts(ledger: Mapping[str, Any]) -> dict[str, int]:
    return {
        key: len(ledger[key]) if isinstance(ledger.get(key), list) else 0
        for key in ALL_LEDGER_LIST_KEYS
    }


def _is_ledger_non_empty(ledger: Mapping[str, Any]) -> bool:
    for key in ALL_LEDGER_LIST_KEYS:
        val = ledger.get(key)
        if val is None:
            continue
        if not isinstance(val, list) or len(val) > 0:
            return True
    return False


def build_migrated_watchlist(
    legacy_ledger: Mapping[str, Any],
    *,
    automation_id: str,
    provider: str,
    calendar_id: str,
    provider_account_id: str | None = None,
) -> dict[str, Any]:
    """Copy a validated legacy ledger and stamp ``binding`` (never fills missing keys)."""
    _validate_legacy_watchlist_structure(legacy_ledger)
    migrated = copy.deepcopy(dict(legacy_ledger))
    binding: dict[str, Any] = {
        "automation_id": str(automation_id).strip().lower(),
        "provider": str(provider).strip().lower(),
        "calendar_id": str(calendar_id).strip(),
    }
    acct = str(provider_account_id or "").strip()
    if acct:
        binding["provider_account_id"] = acct
    migrated["binding"] = binding
    return migrated


async def _ensure_workspace_manager_for_live(
    workspace: Mapping[str, Any] | None,
) -> None:
    """Initialize WorkspaceManager on demand when accessing a live running sandbox in CLI mode."""
    from src.server.models.workspace import served_from_mirror
    from src.server.services.workspace_manager import WorkspaceManager

    if workspace is not None and served_from_mirror(workspace.get("status")):
        return
    if WorkspaceManager.current() is not None:
        return
    from harness.config import ConfigContext, load_from_files

    cfg = await load_from_files(context=ConfigContext.SDK)
    WorkspaceManager.get_instance(config=cfg)


async def _read_workspace_json(
    workspace_id: str,
    rel_path: str,
    *,
    owner_user_id: str,
    workspace: Mapping[str, Any] | None = None,
    backup_ok: bool = True,
) -> dict[str, Any] | None:
    """Read a workspace JSON file through the backend's ``read_workspace_file`` entry point."""
    from fastapi import HTTPException
    from src.server.app.workspace_files import crud as workspace_files_crud

    await _ensure_workspace_manager_for_live(workspace)
    try:
        res = await workspace_files_crud.read_workspace_file(
            workspace_id=workspace_id,
            x_user_id=owner_user_id,
            path=rel_path,
            offset=0,
            limit=workspace_files_crud.DEFAULT_READ_LIMIT_LINES,
            unlimited=True,
            backup_ok=backup_ok,
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            return None
        raise
    if not backup_ok and (res or {}).get("source") == "database":
        # The sandbox is the file source for a running Home; a mirror answer means it stopped mid-run.
        raise RuntimeError(
            f"workspace not running; refusing database mirror copy of {rel_path}"
        )
    content = (res or {}).get("content")
    if not isinstance(content, str):
        raise ValueError(f"workspace file response missing text content: {rel_path}")
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError(f"workspace file is not a JSON object: {rel_path}")
    return data


async def _write_live_workspace_json(
    workspace_id: str,
    rel_path: str,
    payload: Mapping[str, Any],
    *,
    owner_user_id: str,
    conn: Any = None,
) -> None:
    """Write JSON to a running workspace sandbox via ``write_workspace_file`` and read back."""
    from src.server.app.workspace_files import crud as workspace_files_crud
    from src.server.database import workspace as ws_db

    ws = await ws_db.get_workspace(workspace_id, conn=conn)
    if not _is_workspace_running(ws):
        raise RuntimeError(f"home_workspace_not_running:{HOME_NOT_RUNNING_MESSAGE}")

    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    await _ensure_workspace_manager_for_live(ws)
    await workspace_files_crud.write_workspace_file(
        workspace_id=workspace_id,
        x_user_id=owner_user_id,
        path=rel_path,
        body=workspace_files_crud.WriteFileRequest(content=rendered),
    )
    readback = await _read_workspace_json(
        workspace_id,
        rel_path,
        owner_user_id=owner_user_id,
        workspace=ws,
        backup_ok=False,
    )
    if readback != dict(payload):
        raise RuntimeError(f"ledger_readback_mismatch:{rel_path}")


async def _find_legacy_automation(
    user_id: str,
    *,
    legacy_automation_id: str | None,
    user_rows: Sequence[Mapping[str, Any]],
    conn: Any = None,
) -> dict[str, Any] | None:
    from src.dalton.autonomy.schedule import list_all_user_automations
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
    from src.dalton.settings import get_tracker_calendar_automation_id
    from src.server.database import automation as auto_db

    explicit_id = str(
        legacy_automation_id or get_tracker_calendar_automation_id() or ""
    ).strip()
    if explicit_id:
        for owner_candidate in (user_id, COMPANY_SYSTEM_USER_ID):
            row = await auto_db.get_automation(explicit_id, owner_candidate, conn=conn)
            if row is not None:
                return dict(row)
        return None

    for row in user_rows:
        if _is_legacy_earnings_automation(row):
            return dict(row)
    company_rows = await list_all_user_automations(COMPANY_SYSTEM_USER_ID, conn=conn)
    for row in company_rows:
        if _is_legacy_earnings_automation(row):
            return dict(row)
    return None


def _build_target_metadata(
    existing_metadata: Any,
    *,
    target_binding: Mapping[str, Any],
) -> dict[str, Any]:
    from src.dalton.integrations.tracker_calendar import EARNINGS_CALENDAR_METADATA_KEY

    meta = dict(existing_metadata) if isinstance(existing_metadata, Mapping) else {}
    meta.pop("dalton_kind", None)
    meta.pop("watchlist_owner_user_id", None)
    meta.pop("watchlist_source", None)
    meta["dalton_managed"] = True
    meta[EARNINGS_CALENDAR_METADATA_KEY] = dict(target_binding)
    return meta


def _automation_matches_target(
    row: Mapping[str, Any],
    *,
    home_workspace_id: str,
    target_binding: Mapping[str, Any],
) -> bool:
    from src.dalton.integrations.tracker_calendar import (
        EARNINGS_CALENDAR_AUTOMATION_NAME,
        EARNINGS_CALENDAR_FIXED_INSTRUCTION,
        extract_earnings_calendar_binding,
    )

    if str(row.get("name") or "") != EARNINGS_CALENDAR_AUTOMATION_NAME:
        return False
    if str(row.get("scope") or "").strip().lower() != "personal":
        return False
    if str(row.get("workspace_id") or "").strip() != home_workspace_id:
        return False
    if str(row.get("instruction") or "") != EARNINGS_CALENDAR_FIXED_INSTRUCTION:
        return False
    if extract_earnings_calendar_binding(row.get("metadata")) != dict(target_binding):
        return False
    return True


def _build_first_run_pass_criteria(automation_id: str) -> dict[str, Any]:
    scan_dir = f"{target_state_root(automation_id)}/scans/<ET日期>"
    return {
        "scan_dir_template": scan_dir,
        "with_changes": {
            "condition": "plan.json 中 has_changes == true",
            "expected_files": [
                f"{scan_dir}/plan.json",
                f"{scan_dir}/sync_result.json",
                f"{scan_dir}/commit.json",
            ],
            "pass_criteria": (
                "plan.json、sync_result.json（mode=='sync'）与 commit.json 均为 ok=true 且 errors=[]；"
                "远端零重复新建、零误删。"
            ),
        },
        "without_changes": {
            "condition": "plan.json 中 has_changes == false",
            "expected_files": [
                f"{scan_dir}/plan.json",
                f"{scan_dir}/commit.json",
            ],
            "absent_files_ok": [f"{scan_dir}/sync_result.json"],
            "pass_criteria": (
                "不调用写日历、不产出 sync_result.json 属正常；"
                "plan.json（has_changes=false）与 commit.json（ok=true, applied=[], deleted=[], errors=[]）即通过。"
            ),
        },
    }


async def run_plan(
    *,
    user_id: str,
    legacy_automation_id: str | None = None,
    calendar_id: str | None = None,
    tickers: Sequence[str] | str | None = None,
    google_client: GoogleCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    conn: Any = None,
    as_of_date: date | None = None,
) -> tuple[int, dict[str, Any]]:
    """Read-only cutover plan (may run while legacy task is still active)."""
    from src.dalton.autonomy.schedule import list_all_user_automations
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.integrations.google_calendar import (
        GoogleCalendarAPIError,
        GoogleMCPElicitationRequired,
        get_google_calendar_client,
        google_earnings_get_event,
    )
    from src.dalton.integrations.tracker_calendar import (
        EARNINGS_CALENDAR_AUTOMATION_NAME,
        earnings_calendar_marker_for,
        extract_earnings_calendar_binding,
        has_earnings_calendar_binding,
        is_tracker_event,
        resolve_tracker_calendar_target_id,
        verify_user_calendar_binding_target,
    )
    from src.dalton.watchlist.service import normalize_tickers_input
    from src.server.database import workspace as ws_db
    from src.server.database.home_workspace import get_home_workspace_id, is_unbound

    uid = str(user_id or "").strip()
    reasons: list[str] = []
    if not uid:
        return 1, {"ok": False, "command": "plan", "reasons": ["missing_user_id"]}

    old_wl_rel = legacy_watchlist_rel()
    home_workspace_id = get_home_workspace_id(uid)
    home_ws = await ws_db.get_workspace(home_workspace_id, conn=conn)
    home_ws_exists = (
        home_ws is not None and str(home_ws.get("user_id") or "").strip() == uid
    )
    home_ws_running = home_ws_exists and _is_workspace_running(home_ws)
    if not home_ws_exists:
        reasons.append(f"home_workspace_not_found:{home_workspace_id}")
    elif is_unbound(home_ws):
        reasons.append(f"home_workspace_unbound:{home_workspace_id}")

    user_rows = await list_all_user_automations(uid, conn=conn)
    bound_rows = [r for r in user_rows if has_earnings_calendar_binding(r)]
    existing_personal: dict[str, Any] | None = None
    if len(bound_rows) > 1:
        reasons.append(
            "multiple_personal_earnings_automations:"
            + ",".join(str(r.get("automation_id") or "") for r in bound_rows)
        )
    elif len(bound_rows) == 1:
        existing_personal = dict(bound_rows[0])

    legacy_row = await _find_legacy_automation(
        uid,
        legacy_automation_id=legacy_automation_id,
        user_rows=user_rows,
        conn=conn,
    )
    legacy_info: dict[str, Any] | None = None
    legacy_ws: dict[str, Any] | None = None
    legacy_running_count = 0
    if legacy_row is None:
        reasons.append("legacy_automation_not_found")
    else:
        legacy_id = str(legacy_row["automation_id"])
        legacy_owner = str(legacy_row.get("user_id") or "").strip()
        legacy_status = str(legacy_row.get("status") or "").strip().lower()
        legacy_ws_id = (
            str(legacy_row["workspace_id"])
            if legacy_row.get("workspace_id") is not None
            else None
        )
        if legacy_ws_id:
            legacy_ws = await ws_db.get_workspace(legacy_ws_id, conn=conn)
        legacy_running_count = int(
            await probe_mod._count_running_executions([legacy_id], conn=conn)
        )
        owner_case = (
            "personal"
            if legacy_owner == uid
            else ("company" if is_company_system_user(legacy_owner) else "other")
        )
        legacy_info = {
            "automation_id": legacy_id,
            "user_id": legacy_owner,
            "owner_case": owner_case,
            "name": str(legacy_row.get("name") or ""),
            "scope": str(legacy_row.get("scope") or ""),
            "status": legacy_status,
            "workspace_id": legacy_ws_id,
            "workspace_status": (
                str(legacy_ws.get("status") or "")
                if isinstance(legacy_ws, Mapping)
                else None
            ),
            "watchlist_path": old_wl_rel,
            "running_count": legacy_running_count,
        }
        if owner_case == "other":
            reasons.append(f"legacy_automation_unexpected_owner:{legacy_owner}")

    # Target mode: always create_personal or reuse_existing (never mutate legacy in place).
    target_mode: str | None = None
    target_automation_id: str | None = None
    needs_create = False
    reused_existing = False
    target_running_count = 0

    if legacy_row is not None and len(bound_rows) <= 1:
        legacy_id = str(legacy_row["automation_id"])
        if existing_personal is not None:
            existing_id = str(existing_personal["automation_id"])
            if existing_id == legacy_id:
                reasons.append(f"legacy_and_target_same_automation:{legacy_id}")
            else:
                target_mode = "reuse_existing"
                target_automation_id = existing_id
                reused_existing = True
                target_running_count = int(
                    await probe_mod._count_running_executions([existing_id], conn=conn)
                )
        else:
            target_mode = "create_personal"
            needs_create = True

    # Resolve target calendar_id & tickers
    existing_binding = (
        extract_earnings_calendar_binding(existing_personal.get("metadata"))
        if existing_personal is not None
        else None
    )
    resolved_provider = (
        str(existing_binding["provider"]) if existing_binding is not None else "google"
    )
    if tickers is not None:
        target_tickers = normalize_tickers_input(tickers)
    elif existing_binding is not None:
        target_tickers = list(existing_binding.get("tickers") or [])
    else:
        target_tickers = []

    req_calendar_id = str(calendar_id or "").strip()
    if not req_calendar_id and existing_binding is not None:
        req_calendar_id = str(existing_binding.get("calendar_id") or "").strip()
    if not req_calendar_id:
        conn_row = await integrations_db.get_connection(
            uid, resolved_provider, "calendar", decrypt_tokens=False
        )
        req_calendar_id = resolve_tracker_calendar_target_id(conn_row)

    calendar_info: dict[str, Any] = {
        "provider": resolved_provider,
        "calendar_id": req_calendar_id or None,
        "owner_verified": False,
        "provider_account_id": None,
        "auth_epoch": None,
        "remote_events_checked": 0,
        "missing_remote_event_ids": [],
        "unowned_remote_event_ids": [],
        "already_marked_event_ids": [],
    }
    verified_cal: dict[str, Any] | None = None
    if not req_calendar_id:
        reasons.append("missing_target_calendar_id")
    else:
        verified_cal, verify_err = await verify_user_calendar_binding_target(
            user_id=uid,
            provider=resolved_provider,
            calendar_id=req_calendar_id,
            google_client=google_client,
            google_oauth_client=google_oauth_client,
        )
        if verify_err is not None or verified_cal is None:
            err_code = str(
                (verify_err or {}).get("error") or "calendar_verification_failed"
            )
            reasons.append(f"calendar_check_failed:{err_code}")
            calendar_info["error"] = verify_err
        else:
            calendar_info["calendar_id"] = str(verified_cal["calendar_id"])
            calendar_info["owner_verified"] = True
            calendar_info["provider_account_id"] = verified_cal.get(
                "provider_account_id"
            )
            calendar_info["auth_epoch"] = verified_cal.get("auth_epoch")

    sync_mod = _load_sync_skill_module()
    target_rel_path = (
        target_watchlist_rel(target_automation_id)
        if target_automation_id
        else f"{sync_mod.STATE_BASE}/<new_automation_id>/watchlist.json"
    )

    legacy_ledger: dict[str, Any] | None = None
    try:
        if legacy_row is not None and legacy_row.get("workspace_id"):
            legacy_ws_id = str(legacy_row["workspace_id"])
            legacy_ws_owner = (
                str(legacy_ws.get("user_id") or "").strip()
                if isinstance(legacy_ws, Mapping) and legacy_ws.get("user_id")
                else str(legacy_row.get("user_id") or uid).strip()
            )
            legacy_ledger = await _read_workspace_json(
                legacy_ws_id,
                old_wl_rel,
                owner_user_id=legacy_ws_owner,
                workspace=legacy_ws,
            )
    except Exception as exc:
        reasons.append(f"legacy_watchlist_unreadable:{exc}")

    ledger_summary: dict[str, Any] = {
        "old_workspace_id": legacy_info["workspace_id"] if legacy_info else None,
        "old_path": old_wl_rel,
        "target_workspace_id": home_workspace_id,
        "target_rel_path": target_rel_path,
        "future_confirmed_count": 0,
        "expired_confirmed_count": 0,
        "future_confirmed_event_ids": [],
        "pending_delete_event_ids": [],
        "target_event_ids": [],
        "target_ledger_exists": False,
        "target_ledger_non_empty": False,
    }
    legacy_ledger_valid = False
    if legacy_ledger is None:
        if not any(r.startswith("legacy_watchlist_unreadable:") for r in reasons):
            reasons.append("legacy_watchlist_not_found")
    else:
        try:
            parsed = parse_legacy_watchlist(legacy_ledger, as_of_date=as_of_date)
            ledger_summary.update(parsed)
            if parsed["future_confirmed_missing_event_id"]:
                reasons.append("confirmed_entry_missing_event_id")
            else:
                legacy_ledger_valid = True
        except ValueError as exc:
            reasons.append(f"legacy_watchlist_invalid:{exc}")

    # When reusing an existing personal task, refuse if it already has its own non-empty ledger
    if target_mode == "reuse_existing" and target_automation_id:
        existing_target_ledger: dict[str, Any] | None = None
        try:
            if home_ws_exists and not is_unbound(home_ws):
                existing_target_ledger = await _read_workspace_json(
                    home_workspace_id,
                    target_rel_path,
                    owner_user_id=uid,
                    workspace=home_ws,
                )
        except Exception as exc:
            reasons.append(f"target_ledger_unreadable:{exc}")

        if existing_target_ledger is not None:
            ledger_summary["target_ledger_exists"] = True
            non_empty = _is_ledger_non_empty(existing_target_ledger)
            ledger_summary["target_ledger_non_empty"] = non_empty
            ledger_summary["target_ledger_counts"] = _ledger_entry_counts(
                existing_target_ledger
            )
            if non_empty:
                expected_migrated: dict[str, Any] | None = None
                if (
                    legacy_ledger_valid
                    and legacy_ledger is not None
                    and verified_cal is not None
                ):
                    expected_migrated = build_migrated_watchlist(
                        legacy_ledger,
                        automation_id=target_automation_id,
                        provider=resolved_provider,
                        calendar_id=str(verified_cal["calendar_id"]),
                        provider_account_id=verified_cal.get("provider_account_id"),
                    )
                if (
                    expected_migrated is None
                    or existing_target_ledger != expected_migrated
                ):
                    reasons.append(f"target_ledger_non_empty:{target_rel_path}")

    # Verify every extracted event exists AND belongs to the legacy earnings tracker
    if verified_cal is not None and ledger_summary["target_event_ids"]:
        if resolved_provider != "google":
            reasons.append(f"unsupported_cutover_provider:{resolved_provider}")
        else:
            g_cli = google_client or get_google_calendar_client()
            access_token = str(verified_cal["access_token"])
            resolved_cal_id = str(verified_cal["calendar_id"])
            expected_marker = (
                earnings_calendar_marker_for(target_automation_id)
                if target_automation_id
                else None
            )
            missing_ids: list[str] = []
            unowned_ids: list[str] = []
            already_marked_ids: list[str] = []
            checked_count = 0
            for eid in ledger_summary["target_event_ids"]:
                try:
                    ev = await google_earnings_get_event(
                        g_cli,
                        access_token=access_token,
                        calendar_id=resolved_cal_id,
                        event_id=eid,
                    )
                except (GoogleCalendarAPIError, GoogleMCPElicitationRequired) as exc:
                    reasons.append(f"remote_event_lookup_failed:{eid}:{exc}")
                    break
                checked_count += 1
                if ev is None:
                    missing_ids.append(eid)
                    continue
                if not is_tracker_event(ev):
                    unowned_ids.append(eid)
                    continue
                if expected_marker and expected_marker in str(
                    ev.get("description") or ""
                ):
                    already_marked_ids.append(eid)
            calendar_info["remote_events_checked"] = checked_count
            calendar_info["missing_remote_event_ids"] = missing_ids
            calendar_info["unowned_remote_event_ids"] = unowned_ids
            calendar_info["already_marked_event_ids"] = already_marked_ids
            if missing_ids:
                reasons.append("remote_events_missing:" + ",".join(missing_ids))
            if unowned_ids:
                reasons.append(
                    "remote_events_not_owned_by_legacy_tracker:" + ",".join(unowned_ids)
                )

    target_binding = (
        {
            "provider": resolved_provider,
            "calendar_id": str(calendar_info["calendar_id"]),
            "tickers": target_tickers,
        }
        if calendar_info["calendar_id"]
        else None
    )
    target_existing_status = (
        str(existing_personal.get("status") or "").strip().lower()
        if existing_personal is not None
        else None
    )
    target_info = {
        "mode": target_mode,
        "automation_id": target_automation_id,
        "needs_create": needs_create,
        "reused_existing": reused_existing,
        "existing_status": target_existing_status,
        "running_count": target_running_count,
        "name": EARNINGS_CALENDAR_AUTOMATION_NAME,
        "scope": "personal",
        "workspace_id": home_workspace_id,
        "target_binding": target_binding,
    }

    legacy_status_val = legacy_info["status"] if legacy_info else None
    ready_for_apply = (
        len(reasons) == 0
        and home_ws_running
        and legacy_status_val is not None
        and legacy_status_val != "active"
        and legacy_running_count == 0
        and target_existing_status != "active"
        and target_running_count == 0
    )

    ok = len(reasons) == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "command": "plan",
        "user_id": uid,
        "as_of_date": _resolve_as_of_date(as_of_date).isoformat(),
        "ready_for_apply": ready_for_apply,
        "reasons": reasons,
        "legacy_automation": legacy_info,
        "target_automation": target_info,
        "home_workspace": {
            "workspace_id": home_workspace_id,
            "exists": home_ws_exists,
            "running": home_ws_running,
            "status": str(home_ws.get("status") or "")
            if isinstance(home_ws, Mapping)
            else None,
        },
        "ledger": ledger_summary,
        "calendar": calendar_info,
    }
    return (0 if ok else 1), payload


async def run_apply(
    *,
    user_id: str,
    confirm: bool,
    legacy_automation_id: str | None = None,
    calendar_id: str | None = None,
    tickers: Sequence[str] | str | None = None,
    google_client: GoogleCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    conn: Any = None,
    as_of_date: date | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute the 5-step cutover idempotently (requires Home running), stopping on first failure."""
    from src.dalton.integrations.google_calendar import (
        get_google_calendar_client,
        google_earnings_backfill_marker,
        google_earnings_get_event,
    )
    from src.dalton.integrations.tracker_calendar import (
        EARNINGS_CALENDAR_AUTOMATION_NAME,
        EARNINGS_CALENDAR_DEFAULT_CRON,
        EARNINGS_CALENDAR_FIXED_INSTRUCTION,
        TRACKER_DEFAULT_TIMEZONE,
        earnings_calendar_marker_for,
        is_earnings_calendar_event_for_automation,
        verify_user_calendar_binding_target,
    )
    from src.server.database import automation as auto_db
    from src.server.database import workspace as ws_db
    from src.server.database.home_workspace import get_home_workspace_id

    uid = str(user_id or "").strip()
    if not confirm:
        return 1, {
            "ok": False,
            "command": "apply",
            "user_id": uid,
            "error": "confirm_required",
            "message": "必须显式传入 --confirm 才会执行切换写入；请先运行 plan 核验。",
            "completed_steps": [],
            "failed_step": "confirm",
            "step_results": {},
        }

    completed_steps: list[str] = []
    step_results: dict[str, Any] = {}

    def _fail(step: str, error: str, **extra: Any) -> tuple[int, dict[str, Any]]:
        out: dict[str, Any] = {
            "ok": False,
            "command": "apply",
            "user_id": uid,
            "completed_steps": list(completed_steps),
            "failed_step": step,
            "error": error,
            "step_results": step_results,
        }
        out.update(extra)
        return 1, out

    # Step 1: Home must be running + plan passes + neither task is active nor has unsettled runs.
    home_ws_id = get_home_workspace_id(uid)
    home_ws = await ws_db.get_workspace(home_ws_id, conn=conn)
    if not _is_workspace_running(home_ws):
        step_results["check_tasks_not_active_and_idle"] = {
            "status": "failed",
            "reasons": ["home_workspace_not_running"],
            "home_workspace_status": (
                str(home_ws.get("status") or "")
                if isinstance(home_ws, Mapping)
                else None
            ),
        }
        return _fail(
            "check_tasks_not_active_and_idle",
            "home_workspace_not_running",
            message=HOME_NOT_RUNNING_MESSAGE,
            reasons=["home_workspace_not_running"],
        )

    plan_code, plan_doc = await run_plan(
        user_id=uid,
        legacy_automation_id=legacy_automation_id,
        calendar_id=calendar_id,
        tickers=tickers,
        google_client=google_client,
        google_oauth_client=google_oauth_client,
        conn=conn,
        as_of_date=as_of_date,
    )
    if plan_code != 0 or not plan_doc.get("ok"):
        step_results["check_tasks_not_active_and_idle"] = {
            "status": "failed",
            "reasons": plan_doc.get("reasons") or [],
        }
        return _fail(
            "check_tasks_not_active_and_idle",
            "plan_precheck_failed",
            reasons=plan_doc.get("reasons") or [],
            plan=plan_doc,
        )

    legacy_info = plan_doc["legacy_automation"]
    target_info = plan_doc["target_automation"]
    cal_info = plan_doc["calendar"]
    ledger_info = plan_doc["ledger"]
    target_binding = dict(target_info["target_binding"])
    target_provider = str(target_binding["provider"])
    resolved_cal_id = str(target_binding["calendar_id"])
    provider_account_id = cal_info.get("provider_account_id")

    idle_reasons: list[str] = []
    if legacy_info["status"] == "active":
        idle_reasons.append("legacy_automation_still_active")
    if legacy_info["running_count"] > 0:
        idle_reasons.append(
            f"legacy_automation_has_inflight_executions:{legacy_info['running_count']}"
        )
    if target_info.get("existing_status") == "active":
        idle_reasons.append("target_automation_still_active")
    if int(target_info.get("running_count") or 0) > 0:
        idle_reasons.append(
            f"target_automation_has_inflight_executions:{target_info['running_count']}"
        )
    if idle_reasons:
        step_results["check_tasks_not_active_and_idle"] = {
            "status": "failed",
            "reasons": idle_reasons,
        }
        return _fail(
            "check_tasks_not_active_and_idle",
            "tasks_active_or_inflight",
            reasons=idle_reasons,
            plan=plan_doc,
        )

    step_results["check_tasks_not_active_and_idle"] = {
        "status": "passed",
        "home_workspace_running": True,
        "legacy_automation_id": legacy_info["automation_id"],
        "legacy_status": legacy_info["status"],
        "legacy_running_count": legacy_info["running_count"],
        "target_automation_id": target_info.get("automation_id"),
        "target_status": target_info.get("existing_status"),
        "target_running_count": target_info.get("running_count", 0),
    }
    completed_steps.append("check_tasks_not_active_and_idle")

    # Acquire fresh token for remote calendar writes & verification (never emitted to output).
    verified_cal, verify_err = await verify_user_calendar_binding_target(
        user_id=uid,
        provider=target_provider,
        calendar_id=resolved_cal_id,
        google_client=google_client,
        google_oauth_client=google_oauth_client,
    )
    if verify_err is not None or verified_cal is None:
        err_code = str(
            (verify_err or {}).get("error") or "calendar_verification_failed"
        )
        step_results["persist_target_automation"] = {
            "status": "failed",
            "error": err_code,
        }
        return _fail("persist_target_automation", err_code)
    access_token = str(verified_cal["access_token"])
    provider_account_id = verified_cal.get("provider_account_id") or provider_account_id
    g_cli = google_client or get_google_calendar_client()

    # Load legacy ledger from the legacy task's actual workspace file.
    old_wl_rel = legacy_watchlist_rel()
    try:
        legacy_ws_id = str(legacy_info["workspace_id"])
        legacy_ws = await ws_db.get_workspace(legacy_ws_id, conn=conn)
        legacy_ws_owner = (
            str(legacy_ws.get("user_id") or "").strip()
            if isinstance(legacy_ws, Mapping) and legacy_ws.get("user_id")
            else str(legacy_info["user_id"])
        )
        legacy_ledger = await _read_workspace_json(
            legacy_ws_id,
            old_wl_rel,
            owner_user_id=legacy_ws_owner,
            workspace=legacy_ws,
        )
        if legacy_ledger is None:
            raise FileNotFoundError(old_wl_rel)
    except Exception as exc:
        step_results["persist_target_automation"] = {
            "status": "failed",
            "error": f"legacy_ledger_read_failed:{exc}",
        }
        return _fail("persist_target_automation", f"legacy_ledger_read_failed:{exc}")

    # Step 2: disable legacy task (ONLY status/next_run_at/disable_reason) and
    # create or reuse the personal task at the persistence layer.
    target_automation_id: str | None = target_info.get("automation_id")
    mode = str(target_info.get("mode") or "")
    legacy_id = str(legacy_info["automation_id"])
    legacy_owner = str(legacy_info["user_id"])
    try:
        legacy_row = await auto_db.get_automation(legacy_id, legacy_owner, conn=conn)
        if legacy_row is None:
            raise RuntimeError("legacy_automation_disappeared")

        legacy_disabled_now = False
        if str(legacy_row.get("status") or "").strip().lower() != "disabled":
            disabled = await auto_db.update_automation(
                legacy_id,
                legacy_owner,
                status="disabled",
                next_run_at=None,
                disable_reason=LEGACY_MIGRATED_DISABLE_REASON,
                conn=conn,
            )
            if disabled is None:
                raise RuntimeError("disable_legacy_automation_returned_none")
            legacy_disabled_now = True

        if mode == "create_personal":
            create_meta = _build_target_metadata({}, target_binding=target_binding)
            cron_expr = (
                str(legacy_row.get("cron_expression") or "").strip()
                or EARNINGS_CALENDAR_DEFAULT_CRON
            )
            run_tz = (
                str(legacy_row.get("timezone") or "").strip()
                or TRACKER_DEFAULT_TIMEZONE
            )
            created = await auto_db.create_automation(
                user_id=uid,
                name=EARNINGS_CALENDAR_AUTOMATION_NAME,
                description="个人财报日历自动同步",
                trigger_type="cron",
                cron_expression=cron_expr,
                timezone=run_tz,
                next_run_at=None,
                instruction=EARNINGS_CALENDAR_FIXED_INSTRUCTION,
                workspace_id=home_ws_id,
                thread_strategy="new",
                metadata=create_meta,
                status="paused",
                scope="personal",
                created_by=uid,
                conn=conn,
            )
            target_automation_id = str(created["automation_id"])
            step_results["persist_target_automation"] = {
                "status": "done",
                "action": "created_personal_and_disabled_legacy",
                "mode": mode,
                "automation_id": target_automation_id,
                "legacy_disabled": legacy_disabled_now,
            }
        elif mode == "reuse_existing":
            assert target_automation_id is not None
            existing_row = await auto_db.get_automation(
                target_automation_id, uid, conn=conn
            )
            if existing_row is None:
                raise RuntimeError("existing_personal_automation_disappeared")
            target_updated_now = False
            if not _automation_matches_target(
                existing_row,
                home_workspace_id=home_ws_id,
                target_binding=target_binding,
            ):
                new_meta = _build_target_metadata(
                    existing_row.get("metadata"),
                    target_binding=target_binding,
                )
                updated = await auto_db.update_automation(
                    target_automation_id,
                    uid,
                    name=EARNINGS_CALENDAR_AUTOMATION_NAME,
                    scope="personal",
                    workspace_id=home_ws_id,
                    instruction=EARNINGS_CALENDAR_FIXED_INSTRUCTION,
                    metadata=new_meta,
                    conn=conn,
                )
                if updated is None:
                    raise RuntimeError("update_existing_personal_returned_none")
                target_updated_now = True

            step_results["persist_target_automation"] = {
                "status": "done"
                if (legacy_disabled_now or target_updated_now)
                else "skipped",
                "action": "reused_existing_personal",
                "mode": mode,
                "automation_id": target_automation_id,
                "legacy_disabled": legacy_disabled_now,
                "target_updated": target_updated_now,
            }
        else:
            raise RuntimeError(f"unsupported_cutover_mode:{mode}")
    except Exception as exc:
        step_results["persist_target_automation"] = {
            "status": "failed",
            "error": str(exc),
        }
        return _fail("persist_target_automation", str(exc))

    assert target_automation_id is not None
    completed_steps.append("persist_target_automation")

    # Step 3: in-place marker backfill on every planned legacy event (preserving event IDs).
    marker_line = earnings_calendar_marker_for(target_automation_id)
    target_event_ids: list[str] = list(ledger_info["target_event_ids"])
    backfill_updated: list[str] = []
    backfill_skipped: list[str] = []
    for eid in target_event_ids:
        try:
            res = await google_earnings_backfill_marker(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_cal_id,
                event_id=eid,
                marker_line=marker_line,
            )
        except Exception as exc:
            step_results["backfill_event_markers"] = {
                "status": "failed",
                "updated_event_ids": backfill_updated,
                "skipped_event_ids": backfill_skipped,
                "failed_event_id": eid,
                "error": str(exc),
            }
            return _fail(
                "backfill_event_markers",
                f"backfill_failed:{eid}:{exc}",
                target_automation_id=target_automation_id,
            )
        if not res.get("ok") or str(res.get("event_id") or "").strip() != eid:
            err_msg = (
                f"backfill_mismatch:{eid}:status={res.get('status')}:"
                f"returned_id={res.get('event_id')}"
            )
            step_results["backfill_event_markers"] = {
                "status": "failed",
                "updated_event_ids": backfill_updated,
                "skipped_event_ids": backfill_skipped,
                "failed_event_id": eid,
                "error": err_msg,
            }
            return _fail(
                "backfill_event_markers",
                err_msg,
                target_automation_id=target_automation_id,
            )
        if res.get("updated"):
            backfill_updated.append(eid)
        else:
            backfill_skipped.append(eid)

    step_results["backfill_event_markers"] = {
        "status": "done" if backfill_updated else "skipped",
        "marker_line": marker_line,
        "updated_event_ids": backfill_updated,
        "skipped_event_ids": backfill_skipped,
    }
    completed_steps.append("backfill_event_markers")

    # Step 4: copy legacy ledger into the running Home sandbox + read-back verify (also on skip).
    target_rel = target_watchlist_rel(target_automation_id)
    migrated_ledger = build_migrated_watchlist(
        legacy_ledger,
        automation_id=target_automation_id,
        provider=target_provider,
        calendar_id=resolved_cal_id,
        provider_account_id=provider_account_id,
    )
    try:
        home_ws = await ws_db.get_workspace(home_ws_id, conn=conn)
        if not _is_workspace_running(home_ws):
            raise RuntimeError(f"home_workspace_not_running:{HOME_NOT_RUNNING_MESSAGE}")
        existing_target_ledger = await _read_workspace_json(
            home_ws_id,
            target_rel,
            owner_user_id=uid,
            workspace=home_ws,
            backup_ok=False,
        )
        if existing_target_ledger == migrated_ledger:
            readback = await _read_workspace_json(
                home_ws_id,
                target_rel,
                owner_user_id=uid,
                workspace=home_ws,
                backup_ok=False,
            )
            if readback != migrated_ledger:
                raise RuntimeError(f"ledger_readback_mismatch:{target_rel}")
            step_results["copy_ledger_with_binding"] = {
                "status": "skipped",
                "reason": "already_copied",
                "target_rel_path": target_rel,
                "home_workspace_id": home_ws_id,
                "storage": "live_sandbox",
                "readback_verified": True,
            }
        else:
            await _write_live_workspace_json(
                home_ws_id,
                target_rel,
                migrated_ledger,
                owner_user_id=uid,
                conn=conn,
            )
            step_results["copy_ledger_with_binding"] = {
                "status": "done",
                "target_rel_path": target_rel,
                "home_workspace_id": home_ws_id,
                "storage": "live_sandbox",
                "readback_verified": True,
            }
    except Exception as exc:
        step_results["copy_ledger_with_binding"] = {
            "status": "failed",
            "error": str(exc),
        }
        return _fail(
            "copy_ledger_with_binding",
            f"ledger_copy_failed:{exc}",
            target_automation_id=target_automation_id,
        )
    completed_steps.append("copy_ledger_with_binding")

    # Step 5: re-read every remote event and confirm ID match + new task ownership predicate.
    after_event_ids: list[str] = []
    missing_after: list[str] = []
    unowned_after: list[str] = []
    for eid in target_event_ids:
        try:
            ev = await google_earnings_get_event(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_cal_id,
                event_id=eid,
            )
        except Exception as exc:
            step_results["verify_remote_event_ids"] = {
                "status": "failed",
                "error": f"verify_lookup_failed:{eid}:{exc}",
            }
            return _fail(
                "verify_remote_event_ids",
                f"verify_lookup_failed:{eid}:{exc}",
                target_automation_id=target_automation_id,
            )
        if ev is None:
            missing_after.append(eid)
            continue
        actual_id = str(ev.get("event_id") or ev.get("id") or "").strip()
        if actual_id:
            after_event_ids.append(actual_id)
        if not is_earnings_calendar_event_for_automation(
            ev, automation_id=target_automation_id
        ):
            unowned_after.append(eid)

    if missing_after or unowned_after or after_event_ids != target_event_ids:
        step_results["verify_remote_event_ids"] = {
            "status": "failed",
            "before_event_ids": target_event_ids,
            "after_event_ids": after_event_ids,
            "missing_event_ids": missing_after,
            "unowned_event_ids": unowned_after,
        }
        return _fail(
            "verify_remote_event_ids",
            "remote_event_ids_verification_failed",
            target_automation_id=target_automation_id,
        )

    step_results["verify_remote_event_ids"] = {
        "status": "passed",
        "event_count": len(after_event_ids),
        "event_ids_match": True,
        "all_owned_by_target_automation": True,
    }
    completed_steps.append("verify_remote_event_ids")

    return 0, {
        "ok": True,
        "command": "apply",
        "user_id": uid,
        "legacy_automation_id": legacy_id,
        "target_automation_id": target_automation_id,
        "target_ledger_rel_path": target_rel,
        "home_workspace_id": home_ws_id,
        "completed_steps": completed_steps,
        "failed_step": None,
        "step_results": step_results,
    }


async def run_verify(
    *,
    user_id: str,
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    feishu_oauth_client: FeishuOAuthClientProtocol | None = None,
    conn: Any = None,
    now_et: datetime | None = None,
) -> tuple[int, dict[str, Any]]:
    """Read-only verification using ``check_earnings_calendar_sync_readonly`` + live sandbox read."""
    from src.dalton.autonomy.schedule import list_all_user_automations
    from src.dalton.integrations.tracker_calendar import (
        check_earnings_calendar_sync_readonly,
        extract_earnings_calendar_binding,
        has_earnings_calendar_binding,
    )
    from src.server.database import workspace as ws_db
    from src.server.database.home_workspace import get_home_workspace_id

    uid = str(user_id or "").strip()
    reasons: list[str] = []
    if not uid:
        return 1, {"ok": False, "command": "verify", "reasons": ["missing_user_id"]}

    home_workspace_id = get_home_workspace_id(uid)
    home_ws = await ws_db.get_workspace(home_workspace_id, conn=conn)
    if not _is_workspace_running(home_ws):
        return 1, {
            "ok": False,
            "command": "verify",
            "user_id": uid,
            "error": "home_workspace_not_running",
            "message": HOME_NOT_RUNNING_MESSAGE,
            "reasons": ["home_workspace_not_running"],
        }

    user_rows = await list_all_user_automations(uid, conn=conn)
    bound_rows = [r for r in user_rows if has_earnings_calendar_binding(r)]
    if not bound_rows:
        return 1, {
            "ok": False,
            "command": "verify",
            "user_id": uid,
            "reasons": ["target_personal_automation_not_found"],
        }
    if len(bound_rows) > 1:
        return 1, {
            "ok": False,
            "command": "verify",
            "user_id": uid,
            "reasons": [
                "multiple_personal_earnings_automations:"
                + ",".join(str(r.get("automation_id") or "") for r in bound_rows)
            ],
        }

    target_row = dict(bound_rows[0])
    target_id = str(target_row["automation_id"])
    binding = extract_earnings_calendar_binding(target_row.get("metadata"))
    if str(target_row.get("workspace_id") or "").strip() != home_workspace_id:
        reasons.append(f"unexpected_workspace_id:{target_row.get('workspace_id')}")

    # Read back target ledger ONLY from the running Home sandbox.
    target_rel = target_watchlist_rel(target_id)
    ledger_ok = False
    try:
        ledger_doc = await _read_workspace_json(
            home_workspace_id,
            target_rel,
            owner_user_id=uid,
            workspace=home_ws,
            backup_ok=False,
        )
        if ledger_doc is None:
            reasons.append("target_ledger_missing")
        elif binding is not None:
            lb = (
                ledger_doc.get("binding")
                if isinstance(ledger_doc.get("binding"), Mapping)
                else {}
            )
            if (
                str(lb.get("automation_id") or "").strip().lower() != target_id.lower()
                or str(lb.get("provider") or "").strip().lower() != binding["provider"]
                or str(lb.get("calendar_id") or "").strip() != binding["calendar_id"]
            ):
                reasons.append("target_ledger_binding_mismatch")
            else:
                ledger_ok = True
    except Exception as exc:
        reasons.append(f"target_ledger_unreadable:{exc}")

    # Reuse the backend's plan-less earnings_sync read-only check function directly.
    connectivity_check = await check_earnings_calendar_sync_readonly(
        user_id=uid,
        automation=target_row,
        google_client=google_client,
        feishu_client=feishu_client,
        google_oauth_client=google_oauth_client,
        feishu_oauth_client=feishu_oauth_client,
        now_et=now_et,
    )
    if connectivity_check.get("ok") is not True:
        err_code = str(
            connectivity_check.get("error")
            or connectivity_check.get("status")
            or "earnings_sync_check_failed"
        )
        reasons.append(f"earnings_sync_check_failed:{err_code}")

    ok = len(reasons) == 0 and connectivity_check.get("ok") is True
    return (0 if ok else 1), {
        "ok": ok,
        "command": "verify",
        "user_id": uid,
        "automation": {
            "automation_id": target_id,
            "name": str(target_row.get("name") or ""),
            "scope": str(target_row.get("scope") or ""),
            "status": str(target_row.get("status") or ""),
            "workspace_id": str(target_row.get("workspace_id") or ""),
            "binding": binding,
        },
        "ledger": {
            "target_rel_path": target_rel,
            "ok": ledger_ok,
        },
        "connectivity_check": connectivity_check,
        "first_run_pass_criteria": _build_first_run_pass_criteria(target_id),
        "reasons": reasons,
    }


def _parse_optional_date(raw: str) -> date | None:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return None
    return date.fromisoformat(cleaned)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Everflow prod cutover CLI: migrate Richard's legacy earnings tracker "
            "task to per-user dalton-my-earnings-calendar."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--env-file",
        default="",
        help="Optional deployment .env file to load before reading defaults.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--user-id", required=True, help="Target member user_id.")
        sp.add_argument(
            "--legacy-automation-id",
            default="",
            help="Legacy tracker automation_id (defaults to DALTON_TRACKER_CALENDAR_AUTOMATION_ID).",
        )
        sp.add_argument(
            "--calendar-id",
            default="",
            help="Optional explicit Google target calendar_id override.",
        )
        sp.add_argument(
            "--as-of-date",
            default="",
            help="Optional ET reference date YYYY-MM-DD (defaults to today in America/New_York).",
        )

    p_plan = sub.add_parser(
        "plan", help="Read-only cutover precheck and migration plan."
    )
    _add_common_args(p_plan)

    p_apply = sub.add_parser("apply", help="Apply the 5-step cutover idempotently.")
    _add_common_args(p_apply)
    p_apply.add_argument(
        "--confirm",
        action="store_true",
        help="Required confirmation flag before mutating DB, remote events, or ledger.",
    )

    p_verify = sub.add_parser(
        "verify",
        help="Read-only plan-less earnings_sync connectivity check and first-run pass criteria.",
    )
    p_verify.add_argument("--user-id", required=True, help="Target member user_id.")

    return parser


async def _run_cli_async(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    async with probe_mod.open_probe_db_pool():
        try:
            if args.command == "plan":
                return await run_plan(
                    user_id=args.user_id,
                    legacy_automation_id=args.legacy_automation_id or None,
                    calendar_id=args.calendar_id or None,
                    as_of_date=_parse_optional_date(args.as_of_date),
                )
            if args.command == "apply":
                return await run_apply(
                    user_id=args.user_id,
                    confirm=bool(args.confirm),
                    legacy_automation_id=args.legacy_automation_id or None,
                    calendar_id=args.calendar_id or None,
                    as_of_date=_parse_optional_date(args.as_of_date),
                )
            return await run_verify(user_id=args.user_id)
        finally:
            from src.server.services.workspace_manager import WorkspaceManager

            mgr = WorkspaceManager.current()
            if mgr is not None:
                await mgr.shutdown()
                WorkspaceManager.reset_instance()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        probe_mod.load_deployment_env(env_file=probe_mod._extract_cli_env_file(argv))
    except probe_mod.DeploymentEnvFileError as exc:
        err_msg = str(exc)
        print(err_msg, file=sys.stderr)
        print(
            json.dumps(
                {"ok": False, "error_code": "env_file_load_failed", "error": err_msg},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    parser = build_parser()
    args = parser.parse_args(argv)
    code, payload = asyncio.run(_run_cli_async(args))
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
