"""Add one company to daily collection from the public link of its job board."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from company_signals import adapters, db, queries

_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_LOCALE_RE = re.compile(r"[a-z]{2}-[A-Z]{2}")
_WORKDAY_HOST_RE = re.compile(r"([a-z0-9-]+)\.wd[0-9]+\.myworkdayjobs\.com")
# Boards addressed as https://<host>/<slug>/...
_PATH_BOARDS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.ashbyhq.com": "ashby",
    "jobs.lever.co": "lever",
    "careers.smartrecruiters.com": "smartrecruiters",
    "jobs.smartrecruiters.com": "smartrecruiters",
}
# Boards addressed as https://<slug>.<suffix>/...
_SUBDOMAIN_BOARDS = {".recruitee.com": "recruitee", ".breezy.hr": "breezy"}
SUPPORTED_BOARDS = "Greenhouse, Ashby, Lever, SmartRecruiters, Recruitee, Breezy, Workday"


def parse_board_url(url: str) -> dict[str, Any] | None:
    """Map a public job-board or job-posting link to a collection source."""
    try:
        parts = urlsplit(str(url).strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme != "https":
        return None
    path = [p for p in parts.path.split("/") if p]

    workday = _WORKDAY_HOST_RE.fullmatch(host)
    if workday:
        if path and _LOCALE_RE.fullmatch(path[0]):
            path = path[1:]
        if not path or not _SLUG_RE.fullmatch(path[0]):
            return None
        # Totals only: keyword paging costs dozens of rate-limited requests per company.
        return {"type": "workday", "host": host, "tenant": workday.group(1), "site": path[0], "search_terms": []}

    stype = _PATH_BOARDS.get(host)
    slug = path[0] if stype and path else ""
    if stype == "greenhouse" and slug == "embed":
        slug = parse_qs(parts.query).get("for", [""])[0]
    for suffix, subdomain_type in _SUBDOMAIN_BOARDS.items():
        label = host.removesuffix(suffix)
        if label != host and "." not in label:
            stype, slug = subdomain_type, label
    if not stype or not _SLUG_RE.fullmatch(slug):
        return None
    return {"type": stype, "slug": slug}


def _find_known(conn: sqlite3.Connection, names: list[str], source: dict[str, Any]) -> dict[str, Any] | None:
    """Return the company already stored under one of these names or on this board."""
    for name in names:
        row = queries.resolve_company(conn, name)
        if row is not None:
            return row
    board = [str(source.get(k) or "").lower() for k in ("type", "slug", "host", "site")]
    for row in conn.execute("SELECT company_key, source_config_json FROM companies"):
        cfg = json.loads(row["source_config_json"])
        if [str(cfg.get(k) or "").lower() for k in ("type", "slug", "host", "site")] == board:
            return queries.resolve_company(conn, row["company_key"])
    return None


def _known_result(row: dict[str, Any]) -> dict[str, Any]:
    keys = ("company_key", "name", "ticker", "status", "status_note")
    return {"ok": True, "status": "already_known", "company": {k: row[k] for k in keys}}


def _refused(error: str) -> dict[str, Any]:
    return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": error}


def track_company(
    db_path: Path | str,
    *,
    name: str | None = None,
    board_url: str | None = None,
    ticker: str | None = None,
    fetch: Callable[..., tuple[list[dict[str, Any]], dict[str, Any]]] = adapters.fetch,
) -> dict[str, Any]:
    """Check the board returns postings, then add the company to daily collection."""
    clean_name = str(name or "").strip()
    clean_ticker = str(ticker or "").strip().upper() or None
    company_key = re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-") or (clean_ticker or "").lower()
    if not clean_name or not company_key:
        return _refused("name is required.")
    source = parse_board_url(board_url or "")
    if source is None:
        return _refused(f"board_url must be an https job-board or job-posting link on: {SUPPORTED_BOARDS}.")
    names = [n for n in (company_key, clean_name, clean_ticker) if n]

    if not Path(db_path).is_file():
        return {"ok": False, "status": "missing_data", "error": "企业信号数据库不可用。"}
    conn = db.open_signals_db(db_path)
    try:
        known = _find_known(conn, names, source)
        if known is not None:
            return _known_result(known)
        try:
            postings, meta = fetch(source)
        except adapters.SourceError as exc:
            return {"ok": False, "status": exc.fetch_status, "error": f"Job board could not be read: {exc}"}
        # Some boards return postings without a trustworthy total.
        total = meta.get("total_postings") or len(postings)
        if not total:
            return {"ok": False, "status": "no_postings", "error": "The job board returned no postings."}
        with conn:
            # Someone may have added it while the board was being read; insert only, never switch a source.
            conn.execute("BEGIN IMMEDIATE")
            known = _find_known(conn, names, source)
            if known is not None:
                return _known_result(known)
            conn.execute(
                """
                INSERT INTO companies (
                    company_key, name, ticker, source_id, source_type, source_config_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    company_key,
                    clean_name,
                    clean_ticker,
                    db.compute_source_id(source),
                    source["type"],
                    json.dumps(source, ensure_ascii=False, sort_keys=True),
                    db.utc_now_iso(),
                ),
            )
    finally:
        conn.close()
    return {
        "ok": True,
        "status": "tracked",
        "company": {"company_key": company_key, "name": clean_name, "ticker": clean_ticker},
        "source_type": source["type"],
        "total_postings": total,
        "sample_postings": [{"title": p.get("title"), "location": p.get("location")} for p in postings[:5]],
        "note": "从下一次每日采集开始有数据。"
        + (
            "Workday 来源只记录岗位总数。"
            if source["type"] == "workday"
            else "请用样例岗位核对这确实是该公司的招聘页。"
        ),
    }
