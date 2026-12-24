"""Offline tests for adding a company to daily posting collection."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "dalton_company_signals"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from company_signals import adapters, db, tracking  # noqa: E402

from scripts.dalton.research_runtime.host_connectors.company_signals import CompanySignalsConnector  # noqa: E402
from src.dalton.capabilities import CapabilityId  # noqa: E402
from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity  # noqa: E402

BOARD = "https://jobs.lever.co/acme/123"
ROWS = [{"id": "1", "title": "Engineer", "location": "NYC"}]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://boards.greenhouse.io/acme/jobs/123?gh_src=x", {"type": "greenhouse", "slug": "acme"}),
        ("https://boards.greenhouse.io/embed/job_board?for=acme", {"type": "greenhouse", "slug": "acme"}),
        ("https://jobs.ashbyhq.com/Acme", {"type": "ashby", "slug": "Acme"}),
        ("https://acme.recruitee.com/o/engineer", {"type": "recruitee", "slug": "acme"}),
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme_Careers/job/NYC/Engineer_R1",
            {
                "type": "workday",
                "host": "acme.wd5.myworkdayjobs.com",
                "tenant": "acme",
                "site": "Acme_Careers",
                "search_terms": [],
            },
        ),
        ("http://jobs.lever.co/acme", None),
        ("https://jobs.lever.co/", None),
        ("https://jobs.lever.co/a%2Fb", None),
        ("https://jobs.lever.co.evil.test/acme", None),
        ("https://evil.test/x.recruitee.com", None),
        ("https://a.b.breezy.hr/", None),
        ("https://127.0.0.1/acme", None),
        ("", None),
    ],
)
def test_parse_board_url(url: str, expected: dict | None) -> None:
    assert tracking.parse_board_url(url) == expected


def test_track_company_verifies_then_adds_once(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    db.open_signals_db(db_path).close()
    fetch = create_autospec(adapters.fetch, return_value=(ROWS, {"total_postings": 1}))
    res = tracking.track_company(db_path, name="Acme Corp", board_url=BOARD, ticker="acme", fetch=fetch)
    assert (res["status"], res["total_postings"]) == ("tracked", 1)
    assert res["sample_postings"] == [{"title": "Engineer", "location": "NYC"}]

    conn = db.open_signals_db(db_path, read_only=True)
    try:
        row = conn.execute("SELECT * FROM companies").fetchone()
        assert (row["company_key"], row["ticker"], row["status"]) == ("acme-corp", "ACME", "active")
        assert json.loads(row["source_config_json"]) == {"type": "lever", "slug": "acme"}
    finally:
        conn.close()

    again = tracking.track_company(db_path, name="Another Name", board_url=BOARD, fetch=fetch)
    assert again["status"] == "already_known" and again["company"]["company_key"] == "acme-corp"
    assert fetch.call_count == 1


def test_track_company_matches_aliases_and_same_workday_board(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    conn = db.open_signals_db(db_path)
    try:
        wd = {"type": "workday", "host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "Careers"}
        db.sync_seed_companies(
            conn,
            [{"company_key": "acme", "name": "Acme", "aliases": ["Old Acme"], "source": {**wd, "max_pages": 15}}],
        )
    finally:
        conn.close()
    fetch = create_autospec(adapters.fetch)
    by_alias = tracking.track_company(db_path, name="Old Acme", board_url=BOARD, fetch=fetch)
    by_board = tracking.track_company(
        db_path, name="Acme Inc", board_url="https://acme.wd5.myworkdayjobs.com/Careers", fetch=fetch
    )
    assert by_alias["status"] == by_board["status"] == "already_known"
    fetch.assert_not_called()


def test_track_company_never_switches_a_source_added_meanwhile(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    db.open_signals_db(db_path).close()

    def added_meanwhile(_source: object) -> tuple[list, dict]:
        other = db.open_signals_db(db_path)
        try:
            db.sync_seed_companies(
                other, [{"company_key": "acme", "name": "Acme", "source": {"type": "ashby", "slug": "acme"}}]
            )
        finally:
            other.close()
        return ROWS, {"total_postings": 1}

    fetch = create_autospec(adapters.fetch, side_effect=added_meanwhile)
    assert tracking.track_company(db_path, name="Acme", board_url=BOARD, fetch=fetch)["status"] == "already_known"
    conn = db.open_signals_db(db_path, read_only=True)
    try:
        assert [r["source_type"] for r in conn.execute("SELECT source_type FROM companies")] == ["ashby"]
    finally:
        conn.close()


def test_track_company_rejects_bad_links_and_unreadable_boards(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    db.open_signals_db(db_path).close()
    fetch = create_autospec(adapters.fetch)
    assert tracking.track_company(db_path, name="", board_url=BOARD, fetch=fetch)["ok"] is False
    assert tracking.track_company(db_path, name="Acme", board_url="https://acme.test/jobs", fetch=fetch)["ok"] is False
    fetch.assert_not_called()
    fetch.return_value = ([], {"total_postings": 0})
    assert tracking.track_company(db_path, name="Acme", board_url=BOARD, fetch=fetch)["status"] == "no_postings"
    fetch.side_effect = adapters.SourceError("HTTP 429", fetch_status="rate_limited")
    assert tracking.track_company(db_path, name="Acme", board_url=BOARD, fetch=fetch)["status"] == "rate_limited"
    conn = db.open_signals_db(db_path, read_only=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("caller", "status"),
    [
        (CallerIdentity(verified=True, user="u", tier="internal"), "missing_data"),
        (CallerIdentity(verified=True, user="u", tier="external"), "not_allowed"),
        (None, "not_allowed"),
    ],
)
def test_connector_only_lets_internal_members_track(
    tmp_path: Path, caller: CallerIdentity | None, status: str
) -> None:
    connector = CompanySignalsConnector(db_path=tmp_path / "missing.sqlite3")
    token = CURRENT_CALLER_IDENTITY.set(caller)
    try:
        res = asyncio.run(
            connector.call_tool(
                "track_company",
                {"name": "Acme", "board_url": BOARD},
                active_caps=frozenset({CapabilityId.DATA_JOBS}),
            )
        )
    finally:
        CURRENT_CALLER_IDENTITY.reset(token)
    assert res["status"] == status


def test_workday_total_only_stores_total_without_posting_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = create_autospec(adapters._request, return_value={"total": 42, "jobPostings": [], "facets": []})
    monkeypatch.setattr(adapters, "_request", request)
    source = tracking.parse_board_url("https://acme.wd5.myworkdayjobs.com/Careers")
    rows, meta = adapters.fetch(source, default_search_terms=["alpha"], rate_limiter=adapters.RateLimiter(0))
    assert rows == [] and request.call_count == 1

    conn = db.open_signals_db(tmp_path / "signals.sqlite3")
    try:
        db.sync_seed_companies(conn, [{"company_key": "acme", "name": "Acme", "source": source}])
        db.record_company_success(
            conn,
            company_key="acme",
            source_id=db.compute_source_id(source),
            poll_date="2026-12-24",
            postings=rows,
            meta=meta,
            category_counts={"fde": 0},
        )
        row = conn.execute("SELECT * FROM company_daily").fetchone()
        assert (row["fetch_status"], row["total_postings"], row["active_reqs"]) == ("ok", 42, None)
        assert row["category_counts_json"] == "{}"
    finally:
        conn.close()
