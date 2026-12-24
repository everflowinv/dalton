"""Offline unit tests for dalton_company_signals queries and connector."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "dalton_company_signals"
RESEARCH_RUNTIME_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
EXTRA_PLUGINS_DIR = RESEARCH_RUNTIME_DIR / "extra_plugins"
TRANSPORT_PATH = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts" / "connector_transport.py"

if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))
if str(RESEARCH_RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RESEARCH_RUNTIME_DIR))

from company_signals import classify, db, domains, queries  # noqa: E402
from host_connectors.company_signals import CompanySignalsConnector  # noqa: E402
from src.dalton.plugin_loader import clear_plugin_index_cache, load_plugin_index  # noqa: E402
from src.dalton.profile import DeploymentProfile  # noqa: E402
from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime, create_app  # noqa: E402


def _make_posting(
    company_key: str,
    ext_id: str,
    title: str,
    *,
    department: str = "Engineering",
    location: str = "San Francisco",
    url: str = "",
    body: str = "",
    categories: list[str] | None = None,
) -> dict[str, Any]:
    sha, raw_chars, blob = db.compress_body(body)
    return {
        "external_id": ext_id,
        "req_key": classify.req_key(company_key, title, department),
        "title": title,
        "department": department,
        "location": location,
        "url": url or f"https://example.test/{company_key}/{ext_id}",
        "role_bucket": classify.role_bucket(title, department),
        "categories": categories or [],
        "body_sha256": sha,
        "raw_chars": raw_chars,
        "body_zlib": blob,
    }


def _seed_companies(conn: Any, entries: list[dict[str, Any]]) -> None:
    db.sync_seed_companies(conn, entries)


def _assert_reading(res: dict[str, Any]) -> None:
    reading = res.get("reading")
    assert isinstance(reading, dict)
    assert isinstance(reading.get("reflects"), str) and reading["reflects"]
    assert isinstance(reading.get("value"), str) and reading["value"]
    assert isinstance(reading.get("limits"), list) and len(reading["limits"]) >= 1


def _full_meta() -> dict[str, Any]:
    return {"mode": "full", "is_complete": True, "total_basis": "exact"}


def _seed_hiring_db(db_path: Path) -> None:
    conn = db.open_signals_db(db_path)
    try:
        src_a = {"type": "greenhouse", "slug": "acme"}
        src_b1 = {"type": "greenhouse", "slug": "beta-old"}
        src_b2 = {"type": "ashby", "slug": "beta-new"}
        src_c = {"type": "greenhouse", "slug": "gamma"}
        src_d = {"type": "greenhouse", "slug": "delta"}
        _seed_companies(
            conn,
            [
                {
                    "company_key": "acme",
                    "name": "Acme Corp",
                    "aliases": ["Acme AI"],
                    "ticker": "ACME",
                    "market": "US",
                    "status": "active",
                    "source": src_a,
                },
                {
                    "company_key": "beta",
                    "name": "Beta Labs",
                    "ticker": "BETA",
                    "market": "US",
                    "status": "active",
                    "source": src_b1,
                },
                {
                    "company_key": "gamma",
                    "name": "Gamma Inc",
                    "ticker": "GAMA",
                    "market": "US",
                    "status": "active",
                    "source": src_c,
                },
                {
                    "company_key": "delta",
                    "name": "Delta Cloud",
                    "ticker": "DLTA",
                    "market": "US",
                    "status": "active",
                    "source": src_d,
                },
            ],
        )

        # Day 1 (2026-12-01): baseline for all four companies.
        for ck, src, rows, cats in (
            (
                "acme",
                src_a,
                [
                    _make_posting(
                        "acme",
                        "a1",
                        "Forward Deployed Engineer",
                        location="NYC",
                        body="Build Snowflake pipelines with C++ and .NET integrations for enterprise customers.",
                        categories=["fde"],
                    ),
                    _make_posting(
                        "acme",
                        "a2",
                        "Forward Deployed Engineer",
                        location="London",
                        body="Build Snowflake pipelines with C++ and .NET integrations for enterprise customers.",
                        categories=["fde"],
                    ),
                ],
                {"fde": 1},
            ),
            (
                "beta",
                src_b1,
                [_make_posting("beta", "b1", "Backend Engineer", body="Maintain oldtool services.")],
                {"fde": 0},
            ),
            (
                "gamma",
                src_c,
                [_make_posting("gamma", "g1", "Solutions Architect", department="Sales", body="Sell Snowflake solutions.")],
                {"fde": 0},
            ),
            (
                "delta",
                src_d,
                [
                    _make_posting("delta", "d1", "Software Engineer", body="Python services."),
                    _make_posting("delta", "d2", "Data Engineer", body="Spark jobs."),
                ],
                {"fde": 0},
            ),
        ):
            db.record_company_success(
                conn,
                company_key=ck,
                source_id=db.compute_source_id(src) or "",
                poll_date="2026-12-01",
                postings=rows,
                meta={**_full_meta(), "total_postings": len(rows)},
                category_counts=cats,
            )

        # Day 2 (2026-12-08): acme grows (+2), delta shrinks (-1), gamma fails, beta switches source.
        acme_d2 = [
            _make_posting(
                "acme",
                "a1",
                "Forward Deployed Engineer",
                location="NYC",
                body="Updated body: now Databricks and forward deployed workflows replace legacy stack. " + ("detail " * 60),
                categories=["fde"],
            ),
            _make_posting(
                "acme",
                "a2",
                "Forward Deployed Engineer",
                location="London",
                body="Snowflake pipelines in London.",
                categories=["fde"],
            ),
            _make_posting(
                "acme",
                "a3",
                "Staff Engineer",
                body='Special symbols test: foo"bar:(baz)*^ and C++ plus .NET support.',
                categories=[],
            ),
            _make_posting(
                "acme",
                "a4",
                "Forward Deployed Lead",
                body="Lead forward deployed team.",
                categories=["fde"],
            ),
        ]
        db.record_company_success(
            conn,
            company_key="acme",
            source_id=db.compute_source_id(src_a) or "",
            poll_date="2026-12-08",
            postings=acme_d2,
            meta={**_full_meta(), "total_postings": len(acme_d2)},
            category_counts={"fde": 2},
        )
        db.record_company_success(
            conn,
            company_key="delta",
            source_id=db.compute_source_id(src_d) or "",
            poll_date="2026-12-08",
            postings=[_make_posting("delta", "d1", "Software Engineer", body="Python services.")],
            meta={**_full_meta(), "total_postings": 1},
            category_counts={"fde": 0},
        )
        db.record_company_failure(
            conn,
            company_key="gamma",
            source_id=db.compute_source_id(src_c),
            poll_date="2026-12-08",
            fetch_status="rate_limited",
            http_status=429,
            error_detail="HTTP 429",
            mode="full",
        )
        # Source switch for beta on 2026-12-08.
        _seed_companies(
            conn,
            [
                {
                    "company_key": "beta",
                    "name": "Beta Labs",
                    "ticker": "BETA",
                    "market": "US",
                    "status": "active",
                    "source": src_b2,
                }
            ],
        )
        db.record_company_success(
            conn,
            company_key="beta",
            source_id=db.compute_source_id(src_b2) or "",
            poll_date="2026-12-08",
            postings=[_make_posting("beta", "bn1", "Platform Engineer", body="Snowflake platform.")],
            meta={**_full_meta(), "total_postings": 1},
            category_counts={"fde": 0},
        )

        # Day 3 (2026-12-15): steady state for acme (a3 closed), gamma ok, delta ok, beta ok.
        acme_d3 = [
            _make_posting(
                "acme",
                "a1",
                "Forward Deployed Engineer",
                location="NYC",
                body="Updated body: now Databricks and forward deployed workflows replace legacy stack. " + ("detail " * 60),
                categories=["fde"],
            ),
            _make_posting(
                "acme",
                "a2",
                "Forward Deployed Engineer",
                location="London",
                body="Snowflake pipelines in London.",
                categories=["fde"],
            ),
            _make_posting(
                "acme",
                "a4",
                "Forward Deployed Lead",
                body="Lead forward deployed team.",
                categories=["fde"],
            ),
        ]
        db.record_company_success(
            conn,
            company_key="acme",
            source_id=db.compute_source_id(src_a) or "",
            poll_date="2026-12-15",
            postings=acme_d3,
            meta={**_full_meta(), "total_postings": len(acme_d3)},
            category_counts={"fde": 2},
        )
        db.record_company_success(
            conn,
            company_key="delta",
            source_id=db.compute_source_id(src_d) or "",
            poll_date="2026-12-15",
            postings=[_make_posting("delta", "d1", "Software Engineer", body="Python services.")],
            meta={**_full_meta(), "total_postings": 1},
            category_counts={"fde": 0},
        )
        db.record_company_success(
            conn,
            company_key="gamma",
            source_id=db.compute_source_id(src_c) or "",
            poll_date="2026-12-15",
            postings=[_make_posting("gamma", "g1", "Solutions Architect", department="Sales", body="Sell Snowflake solutions.")],
            meta={**_full_meta(), "total_postings": 1},
            category_counts={"fde": 0},
        )
        db.record_company_success(
            conn,
            company_key="beta",
            source_id=db.compute_source_id(src_b2) or "",
            poll_date="2026-12-15",
            postings=[_make_posting("beta", "bn1", "Platform Engineer", body="Snowflake platform.")],
            meta={**_full_meta(), "total_postings": 1},
            category_counts={"fde": 0},
        )
    finally:
        conn.close()


def test_search_uses_current_body_and_keeps_closed_postings(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    _seed_hiring_db(db_path)

    # Updated body: a1 should match Databricks, NOT old Snowflake text; a2 still matches Snowflake.
    res_db = queries.search_postings(db_path, query="Databricks")
    assert res_db["ok"] is True and res_db["status"] == "ok"
    _assert_reading(res_db)
    assert [item["title"] for item in res_db["items"]] == ["Forward Deployed Engineer"]
    assert res_db["items"][0]["location"] == "NYC"
    assert len(res_db["items"][0]["snippet"]) <= 200
    assert "Databricks" in res_db["items"][0]["snippet"]

    res_sf = queries.search_postings(db_path, query="Snowflake")
    assert res_sf["ok"] is True
    assert all(item["location"] != "NYC" for item in res_sf["items"])

    # Closed posting a3 is kept and visible when active_only=False.
    res_c_active = queries.search_postings(db_path, query="C++", active_only=True)
    assert res_c_active["total_matches"] == 0
    res_c_all = queries.search_postings(db_path, query="C++", active_only=False)
    assert res_c_all["total_matches"] == 1
    assert res_c_all["items"][0]["is_active"] is False
    assert res_c_all["items"][0]["ended_reason"] == "closed"


def test_search_postings_special_chars_whole_word_and_group_by_company(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    _seed_hiring_db(db_path)

    for q in ("forward deployed", "C++", ".NET", 'foo"bar:(baz)*^', "AND OR NOT ()"):
        res = queries.search_postings(db_path, query=q, active_only=False)
        assert res["ok"] is True and res["status"] == "ok", f"failed on query={q!r}: {res}"
        _assert_reading(res)

    res_spec = queries.search_postings(db_path, query='foo"bar:(baz)*^', active_only=False)
    assert res_spec["total_matches"] == 1

    # Whole words only: "snow" and "ward deployed" are fragments; hyphens and spaces are interchangeable.
    assert queries.search_postings(db_path, query="snow", active_only=False)["total_matches"] == 0
    assert queries.search_postings(db_path, query="ward deployed", active_only=False)["total_matches"] == 0
    assert (
        queries.search_postings(db_path, query="Forward-Deployed")["total_matches"]
        == queries.search_postings(db_path, query="forward deployed")["total_matches"]
        > 0
    )

    # Company rollup dedupes by req_key.
    res_grp = queries.search_postings(db_path, query="forward deployed", group_by="company")
    assert res_grp["ok"] is True and res_grp["group_by"] == "company"
    assert len(res_grp["companies"]) == 1
    acme = res_grp["companies"][0]
    assert acme["company_key"] == "acme"
    assert acme["req_count"] == 2
    assert acme["sample"]["title"]
    assert len(acme["sample"]["snippet"]) <= 200

    # role_bucket filter distinguishes gtm vs eng.
    res_gtm = queries.search_postings(db_path, query="Snowflake", role_bucket="gtm")
    assert [i["company_key"] for i in res_gtm["items"]] == ["gamma"]


def test_hiring_trend_company_aliases_null_failures_and_ranking(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    _seed_hiring_db(db_path)

    # Lookup by ticker, name, and alias.
    for ref in ("ACME", "Acme Corp", "Acme AI", "acme"):
        res = queries.hiring_trend(db_path, company=ref, category="fde", granularity="day")
        assert res["ok"] is True and res["status"] == "ok", ref
        assert res["company"]["company_key"] == "acme"
        _assert_reading(res)
        assert res["series"][0]["category_active"] == 1
        assert res["series"][1]["category_active"] == 2

    # Weekly granularity.
    res_w = queries.hiring_trend(db_path, company="acme", granularity="week")
    assert res_w["ok"] is True and res_w["granularity"] == "week"
    assert len(res_w["series"]) == 3

    # Failed day returns null (not 0).
    res_fail = queries.hiring_trend(db_path, company="gamma", granularity="day")
    assert res_fail["ok"] is True
    day_fail = [d for d in res_fail["series"] if d["date"] == "2026-12-08"][0]
    assert day_fail["fetch_status"] == "rate_limited"
    assert day_fail["total_postings"] is None
    assert day_fail["active_reqs"] is None
    assert day_fail["opened_reqs"] is None
    assert day_fail["closed_reqs"] is None

    # Ranking window 2026-12-08 -> 2026-12-15:
    # - acme: 3 -> 3 (delta 0, complete both ends) -> ranked
    # - delta: 1 -> 1 (delta 0, complete both ends) -> ranked
    # - beta: switched source on 2026-12-08 (baseline in window) -> reset_or_switched, NOT ranked
    # - gamma: failed on 2026-12-08 -> incomplete, NOT ranked
    rank = queries.hiring_trend(db_path, start_date="2026-12-08", end_date="2026-12-15")
    assert rank["ok"] is True and rank["status"] == "ok"
    _assert_reading(rank)
    ranked_keys = [r["company_key"] for r in rank["ranked"]]
    assert set(ranked_keys) == {"acme", "delta"}
    assert "beta" not in ranked_keys
    assert "gamma" not in ranked_keys
    assert any(r["company_key"] == "beta" for r in rank["reset_or_switched"])
    gamma_inc = next(r for r in rank["incomplete"] if r["company_key"] == "gamma")
    assert gamma_inc["reason"] == "fetch_not_ok"


def test_vendor_prefix_splits_at_first_separator() -> None:
    assert queries.extract_vendor_prefix("vendor-verification:abc123==") == ("vendor", False)
    assert queries.extract_vendor_prefix("brevo-code:eeaec8a8") == ("brevo-code", False)
    assert queries.extract_vendor_prefix("https://status.example.com") is None
    assert queries.extract_vendor_prefix("include:spf.example.net") is None


def test_weekly_flows_skip_partial_days_and_baseline_resets() -> None:
    def day(d: str, opened: int | None, closed: int | None, *, complete: bool = True, reset: bool = False) -> dict:
        return {
            "date": d,
            "total_postings": 5,
            "active_reqs": 5,
            "opened_reqs": opened,
            "closed_reqs": closed,
            "baseline_reset": reset,
            "fetch_status": "ok",
            "mode": "full",
            "is_complete": complete,
            "category_counts": {},
        }

    # Monday is partial; Tuesday's complete snapshot counts the same opening again.
    week = [day("2026-12-14", 2, None, complete=False), day("2026-12-15", 1, 1)]
    out = queries._aggregate_weeks(week, category=None)
    assert (out[0]["opened_reqs"], out[0]["closed_reqs"]) == (1, 1)
    # A failed last day keeps the week's last good snapshot.
    failed = {**day("2026-12-20", None, None, complete=False), "fetch_status": "rate_limited", "active_reqs": None}
    out = queries._aggregate_weeks([*week, failed], category=None)
    assert (out[0]["snapshot_date"], out[0]["active_reqs"], out[0]["week_end"]) == ("2026-12-15", 5, "2026-12-20")
    # A partial day after the last complete one is still the week's latest snapshot.
    partial = {**day("2026-12-19", 1, None, complete=False), "total_postings": 7}
    out = queries._aggregate_weeks([*week, partial, failed], category=None)
    assert (out[0]["snapshot_date"], out[0]["total_postings"], out[0]["opened_reqs"]) == ("2026-12-19", 7, 1)
    out = queries._aggregate_weeks([*week, day("2026-12-16", 0, 0, reset=True)], category=None)
    assert out[0]["baseline_reset"] is True
    assert (out[0]["opened_reqs"], out[0]["closed_reqs"]) == (None, None)


def test_domain_vendor_changes_prefixes_dedupe_baseline_and_existing(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    conn = db.open_signals_db(db_path)
    try:
        domains.import_domain_pool(
            conn,
            [
                {"domain": "acme.com", "pool": "ai", "name": "Acme Corp", "ticker": "ACME"},
                {"domain": "acme.ai", "pool": "ai", "name": "Acme AI", "ticker": "ACME"},
                {"domain": "beta.io", "pool": "ai", "name": "Beta Inc"},
                {"domain": "beta-labs.io", "pool": "ai", "name": "Beta Inc"},
                {"domain": "solo.dev", "pool": "other", "name": ""},
            ],
            import_date="2026-10-01",
        )
        # Baseline scan (2026-10-01).
        domains.record_domain_scan(
            conn,
            domain="acme.com",
            scan_date="2026-10-01",
            status="ok",
            values=[
                '"v=spf1 include:_spf.google.com ~all"',
                '"v=DKIM1; k=rsa; p=ABC"',
                '"v=DMARC1; p=reject"',
                '"This domain does not send email."',
                '"google-site-verification=BASE123"',
                '"slack-domain-verification=BASE456"',
            ],
        )
        domains.record_domain_scan(conn, domain="acme.ai", scan_date="2026-10-01", status="ok", values=[])
        domains.record_domain_scan(conn, domain="beta.io", scan_date="2026-10-01", status="ok", values=[])
        domains.record_domain_scan(conn, domain="beta-labs.io", scan_date="2026-10-01", status="ok", values=[])
        domains.record_domain_scan(conn, domain="solo.dev", scan_date="2026-10-01", status="ok", values=[])

        # Follow-up scan (2026-12-15):
        # - ACME adds giga on BOTH acme.com and acme.ai (must count as 1 company!)
        # - ACME adds slack on acme.ai (already in baseline on acme.com -> NOT new!)
        # - Beta adds giga on beta.io and beta-labs.io (same name, no ticker -> 1 company!)
        # - solo.dev fails scan.
        domains.record_domain_scan(
            conn,
            domain="acme.com",
            scan_date="2026-12-15",
            status="ok",
            values=[
                '"v=spf1 include:_spf.google.com ~all"',
                '"google-site-verification=BASE123"',
                '"slack-domain-verification=BASE456"',
                '"giga-domain-verification-p1ztr7"',
            ],
        )
        domains.record_domain_scan(
            conn,
            domain="acme.ai",
            scan_date="2026-12-15",
            status="ok",
            values=[
                '"slack-domain-verification=SECOND789"',
                '"giga-domain-verification-q9w8e7"',
            ],
        )
        domains.record_domain_scan(
            conn,
            domain="beta.io",
            scan_date="2026-12-15",
            status="ok",
            values=['"giga-domain-verification-z1x2c3"'],
        )
        domains.record_domain_scan(
            conn,
            domain="beta-labs.io",
            scan_date="2026-12-15",
            status="ok",
            values=['"giga-domain-verification-m4n5b6"'],
        )
        domains.record_domain_scan(
            conn,
            domain="solo.dev",
            scan_date="2026-12-15",
            status="failed",
            values=[],
            error_detail="HTTP 503",
        )
    finally:
        conn.close()

    res = queries.domain_vendor_changes(db_path, window_days=91)
    assert res["ok"] is True and res["status"] == "ok"
    _assert_reading(res)
    assert res["baseline_date"] == "2026-10-01"
    assert res["latest_scan_date"] == "2026-12-15"
    assert res["ok_domains"] == 4
    assert res["failed_domains"] == 1
    by_prefix = {v["prefix"]: v for v in res["vendors"]}
    assert set(by_prefix.keys()) == {"giga"}
    giga = by_prefix["giga"]
    assert giga["random_suffix"] is True
    assert giga["new_company_count"] == 2
    assert giga["total_company_count"] == 2
    assert {c["company_key"] for c in giga["new_companies"]} == {"ACME", "beta inc"}
    assert "giga-domain-verification-" in giga["sample"]

    # include_existing=True returns baseline google & slack as well.
    res_ex = queries.domain_vendor_changes(db_path, include_existing=True)
    ex_prefixes = {v["prefix"] for v in res_ex["vendors"]}
    assert {"giga", "google", "slack"}.issubset(ex_prefixes)
    assert not any("spf" in p or "dkim" in p or "dmarc" in p for p in ex_prefixes)

    # History covers all of the company's domains and replaced values, whatever the output filter.
    res_narrow = queries.domain_vendor_changes(db_path, company="acme.ai")
    assert {v["prefix"] for v in res_narrow["vendors"]} == {"giga"}
    conn = db.open_signals_db(db_path)
    try:
        domains.record_domain_scan(
            conn,
            domain="acme.com",
            scan_date="2026-12-22",
            status="ok",
            values=['"google-site-verification=ROTATED"', '"giga-domain-verification-p1ztr7"'],
        )
    finally:
        conn.close()
    rotated = queries.domain_vendor_changes(db_path, window_days=91)
    assert {v["prefix"] for v in rotated["vendors"]} == {"giga"}

    # vendor lookup lists every company carrying the prefix, including baseline records.
    res_vendor = queries.domain_vendor_changes(db_path, vendor="goog")
    assert [v["prefix"] for v in res_vendor["vendors"]] == ["google"]
    assert len(res_vendor["vendors"][0]["companies"]) == res_vendor["vendors"][0]["total_company_count"] > 0

    # pool filter narrows to 'other'.
    res_pool = queries.domain_vendor_changes(db_path, pool="other", include_existing=True)
    assert res_pool["failed_domains"] == 1 and res_pool["ok_domains"] == 0


def test_vendor_history_joins_domains_when_only_one_has_a_ticker(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    conn = db.open_signals_db(db_path)
    try:
        domains.import_domain_pool(
            conn,
            [
                {"domain": "acme.com", "pool": "us", "name": "Acme Corp", "ticker": "ACME"},
                {"domain": "acme.ai", "pool": "private", "name": "Acme Corp"},
            ],
            import_date="2026-10-01",
        )
        for scan_date, com, ai in (
            ("2026-10-01", ['"cursor-domain-verification=one"'], []),
            ("2026-12-20", ['"cursor-domain-verification=one"'], ['"cursor-domain-verification=two"']),
        ):
            domains.record_domain_scan(conn, domain="acme.com", scan_date=scan_date, status="ok", values=com)
            domains.record_domain_scan(conn, domain="acme.ai", scan_date=scan_date, status="ok", values=ai)
    finally:
        conn.close()
    res = queries.domain_vendor_changes(db_path, vendor="cursor", window_days=30)
    vendor = res["vendors"][0]
    assert (vendor["new_company_count"], vendor["total_company_count"]) == (0, 1)


def test_missing_db_empty_tables_and_unknown_company(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist.sqlite3"
    for fn in (queries.hiring_trend, queries.search_postings, queries.domain_vendor_changes):
        res = fn(missing_path)
        assert res["ok"] is True and res["status"] == "missing_data"
        assert res.get("reason")
        _assert_reading(res)

    empty_path = tmp_path / "empty.sqlite3"
    db.open_signals_db(empty_path).close()
    for fn in (queries.hiring_trend, queries.search_postings, queries.domain_vendor_changes):
        res = fn(empty_path)
        assert res["ok"] is True and res["status"] == "missing_data"
        _assert_reading(res)

    seeded_path = tmp_path / "seeded.sqlite3"
    _seed_hiring_db(seeded_path)
    unk = queries.hiring_trend(seeded_path, company="NONEXISTENT")
    assert unk["ok"] is True and unk["status"] == "missing_data"
    assert "NONEXISTENT" in unk["reason"]
    unk_s = queries.search_postings(seeded_path, company="NONEXISTENT")
    assert unk_s["ok"] is True and unk_s["status"] == "missing_data"


def test_connector_declaration_transport_and_external_member_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. plugin.json + mcp.json declarations.
    clear_plugin_index_cache()
    idx = load_plugin_index(environ={}, builtin_roots=(REPO_ROOT / "plugins",), pre_claimed_servers=frozenset())
    decl = idx.get_by_bundle_name("dalton-company-signals")
    assert decl is not None and decl.is_valid
    assert decl.connector_tier == "research_host"
    assert decl.research_connector is not None
    assert decl.research_connector.route_id == "company-signals"
    assert decl.trusted_provenance_servers == ("dalton_company_signals",)
    assert len(decl.data_map) == 1 and decl.data_map[0].id == "company-signals"
    mcp_doc = json.loads((PLUGIN_DIR / "mcp.json").read_text(encoding="utf-8"))
    assert mcp_doc["mcpServers"]["dalton_company_signals"]["url"].endswith("/mcp/company-signals")

    # 2. connector_transport route registered.
    spec = importlib.util.spec_from_file_location("cs_transport_mod", TRANSPORT_PATH)
    assert spec is not None and spec.loader is not None
    transport_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(transport_mod)
    assert transport_mod.ROUTE_TO_DEDICATED_SERVER["company-signals"] == "dalton_company_signals"

    # 3. Connector metadata defaults.
    db_path = tmp_path / "signals.sqlite3"
    _seed_hiring_db(db_path)
    conn_obj = CompanySignalsConnector(db_path=db_path)
    assert conn_obj.external_readable is False
    assert [t["name"] for t in conn_obj.list_tools()] == [
        "hiring_trend",
        "search_postings",
        "domain_vendor_changes",
        "track_company",
    ]
    disabled = asyncio.run(
        conn_obj.call_tool("hiring_trend", {}, active_caps=frozenset())
    )
    assert disabled["ok"] is False and disabled["error_code"] == "capability_disabled"

    # 4. Registered on ResearchHostRuntime via shared_runtime & blocked for external callers.
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_DATA_TASKS_DATA_ROOT", str(tmp_path / "data_root"))
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
    cfg = ResearchHostConfig(
        data_root=tmp_path / "rh_data",
        mcp_token="mcp-tok-test",
        admin_token="admin-tok-test",
        profile=DeploymentProfile.EVERFLOW,
        extra_python_paths=[str(RESEARCH_RUNTIME_DIR)],
        environ=dict(os.environ),
    )
    rt = ResearchHostRuntime(cfg)
    assert "company-signals" in rt.registry.connectors
    rt.registry.connectors["company-signals"] = CompanySignalsConnector(db_path=db_path)
    app = create_app(runtime=rt)
    client = TestClient(app)

    from src.dalton.sandbox_caller_identity import sign_caller_token

    ext_tok = sign_caller_token(
        {"user": "user-ext", "workspace": "ws-1", "thread": "th-1", "tier": "external"},
        admin_token="admin-tok-test",
    )
    int_tok = sign_caller_token(
        {"user": "user-int", "workspace": "ws-1", "thread": "th-1", "tier": "internal"},
        admin_token="admin-tok-test",
    )
    assert ext_tok and int_tok
    ext_headers = {
        "Authorization": "Bearer mcp-tok-test",
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": ext_tok,
    }
    int_headers = {
        "Authorization": "Bearer mcp-tok-test",
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": int_tok,
    }
    ext_list = client.post(
        "/mcp/company-signals",
        headers=ext_headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert ext_list.status_code == 200
    assert ext_list.json()["result"]["tools"] == []

    ext_call = client.post(
        "/mcp/company-signals",
        headers=ext_headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "hiring_trend", "arguments": {}}},
    )
    assert ext_call.status_code == 200
    ext_payload = json.loads(ext_call.json()["result"]["content"][0]["text"])
    assert ext_payload.get("status") == "empty"
    assert "ranked" not in ext_payload

    int_list = client.post(
        "/mcp/company-signals",
        headers=int_headers,
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
    )
    assert int_list.status_code == 200
    assert {t["name"] for t in int_list.json()["result"]["tools"]} == {
        "hiring_trend",
        "search_postings",
        "domain_vendor_changes",
        "track_company",
    }

    int_call = client.post(
        "/mcp/company-signals",
        headers=int_headers,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "hiring_trend", "arguments": {"company": "ACME"}},
        },
    )
    assert int_call.status_code == 200
    int_payload = json.loads(int_call.json()["result"]["content"][0]["text"])
    assert int_payload["ok"] is True and int_payload["company"]["company_key"] == "acme"
