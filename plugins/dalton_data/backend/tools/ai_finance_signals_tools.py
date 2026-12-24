"""`ai_finance_signals` for reviewed daily earnings signals and weekly window reads.

Server identity and the operator owner gate run before any host call.
The database transaction finishes before HTTP. ``save``, ``ingest``, and
``stats`` require ``ai-finance-daily``; ``window`` is read-only and accepts
any running automation whose profile carries the ``ai_finance_signals.window``
grant in ``tool_grants``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from plugins.dalton_data.backend.database.ai_finance import (
    PROFILE,
    authorize_ai_finance_execution,
)
from plugins.dalton_data.backend.settings import get_ai_finance_owner_user_id
from scripts.dalton.ai_finance_signals import (
    DEFAULT_WINDOW_LIMIT,
    MAX_WINDOW_DAYS,
    MAX_WINDOW_LIMIT,
    parse_window_bound,
)
from src.dalton.access_tiers import is_internal_or_admin
from src.dalton.automations.report_continuation import (
    extract_automation_turn_identity,
)
from src.dalton.report_skills import report_profiles_with_grant
from src.dalton.settings import resolve_fund_automation_internal_target

logger = logging.getLogger(__name__)

_ACTIONS = frozenset({"save", "ingest", "stats", "window"})
_SAVE_OBJECTS = ("earnings_dispositions", "signal_records")
_HOST_PATH = "/internal/ai-finance/signals"
_WINDOW_GRANT = "ai_finance_signals.window"
_HTTP_TIMEOUT_SAVE_S = 60.0
_HTTP_TIMEOUT_WINDOW_S = 30.0
_HTTP_TIMEOUT_STATS_S = 90.0
_HTTP_TIMEOUT_INGEST_S = 960.0
_MAX_HOST_RESPONSE_BYTES = 128 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_EMBEDDING_EXCEPTIONS = frozenset({
    "RuntimeError",
    "HTTPError",
    "URLError",
    "TimeoutError",
    "JSONDecodeError",
})
_BUNDLE_STATUS = frozenset({"open", "ingesting", "ingested"})
_HISTORY_STATUS = frozenset({"empty", "complete", "partial", "none"})
_WINDOW_RECORD_KEYS = frozenset({
    "doc_id",
    "company",
    "industry",
    "event_time",
    "signal_direction",
    "evidence_status",
    "summary",
    "evidence",
    "qa_concern",
    "management_response",
    "management_response_status",
})
_FORBIDDEN_HOST_KEYS = frozenset({
    "path",
    "state_root",
    "db",
    "argv",
    "env",
    "stdout",
    "stderr",
    "api_key",
    "db_bytes",
    "comparisons",
    "embedding_models",
})


def create_ai_finance_signals_tools() -> list[BaseTool]:
    """Build `[ai_finance_signals]` for the configured internal owner."""

    @tool("ai_finance_signals")
    async def ai_finance_signals(
        action: str,
        batch_id: str | None = None,
        earnings_dispositions: dict[str, Any] | None = None,
        signal_records: dict[str, Any] | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_WINDOW_LIMIT,
        *,
        config: RunnableConfig,
    ) -> str:
        """Save/ingest this run's earnings signal bundle, or read ingested signals in a time window.

        ``save``, ``ingest``, and ``stats`` are for the running ``ai-finance-daily`` automation.
        ``window`` is read-only and returns compact earnings signals (plus any uncovered ``missing_windows``) for automations carrying the ``ai_finance_signals.window`` tool grant.

        Args:
            action: save, ingest, stats, or window.
            batch_id: batch_id from ai_finance_prepare for save, ingest, or stats (YYYY-MM-DD). Omit for window.
            earnings_dispositions: Required for save. One object whose records cover every prepared earnings candidate once.
            signal_records: Required for save. One object whose records are confirmed earnings signals only.
            start_at: Required for window. Inclusive ISO start timestamp (naive treated as Hong Kong time).
            end_at: Required for window. Exclusive ISO end timestamp (naive treated as Hong Kong time).
            offset: Item offset for window pagination. 0 is the start.
            limit: Maximum records to return for window, from 1 to 100.

        Returns:
            A bounded JSON summary. For window, returns compact earnings records, next_offset, complete, and missing_windows. Follow next_offset until it is null.
        """
        parsed, refused = _parse_call(
            action,
            batch_id,
            earnings_dispositions,
            signal_records,
            start_at,
            end_at,
            offset,
            limit,
        )
        if refused is not None:
            return refused
        assert parsed is not None
        identity, refused = await _gate(config)
        if refused is not None:
            return refused
        assert identity is not None
        allowed_profiles: frozenset[str] | None = None
        if parsed["action"] == "window":
            allowed_profiles = report_profiles_with_grant(_WINDOW_GRANT)
            if not allowed_profiles:
                return _refuse("profile_mismatch", "No automation profile is permitted to read AI-finance signals.")
        try:
            authorized = await authorize_ai_finance_execution(
                user_id=identity["user_id"],
                workspace_id=identity["workspace_id"],
                thread_id=identity["thread_id"],
                run_id=identity["run_id"],
                automation_id=identity["turn_origin_automation_id"],
                execution_id=identity["automation_execution_id"],
                allowed_profiles=allowed_profiles,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai_finance_signals authorize failed: %s", type(exc).__name__)
            return _refuse("signal_unavailable", "The signal bundle could not be used.")
        failure = _authorization_failure(authorized, allowed_profiles=allowed_profiles)
        if failure is not None:
            return failure
        assert isinstance(authorized, Mapping)
        active_profile = str(authorized["profile"])
        body = _request_body(identity, parsed, profile=active_profile)
        if body is None:
            return _refuse("invalid_identity", "Server run identity is not a canonical UUID.")
        try:
            status, payload = await _post_json(_HOST_PATH, body, _timeout_for(str(parsed["action"])))
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException:
            return _refuse("signal_timeout", "The signal operation did not finish before the timeout.")
        except Exception as exc:
            logger.warning("ai_finance_signals host failed: %s", type(exc).__name__)
            return _refuse("host_unavailable", "The signal bundle could not be used.")
        if status != 200 or not isinstance(payload, Mapping) or payload.get("ok") is not True:
            return _host_failure(payload, expected_profile=active_profile)
        accepted = _accept_success(payload, parsed, expected_profile=active_profile)
        if accepted is None:
            return _refuse("invalid_response", "The host response did not match this signal request.")
        return json.dumps(accepted, ensure_ascii=False)

    return [ai_finance_signals]


async def _gate(config: RunnableConfig) -> tuple[dict[str, str] | None, str | None]:
    identity = extract_automation_turn_identity(config)
    if identity is None:
        return None, _refuse("not_automation_run", "This turn is not a server-started automation run.")
    owner = get_ai_finance_owner_user_id()
    if owner is None:
        return None, _refuse("owner_not_configured", "AI-finance signals are not configured.")
    if identity["user_id"].strip().lower() != owner:
        return None, _refuse("not_allowed", "This account cannot use AI-finance signals.")
    if not await is_internal_or_admin(identity["user_id"]):
        return None, _refuse("not_allowed", "This account cannot use AI-finance signals.")
    canonical = _canonical_identity(identity)
    if canonical is None:
        return None, _refuse("invalid_identity", "Server run identity is not a canonical UUID.")
    return canonical, None


def _parse_call(
    action: object,
    batch_id: object,
    earnings_dispositions: object,
    signal_records: object,
    start_at: object,
    end_at: object,
    offset: object,
    limit: object,
) -> tuple[dict[str, Any] | None, str | None]:
    if action not in _ACTIONS:
        return None, _refuse("invalid_action", "action must be save, ingest, stats, or window.")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return None, _refuse("invalid_offset", "offset must be a nonnegative integer.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_WINDOW_LIMIT:
        return None, _refuse("invalid_limit", f"limit must be an integer from 1 to {MAX_WINDOW_LIMIT}.")
    if action == "window":
        if batch_id is not None or earnings_dispositions is not None or signal_records is not None:
            return None, _refuse("invalid_request", "window accepts only start_at, end_at, offset, and limit.")
        start_dt = parse_window_bound(start_at)
        end_dt = parse_window_bound(end_at)
        if start_dt is None or end_dt is None or start_dt >= end_dt:
            return None, _refuse("invalid_window", "start_at and end_at must be ISO timestamps with start_at < end_at.")
        if end_dt - start_dt > timedelta(days=MAX_WINDOW_DAYS):
            return None, _refuse("invalid_window", f"Window span must not exceed {MAX_WINDOW_DAYS} days.")
        return {
            "action": "window",
            "start_at": start_dt.isoformat(),
            "end_at": end_dt.isoformat(),
            "offset": offset,
            "limit": limit,
        }, None
    if start_at is not None or end_at is not None or offset != 0 or limit != DEFAULT_WINDOW_LIMIT:
        return None, _refuse("invalid_request", "start_at, end_at, offset, and limit are only accepted for window.")
    if _iso_date(batch_id) is None:
        return None, _refuse("invalid_batch", "batch_id must be a real YYYY-MM-DD business date.")
    objects = {
        "earnings_dispositions": earnings_dispositions,
        "signal_records": signal_records,
    }
    if action == "save":
        if any(not isinstance(value, dict) for value in objects.values()):
            return None, _refuse("bundle_invalid", "Save requires earnings_dispositions and signal_records.")
    elif any(value is not None for value in objects.values()):
        return None, _refuse("invalid_request", "Only save accepts earnings_dispositions and signal_records.")
    parsed: dict[str, Any] = {
        "action": action,
        "batch_id": batch_id,
    }
    if action == "save":
        parsed.update(objects)
    return parsed, None


def _request_body(
    identity: Mapping[str, str],
    parsed: Mapping[str, Any],
    *,
    profile: str,
) -> dict[str, Any] | None:
    execution_id = _canonical_uuid(identity["automation_execution_id"])
    owner = get_ai_finance_owner_user_id()
    user_id = _canonical_uuid(identity["user_id"])
    workspace_id = _canonical_uuid(identity["workspace_id"])
    thread_id = _canonical_uuid(identity["thread_id"])
    if None in {execution_id, owner, user_id, workspace_id, thread_id}:
        return None
    body: dict[str, Any] = {
        "action": parsed["action"],
        "automation_execution_id": execution_id,
        "owner_user_id": owner,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "thread_id": thread_id,
        "profile": profile,
    }
    if parsed["action"] == "window":
        body["start_at"] = parsed["start_at"]
        body["end_at"] = parsed["end_at"]
        body["offset"] = parsed["offset"]
        body["limit"] = parsed["limit"]
        return body
    body["batch_id"] = parsed["batch_id"]
    if parsed["action"] == "save":
        for key in _SAVE_OBJECTS:
            body[key] = parsed[key]
    return body


def _timeout_for(action: str) -> float:
    if action == "ingest":
        return _HTTP_TIMEOUT_INGEST_S
    if action == "stats":
        return _HTTP_TIMEOUT_STATS_S
    if action == "window":
        return _HTTP_TIMEOUT_WINDOW_S
    return _HTTP_TIMEOUT_SAVE_S


def _authorization_failure(
    authorized: object,
    *,
    allowed_profiles: frozenset[str] | None,
) -> str | None:
    if not isinstance(authorized, Mapping) or authorized.get("ok") is not True:
        code = "signal_unavailable"
        message = "The signal bundle could not be used."
        if isinstance(authorized, Mapping):
            code = _token(authorized.get("code")) or code
            message = _safe_text(authorized.get("error")) or message
        return _refuse(code, message)
    permitted = frozenset({PROFILE}) if allowed_profiles is None else allowed_profiles
    if authorized.get("profile") not in permitted or "period" in authorized:
        return _refuse("profile_mismatch", "This automation profile is not allowed for this action.")
    return None


def _accept_success(
    payload: Mapping[str, Any],
    parsed: Mapping[str, Any],
    *,
    expected_profile: str,
) -> dict[str, Any] | None:
    if _FORBIDDEN_HOST_KEYS & set(payload):
        return None
    if payload.get("ok") is not True or payload.get("action") != parsed["action"]:
        return None
    if payload.get("code") != "ok" or payload.get("profile") != expected_profile:
        return None
    action = str(parsed["action"])
    if action == "window":
        return _accept_window(payload, parsed, expected_profile=expected_profile)
    if payload.get("batch_id") != parsed["batch_id"]:
        return None
    bundle_hash = payload.get("bundle_hash")
    if not isinstance(bundle_hash, str) or _HEX64.fullmatch(bundle_hash) is None:
        return None
    if payload.get("status") not in _BUNDLE_STATUS or not isinstance(payload.get("reused"), bool):
        return None
    if action == "save":
        return _accept_save(payload, bundle_hash)
    if action == "ingest":
        return _accept_ingest(payload, bundle_hash)
    if action == "stats":
        return _accept_stats(payload, bundle_hash)
    return None


def _accept_window(
    payload: Mapping[str, Any],
    parsed: Mapping[str, Any],
    *,
    expected_profile: str,
) -> dict[str, Any] | None:
    if payload.get("start_at") != parsed["start_at"] or payload.get("end_at") != parsed["end_at"]:
        return None
    if payload.get("offset") != parsed["offset"] or payload.get("limit") != parsed["limit"]:
        return None
    total = payload.get("total")
    records = payload.get("records")
    missing_windows = payload.get("missing_windows")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        return None
    if not isinstance(records, list) or len(records) > parsed["limit"]:
        return None
    cleaned_records: list[dict[str, str]] = []
    for item in records:
        if not isinstance(item, Mapping) or set(item) != _WINDOW_RECORD_KEYS:
            return None
        if any(not isinstance(v, str) for v in item.values()):
            return None
        cleaned_records.append({k: str(item[k]) for k in _WINDOW_RECORD_KEYS})
    if not isinstance(missing_windows, list):
        return None
    cleaned_missing: list[dict[str, str]] = []
    for item in missing_windows:
        if not isinstance(item, Mapping) or set(item) != {"start_at", "end_at", "reason"}:
            return None
        s = parse_window_bound(item.get("start_at"))
        e = parse_window_bound(item.get("end_at"))
        reason = item.get("reason")
        if s is None or e is None or s >= e or not isinstance(reason, str) or _TOKEN.fullmatch(reason) is None:
            return None
        cleaned_missing.append({"start_at": s.isoformat(), "end_at": e.isoformat(), "reason": reason})
    nxt = payload.get("next_offset")
    complete = payload.get("complete")
    end_idx = parsed["offset"] + len(cleaned_records)
    if nxt is None:
        if complete is not True or (total > 0 and parsed["offset"] < total and end_idx != total):
            return None
    elif (
        isinstance(nxt, bool)
        or not isinstance(nxt, int)
        or nxt != end_idx
        or nxt <= parsed["offset"]
        or nxt > total
        or complete is not False
    ):
        return None
    return {
        "ok": True,
        "action": "window",
        "code": "ok",
        "profile": expected_profile,
        "start_at": parsed["start_at"],
        "end_at": parsed["end_at"],
        "total": total,
        "offset": parsed["offset"],
        "limit": parsed["limit"],
        "next_offset": nxt,
        "complete": nxt is None,
        "records": cleaned_records,
        "missing_windows": cleaned_missing,
    }


def _accept_save(payload: Mapping[str, Any], bundle_hash: str) -> dict[str, Any] | None:
    manifest = payload.get("manifest_sha256")
    if not isinstance(manifest, str) or _HEX64.fullmatch(manifest) is None:
        return None
    if payload.get("embedding_model") != "gemini-embedding-2" or payload.get("embedding_dim") != 768:
        return None
    summary: dict[str, Any] = {
        "ok": True,
        "action": "save",
        "code": "ok",
        "batch_id": payload["batch_id"],
        "profile": PROFILE,
        "bundle_hash": bundle_hash,
        "manifest_sha256": manifest,
        "status": payload["status"],
        "embedding_model": "gemini-embedding-2",
        "embedding_dim": 768,
        "reused": payload["reused"],
    }
    if payload["reused"] is False:
        counts = _record_counts(payload.get("record_counts"))
        if counts is None:
            return None
        summary["record_counts"] = counts
    elif "record_counts" in payload:
        return None
    return summary


def _accept_ingest(payload: Mapping[str, Any], bundle_hash: str) -> dict[str, Any] | None:
    manifest = payload.get("manifest_sha256")
    if not isinstance(manifest, str) or _HEX64.fullmatch(manifest) is None:
        return None
    if payload.get("embedding_model") != "gemini-embedding-2" or payload.get("embedding_dim") != 768:
        return None
    if payload.get("configured_embedding_model") != "gemini-embedding-2":
        return None
    if payload.get("configured_embedding_dim") != 768:
        return None
    inserted = payload.get("inserted")
    updated = payload.get("updated")
    errors = payload.get("embedding_errors")
    if isinstance(inserted, bool) or not isinstance(inserted, int) or inserted < 0:
        return None
    if isinstance(updated, bool) or not isinstance(updated, int) or updated < 0:
        return None
    if not isinstance(errors, list) or any(not _safe_embedding_error(item) for item in errors):
        return None
    stats = _coverage(payload)
    if stats is None:
        return None
    return {
        "ok": True,
        "action": "ingest",
        "code": "ok",
        "batch_id": payload["batch_id"],
        "profile": PROFILE,
        "bundle_hash": bundle_hash,
        "manifest_sha256": manifest,
        "status": payload["status"],
        "embedding_model": "gemini-embedding-2",
        "embedding_dim": 768,
        "reused": payload["reused"],
        "inserted": inserted,
        "updated": updated,
        "embedding_errors": list(errors),
        **stats,
        "configured_embedding_model": "gemini-embedding-2",
        "configured_embedding_dim": 768,
    }


def _accept_stats(payload: Mapping[str, Any], bundle_hash: str) -> dict[str, Any] | None:
    if payload.get("configured_embedding_model") != "gemini-embedding-2":
        return None
    if payload.get("configured_embedding_dim") != 768:
        return None
    by_source = _count_map(payload.get("signals_by_source"))
    by_direction = _count_map(payload.get("signals_by_direction"))
    embedded_any = payload.get("embedded_signals_any_model")
    if by_source is None or by_direction is None:
        return None
    if isinstance(embedded_any, bool) or not isinstance(embedded_any, int) or embedded_any < 0:
        return None
    stats = _coverage(payload)
    if stats is None:
        return None
    return {
        "ok": True,
        "action": "stats",
        "code": "ok",
        "batch_id": payload["batch_id"],
        "profile": PROFILE,
        "bundle_hash": bundle_hash,
        "status": payload["status"],
        "reused": payload["reused"],
        **stats,
        "embedded_signals_any_model": embedded_any,
        "configured_embedding_model": "gemini-embedding-2",
        "configured_embedding_dim": 768,
        "signals_by_source": by_source,
        "signals_by_direction": by_direction,
    }


def _coverage(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    signals = payload.get("signals")
    embedded = payload.get("embedded_signals")
    status = payload.get("embedding_status")
    coverage = payload.get("embedding_coverage_pct")
    if isinstance(signals, bool) or not isinstance(signals, int) or signals < 0:
        return None
    if isinstance(embedded, bool) or not isinstance(embedded, int) or embedded < 0:
        return None
    if status not in _HISTORY_STATUS:
        return None
    if isinstance(coverage, bool) or not isinstance(coverage, (int, float)) or not math.isfinite(float(coverage)):
        return None
    if float(coverage) < 0 or float(coverage) > 100:
        return None
    return {
        "signals": signals,
        "embedded_signals": embedded,
        "embedding_status": status,
        "embedding_coverage_pct": float(coverage),
    }


def _record_counts(value: object) -> dict[str, int] | None:
    if not isinstance(value, Mapping) or set(value) != set(_SAVE_OBJECTS):
        return None
    counts: dict[str, int] = {}
    for key in _SAVE_OBJECTS:
        count = value.get(key)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        counts[key] = count
    return counts


def _count_map(value: object) -> dict[str, int] | None:
    if not isinstance(value, Mapping) or len(value) > 16:
        return None
    cleaned: dict[str, int] = {}
    for key, count in value.items():
        if not isinstance(key, str) or _TOKEN.fullmatch(key) is None:
            return None
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        cleaned[key] = count
    return cleaned


def _embedding_record_key(record: str) -> bool:
    if len(record) > 4000 or "\x00" in record or "\\" in record or "\n" in record or "\r" in record:
        return False
    if record.startswith("earnings:"):
        external_id = record[len("earnings:"):]
        return (
            bool(external_id)
            and external_id == external_id.strip()
            and len(external_id) <= 128
            and ".." not in external_id
            and "/" not in external_id
            and "\\" not in external_id
        )
    return False


def _safe_embedding_error(value: object) -> bool:
    if not isinstance(value, str) or "\n" in value or "\r" in value or "\\" in value or "\x00" in value:
        return False
    record, separator, kind = value.rpartition(": ")
    if separator != ": " or kind not in _EMBEDDING_EXCEPTIONS:
        return False
    return _embedding_record_key(record)


def _host_failure(payload: Mapping[str, Any] | None, *, expected_profile: str) -> str:
    body: dict[str, Any] = {
        "ok": False,
        "code": "host_unavailable",
        "error": "The signal bundle could not be used.",
    }
    if not isinstance(payload, Mapping):
        return json.dumps(body, ensure_ascii=False)
    if _FORBIDDEN_HOST_KEYS & set(payload) or "text" in payload or "comparisons" in payload:
        return json.dumps(body, ensure_ascii=False)
    code = _token(payload.get("code")) or "host_unavailable"
    body["code"] = code
    error = _safe_text(payload.get("error"))
    if error is not None:
        body["error"] = error
    batch_id = payload.get("batch_id")
    if _iso_date(batch_id) == batch_id:
        body["batch_id"] = batch_id
    reason = _token(payload.get("reason"))
    if reason is not None:
        body["reason"] = reason
    status = payload.get("status")
    if isinstance(status, str) and status in _BUNDLE_STATUS:
        body["status"] = status
    bundle_hash = payload.get("bundle_hash")
    if isinstance(bundle_hash, str) and _HEX64.fullmatch(bundle_hash):
        body["bundle_hash"] = bundle_hash
    if isinstance(payload.get("reused"), bool):
        body["reused"] = payload["reused"]
    action = payload.get("action")
    if isinstance(action, str) and action in _ACTIONS:
        body["action"] = action
    if payload.get("profile") == expected_profile:
        body["profile"] = expected_profile
    return json.dumps(body, ensure_ascii=False)


def _canonical_identity(identity: Mapping[str, str]) -> dict[str, str] | None:
    cleaned: dict[str, str] = {}
    for key in (
        "user_id",
        "workspace_id",
        "thread_id",
        "run_id",
        "turn_origin_automation_id",
        "automation_execution_id",
    ):
        value = _canonical_uuid(identity.get(key))
        if value is None:
            return None
        cleaned[key] = value
    return cleaned


def _canonical_uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 36:
        return None
    try:
        parsed = uuid.UUID(text)
    except (TypeError, ValueError, AttributeError):
        return None
    canonical = str(parsed)
    if canonical != text.lower():
        return None
    return canonical


def _iso_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 10 or text != value:
        return None
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    if parsed.strftime("%Y-%m-%d") != text:
        return None
    return text


def _token(value: object) -> str | None:
    if isinstance(value, str) and _TOKEN.fullmatch(value):
        return value
    return None


def _safe_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 200 or _pathlike(text):
        return None
    folded = text.lower()
    if any(needle in folded for needle in ("secret", "token", "api_key", "gemini_api")):
        return None
    return text


def _pathlike(value: str) -> bool:
    folded = value.lower()
    if value.startswith(("/", "~", "\\")) or "\\" in value or "file:" in folded:
        return True
    return any(
        needle in folded
        for needle in ("/users/", "/home/", "/var/", "/tmp/", "/private/", "/opt/")
    )


async def _post_json(
    path: str,
    body: Mapping[str, Any],
    timeout: float,
) -> tuple[int, dict[str, Any] | None]:
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.FUND_AUTOMATIONS):
        return 0, {"ok": False, "code": "capability_disabled"}
    base_url, token, token_header = resolve_fund_automation_internal_target()
    base_url = base_url.rstrip("/")
    if not token or not base_url:
        return 0, {"ok": False, "code": "bridge_not_configured"}
    url = f"{base_url}{path}"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        token_header: token,
    }
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        async with client.stream("POST", url, json=dict(body), headers=headers) as resp:
            raw = await _read_capped(resp)
            status = resp.status_code
    if raw is None:
        return status, {"ok": False, "code": "response_exceeds_bound"}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return status, None
    if not isinstance(data, dict):
        return status, None
    return status, data


async def _read_capped(resp: httpx.Response) -> bytes | None:
    declared = resp.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            return None
        if size < 0 or size > _MAX_HOST_RESPONSE_BYTES:
            return None
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        if not chunk:
            continue
        if len(buf) + len(chunk) > _MAX_HOST_RESPONSE_BYTES:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _refuse(code: str, error: str) -> str:
    return json.dumps({"ok": False, "code": code, "error": error}, ensure_ascii=False)


__all__ = ["create_ai_finance_signals_tools"]
