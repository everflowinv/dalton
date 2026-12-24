#!/usr/bin/env python3
"""Save one AI News Daily, its rendered card, and the post-send news seen state.

The model supplies the daily and the broadcast news keys. Paths, the owner,
and the batch clock come from the operator config and the prepared batch (or
the ingested earnings signal bundle). This module does not send a card or call
an embedding API.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import re
import stat
import tempfile
import threading
import uuid
from collections.abc import Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from scripts.dalton.ai_finance.ai_finance_daily_validate import (
        CARD_TITLE,
        check_daily_structure,
        validate_markdown,
        validate_records,
    )
except ImportError:
    from ai_finance.ai_finance_daily_validate import (
        CARD_TITLE,
        check_daily_structure,
        validate_markdown,
        validate_records,
    )

PROFILE = "ai-finance-daily"
HKT = ZoneInfo("Asia/Hong_Kong")
MAX_MARKDOWN_BYTES = 128 * 1024
MAX_CARD_JSON_BYTES = 262144
MAX_RESPONSE_BYTES = 384 * 1024
MAX_SEEN_BYTES = 2 * 1024 * 1024
MAX_CHARS = 32000
NEWS_KEEP_DAYS = 7
_FIRST_DATE_ENV = "DALTON_AI_FINANCE_FIRST_REPORT_DATE"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ACTIONS = frozenset({"save", "get", "commit_seen"})
_COMMON_KEYS = frozenset({
    "action",
    "batch_id",
    "automation_execution_id",
    "owner_user_id",
    "user_id",
    "workspace_id",
    "thread_id",
    "profile",
})
_THREAD_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_OVERLAY_CARD = (
    Path(__file__).resolve().parents[2]
    / "plugins"
    / "dalton"
    / "skills"
    / "dalton-conventions"
    / "scripts"
    / "render_card.py"
)
_CARD_RENDERER: Any = None
_MESSAGES = {
    "not_configured": "AI-finance reports are not configured.",
    "config_invalid": "AI-finance config is invalid.",
    "invalid_request": "The request is not valid.",
    "unknown_field": "Request keys are not allowed.",
    "invalid_action": "action must be save, get, or commit_seen.",
    "invalid_batch": "batch_id must be a real YYYY-MM-DD business date.",
    "invalid_owner": "owner_user_id must be a canonical UUID.",
    "invalid_identity": "Server run identity is not a canonical UUID.",
    "owner_mismatch": "This batch belongs to another owner.",
    "profile_mismatch": "This automation profile is not allowed for this action.",
    "not_ready": "The ingested signal bundle is not ready for a report.",
    "bundle_missing": "Save a signal bundle before this report.",
    "legacy_batch_format": "This batch was created before the daily news-only change.",
    "clock_inconsistent": "The saved batch clock could not be read.",
    "not_found": "The prepared batch is not available.",
    "batch_not_ready": "The prepared batch is not complete.",
    "report_missing": "Save the daily before this action.",
    "report_invalid": "The daily did not pass the report check.",
    "report_too_large": "The card does not fit in the report limit.",
    "content_conflict": "This batch already has a different daily.",
    "hash_mismatch": "The saved report failed the hash check.",
    "commit_inconsistent": "The saved report could not be read.",
    "news_mismatch": "The news keys do not match the daily.",
    "report_date_closed": "This business date is outside the allowed report window.",
    "seen_incomplete": "The broadcast state was only partly updated. Retry the same commit.",
    "seen_failed": "The broadcast state could not be updated.",
    "path_escape": "The report path is not inside this state root.",
    "offset_past_end": "offset is past the end of the daily.",
    "invalid_offset": "offset must be a nonnegative integer.",
    "invalid_max_chars": "max_chars must be an integer from 0 to 32000.",
    "response_exceeds_bound": "The page does not fit in the response bound.",
    "report_failed": "The report operation did not finish.",
    "report_timeout": "The report operation did not finish before the timeout.",
}


def operation_timeout_seconds(action: str) -> float:
    """Outer wait for one report action. Save includes the local validator."""
    if action == "save":
        return 60.0
    return 30.0


def first_report_date() -> str | None | dict[str, Any]:
    """Operator floor for a new formal daily. Unset means no extra floor."""
    raw = os.environ.get(_FIRST_DATE_ENV, "").strip()
    if not raw:
        return None
    parsed = _iso_date(raw)
    if parsed is None:
        return _error("config_invalid")
    return parsed


def _overlay_card_module() -> Any:
    """Load the single-source stdlib card renderer from the checked-in repository tree."""
    global _CARD_RENDERER
    renderer = _CARD_RENDERER
    if isinstance(renderer, tuple):
        return renderer[0]
    spec = importlib.util.spec_from_file_location("_ai_finance_overlay_card", _OVERLAY_CARD)
    if spec is None or spec.loader is None:
        raise ImportError("card renderer")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    loaded = getattr(module, "markdown_to_card_elements", None)
    if not callable(loaded):
        raise ImportError("card renderer")
    _CARD_RENDERER = (module, loaded)
    return module


def _overlay_card_renderer() -> Any:
    """Load the single-source stdlib card renderer without importing backend packages."""
    global _CARD_RENDERER
    renderer = _CARD_RENDERER
    if callable(renderer):
        return renderer
    if isinstance(renderer, tuple):
        return renderer[1]
    module = _overlay_card_module()
    return getattr(module, "markdown_to_card_elements")


def render_daily_card(markdown: str, batch_id: str) -> dict[str, Any]:
    """Render one card with the checked-in overlay renderer, independent of cwd."""
    card = _overlay_card_renderer()(markdown, CARD_TITLE.format(date=batch_id))
    if not isinstance(card, dict):
        raise TypeError("card")
    return card


def render_daily_cards(markdown: str, batch_id: str) -> list[dict[str, Any]]:
    """Render and split into gateway-compliant cards when chunking is available."""
    title = CARD_TITLE.format(date=batch_id)
    chunker = getattr(_overlay_card_module(), "markdown_to_card_chunks", None)
    if callable(chunker):
        cards = chunker(markdown, title)
        if isinstance(cards, list) and cards and all(isinstance(c, dict) for c in cards):
            return cards
    return [render_daily_card(markdown, batch_id)]


def parse_report_request(body: object) -> dict[str, Any]:
    """Accept one report action. Paths, models, and recipients are refused."""
    if not isinstance(body, dict):
        return _error("invalid_request")
    action = body.get("action")
    if action not in _ACTIONS:
        if any(not isinstance(key, str) for key in body):
            return _error("invalid_request")
        return _error("invalid_action" if "action" in body else "invalid_request")
    allowed = set(_COMMON_KEYS)
    if action == "save":
        allowed |= {"markdown", "news_events"}
    elif action == "get":
        allowed |= {"offset", "max_chars"}
    else:
        allowed |= {"body_sha256", "content_sha256"}
    unknown = [key for key in body if key not in allowed]
    if unknown:
        return _error("unknown_field")
    batch_id = _iso_date(body.get("batch_id"))
    if batch_id is None:
        return _error("invalid_batch")
    owner = _canonical_uuid(body.get("owner_user_id"))
    user_id = _canonical_uuid(body.get("user_id"))
    if owner is None:
        return _error("invalid_owner")
    if user_id is None or body.get("profile") != PROFILE:
        return _error("invalid_identity" if user_id is None else "profile_mismatch")
    for key in ("automation_execution_id", "workspace_id", "thread_id"):
        if _canonical_uuid(body.get(key)) is None:
            return _error("invalid_identity")
    parsed: dict[str, Any] = {
        "ok": True,
        "action": action,
        "batch_id": batch_id,
        "owner_user_id": owner,
        "user_id": user_id,
        "profile": PROFILE,
    }
    if action == "save":
        if not isinstance(body.get("markdown"), str) or "news_events" not in body:
            return _error("invalid_request")
        parsed["markdown"] = body["markdown"]
        parsed["news_events"] = body["news_events"]
    elif action == "get":
        offset = body["offset"] if "offset" in body else 0
        max_chars = body["max_chars"] if "max_chars" in body else 0
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > 32 * 1024 * 1024:
            return _error("invalid_offset")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 0 <= max_chars <= MAX_CHARS:
            return _error("invalid_max_chars")
        parsed["offset"] = offset
        parsed["max_chars"] = max_chars
    else:
        body_sha = body.get("body_sha256")
        content_sha = body.get("content_sha256")
        if not isinstance(body_sha, str) or _HEX64.fullmatch(body_sha) is None:
            return _error("hash_mismatch")
        if not isinstance(content_sha, str) or _HEX64.fullmatch(content_sha) is None:
            return _error("hash_mismatch")
        parsed["body_sha256"] = body_sha
        parsed["content_sha256"] = content_sha
    return parsed


def execute_report(parsed: Mapping[str, Any], *, state_root: Path) -> dict[str, Any]:
    """Run one parsed report action against the operator state root."""
    if parsed.get("ok") is not True or parsed.get("action") not in _ACTIONS:
        return _error("invalid_request")
    if parsed["action"] == "save":
        return save_report(
            state_root=state_root,
            batch_id=str(parsed["batch_id"]),
            owner_user_id=str(parsed["owner_user_id"]),
            markdown=parsed["markdown"],
            news_events=parsed["news_events"],
        )
    if parsed["action"] == "get":
        return get_report(
            state_root=state_root,
            batch_id=str(parsed["batch_id"]),
            owner_user_id=str(parsed["owner_user_id"]),
            offset=int(parsed.get("offset", 0)),
            max_chars=int(parsed.get("max_chars", 0)),
        )
    return commit_report_seen(
        state_root=state_root,
        batch_id=str(parsed["batch_id"]),
        owner_user_id=str(parsed["owner_user_id"]),
        body_sha256=str(parsed["body_sha256"]),
        content_sha256=str(parsed["content_sha256"]),
    )


def save_report(
    *,
    state_root: Path,
    batch_id: str,
    owner_user_id: str,
    markdown: str,
    news_events: object,
) -> dict[str, Any]:
    """Validate one daily, render its card, and store that exact pair.

    When the earnings scan failed for this batch, allows saving a pure-news
    daily without an ingested signal bundle.
    """
    closed = _closed_date(batch_id)
    if closed is not None:
        return closed
    root = _require_root(state_root)
    if isinstance(root, dict):
        return root
    if _iso_date(batch_id) is None:
        return _error("invalid_batch")
    owner = _canonical_uuid(owner_user_id)
    if owner is None:
        return _error("invalid_owner")
    if not isinstance(markdown, str):
        return _error("invalid_request")
    bundle = _signals().read_report_bundle(
        state_root=root,
        batch_id=batch_id,
        owner_user_id=owner,
    )
    if bundle.get("ok") is True:
        news_only = False
    elif bundle.get("code") == "earnings_failed" and isinstance(bundle.get("started_at"), str):
        news_only = True
    else:
        return _relay(bundle, batch_id)
    try:
        checked = _check_daily(markdown, news_events, bundle, batch_id, news_only=news_only)
    except (OSError, TypeError, ValueError, UnicodeError, json.JSONDecodeError):
        return _error("report_invalid", batch_id=batch_id)
    if checked.get("ok") is not True:
        return checked
    with _report_lock(root, batch_id):
        return _save_locked(root, batch_id, owner, checked)


def get_report(
    *,
    state_root: Path,
    batch_id: str,
    owner_user_id: str,
    offset: int = 0,
    max_chars: int = 0,
) -> dict[str, Any]:
    """Return the saved daily metadata and original card."""
    root = _require_root(state_root)
    if isinstance(root, dict):
        return root
    if _iso_date(batch_id) is None:
        return _error("invalid_batch")
    owner = _canonical_uuid(owner_user_id)
    if owner is None:
        return _error("invalid_owner")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return _error("invalid_offset")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 0 <= max_chars <= MAX_CHARS:
        return _error("invalid_max_chars")
    with _report_lock(root, batch_id):
        loaded = _load_saved(root, batch_id, owner)
        if loaded.get("ok") is not True:
            return loaded
        public = _public_saved(loaded, action="get")
        if max_chars == 0 and offset == 0:
            return public
        return _page_body(public, loaded["markdown"], offset, max_chars)


def commit_report_seen(
    *,
    state_root: Path,
    batch_id: str,
    owner_user_id: str,
    body_sha256: str,
    content_sha256: str,
) -> dict[str, Any]:
    """Merge the saved broadcast into news seen.json after confirmed delivery."""
    closed = _closed_date(batch_id)
    if closed is not None:
        return closed
    root = _require_root(state_root)
    if isinstance(root, dict):
        return root
    if _iso_date(batch_id) is None:
        return _error("invalid_batch")
    owner = _canonical_uuid(owner_user_id)
    if owner is None:
        return _error("invalid_owner")
    if not isinstance(body_sha256, str) or _HEX64.fullmatch(body_sha256) is None:
        return _error("hash_mismatch")
    if not isinstance(content_sha256, str) or _HEX64.fullmatch(content_sha256) is None:
        return _error("hash_mismatch")
    with _report_lock(root, batch_id):
        loaded = _load_saved(root, batch_id, owner)
        if loaded.get("ok") is not True:
            return loaded
        if loaded["body_sha256"] != body_sha256 or loaded["content_sha256"] != content_sha256:
            return _error("hash_mismatch", batch_id=batch_id)
        with _seen_lock(root):
            return _commit_seen_locked(root, batch_id, loaded)


def card_content_sha256(cards: list[dict[str, Any]]) -> str:
    """Match ``automation_report_content_sha256`` for one card batch."""
    canonical = {
        "profile": PROFILE,
        "content_kind": "cards",
        "cards": cards,
        "failure_text": None,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _closed_date(batch_id: str) -> dict[str, Any] | None:
    floor = first_report_date()
    if isinstance(floor, dict):
        return floor
    if floor is not None and _iso_date(batch_id) is not None and batch_id < floor:
        return _error("report_date_closed", batch_id=batch_id)
    return None


def _signals() -> Any:
    try:
        from scripts.dalton import ai_finance_signals as signals
    except ImportError:
        import ai_finance_signals as signals
    return signals


def _check_daily(
    markdown: str,
    news_events: object,
    bundle: Mapping[str, Any],
    batch_id: str,
    *,
    news_only: bool = False,
) -> dict[str, Any]:
    encoded = markdown.encode("utf-8")
    if len(encoded) > MAX_MARKDOWN_BYTES or "\x00" in markdown:
        return _error("report_invalid", batch_id=batch_id)
    structure = check_daily_structure(markdown)
    if structure is not None:
        return _error("report_invalid", batch_id=batch_id, reason=structure)
    news_keys = _news_keys(news_events)
    if isinstance(news_keys, dict):
        return news_keys
    with tempfile.TemporaryDirectory(prefix="ai-finance-report-") as temporary:
        directory = Path(temporary)
        markdown_path = directory / "daily.md"
        markdown_path.write_bytes(encoded)
        violations: list[str] = []
        metrics = validate_markdown(markdown_path, violations)
        if not news_only:
            scan = bundle.get("earnings_scan")
            dispositions = bundle.get("earnings_dispositions")
            records = bundle.get("signal_records")
            if not all(isinstance(item, dict) for item in (scan, dispositions, records)):
                return _error("commit_inconsistent", batch_id=batch_id)
            scan_path = directory / "earnings_scan.json"
            dispositions_path = directory / "earnings_dispositions.json"
            signals_path = directory / "signal_records.json"
            scan_path.write_bytes(_canonical(scan))
            dispositions_path.write_bytes(_canonical(dispositions))
            signals_path.write_bytes(_canonical(records))
            metrics.update(validate_records(scan_path, dispositions_path, signals_path, violations))
    if violations or not isinstance(metrics, dict):
        return _invalid(batch_id, violations)
    news_items = metrics.get("news_items")
    if isinstance(news_items, bool) or not isinstance(news_items, int) or news_items != len(news_keys):
        return _error("news_mismatch", batch_id=batch_id)
    try:
        cards = render_daily_cards(markdown, batch_id)
    except (OSError, TypeError, ValueError, ImportError):
        return _error("report_invalid", batch_id=batch_id)
    if not cards or not all(isinstance(c, dict) for c in cards):
        return _error("report_invalid", batch_id=batch_id)
    cards_bytes = json.dumps(cards, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(cards_bytes) > MAX_CARD_JSON_BYTES:
        return _error("report_too_large", batch_id=batch_id)
    started = _parse_instant(bundle.get("started_at"))
    if started is None:
        return _error("clock_inconsistent", batch_id=batch_id)
    body_sha = hashlib.sha256(encoded).hexdigest()
    content_sha = card_content_sha256(cards)
    if news_only:
        bundle_hash = hashlib.sha256(f"news-only:{batch_id}:{started.isoformat()}".encode("utf-8")).hexdigest()
        generation = "0" * 32
        manifest_sha: str | None = None
        outcome_sha: str | None = None
    else:
        bundle_hash = str(bundle["bundle_hash"])
        generation = str(bundle["generation"])
        manifest_sha = str(bundle["manifest_sha256"])
        outcome_sha = str(bundle["outcome_sha256"])
    identity = _identity_sha(body_sha, news_keys, bundle_hash, generation)
    return {
        "ok": True,
        "markdown": markdown,
        "encoded": encoded,
        "card": cards[0],
        "cards": cards,
        "news_keys": news_keys,
        "broadcast_at": started.timestamp(),
        "body_sha256": body_sha,
        "content_sha256": content_sha,
        "identity_sha256": identity,
        "bundle_hash": bundle_hash,
        "generation": generation,
        "manifest_sha256": manifest_sha,
        "outcome_sha256": outcome_sha,
        "news_only": news_only,
    }


def _news_keys(value: object) -> list[str] | dict[str, Any]:
    if not isinstance(value, dict) or len(value) > 8:
        return _error("invalid_request")
    keys: list[str] = []
    for key, stamp in value.items():
        if not isinstance(key, str) or _HEX64.fullmatch(key) is None:
            return _error("invalid_request")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(float(stamp)):
            return _error("invalid_request")
        keys.append(key)
    return sorted(set(keys))


def _identity_sha(
    body_sha: str,
    news_keys: list[str],
    bundle_hash: str,
    generation: str,
) -> str:
    payload = {
        "body_sha256": body_sha,
        "bundle_hash": bundle_hash,
        "generation": generation,
        "news": news_keys,
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _save_locked(
    root: Path,
    batch_id: str,
    owner: str,
    checked: Mapping[str, Any],
) -> dict[str, Any]:
    existing = _load_saved(root, batch_id, owner)
    if existing.get("ok") is True:
        if existing["identity_sha256"] == checked["identity_sha256"]:
            public = _public_saved(existing, action="save")
            public["reused"] = True
            return public
        return _error("content_conflict", batch_id=batch_id)
    if existing.get("code") not in {None, "report_missing"}:
        return existing
    directory = _report_dir(root, batch_id)
    if isinstance(directory, dict):
        return directory
    broadcast = {
        "schema": 1,
        "news_keys": list(checked["news_keys"]),
        "broadcast_at": checked["broadcast_at"],
    }
    report = {
        "schema": 1,
        "batch_id": batch_id,
        "profile": PROFILE,
        "owner_user_id": owner,
        "report_run_id": f"ai-finance:{batch_id}",
        "bundle_hash": checked["bundle_hash"],
        "generation": checked["generation"],
        "manifest_sha256": checked["manifest_sha256"],
        "outcome_sha256": checked["outcome_sha256"],
        "body_sha256": checked["body_sha256"],
        "content_sha256": checked["content_sha256"],
        "identity_sha256": checked["identity_sha256"],
        "broadcast_sha256": hashlib.sha256(_canonical(broadcast)).hexdigest(),
        "news_count": len(checked["news_keys"]),
        "news_only": bool(checked.get("news_only")),
    }
    _atomic_write(directory / "body.md", checked["encoded"])
    _atomic_write(directory / "card.json", _canonical(checked["card"]))
    cards_list = list(checked.get("cards") or [checked["card"]])
    if len(cards_list) > 1:
        _atomic_write(directory / "cards.json", _canonical(cards_list))
    elif (directory / "cards.json").exists():
        (directory / "cards.json").unlink()
    _atomic_write(directory / "broadcast.json", _canonical(broadcast))
    _atomic_write(directory / "report.json", _canonical(report))
    loaded = _load_saved(root, batch_id, owner)
    if loaded.get("ok") is not True or loaded["identity_sha256"] != checked["identity_sha256"]:
        return _error("commit_inconsistent", batch_id=batch_id)
    public = _public_saved(loaded, action="save")
    public["reused"] = False
    return public


def _load_saved(root: Path, batch_id: str, owner: str) -> dict[str, Any]:
    directory = root / "reports" / batch_id
    if _real_dir(directory) is None:
        return _error("report_missing", batch_id=batch_id)
    if _real_dir(directory) is not True:
        return _error("path_escape", batch_id=batch_id)
    report = _read_json(directory / "report.json", 64 * 1024)
    if report is None:
        if _read_file(directory / "report.json", max_bytes=64 * 1024) is None and not (directory / "report.json").exists():
            return _error("report_missing", batch_id=batch_id)
        return _error("commit_inconsistent", batch_id=batch_id)
    if report.get("owner_user_id") != owner:
        return _error("owner_mismatch", batch_id=batch_id)
    if not _report_shape(report, batch_id, owner):
        return _error("commit_inconsistent", batch_id=batch_id)
    body = _read_file(directory / "body.md", max_bytes=MAX_MARKDOWN_BYTES)
    card_raw = _read_file(directory / "card.json", max_bytes=MAX_CARD_JSON_BYTES)
    broadcast_raw = _read_file(directory / "broadcast.json", max_bytes=256 * 1024)
    if body is None or card_raw is None or broadcast_raw is None:
        return _error("commit_inconsistent", batch_id=batch_id)
    if hashlib.sha256(body).hexdigest() != report["body_sha256"]:
        return _error("hash_mismatch", batch_id=batch_id)
    if hashlib.sha256(broadcast_raw).hexdigest() != report["broadcast_sha256"]:
        return _error("hash_mismatch", batch_id=batch_id)
    try:
        card = json.loads(card_raw.decode("utf-8"))
        broadcast = json.loads(broadcast_raw.decode("utf-8"))
        markdown = body.decode("utf-8")
    except (UnicodeError, json.JSONDecodeError):
        return _error("commit_inconsistent", batch_id=batch_id)
    if not isinstance(card, dict) or not isinstance(broadcast, dict):
        return _error("commit_inconsistent", batch_id=batch_id)
    cards: list[dict[str, Any]] = [card]
    cards_path = directory / "cards.json"
    if cards_path.exists():
        cards_raw = _read_file(cards_path, max_bytes=MAX_CARD_JSON_BYTES)
        if cards_raw is None:
            return _error("commit_inconsistent", batch_id=batch_id)
        try:
            loaded_cards = json.loads(cards_raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            return _error("commit_inconsistent", batch_id=batch_id)
        if not isinstance(loaded_cards, list) or not loaded_cards or not all(isinstance(c, dict) for c in loaded_cards):
            return _error("commit_inconsistent", batch_id=batch_id)
        cards = loaded_cards
    if card_content_sha256(cards) != report["content_sha256"]:
        return _error("hash_mismatch", batch_id=batch_id)
    completion = _completion(directory, report)
    return {
        "ok": True,
        "report": report,
        "markdown": markdown,
        "card": card,
        "cards": cards,
        "broadcast": broadcast,
        "body_sha256": report["body_sha256"],
        "content_sha256": report["content_sha256"],
        "identity_sha256": report["identity_sha256"],
        "seen_status": "complete" if completion else "pending",
    }


def _report_shape(data: Mapping[str, Any], batch_id: str, owner: str) -> bool:
    if data.get("schema") != 1 or data.get("batch_id") != batch_id or data.get("profile") != PROFILE:
        return False
    if data.get("owner_user_id") != owner or data.get("report_run_id") != f"ai-finance:{batch_id}":
        return False
    for key in (
        "bundle_hash",
        "body_sha256",
        "content_sha256",
        "identity_sha256",
        "broadcast_sha256",
    ):
        if not isinstance(data.get(key), str) or _HEX64.fullmatch(data[key]) is None:
            return False
    for key in ("manifest_sha256", "outcome_sha256"):
        value = data.get(key)
        if value is not None and (not isinstance(value, str) or _HEX64.fullmatch(value) is None):
            return False
    generation = data.get("generation")
    if not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation):
        return False
    news_count = data.get("news_count")
    if isinstance(news_count, bool) or not isinstance(news_count, int) or news_count < 0:
        return False
    if "news_only" in data and not isinstance(data["news_only"], bool):
        return False
    return True


def _completion(directory: Path, report: Mapping[str, Any]) -> bool:
    data = _read_json(directory / "seen_commit.json", 64 * 1024)
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("complete") is not True:
        return False
    return (
        data.get("batch_id") == report["batch_id"]
        and data.get("body_sha256") == report["body_sha256"]
        and data.get("content_sha256") == report["content_sha256"]
        and data.get("broadcast_sha256") == report["broadcast_sha256"]
    )


def _public_saved(loaded: Mapping[str, Any], *, action: str) -> dict[str, Any]:
    report = loaded["report"]
    payload: dict[str, Any] = {
        "ok": True,
        "action": action,
        "code": "ok",
        "batch_id": report["batch_id"],
        "profile": PROFILE,
        "owner_user_id": report["owner_user_id"],
        "report_run_id": report["report_run_id"],
        "bundle_hash": report["bundle_hash"],
        "generation": report["generation"],
        "manifest_sha256": report["manifest_sha256"],
        "body_sha256": report["body_sha256"],
        "content_sha256": report["content_sha256"],
        "seen_status": loaded["seen_status"],
        "news_count": report["news_count"],
        "card": loaded["card"],
        "cards": list(loaded.get("cards") or [loaded["card"]]),
        "reused": False,
    }
    if report.get("news_only"):
        payload["news_only"] = True
    return payload


def _page_body(public: dict[str, Any], markdown: str, offset: int, max_chars: int) -> dict[str, Any]:
    total = len(markdown)
    if offset > total:
        return _error(
            "offset_past_end",
            batch_id=public["batch_id"],
            offset=offset,
            total_chars=total,
            body_sha256=public["body_sha256"],
        )
    window = min(max_chars, total - offset)
    shell = dict(public)
    shell["action"] = "get"
    shell["offset"] = offset
    shell["max_chars"] = max_chars
    shell["total_chars"] = total
    lo = 0
    hi = window
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        page = _slice_page(shell, markdown, offset, mid, total)
        if len(_encode(page)) <= MAX_RESPONSE_BYTES:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if window > 0 and best == 0:
        return _error("response_exceeds_bound", batch_id=public["batch_id"])
    return _slice_page(shell, markdown, offset, best, total)


def _slice_page(shell: Mapping[str, Any], full: str, offset: int, count: int, total: int) -> dict[str, Any]:
    end = offset + count
    page = dict(shell)
    page["text"] = full[offset:end]
    page["next_offset"] = None if end >= total else end
    page["complete"] = end >= total
    return page


def _commit_seen_locked(root: Path, batch_id: str, loaded: Mapping[str, Any]) -> dict[str, Any]:
    report = loaded["report"]
    broadcast = loaded["broadcast"]
    news_keys = broadcast.get("news_keys")
    broadcast_at = broadcast.get("broadcast_at")
    if not isinstance(news_keys, list):
        return _error("commit_inconsistent", batch_id=batch_id)
    if isinstance(broadcast_at, bool) or not isinstance(broadcast_at, (int, float)) or not math.isfinite(float(broadcast_at)):
        return _error("commit_inconsistent", batch_id=batch_id)
    directory = root / "reports" / batch_id
    already = _completion(directory, report)
    news_path = root / "seen.json"
    try:
        news = _merge_news(news_path, [str(item) for item in news_keys], float(broadcast_at))
    except _SeenRejected as exc:
        return _error(exc.code, batch_id=batch_id)
    if isinstance(news, dict) and news.get("ok") is False:
        return news
    assert isinstance(news, bytes)
    if not _replace_seen(news_path, news):
        return _error("seen_incomplete", batch_id=batch_id)
    completion = {
        "schema": 1,
        "batch_id": batch_id,
        "body_sha256": report["body_sha256"],
        "content_sha256": report["content_sha256"],
        "broadcast_sha256": report["broadcast_sha256"],
        "broadcast_at": float(broadcast_at),
        "complete": True,
    }
    if not _replace_seen(directory / "seen_commit.json", _canonical(completion)):
        return _error("seen_incomplete", batch_id=batch_id)
    if not _completion(directory, report):
        return _error("seen_incomplete", batch_id=batch_id)
    return {
        "ok": True,
        "action": "commit_seen",
        "code": "ok",
        "batch_id": batch_id,
        "profile": PROFILE,
        "body_sha256": report["body_sha256"],
        "content_sha256": report["content_sha256"],
        "seen_status": "complete",
        "reused": already,
        "news_count": report["news_count"],
    }


class _SeenRejected(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _merge_news(path: Path, keys: list[str], broadcast_at: float) -> bytes | dict[str, Any]:
    current = _read_seen_object(path)
    if isinstance(current, dict) and current.get("ok") is False:
        return current
    assert isinstance(current, dict)
    merged: dict[str, Any] = dict(current)
    for key in keys:
        if _HEX64.fullmatch(key) is None:
            raise _SeenRejected("commit_inconsistent")
        if key not in merged:
            merged[key] = broadcast_at
    cutoff = broadcast_at - NEWS_KEEP_DAYS * 86400
    kept: dict[str, Any] = {}
    for key, stamp in merged.items():
        if isinstance(key, str) and _HEX64.fullmatch(key) and _finite_number(stamp):
            if float(stamp) >= cutoff:
                kept[key] = stamp
            continue
        kept[key] = stamp
    return _pretty(kept)


def _read_seen_object(path: Path) -> dict[str, Any]:
    if _is_symlink(path):
        return _error("path_escape")
    if not path.exists():
        return {}
    raw = _read_file(path, max_bytes=MAX_SEEN_BYTES)
    if raw is None:
        return _error("commit_inconsistent")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return _error("commit_inconsistent")
    if not isinstance(data, dict):
        return _error("commit_inconsistent")
    return data


def _replace_seen(path: Path, payload: bytes) -> bool:
    try:
        if _is_symlink(path):
            return False
        _atomic_write(path, payload)
    except OSError:
        return False
    return True


def _finite_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _report_dir(root: Path, batch_id: str) -> Path | dict[str, Any]:
    parent = root / "reports"
    if not _ensure_real_dir(parent):
        return _error("path_escape", batch_id=batch_id)
    directory = parent / batch_id
    if directory.exists():
        if _real_dir(directory) is not True:
            return _error("path_escape", batch_id=batch_id)
        return directory
    directory.mkdir()
    if _real_dir(directory) is not True:
        return _error("path_escape", batch_id=batch_id)
    return directory


def _relay(payload: Mapping[str, Any], batch_id: str) -> dict[str, Any]:
    code = payload.get("code")
    if not isinstance(code, str) or code not in _MESSAGES:
        code = "not_ready" if payload.get("status") in {"open", "ingesting"} else "report_failed"
    extra: dict[str, Any] = {"batch_id": batch_id}
    if payload.get("status") in {"open", "ingesting", "ingested"}:
        extra["status"] = payload["status"]
    return _error(code, **extra)


def _invalid(batch_id: str, violations: list[str]) -> dict[str, Any]:
    safe = [_safe_violation(item) for item in violations[:8] if _safe_violation(item)]
    return _error("report_invalid", batch_id=batch_id, violation_count=len(violations), violations=safe)


_VIOLATION_CREDENTIAL = re.compile(
    r"(?i)(?<![\w.-])(?:"
    r"bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|sk-[A-Za-z0-9-]{16,}"
    r"|(?:api[_-]?key|secret|token|password|passwd|authorization)(?![\w.-])\s*[:=]\s*[^\s,，。;]+"
    r")"
)
_VIOLATION_URL = re.compile(r"(?i)\b(?:https?|file)://[^\s,，。;]+")
_VIOLATION_DRIVE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\][^\s,，。;]*")
_VIOLATION_UNC = re.compile(r"\\\\[^\s,，。;]*")
_VIOLATION_TILDE = re.compile(r"~[/\\][^\s,，。;]*")
_VIOLATION_ABSOLUTE = re.compile(r"(?<![\w.-])/(?:[^\s,，。;\\])+")
_VIOLATION_SLASH_RUN = re.compile(r"[^\s,，。;]*[/\\][^\s,，。;]*")


def _clip_violation(text: str) -> str:
    if len(text) <= 180:
        return text
    clipped = text[:180]
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.strip()


def _violation_residue_unsafe(text: str) -> bool:
    return (
        "~/" in text
        or "~\\" in text
        or "/" in text
        or "\\" in text
        or bool(_VIOLATION_CREDENTIAL.search(text))
    )


def _safe_violation(text: str) -> str:
    """Drop filesystem paths, slash runs, and credential material from validator messages."""
    cleaned = _VIOLATION_CREDENTIAL.sub(" ", text)
    cleaned = _VIOLATION_URL.sub(" ", cleaned)
    cleaned = _VIOLATION_DRIVE.sub(" ", cleaned)
    cleaned = _VIOLATION_UNC.sub(" ", cleaned)
    cleaned = _VIOLATION_TILDE.sub(" ", cleaned)
    cleaned = _VIOLATION_ABSOLUTE.sub(" ", cleaned)
    cleaned = _VIOLATION_SLASH_RUN.sub(" ", cleaned)
    cleaned = _clip_violation(re.sub(r"\s+", " ", cleaned).strip())
    if len(cleaned) > 180:
        cleaned = _clip_violation(cleaned)
    if not cleaned or _violation_residue_unsafe(cleaned):
        return ""
    return cleaned[:180]


def _error(code: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "code": code,
        "error": _MESSAGES.get(code, "The report operation did not finish."),
    }
    for key, value in extra.items():
        if key in {"text", "content", "body", "path", "state_root", "markdown", "card"}:
            continue
        payload[key] = value
    if code == "report_invalid" and isinstance(extra.get("reason"), str):
        payload["violations"] = [_safe_violation(extra["reason"])]
        payload["violation_count"] = 1
    return payload


def _canonical_uuid(value: object) -> str | None:
    if not isinstance(value, str) or len(value.strip()) != 36:
        return None
    text = value.strip()
    try:
        parsed = uuid.UUID(text)
    except (TypeError, ValueError, AttributeError):
        return None
    canonical = str(parsed)
    if canonical != text.lower():
        return None
    return canonical


def _iso_date(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    if parsed.strftime("%Y-%m-%d") != value:
        return None
    return value


def _parse_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 64 or "/" in value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return None
    return parsed


def _require_root(state_root: Path) -> Path | dict[str, Any]:
    if not isinstance(state_root, Path) or not state_root.is_absolute():
        return _error("config_invalid")
    if any(part in {".openclaw", ".feishu-daily-ai-finance"} for part in state_root.parts):
        return _error("config_invalid")
    try:
        if state_root.is_symlink() or not state_root.is_dir():
            return _error("config_invalid")
    except OSError:
        return _error("config_invalid")
    return state_root


def _thread_lock(name: str) -> threading.Lock:
    with _THREAD_GUARD:
        lock = _THREAD_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[name] = lock
        return lock


@contextlib.contextmanager
def _flock(path: Path, thread_lock: threading.Lock) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with thread_lock:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _report_lock(root: Path, batch_id: str) -> Iterator[None]:
    with _flock(root / "locks" / f"reports-{batch_id}.lock", _thread_lock(f"report:{batch_id}")):
        yield


@contextlib.contextmanager
def _seen_lock(root: Path) -> Iterator[None]:
    with _flock(root / "locks" / "ai-finance-seen.lock", _thread_lock("seen")):
        yield


def _ensure_real_dir(path: Path) -> bool:
    if path.exists():
        return _real_dir(path) is True
    path.mkdir(parents=True)
    return _real_dir(path) is True


def _real_dir(path: Path) -> bool | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    return True


def _is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _read_json(path: Path, max_bytes: int) -> dict[str, Any] | None:
    raw = _read_file(path, max_bytes=max_bytes)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _read_file(path: Path, *, max_bytes: int) -> bytes | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > max_bytes:
                return None
            chunks.append(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.write(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(temporary, path)
        temporary = ""
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary:
            with contextlib.suppress(OSError):
                os.unlink(temporary)


def _canonical(document: object) -> bytes:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"


def _pretty(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


def _encode(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")
