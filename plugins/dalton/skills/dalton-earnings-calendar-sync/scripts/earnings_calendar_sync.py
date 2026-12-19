"""Per-user earnings calendar weekly sync helper (purely local ledger & plan CLI).

Reads the per-run isolated watchlist file passed via ``--coverage-file <path>``
inside ``--workspace-dir``. Maintains per-automation isolated state under
``state/earnings-calendar-sync/<automation_id>/``. Produces binding-stamped sync
plans consumed by backend ``dalton_calendar(action="earnings_sync", plan=...)``
without performing network I/O or duplicating backend event formatting.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from pathlib import Path
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

_CONVENTIONS_SCRIPTS = str(
    Path(__file__).resolve().parents[2] / "dalton-conventions" / "scripts"
)
if _CONVENTIONS_SCRIPTS not in sys.path:
    sys.path.insert(0, _CONVENTIONS_SCRIPTS)
import card_io  # noqa: E402
from ticker_market import detect_market  # noqa: E402

ET = ZoneInfo("America/New_York")
STATE_BASE = "state/earnings-calendar-sync"
PROVIDERS = ("google", "feishu")
GROUPS = ("A", "B", "C", "D")
STATUSES = ("announced", "already_reported", "not_announced", "scan_failed")
TIMINGS = ("BMO", "AMC", "unknown")
CONF_RANK = {"high": 2, "medium": 1}
STATUS_RANK = {"announced": 2, "already_reported": 1, "not_announced": 0}
RECORD_KEYS = (
    "ticker",
    "name",
    "status",
    "earnings_date",
    "timing",
    "quarter_label",
    "confidence",
    "source_url",
    "evidence",
    "notes",
    "group",
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_AUTO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_QUARTER_RE = re.compile(r"^(FQ|Q)([1-4])\s+(FY)?(20\d{2})$", re.IGNORECASE)
_YEAR_RE = re.compile(r"(20\d{2})")
_INTERIM_RE = re.compile(r"中期|中报|半年报")
_ANNUAL_RE = re.compile(r"全年业绩|年报|全年")


def workspace_file(workspace: Path, relative: str) -> Path:
    return card_io.workspace_file(workspace, relative, reject_parent_symlinks=True)


def write_bytes_exclusive(path: Path, payload: bytes) -> None:
    card_io.write_bytes_exclusive(path, payload)


def require_automation_id(value: str | None) -> str:
    cleaned = str(value or "").strip().lower()
    if not cleaned or _AUTO_ID_RE.fullmatch(cleaned) is None:
        raise ValueError("invalid --automation-id")
    return cleaned


def now_et() -> datetime:
    """Clock for scan date. Tests replace this function."""
    return datetime.now(ET)


def today_et() -> date:
    return now_et().date()


def report_run_id(day: date) -> str:
    return f"earnings-calendar-sync-{day.isoformat()}"


def skipped_report_run_id(day: date) -> str:
    return f"earnings-calendar-sync-{day.isoformat()}-skipped"


def _fail(error: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error": error}
    payload.update(extra)
    return payload


def _dump(data: Any) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _write_json(workspace: Path, relative: str, data: Any) -> None:
    write_bytes_exclusive(workspace_file(workspace, relative), _dump(data))


def _read_json_file(path: Path) -> Any:
    if path.is_symlink():
        raise ValueError("refusing symlink")
    return json.loads(path.read_text(encoding="utf-8"))


def _state_root(automation_id: str) -> str:
    return f"{STATE_BASE}/{automation_id}"


def _watchlist_rel(automation_id: str) -> str:
    return f"{_state_root(automation_id)}/watchlist.json"


def _scan_rel(automation_id: str, day: str, name: str) -> str:
    if _DATE_RE.fullmatch(day) is None:
        raise ValueError("bad scan date")
    return f"{_state_root(automation_id)}/scans/{day}/{name}"


def parse_iso_date(value: Any) -> date | None:
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_yaml_or_json(text: str) -> Any:
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except Exception:
        return json.loads(text)


def _resolve_coverage_file(
    workspace: Path | None = None,
    coverage_file: str | Path | None = None,
) -> Path:
    if coverage_file is not None and str(coverage_file).strip():
        raw = Path(str(coverage_file).strip())
        if workspace is not None and not raw.is_absolute():
            path = workspace_file(workspace, str(raw))
        else:
            path = raw
    else:
        raise ValueError("missing_coverage_file")
    if path.is_symlink():
        raise ValueError("refusing symlink")
    return path


def _derive_group(entry: dict[str, Any], ticker: str, tier: str) -> str:
    earnings = entry.get("earnings") if isinstance(entry.get("earnings"), dict) else {}
    raw_group = str(earnings.get("group") or entry.get("group") or "").strip().upper()
    if raw_group in GROUPS:
        return raw_group
    if tier == "core":
        return "A"
    market = str(entry.get("market") or "").strip().upper() or detect_market(ticker)
    if market in ("HK", "CN"):
        return "D"
    section = str(entry.get("sheet_section") or "").strip()
    if section == "US Financial":
        return "C"
    return "B"


def _derive_note(entry: dict[str, Any]) -> str:
    earnings = entry.get("earnings") if isinstance(entry.get("earnings"), dict) else {}
    fye = str(earnings.get("fiscal_year_end") or "").strip()
    if fye:
        return f"FY ends {fye}"
    return str(earnings.get("note") or "").strip()


def _company_to_universe_row(entry: dict[str, Any]) -> dict[str, Any] | None:
    aliases = entry.get("aliases") if isinstance(entry.get("aliases"), dict) else {}
    ticker = str(aliases.get("earnings_tracker") or entry.get("ticker") or "").strip()
    if not ticker:
        return None
    name = str(entry.get("name") or ticker).strip() or ticker
    tier = str(entry.get("tier") or "").strip().lower()
    group = _derive_group(entry, ticker, tier)
    note = _derive_note(entry)
    row: dict[str, Any] = {
        "ticker": ticker,
        "name": name,
        "group": group,
        "note": note,
    }
    if tier in ("core", "watch", "radar"):
        row["tier"] = tier
    return row


def load_universe(
    workspace: Path | None = None,
    coverage_file: str | Path | None = None,
) -> list[dict[str, Any]]:
    path = _resolve_coverage_file(workspace, coverage_file)
    if not path.is_file():
        raise ValueError("missing_coverage_file")
    data = _parse_yaml_or_json(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        owner_status = str(data.get("watchlist_owner_status") or "").strip()
        if owner_status in ("owner_unbound", "owner_inactive", "write_failed"):
            raise ValueError(f"watchlist_{owner_status}")
        companies = data.get("companies")
        if not isinstance(companies, list):
            raise ValueError("universe")
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in companies:
            if not isinstance(item, dict):
                continue
            parsed = _company_to_universe_row(item)
            if parsed is None or parsed["ticker"] in seen:
                continue
            seen.add(parsed["ticker"])
            rows.append(parsed)
        return rows
    if isinstance(data, list) and all(isinstance(row, dict) for row in data):
        return data
    raise ValueError("universe")


def universe_index(
    workspace: Path | None = None,
    coverage_file: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    return {str(row["ticker"]): row for row in load_universe(workspace, coverage_file)}


def _universe_ok(rows: list[dict[str, Any]]) -> bool:
    if not rows:
        return False
    seen: set[str] = set()
    for row in rows:
        ticker = row.get("ticker")
        group = row.get("group")
        if not isinstance(ticker, str) or not ticker.strip() or ticker in seen or group not in GROUPS:
            return False
        seen.add(ticker)
    return True


def _watchlist_exists(workspace: Path, automation_id: str) -> bool:
    try:
        path = workspace_file(workspace, _watchlist_rel(automation_id))
    except ValueError:
        return False
    return path.is_file() and not path.is_symlink()


def _empty_watchlist(
    *,
    automation_id: str,
    provider: str,
    calendar_id: str,
    provider_account_id: str | None = None,
    day_str: str,
) -> dict[str, Any]:
    binding: dict[str, Any] = {
        "automation_id": automation_id,
        "provider": provider,
        "calendar_id": calendar_id,
    }
    acct = str(provider_account_id or "").strip()
    if acct:
        binding["provider_account_id"] = acct
    return {
        "binding": binding,
        "updated": day_str,
        "confirmed": [],
        "pending": [],
        "reported": [],
        "pending_delete_event_ids": [],
    }


def _load_watchlist(workspace: Path, automation_id: str) -> dict[str, Any] | None:
    path = workspace_file(workspace, _watchlist_rel(automation_id))
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError("refusing symlink")
    data = _read_json_file(path)
    if not isinstance(data, dict):
        raise ValueError("watchlist_unreadable")
    for key in ("confirmed", "pending", "reported"):
        if key not in data:
            data[key] = []
        if not isinstance(data[key], list):
            raise ValueError("watchlist_unreadable")
    if "pending_delete_event_ids" not in data:
        data["pending_delete_event_ids"] = []
    elif not isinstance(data["pending_delete_event_ids"], list):
        raise ValueError("watchlist_unreadable")
    return data


def _save_watchlist(workspace: Path, automation_id: str, watchlist: dict[str, Any]) -> None:
    _write_json(workspace, _watchlist_rel(automation_id), watchlist)


def _ticker_map(rows: list[Any]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for item in rows:
        if isinstance(item, dict) and isinstance(item.get("ticker"), str):
            found[item["ticker"]] = item
    return found


def _drop_ticker(rows: list[Any], ticker: str) -> list[Any]:
    return [
        item
        for item in rows
        if not (isinstance(item, dict) and item.get("ticker") == ticker)
    ]


def _current_event_ids(watchlist: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for key in ("confirmed", "pending"):
        rows = watchlist.get(key)
        if not isinstance(rows, list):
            continue
        for item in rows:
            if not isinstance(item, dict):
                continue
            event_id = item.get("calendar_event_id")
            if isinstance(event_id, str) and event_id.strip():
                found.add(event_id.strip())
    return found


def advance_period(label: str, earnings_date: str) -> str | None:
    """Advance quarter/interim/annual period labels to the next reporting period."""
    token = label.split("/", 1)[0].strip()
    matched = _QUARTER_RE.fullmatch(token)
    if matched:
        prefix = matched.group(1).upper()
        quarter = int(matched.group(2))
        fiscal = "FY" if matched.group(3) else ""
        year = int(matched.group(4))
        if quarter == 4:
            return f"{prefix}1 {fiscal}{year + 1}"
        return f"{prefix}{quarter + 1} {fiscal}{year}"
    year_match = _YEAR_RE.search(token)
    if year_match:
        year: int | None = int(year_match.group(1))
    elif len(earnings_date) >= 4 and earnings_date[:4].isdigit():
        year = int(earnings_date[:4])
    else:
        year = None
    if year is None:
        return None
    if _INTERIM_RE.search(token):
        return f"{year} 全年业绩"
    if _ANNUAL_RE.search(token):
        return f"{year + 1} 中期"
    return None


def _next_note(label: str, earnings_date: str) -> str:
    advanced = advance_period(label, earnings_date)
    shown = advanced if advanced is not None else label.strip()
    return f"下一期 {shown}".strip()


def _blank(value: Any) -> Any:
    if value == "":
        return None
    return value


def _normalize_record(
    raw: dict[str, Any],
    day: date,
    *,
    index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    missing = [key for key in RECORD_KEYS if key not in raw]
    if missing:
        return _fail("missing_fields", fields=missing)
    unknown = sorted(key for key in raw if key not in RECORD_KEYS)
    if unknown:
        return _fail("unknown_fields", fields=unknown)
    row = {key: _blank(raw[key]) for key in RECORD_KEYS}
    ticker = row["ticker"]
    name = row["name"]
    status = row["status"]
    group = row["group"]
    if not isinstance(ticker, str) or not ticker:
        return _fail("invalid_field", field="ticker")
    if not isinstance(name, str) or not name.strip():
        return _fail("invalid_field", field="name")
    if not isinstance(status, str) or status not in STATUSES:
        return _fail("invalid_status")
    if not isinstance(group, str) or group not in GROUPS:
        return _fail("group_mismatch")
    known = index.get(ticker)
    if known is None:
        return _fail("unknown_ticker")
    if known.get("group") != group:
        return _fail("group_mismatch")
    for key in ("quarter_label", "source_url", "evidence", "notes"):
        if row[key] is not None and not isinstance(row[key], str):
            return _fail("invalid_field", field=key)
    timing = row["timing"]
    if timing is not None and (not isinstance(timing, str) or timing not in TIMINGS):
        return _fail("invalid_field", field="timing")
    confidence = row["confidence"]
    if confidence is not None and (not isinstance(confidence, str) or confidence not in CONF_RANK):
        return _fail("invalid_field", field="confidence")
    earnings_date = row["earnings_date"]
    if earnings_date is not None and parse_iso_date(earnings_date) is None:
        return _fail("invalid_field", field="earnings_date")
    if status == "announced":
        parsed_day = parse_iso_date(earnings_date)
        if (
            parsed_day is None
            or parsed_day < day
            or timing not in TIMINGS
            or confidence not in CONF_RANK
        ):
            return _fail("invalid_announced")
    row["name"] = name.strip()
    return {"ok": True, "row": row}


def _append_jsonl(workspace: Path, relative: str, row: dict[str, Any]) -> None:
    path = workspace_file(workspace, relative)
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    card_io.append_bytes_nofollow(path, line)


def _load_scans(
    workspace: Path,
    automation_id: str,
    day: str,
    *,
    coverage_file: str | Path | None = None,
    index: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[Any]]:
    scan_dir = workspace_file(workspace, _scan_rel(automation_id, day, "placeholder")).parent
    if not scan_dir.is_dir():
        return {}, []
    uni_idx = index if index is not None else universe_index(workspace, coverage_file)
    recs: dict[str, dict[str, Any]] = {}
    bad: list[Any] = []
    paths = sorted(
        path
        for path in scan_dir.glob("*.jsonl")
        if path.is_file() and not path.is_symlink()
    )
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines()):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                bad.append(f"{path.name}:{line_no + 1} {exc}")
                continue
            if not isinstance(row, dict):
                bad.append(f"{path.name}:{line_no + 1} not an object")
                continue
            checked = _normalize_record(row, date.fromisoformat(day), index=uni_idx)
            if checked.get("ok") is not True:
                ticker = row.get("ticker") if isinstance(row.get("ticker"), str) else None
                bad.append(
                    {
                        "file": path.name,
                        "line": line_no + 1,
                        "ticker": ticker,
                        "error": checked.get("error"),
                    }
                )
                continue
            row = checked["row"]
            ticker = row["ticker"]
            prev = recs.get(ticker)
            rank = STATUS_RANK.get(str(row.get("status")), 0)
            prev_rank = -1 if prev is None else STATUS_RANK.get(str(prev.get("status")), 0)
            if prev is None or rank >= prev_rank:
                recs[ticker] = row
    return recs, bad


def _apply_scan_errors(bad: list[Any], recs: dict[str, dict[str, Any]]) -> list[Any]:
    finished = {ticker for ticker, row in recs.items() if row.get("status") != "scan_failed"}
    chosen: list[Any] = []
    for item in bad:
        if not isinstance(item, dict):
            chosen.append(item)
            continue
        ticker = item.get("ticker")
        if isinstance(ticker, str) and ticker in finished:
            continue
        chosen.append(item)
    return chosen


def _scan_failure(row: dict[str, Any]) -> dict[str, str]:
    detail = row.get("notes") or row.get("evidence") or row.get("source_url") or "scan_failed"
    if not isinstance(detail, str) or not detail.strip():
        detail = "scan_failed"
    name = row.get("name") if isinstance(row.get("name"), str) else ""
    ticker = row.get("ticker") if isinstance(row.get("ticker"), str) else ""
    return {"ticker": ticker, "name": name, "error": detail.strip()}


def _normalize_provider(value: str | None) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned not in PROVIDERS:
        raise ValueError("provider must be 'google' or 'feishu'")
    return cleaned


def _normalize_calendar_id(value: str | None) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError("missing --calendar-id")
    return cleaned


def _plan_timing(raw_timing: str | None) -> str:
    cleaned = str(raw_timing or "unknown").strip().upper()
    if cleaned in ("BMO", "AMC"):
        return cleaned
    return "TBD"


def _ledger_timing(raw_timing: str | None) -> str:
    cleaned = str(raw_timing or "").strip().upper()
    if cleaned in ("BMO", "AMC"):
        return cleaned
    return "unknown"


def _queue(
    workspace: Path,
    automation_id: str,
    day: date,
    recorded: set[str],
    *,
    universe_rows: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Order remaining companies A->D: pending, then future confirmed, then remaining."""
    watchlist = _load_watchlist(workspace, automation_id)
    pending_ids: set[str] = set()
    confirmed_by: dict[str, dict[str, Any]] = {}
    if watchlist is not None:
        pending_ids = set(_ticker_map(watchlist["pending"]))
        confirmed_by = _ticker_map(watchlist["confirmed"])
    buckets: dict[str, dict[str, list[dict[str, str]]]] = {
        group: {"pending": [], "confirmed": [], "rest": []} for group in GROUPS
    }
    for row in universe_rows:
        ticker = str(row["ticker"])
        if ticker in recorded:
            continue
        group = str(row.get("group") or "")
        if group not in buckets:
            continue
        item = {"ticker": ticker, "name": str(row.get("name") or ticker), "group": group}
        if ticker in pending_ids:
            buckets[group]["pending"].append(item)
            continue
        confirmed = confirmed_by.get(ticker)
        parsed = parse_iso_date(confirmed.get("date")) if isinstance(confirmed, dict) else None
        if parsed is not None and parsed >= day:
            buckets[group]["confirmed"].append(item)
            continue
        buckets[group]["rest"].append(item)
    ordered: list[dict[str, str]] = []
    for group in GROUPS:
        ordered.extend(buckets[group]["pending"])
        ordered.extend(buckets[group]["confirmed"])
        ordered.extend(buckets[group]["rest"])
    return ordered


def cmd_self_test(args: argparse.Namespace) -> dict[str, Any]:
    workspace = card_io.require_workspace(args.workspace_dir)
    automation_id = require_automation_id(args.automation_id)
    day = today_et()
    coverage_file = getattr(args, "coverage_file", None)
    explicit_owner_status = str(getattr(args, "owner_status", None) or "").strip() or None
    owner_status: str | None = explicit_owner_status
    if owner_status is not None:
        universe_ok = False
        universe_count = 0
    else:
        try:
            rows = load_universe(workspace, coverage_file)
            universe_ok = _universe_ok(rows)
            universe_count = len(rows)
        except (OSError, ValueError) as exc:
            universe_ok = False
            universe_count = 0
            if str(exc) in (
                "watchlist_owner_unbound",
                "watchlist_owner_inactive",
                "watchlist_write_failed",
            ):
                owner_status = str(exc)
    skipped_personal_watchlist = owner_status is not None
    out: dict[str, Any] = {
        "ok": universe_ok or skipped_personal_watchlist,
        "automation_id": automation_id,
        "state_dir": _state_root(automation_id),
        "universe_ok": universe_ok,
        "universe_count": universe_count,
        "watchlist_exists": _watchlist_exists(workspace, automation_id),
        "report_run_id": (
            skipped_report_run_id(day) if skipped_personal_watchlist else report_run_id(day)
        ),
        "date": day.isoformat(),
    }
    if owner_status is not None:
        out["owner_status"] = owner_status
        out["skipped_personal_watchlist"] = True
    return out


def cmd_roll(args: argparse.Namespace) -> dict[str, Any]:
    workspace = card_io.require_workspace(args.workspace_dir)
    automation_id = require_automation_id(args.automation_id)
    provider = _normalize_provider(getattr(args, "provider", None))
    calendar_id = _normalize_calendar_id(getattr(args, "calendar_id", None))
    provider_account_id = str(getattr(args, "provider_account_id", None) or "").strip() or None
    day = today_et()
    day_str = day.isoformat()

    watchlist = _load_watchlist(workspace, automation_id)
    initialized = False
    rebound = False
    previous_binding: dict[str, Any] | None = None

    if watchlist is None:
        watchlist = _empty_watchlist(
            automation_id=automation_id,
            provider=provider,
            calendar_id=calendar_id,
            provider_account_id=provider_account_id,
            day_str=day_str,
        )
        _save_watchlist(workspace, automation_id, watchlist)
        initialized = True
    else:
        existing_binding = watchlist.get("binding") if isinstance(watchlist.get("binding"), dict) else {}
        prev_prov = str(existing_binding.get("provider") or "").strip().lower()
        prev_cal = str(existing_binding.get("calendar_id") or "").strip()
        if (prev_prov or prev_cal) and (prev_prov != provider or prev_cal != calendar_id):
            previous_binding = dict(existing_binding)
            watchlist = _empty_watchlist(
                automation_id=automation_id,
                provider=provider,
                calendar_id=calendar_id,
                provider_account_id=provider_account_id,
                day_str=day_str,
            )
            _save_watchlist(workspace, automation_id, watchlist)
            rebound = True
        else:
            new_binding: dict[str, Any] = {
                "automation_id": automation_id,
                "provider": provider,
                "calendar_id": calendar_id,
            }
            eff_acct = provider_account_id or str(
                existing_binding.get("provider_account_id") or ""
            ).strip()
            if eff_acct:
                new_binding["provider_account_id"] = eff_acct
            if existing_binding != new_binding:
                watchlist["binding"] = new_binding
                _save_watchlist(workspace, automation_id, watchlist)

    pending = [item for item in watchlist["pending"]]
    pending_by = _ticker_map(pending)
    reported = list(watchlist["reported"])
    kept: list[Any] = []
    moved: list[dict[str, Any]] = []
    for entry in watchlist["confirmed"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("ticker"), str):
            kept.append(entry)
            continue
        parsed = parse_iso_date(entry.get("date"))
        if parsed is None or parsed >= day:
            kept.append(entry)
            continue
        reported.append(dict(entry))
        label = entry.get("quarter") if isinstance(entry.get("quarter"), str) else ""
        earnings_date = entry.get("date") if isinstance(entry.get("date"), str) else ""
        note = _next_note(label, earnings_date)
        ticker = entry["ticker"]
        name = (
            entry.get("name")
            if isinstance(entry.get("name"), str) and entry.get("name")
            else ticker
        )
        existing = pending_by.get(ticker)
        if existing is None:
            created = {"ticker": ticker, "name": name, "note": note}
            pending.append(created)
            pending_by[ticker] = created
        else:
            existing["note"] = note
            if not existing.get("name"):
                existing["name"] = name
        moved.append({"ticker": ticker, "name": name, "date": entry.get("date"), "note": note})

    if moved:
        watchlist["confirmed"] = kept
        watchlist["pending"] = pending
        watchlist["reported"] = reported
        watchlist["updated"] = day_str
        _save_watchlist(workspace, automation_id, watchlist)

    roll_doc: dict[str, Any] = {
        "date": day_str,
        "automation_id": automation_id,
        "binding": watchlist["binding"],
        "initialized": initialized,
        "rebound": rebound,
        "moved": moved,
    }
    if previous_binding is not None:
        roll_doc["previous_binding"] = previous_binding
    _write_json(workspace, _scan_rel(automation_id, day_str, "roll.json"), roll_doc)
    return {
        "ok": True,
        **roll_doc,
        "moved_count": len(moved),
    }


def cmd_list(args: argparse.Namespace) -> dict[str, Any]:
    workspace = card_io.require_workspace(args.workspace_dir)
    automation_id = require_automation_id(args.automation_id)
    coverage_file = getattr(args, "coverage_file", None)
    rows = load_universe(workspace, coverage_file)
    day = today_et()
    recs, _bad = _load_scans(
        workspace,
        automation_id,
        day.isoformat(),
        index={str(r["ticker"]): r for r in rows},
    )
    finished = {t for t, r in recs.items() if r.get("status") != "scan_failed"}
    counts = {group: 0 for group in GROUPS}
    for row in rows:
        group = str(row.get("group"))
        if group in counts:
            counts[group] += 1
    queue = _queue(workspace, automation_id, day, finished, universe_rows=rows)
    return {
        "ok": _universe_ok(rows),
        "automation_id": automation_id,
        "count": len(rows),
        "groups": counts,
        "companies": rows,
        "remaining": queue,
        "next": queue[0] if queue else None,
    }


def cmd_record(args: argparse.Namespace) -> dict[str, Any]:
    workspace = card_io.require_workspace(args.workspace_dir)
    automation_id = require_automation_id(args.automation_id)
    source = workspace_file(workspace, args.input)
    if source.is_symlink():
        raise ValueError("refusing symlink")
    raw = _read_json_file(source)
    if not isinstance(raw, dict):
        return _fail("invalid_record")
    day_value = today_et()
    idx = universe_index(workspace, getattr(args, "coverage_file", None))
    checked = _normalize_record(raw, day_value, index=idx)
    if checked.get("ok") is not True:
        return checked
    row = checked["row"]
    day = day_value.isoformat()
    recs, _bad = _load_scans(workspace, automation_id, day, index=idx)
    existing = recs.get(row["ticker"])
    if existing is not None and existing.get("status") != "scan_failed":
        return {
            "ok": True,
            "status": "already_recorded",
            "ticker": row["ticker"],
            "date": day,
        }
    relative = _scan_rel(automation_id, day, f"{row['group']}.jsonl")
    _append_jsonl(workspace, relative, row)
    return {
        "ok": True,
        "status": "recorded",
        "ticker": row["ticker"],
        "date": day,
        "group": row["group"],
    }


def cmd_plan(args: argparse.Namespace) -> dict[str, Any]:
    workspace = card_io.require_workspace(args.workspace_dir)
    automation_id = require_automation_id(args.automation_id)
    provider = _normalize_provider(getattr(args, "provider", None))
    calendar_id = _normalize_calendar_id(getattr(args, "calendar_id", None))
    coverage_file = getattr(args, "coverage_file", None)
    scan_date = today_et().isoformat()

    watchlist = _load_watchlist(workspace, automation_id)
    if watchlist is None:
        return _fail("watchlist_missing")
    wl_binding = watchlist.get("binding") if isinstance(watchlist.get("binding"), dict) else {}
    if wl_binding:
        wl_prov = str(wl_binding.get("provider") or "").strip().lower()
        wl_cal = str(wl_binding.get("calendar_id") or "").strip()
        if (wl_prov and wl_prov != provider) or (wl_cal and wl_cal != calendar_id):
            return _fail(
                "binding_mismatch_with_ledger",
                ledger_binding=wl_binding,
                requested_binding={
                    "automation_id": automation_id,
                    "provider": provider,
                    "calendar_id": calendar_id,
                },
            )

    universe_rows = load_universe(workspace, coverage_file)
    universe_valid = _universe_ok(universe_rows)
    input_universe = {str(row["ticker"]): row for row in universe_rows}
    recs, bad = _load_scans(workspace, automation_id, scan_date, index=input_universe)
    errors = _apply_scan_errors(bad, recs)
    pending = _ticker_map(watchlist["pending"])
    confirmed = _ticker_map(watchlist["confirmed"])
    allowed_tickers = set(input_universe)

    upserts: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for ticker in sorted(recs):
        row = recs[ticker]
        if ticker not in allowed_tickers:
            skipped.append({"ticker": ticker, "reason": "not in watchlist"})
            continue
        if row.get("status") == "scan_failed":
            errors.append(_scan_failure(row))
            continue
        if row.get("status") != "announced":
            continue
        earnings_date = row.get("earnings_date")
        timing = row.get("timing") or "unknown"
        confidence = row.get("confidence")
        if (
            not isinstance(earnings_date, str)
            or parse_iso_date(earnings_date) is None
            or earnings_date < scan_date
            or confidence not in CONF_RANK
            or timing not in TIMINGS
        ):
            skipped.append(
                {
                    "ticker": ticker,
                    "reason": (
                        f"invalid record date={earnings_date} timing={timing} conf={confidence}"
                    ),
                }
            )
            continue
        if ticker not in confirmed:
            display_name = (
                (pending[ticker].get("name") if ticker in pending else None)
                or (input_universe[ticker].get("name") if ticker in input_universe else None)
                or row.get("name")
                or ticker
            )
            upserts.append(
                {
                    "action": "add",
                    "ticker": ticker,
                    "name": display_name,
                    "quarter": row.get("quarter_label") or "",
                    "date": earnings_date,
                    "timing": _plan_timing(timing),
                    "confidence": confidence,
                    "source": row.get("source_url") or "",
                }
            )
            continue
        old = confirmed[ticker]
        old_timing = _ledger_timing(old.get("timing"))
        if old.get("date") == earnings_date and old_timing == timing:
            continue
        if old.get("date") == earnings_date and timing == "unknown":
            continue
        old_rank = CONF_RANK.get(old.get("confidence"), 0)
        if CONF_RANK[confidence] < old_rank:
            skipped.append(
                {
                    "ticker": ticker,
                    "reason": (
                        f"scan {earnings_date} {timing} ({confidence}) weaker than "
                        f"recorded {old.get('date')} ({old.get('confidence')})"
                    ),
                }
            )
            continue
        quarter = old.get("quarter") or row.get("quarter_label") or ""
        item: dict[str, Any] = {
            "action": "replace",
            "ticker": ticker,
            "name": old.get("name") or ticker,
            "quarter": quarter,
            "date": earnings_date,
            "timing": _plan_timing(timing),
            "confidence": confidence,
            "source": row.get("source_url") or "",
        }
        old_event_id = str(old.get("calendar_event_id") or "").strip()
        if old_event_id:
            item["old_event_id"] = old_event_id
        upserts.append(item)

    removed_confirmed: list[dict[str, Any]] = []
    removed_pending: list[dict[str, Any]] = []
    if universe_valid:
        for ticker, entry in confirmed.items():
            if ticker not in input_universe:
                eid = str(entry.get("calendar_event_id") or "").strip()
                removed_confirmed.append(
                    {
                        "ticker": ticker,
                        "name": str(entry.get("name") or ticker),
                        "calendar_event_id": eid,
                    }
                )
        for ticker, entry in pending.items():
            if ticker not in input_universe:
                removed_pending.append(
                    {
                        "ticker": ticker,
                        "name": str(entry.get("name") or ticker),
                    }
                )
        removed_confirmed.sort(key=lambda item: item["ticker"])
        removed_pending.sort(key=lambda item: item["ticker"])

    current_ids = _current_event_ids(watchlist)
    raw_pending_deletes = watchlist.get("pending_delete_event_ids") or []
    deletes = [
        str(eid).strip()
        for eid in raw_pending_deletes
        if isinstance(eid, str) and eid.strip() and eid.strip() not in current_ids
    ]
    for item in removed_confirmed:
        eid = item["calendar_event_id"]
        if eid and eid not in deletes:
            deletes.append(eid)

    plan_payload: dict[str, Any] = {
        "binding": {
            "automation_id": automation_id,
            "provider": provider,
            "calendar_id": calendar_id,
        },
        "scan_date": scan_date,
        "upserts": upserts,
        "deletes": deletes,
    }
    has_changes = bool(upserts or deletes)
    doc = {
        "ok": True,
        "scan_date": scan_date,
        "automation_id": automation_id,
        "has_changes": has_changes,
        "plan": plan_payload,
        "removed_confirmed": removed_confirmed,
        "removed_pending": removed_pending,
        "skipped": skipped,
        "errors": errors,
        "scanned_unique": len(recs),
    }
    _write_json(workspace, _scan_rel(automation_id, scan_date, "plan.json"), doc)
    return doc


def cmd_commit(args: argparse.Namespace) -> dict[str, Any]:
    workspace = card_io.require_workspace(args.workspace_dir)
    automation_id = require_automation_id(args.automation_id)
    scan_date = today_et().isoformat()

    watchlist = _load_watchlist(workspace, automation_id)
    if watchlist is None:
        return _fail("watchlist_missing")

    plan_path = workspace_file(workspace, _scan_rel(automation_id, scan_date, "plan.json"))
    if not plan_path.is_file():
        return _fail("plan_missing")
    plan_doc = _read_json_file(plan_path)
    if not isinstance(plan_doc, dict) or not isinstance(plan_doc.get("plan"), dict):
        return _fail("plan_unreadable")

    plan_body = plan_doc["plan"]
    planned_upserts = (
        plan_body.get("upserts") if isinstance(plan_body.get("upserts"), list) else []
    )
    planned_by_ticker = {
        str(item.get("ticker") or "").strip().upper(): item
        for item in planned_upserts
        if isinstance(item, dict) and str(item.get("ticker") or "").strip()
    }
    planned_removed_confirmed = (
        plan_doc.get("removed_confirmed")
        if isinstance(plan_doc.get("removed_confirmed"), list)
        else []
    )
    planned_removed_pending = (
        plan_doc.get("removed_pending")
        if isinstance(plan_doc.get("removed_pending"), list)
        else []
    )
    skipped = plan_doc.get("skipped") if isinstance(plan_doc.get("skipped"), list) else []
    errors: list[Any] = list(plan_doc.get("errors") or [])

    no_changes = bool(getattr(args, "no_changes", False))
    sync_result_rel = getattr(args, "sync_result", None)
    applied_entries: list[dict[str, Any]] = []
    deleted_ids: set[str] = set()
    kept_pending_deletes: list[str] = []
    removed_tickers: set[str] = set()
    removed_deleted_event_ids: set[str] = set()
    sync_ok = True
    watchlist_dirty = False
    sync_res: dict[str, Any] = {}

    if no_changes:
        if planned_upserts or (plan_body.get("deletes") or []):
            return _fail("plan_has_pending_changes")
    else:
        if not sync_result_rel:
            return _fail("missing_sync_result")
        sync_path = workspace_file(workspace, sync_result_rel)
        raw_sync_res = _read_json_file(sync_path)
        if not isinstance(raw_sync_res, dict):
            return _fail("invalid_sync_result")
        sync_res = raw_sync_res
        sync_ok = sync_res.get("ok") is True
        if sync_res.get("errors"):
            errors.extend(
                sync_res["errors"]
                if isinstance(sync_res["errors"], list)
                else [sync_res["errors"]]
            )
        elif not sync_ok:
            errors.append(
                {
                    "error": sync_res.get("error") or sync_res.get("status") or "sync_failed",
                    "message": sync_res.get("message") or "",
                }
            )
        raw_deleted = sync_res.get("deleted") if isinstance(sync_res.get("deleted"), list) else []
        deleted_ids = {str(eid).strip() for eid in raw_deleted if isinstance(eid, str) and eid.strip()}
        raw_pending_del = (
            sync_res.get("pending_deletes")
            if isinstance(sync_res.get("pending_deletes"), list)
            else []
        )
        kept_pending_deletes = [
            str(eid).strip() for eid in raw_pending_del if isinstance(eid, str) and eid.strip()
        ]
        raw_applied = sync_res.get("applied") if isinstance(sync_res.get("applied"), list) else []
        for item in raw_applied:
            if not isinstance(item, dict):
                continue
            ticker = str(item.get("ticker") or "").strip().upper()
            event_id = str(item.get("event_id") or "").strip()
            day_str = str(item.get("date") or "").strip()
            if not ticker or not event_id or parse_iso_date(day_str) is None:
                continue
            planned = planned_by_ticker.get(ticker, {})
            entry = {
                "ticker": ticker,
                "name": str(planned.get("name") or ticker),
                "date": day_str,
                "timing": _ledger_timing(item.get("timing") or planned.get("timing")),
                "quarter": str(planned.get("quarter") or ""),
                "calendar_event_id": event_id,
                "source": str(planned.get("source") or ""),
                "confidence": str(planned.get("confidence") or "high"),
                "marked_at": scan_date,
            }
            watchlist["pending"] = _drop_ticker(watchlist["pending"], ticker)
            watchlist["confirmed"] = _drop_ticker(watchlist["confirmed"], ticker)
            watchlist["confirmed"].append(entry)
            applied_entries.append(
                {
                    "action": str(item.get("action") or planned.get("action") or "add"),
                    "ticker": ticker,
                    "name": entry["name"],
                    "date": day_str,
                    "timing": entry["timing"],
                    "source": entry["source"],
                    "event_id": event_id,
                    "reused": bool(item.get("reused")),
                }
            )
        watchlist_dirty = True

    for item in planned_removed_confirmed:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker") or "").strip()
        if not ticker:
            continue
        eid = str(item.get("calendar_event_id") or "").strip()
        if eid:
            if eid not in deleted_ids:
                continue
            removed_deleted_event_ids.add(eid)
        before_len = len(watchlist["confirmed"])
        watchlist["confirmed"] = _drop_ticker(watchlist["confirmed"], ticker)
        if len(watchlist["confirmed"]) != before_len:
            removed_tickers.add(ticker)
            watchlist_dirty = True

    for item in planned_removed_pending:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker") or "").strip()
        if not ticker:
            continue
        before_len = len(watchlist["pending"])
        watchlist["pending"] = _drop_ticker(watchlist["pending"], ticker)
        if len(watchlist["pending"]) != before_len:
            removed_tickers.add(ticker)
            watchlist_dirty = True

    if not no_changes:
        watchlist["confirmed"].sort(
            key=lambda row: str(row.get("date") or "") if isinstance(row, dict) else ""
        )
        existing_pending = [
            str(eid).strip()
            for eid in (watchlist.get("pending_delete_event_ids") or [])
            if isinstance(eid, str) and eid.strip() and eid.strip() not in deleted_ids
        ]
        merged_pending = list(dict.fromkeys([*existing_pending, *kept_pending_deletes]))
        current_ids = _current_event_ids(watchlist)
        watchlist["pending_delete_event_ids"] = [
            eid for eid in merged_pending if eid not in current_ids
        ]
        if sync_res.get("provider_account_id") and isinstance(watchlist.get("binding"), dict):
            watchlist["binding"]["provider_account_id"] = str(sync_res["provider_account_id"])
    if watchlist_dirty:
        watchlist["updated"] = scan_date
        _save_watchlist(workspace, automation_id, watchlist)

    confirmed_ids = set(_ticker_map(watchlist["confirmed"]))
    pending_ids = set(_ticker_map(watchlist["pending"]))
    result = {
        "ok": sync_ok and not errors,
        "scan_date": scan_date,
        "automation_id": automation_id,
        "applied": applied_entries,
        "deleted": sorted(deleted_ids),
        "removed": sorted(removed_tickers),
        "removed_count": len(removed_tickers),
        "removed_deleted_count": len(removed_deleted_event_ids),
        "skipped": skipped,
        "errors": errors,
        "confirmed": len(confirmed_ids),
        "pending": len(pending_ids),
        "union": len(confirmed_ids | pending_ids),
    }
    _write_json(workspace, _scan_rel(automation_id, scan_date, "commit.json"), result)
    return result


def _timing_tag(timing: Any) -> str:
    if timing in ("BMO", "AMC"):
        return str(timing)
    return "时间未定"


def _section_names(rows: list[dict[str, Any]]) -> str:
    names = []
    for item in rows:
        name = item.get("name") or item.get("ticker") or ""
        if name:
            names.append(str(name))
    return "、".join(names)


def cmd_summary(args: argparse.Namespace) -> dict[str, Any]:
    workspace = card_io.require_workspace(args.workspace_dir)
    automation_id = require_automation_id(args.automation_id)
    coverage_file = getattr(args, "coverage_file", None)
    day = today_et()
    day_text = day.isoformat()
    base = {
        "ok": True,
        "automation_id": automation_id,
        "report_run_id": report_run_id(day),
        "date": day_text,
    }

    roll_path = workspace_file(workspace, _scan_rel(automation_id, day_text, "roll.json"))
    moved: list[dict[str, Any]] = []
    rebound = False
    previous_binding: dict[str, Any] | None = None
    if roll_path.is_file():
        roll_doc = _read_json_file(roll_path)
        if isinstance(roll_doc, dict):
            if isinstance(roll_doc.get("moved"), list):
                moved = [item for item in roll_doc["moved"] if isinstance(item, dict)]
            rebound = bool(roll_doc.get("rebound"))
            if isinstance(roll_doc.get("previous_binding"), dict):
                previous_binding = roll_doc["previous_binding"]

    explicit_owner_status = str(getattr(args, "owner_status", None) or "").strip() or None
    explicit_owner_reason = str(getattr(args, "owner_reason", None) or "").strip() or None
    owner_status: str | None = explicit_owner_status
    universe_rows: list[dict[str, Any]] = []
    if owner_status is None:
        try:
            universe_rows = load_universe(workspace, coverage_file)
        except ValueError as exc:
            if str(exc) in (
                "watchlist_owner_unbound",
                "watchlist_owner_inactive",
                "watchlist_write_failed",
                "missing_coverage_file",
            ):
                owner_status = str(exc)
            else:
                raise
    if owner_status is not None:
        reason_detail = explicit_owner_reason or owner_status
        skip_lines = [
            f"本轮未读取个人名单（原因：{reason_detail}），已跳过财报核查与日历写入。"
        ]
        if moved:
            skip_lines.append(f"滚动移回待披露：{_section_names(moved)}")
        return {
            **base,
            "report_run_id": skipped_report_run_id(day),
            "skipped_personal_watchlist": True,
            "owner_status": owner_status,
            "text": "\n".join(skip_lines),
        }

    expected_count = len(universe_rows)
    commit_path = workspace_file(workspace, _scan_rel(automation_id, day_text, "commit.json"))
    if not commit_path.is_file():
        return {**base, "text": "日历未写入：commit 尚未运行"}
    commit_doc = _read_json_file(commit_path)
    if not isinstance(commit_doc, dict):
        raise ValueError("commit_unreadable")

    recs, _bad = _load_scans(
        workspace,
        automation_id,
        day_text,
        index={str(r["ticker"]): r for r in universe_rows},
    )
    already = [row for row in recs.values() if row.get("status") == "already_reported"]
    not_announced = [row for row in recs.values() if row.get("status") == "not_announced"]
    failed = [row for row in recs.values() if row.get("status") == "scan_failed"]
    applied = commit_doc.get("applied") if isinstance(commit_doc.get("applied"), list) else []
    skipped = commit_doc.get("skipped") if isinstance(commit_doc.get("skipped"), list) else []
    errors = commit_doc.get("errors") if isinstance(commit_doc.get("errors"), list) else []
    union = commit_doc.get("union") if isinstance(commit_doc.get("union"), int) else 0
    confirmed = commit_doc.get("confirmed") if isinstance(commit_doc.get("confirmed"), int) else 0
    pending = commit_doc.get("pending") if isinstance(commit_doc.get("pending"), int) else 0
    removed_count = (
        commit_doc.get("removed_count")
        if isinstance(commit_doc.get("removed_count"), int)
        else 0
    )
    removed_deleted_count = (
        commit_doc.get("removed_deleted_count")
        if isinstance(commit_doc.get("removed_deleted_count"), int)
        else 0
    )

    quiet = (
        not applied
        and not skipped
        and not moved
        and not already
        and not errors
        and not failed
        and not rebound
        and removed_count == 0
    )
    if quiet:
        return {**base, "text": f"{confirmed} 家已确认 / {pending} 家待披露"}

    adds = sum(1 for item in applied if isinstance(item, dict) and item.get("action") == "add")
    replaces = sum(
        1 for item in applied if isinstance(item, dict) and item.get("action") == "replace"
    )
    lines = [
        f"已核查 {len(recs)}/{expected_count}",
        f"日历：新增 {adds} / 改期 {replaces} / 跳过 {len(skipped)}，账本已确认 {confirmed} + 待披露 {pending} = {union}",
    ]
    if removed_count > 0:
        lines.append(f"移出名单：{removed_count} 家（删除日程 {removed_deleted_count} 条）")
    if rebound:
        prev_desc = ""
        if previous_binding:
            prev_desc = f"（原目标 {previous_binding.get('provider', '')}）"
        lines.append(
            f"已切换至新目标日历并初始化新账本{prev_desc}，原日历中的历史日程已保留。"
        )
    for item in skipped:
        if isinstance(item, dict):
            lines.append(f"跳过：{item.get('ticker', '')} {item.get('reason', '')}".rstrip())
    if moved:
        lines.append(f"滚动移回待披露：{_section_names(moved)}")
    for item in applied:
        if isinstance(item, dict):
            source = item.get("source") or ""
            lines.append(
                f"新增或改期：{item.get('name')} {item.get('date')} {_timing_tag(item.get('timing'))} {source}".rstrip()
            )
    if already:
        lines.append(f"已发布：{_section_names(already)}")
    lines.append(f"待官宣：{len(not_announced)}")
    for row in failed:
        detail = row.get("notes") or row.get("evidence") or ""
        if not isinstance(detail, str):
            detail = ""
        who = row.get("name") or row.get("ticker") or ""
        lines.append(f"扫描失败：{who} {detail}".rstrip())
    if errors:
        lines.append("异常：")
        for err in errors:
            lines.append(err if isinstance(err, str) else json.dumps(err, ensure_ascii=False))
    return {**base, "text": "\n".join(lines)}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Personal earnings calendar weekly sync helper")
    parser.add_argument("--workspace-dir", default=None)
    parser.add_argument("--automation-id", default=None)
    parser.add_argument("--coverage-file", default=None)
    parser.add_argument("--json", action="store_true")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--workspace-dir", default=argparse.SUPPRESS)
    shared.add_argument("--automation-id", default=argparse.SUPPRESS)
    shared.add_argument("--coverage-file", default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    probe = sub.add_parser("self-test", parents=[shared])
    probe.add_argument("--owner-status", default=None)
    probe.set_defaults(func=cmd_self_test)

    roll = sub.add_parser("roll", parents=[shared])
    roll.add_argument("--provider", required=True, choices=PROVIDERS)
    roll.add_argument("--calendar-id", required=True)
    roll.add_argument("--provider-account-id", default=None)
    roll.set_defaults(func=cmd_roll)

    listed = sub.add_parser("list", parents=[shared])
    listed.set_defaults(func=cmd_list)

    record = sub.add_parser("record", parents=[shared])
    record.add_argument("--input", required=True)
    record.set_defaults(func=cmd_record)

    plan = sub.add_parser("plan", parents=[shared])
    plan.add_argument("--provider", required=True, choices=PROVIDERS)
    plan.add_argument("--calendar-id", required=True)
    plan.set_defaults(func=cmd_plan)

    commit = sub.add_parser("commit", parents=[shared])
    commit.add_argument("--sync-result", default=None)
    commit.add_argument("--no-changes", action="store_true", default=False)
    commit.set_defaults(func=cmd_commit)

    summary = sub.add_parser("summary", parents=[shared])
    summary.add_argument("--owner-status", default=None)
    summary.add_argument("--owner-reason", default=None)
    summary.set_defaults(func=cmd_summary)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit:
        return 2
    try:
        result = args.func(args)
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": card_io.public_error(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
