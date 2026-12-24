"""SQLite schema, path resolution, and transactional write rules for company signals."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import zlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCHEMA_VERSION = "1"
EASTERN_TZ = ZoneInfo("America/New_York")
DEFAULT_BUSY_TIMEOUT_MS = 5000
SUSPECT_ZERO_CONFIRM_DAYS = 7

_NON_IDENTITY_SOURCE_KEYS = frozenset({"timeout"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS companies (
    company_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    ticker TEXT,
    market TEXT,
    domain TEXT,
    source_id TEXT,
    source_type TEXT,
    source_config_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'no_source', 'inactive')),
    status_note TEXT,
    baseline_pending INTEGER NOT NULL DEFAULT 1,
    source_baseline_date TEXT,
    last_full_ok_date TEXT,
    last_ok_date TEXT,
    last_ok_total INTEGER,
    consecutive_zero_days INTEGER NOT NULL DEFAULT 0,
    last_zero_date TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS company_daily (
    company_key TEXT NOT NULL,
    poll_date TEXT NOT NULL,
    source_id TEXT,
    fetch_status TEXT NOT NULL CHECK (
        fetch_status IN ('ok', 'rate_limited', 'http_error', 'timeout', 'parse_error', 'suspect_zero')
    ),
    http_status INTEGER,
    error_detail TEXT,
    mode TEXT CHECK (mode IN ('full', 'search') OR mode IS NULL),
    is_complete INTEGER NOT NULL DEFAULT 0,
    total_postings INTEGER,
    total_basis TEXT,
    active_reqs INTEGER,
    opened_reqs INTEGER,
    closed_reqs INTEGER,
    baseline_reset INTEGER NOT NULL DEFAULT 0,
    category_counts_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (company_key, poll_date)
);

CREATE TABLE IF NOT EXISTS job_descriptions (
    body_sha256 TEXT PRIMARY KEY,
    raw_chars INTEGER NOT NULL,
    body_zlib BLOB NOT NULL,
    first_stored_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS postings (
    posting_id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_key TEXT NOT NULL,
    source_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    req_key TEXT NOT NULL,
    title TEXT NOT NULL,
    department TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    role_bucket TEXT NOT NULL DEFAULT 'other' CHECK (role_bucket IN ('eng', 'gtm', 'ops', 'other')),
    categories_json TEXT NOT NULL DEFAULT '[]',
    first_seen_date TEXT NOT NULL,
    last_seen_date TEXT NOT NULL,
    ended_reason TEXT CHECK (ended_reason IN ('closed', 'source_switched') OR ended_reason IS NULL),
    body_sha256 TEXT,
    body_updated_date TEXT,
    UNIQUE (company_key, source_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_postings_company_source_active
    ON postings (company_key, source_id, ended_reason);

CREATE INDEX IF NOT EXISTS idx_postings_company_req
    ON postings (company_key, req_key);

CREATE TABLE IF NOT EXISTS domain_pool (
    domain TEXT NOT NULL,
    pool TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    ticker TEXT,
    added_date TEXT NOT NULL,
    removed_date TEXT,
    PRIMARY KEY (domain, pool)
);

CREATE TABLE IF NOT EXISTS domain_scans (
    domain TEXT NOT NULL,
    scan_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'nxdomain', 'failed')),
    error_detail TEXT,
    is_baseline INTEGER NOT NULL DEFAULT 0,
    record_count INTEGER,
    PRIMARY KEY (domain, scan_date)
);

CREATE TABLE IF NOT EXISTS domain_txt (
    domain TEXT NOT NULL,
    value_sha256 TEXT NOT NULL,
    value TEXT NOT NULL,
    first_seen_date TEXT NOT NULL,
    last_seen_date TEXT NOT NULL,
    removed_date TEXT,
    is_baseline INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (domain, value_sha256)
);
"""


def resolve_data_root(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the shared Dalton data-tasks root directory."""
    env = os.environ if environ is None else environ
    for key in ("DALTON_DATA_TASKS_DATA_ROOT", "OPENCLAW_WORKSPACE"):
        raw = str(env.get(key) or "").strip()
        if raw:
            return Path(raw).expanduser().resolve()
    return (Path(__file__).resolve().parents[3] / "var" / "dalton" / "openclaw-data").resolve()


def resolve_signals_db_path(environ: Mapping[str, str] | None = None) -> Path:
    """Single canonical path for the company signals SQLite database."""
    return resolve_data_root(environ) / "company_signals" / "signals.sqlite3"


def resolve_seed_path(environ: Mapping[str, str] | None = None) -> Path:
    """Default seed YAML path matching scripts/dalton/seed_openclaw_data.sh layout."""
    return resolve_data_root(environ) / "scripts" / "company_signals_seed.yaml"


def today_et(now: datetime | None = None) -> str:
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(EASTERN_TZ).date().isoformat()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compute_source_id(source: Mapping[str, Any] | None) -> str | None:
    """Deterministic source identifier; changes whenever the source endpoint or filter changes."""
    if not source:
        return None
    stype = str(source.get("type") or "").strip().lower()
    if not stype:
        return None
    identity = {k: v for k, v in source.items() if k not in _NON_IDENTITY_SOURCE_KEYS}
    canonical = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]
    return f"{stype}:{digest}"


def compress_body(body_text: str) -> tuple[str, int, bytes] | tuple[None, 0, None]:
    """Hash and zlib-compress cleaned JD body text outside SQLite write transactions."""
    cleaned = (body_text or "").strip()
    if not cleaned:
        return None, 0, None
    raw = cleaned.encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), len(cleaned), zlib.compress(raw, level=6)


def decompress_body(body_zlib: bytes | bytearray | memoryview | None) -> str:
    """Decompress stored JD body text, returning empty string on missing or corrupt blobs."""
    if not body_zlib:
        return ""
    try:
        return zlib.decompress(bytes(body_zlib)).decode("utf-8", errors="replace")
    except zlib.error:
        return ""


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    conn.commit()


def open_signals_db(db_path: Path | str, *, read_only: bool = False) -> sqlite3.Connection:
    path = Path(db_path).expanduser()
    if read_only:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS}")
        return conn

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    init_schema(conn)
    return conn


def sync_seed_companies(
    conn: sqlite3.Connection,
    companies: Sequence[Mapping[str, Any]],
    *,
    now_iso: str | None = None,
) -> dict[str, int]:
    """Idempotently upsert seed companies; detect source switches without losing history."""
    ts = now_iso or utc_now_iso()
    inserted = 0
    switched = 0
    for entry in companies:
        company_key = str(entry["company_key"]).strip()
        name = str(entry["name"]).strip()
        aliases_json = json.dumps(list(entry.get("aliases") or []), ensure_ascii=False)
        ticker = entry.get("ticker")
        market = entry.get("market")
        domain = entry.get("domain")
        status = str(entry.get("status") or "active")
        status_note = entry.get("status_note")
        source = entry.get("source")
        if status == "inactive" or not source:
            source_type = (
                str(source.get("type")).strip().lower()
                if isinstance(source, Mapping) and source.get("type")
                else None
            )
            source_id = compute_source_id(source) if isinstance(source, Mapping) and source_type else None
            source_config_json = (
                json.dumps(dict(source), ensure_ascii=False, sort_keys=True)
                if isinstance(source, Mapping)
                else "{}"
            )
        else:
            source_type = str(source["type"]).strip().lower()
            source_id = compute_source_id(source)
            source_config_json = json.dumps(dict(source), ensure_ascii=False, sort_keys=True)

        with conn:
            existing = conn.execute(
                "SELECT source_id, source_type, source_config_json FROM companies WHERE company_key = ?",
                (company_key,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO companies (
                        company_key, name, aliases_json, ticker, market, domain,
                        source_id, source_type, source_config_json, status, status_note,
                        baseline_pending, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        company_key,
                        name,
                        aliases_json,
                        ticker,
                        market,
                        domain,
                        source_id,
                        source_type,
                        source_config_json,
                        status,
                        status_note,
                        ts,
                    ),
                )
                inserted += 1
                continue

            prev_source_id = existing["source_id"]
            is_switch = (
                status == "active"
                and source_id is not None
                and prev_source_id != source_id
            )
            if is_switch:
                conn.execute(
                    """
                    UPDATE postings
                       SET ended_reason = 'source_switched'
                     WHERE company_key = ?
                       AND source_id != ?
                       AND ended_reason IS NULL
                    """,
                    (company_key, source_id),
                )
                conn.execute(
                    """
                    UPDATE companies
                       SET name = ?, aliases_json = ?, ticker = ?, market = ?, domain = ?,
                           source_id = ?, source_type = ?, source_config_json = ?,
                           status = ?, status_note = ?,
                           baseline_pending = 1,
                           source_baseline_date = NULL,
                           last_full_ok_date = NULL,
                           last_ok_date = NULL,
                           last_ok_total = NULL,
                           consecutive_zero_days = 0,
                           last_zero_date = NULL,
                           updated_at = ?
                     WHERE company_key = ?
                    """,
                    (
                        name,
                        aliases_json,
                        ticker,
                        market,
                        domain,
                        source_id,
                        source_type,
                        source_config_json,
                        status,
                        status_note,
                        ts,
                        company_key,
                    ),
                )
                switched += 1
            else:
                if status != "active":
                    # Keep the last collected source so reactivating on a new one resets the baseline.
                    source_id = prev_source_id
                    source_type = existing["source_type"]
                    source_config_json = existing["source_config_json"]
                conn.execute(
                    """
                    UPDATE companies
                       SET name = ?, aliases_json = ?, ticker = ?, market = ?, domain = ?,
                           source_id = ?, source_type = ?, source_config_json = ?,
                           status = ?, status_note = ?,
                           updated_at = ?
                     WHERE company_key = ?
                    """,
                    (
                        name,
                        aliases_json,
                        ticker,
                        market,
                        domain,
                        source_id,
                        source_type,
                        source_config_json,
                        status,
                        status_note,
                        ts,
                        company_key,
                    ),
                )
    return {"inserted": inserted, "switched": switched}


def should_skip_today(
    conn: sqlite3.Connection,
    company_key: str,
    poll_date: str,
    source_id: str,
) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM company_daily
         WHERE company_key = ? AND poll_date = ? AND source_id = ? AND fetch_status = 'ok'
        """,
        (company_key, poll_date, source_id),
    ).fetchone()
    return row is not None


def _dedupe_postings(postings: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    deduped: list[Mapping[str, Any]] = []
    seen_ext: set[str] = set()
    for p in postings:
        ext_id = str(p.get("external_id") or "")
        if not ext_id or ext_id in seen_ext:
            continue
        seen_ext.add(ext_id)
        deduped.append(p)
    return deduped


def _upsert_postings_and_bodies(
    conn: sqlite3.Connection,
    *,
    company_key: str,
    source_id: str,
    poll_date: str,
    deduped: Sequence[Mapping[str, Any]],
    existing_by_ext: Mapping[str, sqlite3.Row],
) -> None:
    body_rows: dict[str, tuple[int, bytes]] = {}
    for p in deduped:
        sha = p.get("body_sha256")
        zlib_blob = p.get("body_zlib")
        if sha and zlib_blob is not None:
            body_rows[str(sha)] = (int(p.get("raw_chars") or 0), bytes(zlib_blob))
    if body_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO job_descriptions (
                body_sha256, raw_chars, body_zlib, first_stored_date
            ) VALUES (?, ?, ?, ?)
            """,
            [
                (sha, raw_chars, blob, poll_date)
                for sha, (raw_chars, blob) in body_rows.items()
            ],
        )

    for p in deduped:
        ext_id = str(p["external_id"])
        req_key_val = str(p["req_key"])
        title = str(p.get("title") or "")
        department = str(p.get("department") or "")
        location = str(p.get("location") or "")
        url = str(p.get("url") or "")
        role_bucket = str(p.get("role_bucket") or "other")
        categories_json = json.dumps(list(p.get("categories") or []), ensure_ascii=False)
        new_sha = p.get("body_sha256")

        ex = existing_by_ext.get(ext_id)
        if ex is None:
            conn.execute(
                """
                INSERT INTO postings (
                    company_key, source_id, external_id, req_key, title, department,
                    location, url, role_bucket, categories_json,
                    first_seen_date, last_seen_date, ended_reason,
                    body_sha256, body_updated_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    company_key,
                    source_id,
                    ext_id,
                    req_key_val,
                    title,
                    department,
                    location,
                    url,
                    role_bucket,
                    categories_json,
                    poll_date,
                    poll_date,
                    new_sha,
                    poll_date if new_sha else None,
                ),
            )
        else:
            if new_sha is not None and new_sha != ex["body_sha256"]:
                body_sha_val = new_sha
                body_updated_val = poll_date
            else:
                body_sha_val = ex["body_sha256"]
                body_updated_val = ex["body_updated_date"]
            conn.execute(
                """
                UPDATE postings
                   SET req_key = ?,
                       title = ?,
                       department = ?,
                       location = ?,
                       url = ?,
                       role_bucket = ?,
                       categories_json = ?,
                       last_seen_date = ?,
                       ended_reason = NULL,
                       body_sha256 = ?,
                       body_updated_date = ?
                 WHERE posting_id = ?
                """,
                (
                    req_key_val,
                    title,
                    department,
                    location,
                    url,
                    role_bucket,
                    categories_json,
                    poll_date,
                    body_sha_val,
                    body_updated_val,
                    ex["posting_id"],
                ),
            )


def _upsert_company_daily(
    conn: sqlite3.Connection,
    *,
    company_key: str,
    poll_date: str,
    source_id: str | None,
    fetch_status: str,
    http_status: int | None,
    error_detail: str | None,
    mode: str | None,
    is_complete: int,
    total_postings: int | None,
    total_basis: str | None,
    active_reqs: int | None,
    opened_reqs: int | None,
    closed_reqs: int | None,
    baseline_reset: int,
    category_counts_json: str,
) -> None:
    conn.execute(
        """
        INSERT INTO company_daily (
            company_key, poll_date, source_id, fetch_status, http_status, error_detail,
            mode, is_complete, total_postings, total_basis,
            active_reqs, opened_reqs, closed_reqs, baseline_reset, category_counts_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (company_key, poll_date) DO UPDATE SET
            source_id = excluded.source_id,
            fetch_status = excluded.fetch_status,
            http_status = excluded.http_status,
            error_detail = excluded.error_detail,
            mode = excluded.mode,
            is_complete = excluded.is_complete,
            total_postings = excluded.total_postings,
            total_basis = excluded.total_basis,
            active_reqs = excluded.active_reqs,
            opened_reqs = excluded.opened_reqs,
            closed_reqs = excluded.closed_reqs,
            baseline_reset = excluded.baseline_reset,
            category_counts_json = excluded.category_counts_json
        """,
        (
            company_key,
            poll_date,
            source_id,
            fetch_status,
            http_status,
            error_detail,
            mode,
            is_complete,
            total_postings,
            total_basis,
            active_reqs,
            opened_reqs,
            closed_reqs,
            baseline_reset,
            category_counts_json,
        ),
    )


def record_company_failure(
    conn: sqlite3.Connection,
    *,
    company_key: str,
    source_id: str | None,
    poll_date: str,
    fetch_status: str,
    http_status: int | None,
    error_detail: str,
    mode: str | None,
    partial_postings: Sequence[Mapping[str, Any]] = (),
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Record a failed fetch, keeping any partial seen postings without closing or touching zero count."""
    ts = now_iso or utc_now_iso()
    deduped = _dedupe_postings(partial_postings)
    with conn:
        if deduped and source_id:
            existing_rows = conn.execute(
                """
                SELECT posting_id, external_id, req_key, first_seen_date, ended_reason,
                       body_sha256, body_updated_date
                  FROM postings
                 WHERE company_key = ? AND source_id = ?
                """,
                (company_key, source_id),
            ).fetchall()
            _upsert_postings_and_bodies(
                conn,
                company_key=company_key,
                source_id=source_id,
                poll_date=poll_date,
                deduped=deduped,
                existing_by_ext={row["external_id"]: row for row in existing_rows},
            )
        _upsert_company_daily(
            conn,
            company_key=company_key,
            poll_date=poll_date,
            source_id=source_id,
            fetch_status=fetch_status,
            http_status=http_status,
            error_detail=error_detail[:1000],
            mode=mode,
            is_complete=0,
            total_postings=None,
            total_basis=None,
            active_reqs=None,
            opened_reqs=None,
            closed_reqs=None,
            baseline_reset=0,
            category_counts_json="{}",
        )
        conn.execute(
            "UPDATE companies SET updated_at = ? WHERE company_key = ?",
            (ts, company_key),
        )
    return {"status": fetch_status, "opened_reqs": 0, "closed_reqs": 0}


def record_company_success(
    conn: sqlite3.Connection,
    *,
    company_key: str,
    source_id: str,
    poll_date: str,
    postings: Sequence[Mapping[str, Any]],
    meta: Mapping[str, Any],
    category_counts: Mapping[str, Any],
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Persist one company's prepared postings, bodies, and daily status in one short transaction."""
    ts = now_iso or utc_now_iso()
    mode = str(meta.get("mode") or "search")
    reported_total = meta.get("total_postings")
    total_basis = str(meta.get("total_basis") or "none")
    is_complete = 1 if (mode == "full" and bool(meta.get("is_complete"))) else 0

    deduped = _dedupe_postings(postings)
    is_zero_response = (
        reported_total == 0 if reported_total is not None else len(deduped) == 0
    )

    with conn:
        comp = conn.execute(
            """
            SELECT baseline_pending, last_full_ok_date, last_ok_total,
                   consecutive_zero_days, last_zero_date
              FROM companies
             WHERE company_key = ?
            """,
            (company_key,),
        ).fetchone()
        if comp is None:
            raise KeyError(f"Unknown company_key in companies table: {company_key}")

        prev_last_ok_total = comp["last_ok_total"]
        prev_zero_days = int(comp["consecutive_zero_days"] or 0)
        prev_last_zero_date = comp["last_zero_date"]
        baseline_pending = int(comp["baseline_pending"] or 0)
        prev_last_full_ok_date = comp["last_full_ok_date"]

        # Only complete zero responses advance the suspect-zero counter.
        if is_complete and (prev_last_ok_total or 0) > 0 and is_zero_response:
            zero_days = (
                prev_zero_days if prev_last_zero_date == poll_date else prev_zero_days + 1
            )
            if zero_days < SUSPECT_ZERO_CONFIRM_DAYS:
                _upsert_company_daily(
                    conn,
                    company_key=company_key,
                    poll_date=poll_date,
                    source_id=source_id,
                    fetch_status="suspect_zero",
                    http_status=None,
                    error_detail=f"suspect_zero day {zero_days}/{SUSPECT_ZERO_CONFIRM_DAYS}",
                    mode=mode,
                    is_complete=0,
                    total_postings=None,
                    total_basis=total_basis,
                    active_reqs=None,
                    opened_reqs=None,
                    closed_reqs=None,
                    baseline_reset=0,
                    category_counts_json="{}",
                )
                conn.execute(
                    """
                    UPDATE companies
                       SET consecutive_zero_days = ?,
                           last_zero_date = ?,
                           updated_at = ?
                     WHERE company_key = ?
                    """,
                    (zero_days, poll_date, ts, company_key),
                )
                return {"status": "suspect_zero", "opened_reqs": 0, "closed_reqs": 0}
            new_zero_days = zero_days
            new_last_zero_date = poll_date
        elif is_zero_response:
            new_zero_days = prev_zero_days
            new_last_zero_date = prev_last_zero_date
        else:
            new_zero_days = 0
            new_last_zero_date = None

        existing_rows = conn.execute(
            """
            SELECT posting_id, external_id, req_key, first_seen_date, ended_reason,
                   body_sha256, body_updated_date
              FROM postings
             WHERE company_key = ? AND source_id = ?
            """,
            (company_key, source_id),
        ).fetchall()
        existing_by_ext = {row["external_id"]: row for row in existing_rows}

        _upsert_postings_and_bodies(
            conn,
            company_key=company_key,
            source_id=source_id,
            poll_date=poll_date,
            deduped=deduped,
            existing_by_ext=existing_by_ext,
        )

        seen_ext = {str(p["external_id"]) for p in deduped}
        cur_open_req_keys = {str(p["req_key"]) for p in deduped}
        baseline_reset = 0
        opened_reqs: int | None
        closed_reqs: int | None

        # Requisitions open as of the last complete collection; one req_key may span several postings.
        prev_open_req_keys = {
            row["req_key"]
            for row in existing_rows
            if row["ended_reason"] is None
            and prev_last_full_ok_date is not None
            and row["first_seen_date"] <= prev_last_full_ok_date
        }
        needs_baseline = bool(baseline_pending) or prev_last_full_ok_date is None

        if is_complete:
            to_close = [
                (row["posting_id"],)
                for row in existing_rows
                if row["ended_reason"] is None and row["external_id"] not in seen_ext
            ]
            if to_close:
                conn.executemany(
                    "UPDATE postings SET ended_reason = 'closed' WHERE posting_id = ?",
                    to_close,
                )
            if needs_baseline:
                baseline_reset = 1
                opened_reqs = 0
                closed_reqs = 0
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('full_collection_start_date', ?)",
                    (poll_date,),
                )
            else:
                opened_reqs = len(cur_open_req_keys - prev_open_req_keys)
                closed_reqs = len(prev_open_req_keys - cur_open_req_keys)
            active_reqs = len(cur_open_req_keys)
        else:
            open_req_keys = {
                row["req_key"]
                for row in conn.execute(
                    """
                    SELECT DISTINCT req_key
                      FROM postings
                     WHERE company_key = ? AND source_id = ? AND ended_reason IS NULL
                    """,
                    (company_key, source_id),
                )
            }
            opened_reqs = None if needs_baseline else len(open_req_keys - prev_open_req_keys)
            closed_reqs = None
            active_reqs = len(open_req_keys)
        if meta.get("total_only"):
            opened_reqs = active_reqs = None
            category_counts = {}

        stored_total = (
            reported_total
            if reported_total is not None
            else (len(deduped) if is_complete else None)
        )
        if stored_total is not None and not (is_zero_response and not is_complete):
            new_last_ok_total = stored_total
        else:
            new_last_ok_total = prev_last_ok_total

        _upsert_company_daily(
            conn,
            company_key=company_key,
            poll_date=poll_date,
            source_id=source_id,
            fetch_status="ok",
            http_status=None,
            error_detail=None,
            mode=mode,
            is_complete=is_complete,
            total_postings=stored_total,
            total_basis=total_basis,
            active_reqs=active_reqs,
            opened_reqs=opened_reqs,
            closed_reqs=closed_reqs,
            baseline_reset=baseline_reset,
            category_counts_json=json.dumps(dict(category_counts), ensure_ascii=False, sort_keys=True),
        )

        if is_complete and baseline_reset:
            conn.execute(
                """
                UPDATE companies
                   SET baseline_pending = 0,
                       source_baseline_date = ?,
                       last_full_ok_date = ?,
                       last_ok_date = ?,
                       last_ok_total = ?,
                       consecutive_zero_days = ?,
                       last_zero_date = ?,
                       updated_at = ?
                 WHERE company_key = ?
                """,
                (
                    poll_date,
                    poll_date,
                    poll_date,
                    new_last_ok_total,
                    new_zero_days,
                    new_last_zero_date,
                    ts,
                    company_key,
                ),
            )
        elif is_complete:
            conn.execute(
                """
                UPDATE companies
                   SET last_full_ok_date = ?,
                       last_ok_date = ?,
                       last_ok_total = ?,
                       consecutive_zero_days = ?,
                       last_zero_date = ?,
                       updated_at = ?
                 WHERE company_key = ?
                """,
                (
                    poll_date,
                    poll_date,
                    new_last_ok_total,
                    new_zero_days,
                    new_last_zero_date,
                    ts,
                    company_key,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE companies
                   SET last_ok_date = ?,
                       last_ok_total = ?,
                       consecutive_zero_days = ?,
                       last_zero_date = ?,
                       updated_at = ?
                 WHERE company_key = ?
                """,
                (
                    poll_date,
                    new_last_ok_total,
                    new_zero_days,
                    new_last_zero_date,
                    ts,
                    company_key,
                ),
            )

    return {
        "status": "ok",
        "opened_reqs": int(opened_reqs or 0),
        "closed_reqs": int(closed_reqs or 0),
    }
