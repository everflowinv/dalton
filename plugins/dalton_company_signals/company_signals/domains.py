"""Domain pool import and weekly DNS-over-HTTPS TXT record scanning."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

import httpx
import yaml

from company_signals import adapters, db

DOH_URL = "https://dns.google/resolve"
USER_AGENT = "dalton-company-signals/0.1"
TXT_RECORD_TYPE = 16
DEFAULT_CONCURRENCY = 8
DEFAULT_TIMEOUT = 15.0
MAX_RETRIES = 3
MAX_FAILURE_DETAILS = 20
PROGRESS_INTERVAL = 20


def normalize_domain(raw: str) -> str:
    return (raw or "").strip().lower().rstrip(".")


def load_domain_entries(file_path: Path) -> list[dict[str, Any]]:
    """Load domain list entries ({domain, pool, name, ticker?}) from YAML or JSON."""
    if not file_path.is_file():
        raise FileNotFoundError(f"domain list file not found: {file_path}")
    text = file_path.read_text(encoding="utf-8")
    if file_path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = yaml.safe_load(text)
    if not isinstance(data, list):
        raise ValueError(f"domain list file must be a list of objects: {file_path}")
    entries: list[dict[str, Any]] = []
    for idx, item in enumerate(data):
        if not isinstance(item, Mapping):
            raise ValueError(f"domain list entry {idx} must be an object")
        domain = normalize_domain(str(item.get("domain") or ""))
        pool = str(item.get("pool") or "").strip()
        if not domain or not pool:
            raise ValueError(f"domain list entry {idx} requires non-empty 'domain' and 'pool'")
        ticker_raw = item.get("ticker")
        ticker = str(ticker_raw).strip() if ticker_raw is not None and str(ticker_raw).strip() else None
        entries.append(
            {
                "domain": domain,
                "pool": pool,
                "name": str(item.get("name") or "").strip(),
                "ticker": ticker,
            }
        )
    return entries


def import_domain_pool(
    conn: sqlite3.Connection,
    entries: Sequence[Mapping[str, Any]],
    *,
    import_date: str | None = None,
) -> dict[str, int]:
    """Idempotently sync domain_pool rows per pool present in entries."""
    effective_date = import_date or db.today_et()
    by_pool: dict[str, dict[str, dict[str, Any]]] = {}
    for item in entries:
        domain = normalize_domain(str(item.get("domain") or ""))
        pool = str(item.get("pool") or "").strip()
        if not domain or not pool:
            continue
        by_pool.setdefault(pool, {})[domain] = {
            "domain": domain,
            "pool": pool,
            "name": str(item.get("name") or "").strip(),
            "ticker": item.get("ticker"),
        }

    upserted = 0
    removed = 0
    with conn:
        for pool, pool_items in by_pool.items():
            for rec in pool_items.values():
                conn.execute(
                    """
                    INSERT INTO domain_pool (domain, pool, name, ticker, added_date, removed_date)
                    VALUES (?, ?, ?, ?, ?, NULL)
                    ON CONFLICT (domain, pool) DO UPDATE SET
                        name = excluded.name,
                        ticker = excluded.ticker,
                        removed_date = NULL
                    """,
                    (rec["domain"], pool, rec["name"], rec["ticker"], effective_date),
                )
                upserted += 1

            existing_active = conn.execute(
                "SELECT domain FROM domain_pool WHERE pool = ? AND removed_date IS NULL",
                (pool,),
            ).fetchall()
            to_remove = [
                (effective_date, row["domain"], pool)
                for row in existing_active
                if row["domain"] not in pool_items
            ]
            if to_remove:
                conn.executemany(
                    "UPDATE domain_pool SET removed_date = ? WHERE domain = ? AND pool = ?",
                    to_remove,
                )
                removed += len(to_remove)

    active_count = int(
        conn.execute("SELECT COUNT(DISTINCT domain) FROM domain_pool WHERE removed_date IS NULL").fetchone()[0]
    )
    return {
        "pools": len(by_pool),
        "upserted": upserted,
        "removed": removed,
        "active_domains": active_count,
    }


def list_active_domains(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT domain FROM domain_pool WHERE removed_date IS NULL ORDER BY domain"
    ).fetchall()
    return [str(r["domain"]) for r in rows]


def _should_skip_domain_today(conn: sqlite3.Connection, domain: str, scan_date: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM domain_scans WHERE domain = ? AND scan_date = ? AND status = 'ok'",
        (domain, scan_date),
    ).fetchone()
    return row is not None


def fetch_domain_txt(
    client: httpx.Client,
    domain: str,
    *,
    max_retries: int = MAX_RETRIES,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Query Google DoH for TXT records (type 16), retrying 429/5xx/timeouts."""
    max_attempts = max(1, max_retries + 1)
    last_error = "unknown error"

    for attempt in range(max_attempts):
        try:
            resp = client.get(
                DOH_URL,
                params={"name": domain, "type": "TXT"},
                headers={"User-Agent": USER_AGENT, "Accept": "application/dns-json"},
            )
        except httpx.TimeoutException as exc:
            last_error = f"timeout: {exc}"
            if attempt + 1 < max_attempts:
                sleeper(adapters.retry_after_seconds(None, attempt))
                continue
            return {"domain": domain, "status": "failed", "values": [], "error_detail": last_error}
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < max_attempts:
                sleeper(adapters.retry_after_seconds(None, attempt))
                continue
            return {"domain": domain, "status": "failed", "values": [], "error_detail": last_error}

        code = resp.status_code
        if code == 429:
            last_error = "HTTP 429"
            if attempt + 1 < max_attempts:
                sleeper(adapters.retry_after_seconds(resp.headers, attempt))
                continue
            return {"domain": domain, "status": "failed", "values": [], "error_detail": last_error}
        if 500 <= code < 600:
            last_error = f"HTTP {code}"
            if attempt + 1 < max_attempts:
                sleeper(adapters.retry_after_seconds(None, attempt))
                continue
            return {"domain": domain, "status": "failed", "values": [], "error_detail": last_error}
        if code != 200:
            return {"domain": domain, "status": "failed", "values": [], "error_detail": f"HTTP {code}"}

        try:
            payload = resp.json()
        except ValueError as exc:
            return {"domain": domain, "status": "failed", "values": [], "error_detail": f"invalid JSON: {exc}"}

        if not isinstance(payload, Mapping):
            return {"domain": domain, "status": "failed", "values": [], "error_detail": "invalid DoH payload"}
        if payload.get("TC") is True:
            return {
                "domain": domain,
                "status": "failed",
                "values": [],
                "error_detail": "DNS response truncated (TC=true)",
            }

        dns_status = payload.get("Status")
        if dns_status == 3:
            return {"domain": domain, "status": "nxdomain", "values": [], "error_detail": None}
        if dns_status != 0:
            return {
                "domain": domain,
                "status": "failed",
                "values": [],
                "error_detail": f"DNS Status {dns_status}",
            }

        answers = payload.get("Answer") or []
        if not isinstance(answers, list):
            return {"domain": domain, "status": "failed", "values": [], "error_detail": "invalid Answer list"}

        # Keep full raw TXT value without truncation or case normalization; CNAME-chained TXT records stay type 16.
        values: list[str] = []
        seen_raw: set[str] = set()
        for ans in answers:
            if not isinstance(ans, Mapping):
                continue
            if ans.get("type") != TXT_RECORD_TYPE:
                continue
            raw_val = ans.get("data")
            if raw_val is None:
                continue
            val = str(raw_val)
            if val not in seen_raw:
                seen_raw.add(val)
                values.append(val)
        return {"domain": domain, "status": "ok", "values": values, "error_detail": None}

    return {"domain": domain, "status": "failed", "values": [], "error_detail": last_error}


def record_domain_scan(
    conn: sqlite3.Connection,
    *,
    domain: str,
    scan_date: str,
    status: str,
    values: Sequence[str],
    error_detail: str | None = None,
) -> dict[str, Any]:
    """Commit one domain scan result in a single short transaction."""
    with conn:
        if status != "ok":
            conn.execute(
                """
                INSERT INTO domain_scans (domain, scan_date, status, error_detail, is_baseline, record_count)
                VALUES (?, ?, ?, ?, 0, NULL)
                ON CONFLICT (domain, scan_date) DO UPDATE SET
                    status = excluded.status,
                    error_detail = excluded.error_detail,
                    is_baseline = 0,
                    record_count = NULL
                WHERE domain_scans.status != 'ok'
                """,
                (domain, scan_date, status, (error_detail or "")[:1000] if error_detail else None),
            )
            return {"status": status, "added": 0, "removed": 0, "baseline": 0}

        has_prior_ok = (
            conn.execute(
                "SELECT 1 FROM domain_scans WHERE domain = ? AND status = 'ok' LIMIT 1",
                (domain,),
            ).fetchone()
            is not None
        )
        is_baseline = 0 if has_prior_ok else 1

        existing_rows = conn.execute(
            "SELECT value_sha256, removed_date FROM domain_txt WHERE domain = ?",
            (domain,),
        ).fetchall()
        existing = {str(r["value_sha256"]): r for r in existing_rows}

        seen_map: dict[str, str] = {}
        for val in values:
            sha = hashlib.sha256(val.encode("utf-8")).hexdigest()
            seen_map[sha] = val

        added = 0
        removed = 0
        for sha, val in seen_map.items():
            if sha not in existing:
                conn.execute(
                    """
                    INSERT INTO domain_txt (
                        domain, value_sha256, value, first_seen_date, last_seen_date, removed_date, is_baseline
                    ) VALUES (?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (domain, sha, val, scan_date, scan_date, is_baseline),
                )
                added += 1
            else:
                conn.execute(
                    """
                    UPDATE domain_txt
                       SET last_seen_date = ?,
                           removed_date = NULL
                     WHERE domain = ? AND value_sha256 = ?
                    """,
                    (scan_date, domain, sha),
                )

        for sha, row in existing.items():
            if sha not in seen_map and row["removed_date"] is None:
                conn.execute(
                    "UPDATE domain_txt SET removed_date = ? WHERE domain = ? AND value_sha256 = ?",
                    (scan_date, domain, sha),
                )
                removed += 1

        conn.execute(
            """
            INSERT INTO domain_scans (domain, scan_date, status, error_detail, is_baseline, record_count)
            VALUES (?, ?, 'ok', NULL, ?, ?)
            ON CONFLICT (domain, scan_date) DO UPDATE SET
                status = 'ok',
                error_detail = NULL,
                is_baseline = excluded.is_baseline,
                record_count = excluded.record_count
            """,
            (domain, scan_date, is_baseline, len(seen_map)),
        )
        return {
            "status": "ok",
            "added": 0 if is_baseline else added,
            "removed": removed,
            "baseline": added if is_baseline else 0,
        }


def run_domains_scan(
    *,
    db_path: Path,
    scan_date: str | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    client: httpx.Client | None = None,
    progress_every: int = PROGRESS_INTERVAL,
    sleeper: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], int]:
    """Scan active domain_pool domains for TXT records via DoH with bounded concurrency."""
    t0 = time.monotonic()
    effective_date = scan_date or db.today_et()
    conn = db.open_signals_db(db_path)
    try:
        active = list_active_domains(conn)
        if not active:
            return (
                {
                    "ok": False,
                    "scan_date": effective_date,
                    "db_path": str(db_path),
                    "error": "domain pool is empty; run domains-import first",
                    "status_counts": {"ok": 0, "nxdomain": 0, "failed": 0, "skipped": 0},
                    "added_records": 0,
                    "baseline_records": 0,
                    "removed_records": 0,
                    "duration_seconds": round(time.monotonic() - t0, 3),
                    "failures": [],
                },
                1,
            )

        status_counts = {"ok": 0, "nxdomain": 0, "failed": 0, "skipped": 0}
        to_scan: list[str] = []
        for domain in active:
            if _should_skip_domain_today(conn, domain, effective_date):
                status_counts["skipped"] += 1
            else:
                to_scan.append(domain)

        added_total = 0
        baseline_total = 0
        removed_total = 0
        failures: list[dict[str, str]] = []
        attempted = len(to_scan)
        completed = 0

        def _do_scan(active_client: httpx.Client) -> None:
            nonlocal added_total, baseline_total, removed_total, completed
            effective_concurrency = max(1, concurrency)
            max_inflight = effective_concurrency * 2
            dom_iter = iter(to_scan)
            inflight: set[Future[dict[str, Any]]] = set()

            def _safe_fetch(domain: str) -> dict[str, Any]:
                try:
                    return fetch_domain_txt(active_client, domain, sleeper=sleeper)
                except Exception as exc:
                    return {
                        "domain": domain,
                        "status": "failed",
                        "values": [],
                        "error_detail": f"{type(exc).__name__}: {exc}",
                    }

            with ThreadPoolExecutor(max_workers=effective_concurrency) as pool:
                def _refill() -> None:
                    while len(inflight) < max_inflight:
                        nxt = next(dom_iter, None)
                        if nxt is None:
                            break
                        inflight.add(pool.submit(_safe_fetch, nxt))

                _refill()
                while inflight:
                    done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                    for fut in done:
                        inflight.discard(fut)
                        _refill()
                        res = fut.result()
                        outcome = record_domain_scan(
                            conn,
                            domain=res["domain"],
                            scan_date=effective_date,
                            status=res["status"],
                            values=res["values"],
                            error_detail=res.get("error_detail"),
                        )
                        st = outcome["status"]
                        status_counts[st] = status_counts.get(st, 0) + 1
                        added_total += outcome["added"]
                        baseline_total += outcome["baseline"]
                        removed_total += outcome["removed"]
                        if st == "failed" and len(failures) < MAX_FAILURE_DETAILS:
                            failures.append(
                                {
                                    "domain": res["domain"],
                                    "error": str(res.get("error_detail") or "failed"),
                                }
                            )
                        completed += 1
                        if progress_every > 0 and completed % progress_every == 0:
                            print(
                                f"[domains-scan {completed}/{attempted}] "
                                f"ok={status_counts['ok']} nxdomain={status_counts['nxdomain']} "
                                f"failed={status_counts['failed']}",
                                file=sys.stderr,
                                flush=True,
                            )

        if attempted:
            if client is not None:
                _do_scan(client)
            else:
                effective_concurrency = max(1, concurrency)
                limits = httpx.Limits(
                    max_connections=effective_concurrency * 2,
                    max_keepalive_connections=effective_concurrency,
                )
                with httpx.Client(timeout=DEFAULT_TIMEOUT, limits=limits) as http_client:
                    _do_scan(http_client)

        all_failed = (
            attempted > 0
            and status_counts["ok"] == 0
            and status_counts["nxdomain"] == 0
        )
        summary = {
            "ok": not all_failed,
            "scan_date": effective_date,
            "db_path": str(db_path),
            "status_counts": status_counts,
            "added_records": added_total,
            "baseline_records": baseline_total,
            "removed_records": removed_total,
            "duration_seconds": round(time.monotonic() - t0, 3),
            "failures": failures,
        }
        return summary, (1 if all_failed else 0)
    finally:
        conn.close()
