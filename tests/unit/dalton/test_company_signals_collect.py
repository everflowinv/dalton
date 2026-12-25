"""Offline unit tests for dalton_company_signals Step 1 (round 2)."""

from __future__ import annotations

import json
import sys
import zlib
from pathlib import Path
import urllib.error
from typing import Any
from unittest.mock import create_autospec

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "dalton_company_signals"
SEED_PATH = REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "company_signals_seed.yaml"

if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import cli  # noqa: E402
from company_signals import adapters, classify, db  # noqa: E402


def _write_seed(
    tmp_path: Path,
    companies: list[dict[str, Any]],
    *,
    categories: dict[str, Any] | None = None,
) -> Path:
    seed_file = tmp_path / "seed.yaml"
    payload = {
        "version": 1,
        "default_search_terms": ["alpha role"],
        "categories": categories or {},
        "companies": companies,
    }
    seed_file.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return seed_file


_ORIG_REQUEST = adapters._request
_ORIG_REQUEST_TEXT = adapters._request_text
_ORIG_FETCH = adapters.fetch


def _mock_request(monkeypatch: pytest.MonkeyPatch, fn: Any) -> Any:
    mock = create_autospec(_ORIG_REQUEST, side_effect=fn)
    monkeypatch.setattr(adapters, "_request", mock)
    return mock


def _mock_request_text(monkeypatch: pytest.MonkeyPatch, fn: Any) -> Any:
    mock = create_autospec(_ORIG_REQUEST_TEXT, side_effect=fn)
    monkeypatch.setattr(adapters, "_request_text", mock)
    return mock


def _mock_fetch(monkeypatch: pytest.MonkeyPatch, fn: Any) -> Any:
    mock = create_autospec(_ORIG_FETCH, side_effect=fn)
    monkeypatch.setattr(adapters, "fetch", mock)
    return mock


# ---------------------------------------------------------------------------
# Path resolution, plugin metadata & release checker registration
# ---------------------------------------------------------------------------


def test_resolve_signals_db_path_three_tiers(tmp_path: Path) -> None:
    data_root = tmp_path / "data-root"
    oc_root = tmp_path / "openclaw-root"

    assert (
        db.resolve_signals_db_path({"DALTON_DATA_TASKS_DATA_ROOT": str(data_root), "OPENCLAW_WORKSPACE": str(oc_root)})
        == data_root.resolve() / "company_signals" / "signals.sqlite3"
    )
    assert (
        db.resolve_signals_db_path({"OPENCLAW_WORKSPACE": str(oc_root)})
        == oc_root.resolve() / "company_signals" / "signals.sqlite3"
    )
    assert (
        db.resolve_signals_db_path({})
        == (REPO_ROOT / "var" / "dalton" / "openclaw-data" / "company_signals" / "signals.sqlite3").resolve()
    )
    assert (
        db.resolve_seed_path({"DALTON_DATA_TASKS_DATA_ROOT": str(data_root)})
        == data_root.resolve() / "scripts" / "company_signals_seed.yaml"
    )


def test_plugin_json_seed_contract_and_response_cap() -> None:
    manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "dalton-company-signals"
    assert manifest["extensions"]["ai.dalton"]["capability"] == "data_jobs"
    assert adapters.MAX_RESPONSE_BYTES == 80 * 1024 * 1024
    assert "capgemini" not in adapters.FETCHERS

    seed = yaml.safe_load(SEED_PATH.read_text(encoding="utf-8"))
    assert "source_universe_version" not in seed
    companies = {c["company_key"]: c for c in seed["companies"]}
    assert len(companies) >= 233
    assert all("tags" not in c for c in companies.values())
    assert companies["amazon-aws"]["source"]["url"].startswith("https://")
    assert companies["google"]["source"]["url"].startswith("https://")
    assert companies["hubspot"]["source"] == {"type": "greenhouse", "slug": "hubspotjobs"}
    assert companies["hightouch"]["source"] == {"type": "ashby", "slug": "hightouch-inc"}
    assert companies["thoughtworks"]["source"] == {"type": "ashby", "slug": "thoughtworks"}
    assert companies["gigs"]["source"] == {"type": "ashby", "slug": "gigs"}
    assert companies["defense-unicorns"]["source"] == {"type": "ashby", "slug": "defenseunicorns"}
    assert companies["norm-ai"]["source"] == {"type": "ashby", "slug": "norm"}
    assert companies["aircall"]["source"] == {"type": "greenhouse", "slug": "aircallioinc"}
    assert companies["beacon-software"]["source"] == {"type": "ashby", "slug": "beaconholdings"}
    assert companies["pryzm"]["name"] == "Belisar"
    assert "Pryzm" in companies["pryzm"]["aliases"]
    assert companies["pryzm"]["source"] == {"type": "ashby", "slug": "belisar"}
    assert companies["xai"]["source"]["slug"] == "spacex"
    assert companies["xai"]["source"]["metadata_filter"] == {"name": "Program", "contains": "SpaceXSI"}
    assert companies["anysphere-cursor"]["status"] == "inactive"
    assert companies["anysphere-cursor"]["status_note"] == "已并入 xAI"
    for c in companies.values():
        if c["status"] == "active":
            assert c["source"]["type"] in adapters.FETCHERS

    checker_text = (REPO_ROOT / "scripts" / "dalton" / "ops" / "check_core_release_package.py").read_text(
        encoding="utf-8"
    )
    assert '"plugins/dalton_company_signals"' in checker_text


# ---------------------------------------------------------------------------
# Per-platform parser & completeness tests (synthetic payloads, zero network)
# ---------------------------------------------------------------------------


def test_missing_posting_id_is_empty_string() -> None:
    rec = adapters._p(None, "Role", "Remote", "https://example.test/1")
    assert rec["id"] == ""


def test_parse_greenhouse_metadata_filter_and_meta_total_check(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "jobs": [
            {
                "id": 101,
                "title": "Systems Engineer",
                "location": {"name": "Austin, TX"},
                "absolute_url": "https://example.test/gh/101",
                "updated_at": "2026-12-01T00:00:00Z",
                "departments": [{"name": "Core"}],
                "metadata": [{"name": "Program", "value": "UnitX"}],
                "content": "&lt;p&gt;Build &amp; deploy systems.&lt;/p&gt;",
            },
            {
                "id": 102,
                "title": "Other Engineer",
                "location": {"name": "Remote"},
                "absolute_url": "https://example.test/gh/102",
                "metadata": [{"name": "Program", "value": "OtherUnit"}],
                "content": "<p>Ignore me</p>",
            },
        ],
        "meta": {"total": 2},
    }
    _mock_request(monkeypatch, lambda *a, **kw: payload)
    rows, meta = adapters.fetch(
        {"type": "greenhouse", "slug": "acme", "metadata_filter": {"name": "Program", "contains": "UnitX"}}
    )
    assert meta == {"total_postings": 1, "total_basis": "exact", "mode": "full", "is_complete": True, "truncated": False}
    assert len(rows) == 1 and rows[0]["id"] == "101" and rows[0]["department"] == "Core"
    assert rows[0]["body"] == "Build & deploy systems."

    # meta.total mismatch marks response incomplete
    payload_short = {**payload, "meta": {"total": 5}}
    _mock_request(monkeypatch, lambda *a, **kw: payload_short)
    _rows2, meta2 = adapters.fetch({"type": "greenhouse", "slug": "acme"})
    assert meta2["is_complete"] is False and meta2["truncated"] is True


def test_parse_lever(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = [
        {
            "id": "lv-1",
            "text": "Platform Engineer",
            "hostedUrl": "https://example.test/lv/1",
            "createdAt": 1700000000,
            "categories": {"location": "NYC", "team": "Infra"},
            "descriptionPlain": "Manage clusters.",
        }
    ]
    _mock_request(monkeypatch, lambda *a, **kw: payload)
    rows, meta = adapters.fetch({"type": "lever", "slug": "acme"})
    assert meta["is_complete"] is True and meta["mode"] == "full"
    assert rows[0]["department"] == "Infra" and rows[0]["body"] == "Manage clusters."


def test_parse_ashby(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "jobs": [
            {
                "id": "ab-1",
                "title": "Product Engineer",
                "location": "SF",
                "jobUrl": "https://example.test/ab/1",
                "publishedAt": "2026-12-01",
                "department": "Product",
                "descriptionHtml": "<div>Ship features.</div>",
            }
        ]
    }
    _mock_request(monkeypatch, lambda *a, **kw: payload)
    rows, meta = adapters.fetch({"type": "ashby", "slug": "acme"})
    assert meta["is_complete"] is True and meta["mode"] == "full"
    assert rows[0]["body"] == "Ship features."


def test_parse_smartrecruiters_completeness(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_complete(url: str, *a: Any, **kw: Any) -> dict[str, Any]:
        return {
            "totalFound": 1,
            "content": [
                {
                    "id": "sr-1",
                    "name": "Data Engineer",
                    "location": {"city": "Berlin", "country": "de"},
                    "department": {"label": "Data"},
                    "releasedDate": "2026-12-01",
                    "jobAd": {"sections": {"jobDescription": {"text": "<p>ETL pipelines</p>"}}},
                }
            ],
        }

    _mock_request(monkeypatch, fake_complete)
    rows, meta = adapters.fetch({"type": "smartrecruiters", "slug": "acme"})
    assert meta["is_complete"] is True and meta["total_postings"] == 1
    assert rows[0]["location"] == "Berlin, de" and rows[0]["body"] == "ETL pipelines"

    # Short page before reaching totalFound must be marked incomplete
    def fake_short(url: str, *a: Any, **kw: Any) -> dict[str, Any]:
        return {
            "totalFound": 3,
            "content": [{"id": "sr-1", "name": "Data Engineer"}],
        }

    _mock_request(monkeypatch, fake_short)
    rows_short, meta_short = adapters.fetch({"type": "smartrecruiters", "slug": "acme", "page_size": 10})
    assert len(rows_short) == 1
    assert meta_short["is_complete"] is False and meta_short["truncated"] is True


def test_parse_recruitee(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "offers": [
            {
                "id": 9,
                "title": "QA Lead",
                "city": "Paris",
                "careers_url": "https://example.test/rc/9",
                "department": "Quality",
                "description": "<p>Test apps.</p>",
                "requirements": "<p>Python.</p>",
            }
        ]
    }
    _mock_request(monkeypatch, lambda *a, **kw: payload)
    rows, meta = adapters.fetch({"type": "recruitee", "slug": "acme"})
    assert meta["is_complete"] is True and rows[0]["body"] == "Test apps. Python."


def test_parse_breezy(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = [
        {
            "id": "bz-1",
            "name": "Support Engineer",
            "location": {"name": "Remote"},
            "url": "https://example.test/bz/1",
            "department": "Support",
            "description": "<p>Help users.</p>",
        }
    ]
    _mock_request(monkeypatch, lambda *a, **kw: payload)
    rows, meta = adapters.fetch({"type": "breezy", "slug": "acme"})
    assert meta["is_complete"] is True and rows[0]["body"] == "Help users."


def test_parse_sitemap_completeness_unescape_and_index(monkeypatch: pytest.MonkeyPatch) -> None:
    xml_ok = """
    <urlset>
      <url><loc>https://jobs.example.test/jobs/jbr0002160/senior-alpha-engineer/?a=1&amp;b=2</loc></url>
    </urlset>
    """
    _mock_request_text(monkeypatch, lambda *a, **kw: xml_ok)
    rows, meta = adapters.fetch(
        {
            "type": "sitemap",
            "url": "https://jobs.example.test/sitemap.xml",
            "job_pattern": r"jobs\.example\.test/jobs/(?P<id>[a-zA-Z0-9]+)/(?P<slug>[^/?]+)",
        }
    )
    assert meta["is_complete"] is True and meta["total_basis"] == "sitemap"
    assert rows[0]["id"] == "jbr0002160"
    assert rows[0]["url"] == "https://jobs.example.test/jobs/jbr0002160/senior-alpha-engineer/?a=1&b=2"

    # Missing </urlset> => incomplete
    xml_truncated = "<urlset><url><loc>https://example.test/careers/staff-role</loc></url>"
    _mock_request_text(monkeypatch, lambda *a, **kw: xml_truncated)
    rows_t, meta_t = adapters.fetch(
        {
            "type": "sitemap",
            "url": "https://example.test/sitemap.xml",
            "job_pattern": r"example\.test/careers/(?P<slug>[^/?#]+)/?$",
        }
    )
    assert len(rows_t) == 1 and meta_t["is_complete"] is False and meta_t["total_postings"] is None

    # <sitemapindex> => incomplete
    xml_index = "<sitemapindex><sitemap><loc>https://example.test/sub.xml</loc></sitemap></sitemapindex>"
    _mock_request_text(monkeypatch, lambda *a, **kw: xml_index)
    rows_i, meta_i = adapters.fetch(
        {
            "type": "sitemap",
            "url": "https://example.test/sitemap.xml",
            "job_pattern": r"example\.test/careers/(?P<slug>[^/?#]+)/?$",
        }
    )
    assert rows_i == [] and meta_i["is_complete"] is False and meta_i["total_postings"] is None


def test_parse_workday_rate_limit_short_page_and_missing_field(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    sleeps: list[float] = []
    seen_offsets: list[tuple[str, int]] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    def fake_req(url: str, data: bytes | None = None, **kw: Any) -> dict[str, Any]:
        limiter = kw.get("rate_limiter")
        if limiter is not None:
            limiter.wait()
        body = json.loads((data or b"{}").decode("utf-8"))
        term = body.get("searchText", "")
        offset = int(body.get("offset", 0))
        if term == "":
            return {
                "total": 2000,
                "facets": [{"facetParameter": "timeType", "values": [{"count": 1500}, {"count": 1200}]}],
                "jobPostings": [],
            }
        seen_offsets.append((term, offset))
        return {
            "total": 1,
            "jobPostings": [
                {
                    "title": f"{term} role",
                    "externalPath": f"/job/{term}/R{offset}",
                    "locationsText": "Boston",
                    "bulletFields": [f"R-{term}-{offset}"],
                }
            ],
        }

    _mock_request(monkeypatch, fake_req)
    limiter = adapters.RateLimiter(2.5, clock=fake_clock, sleeper=fake_sleep)
    rows, meta = adapters.fetch(
        {"type": "workday", "host": "ex.wd1.myworkdayjobs.com", "tenant": "ex", "site": "Careers"},
        default_search_terms=["termA", "termB"],
        rate_limiter=limiter,
    )
    assert meta["total_postings"] == 2700 and meta["total_basis"] == "facet_sum"
    # Short page (<20) stops pagination immediately per term.
    assert seen_offsets == [("termA", 0), ("termB", 0)]
    assert len(rows) == 2
    assert sleeps and all(s == pytest.approx(2.5) for s in sleeps)

    # HTTP 200 missing jobPostings raises parse_error instead of returning empty page.
    _mock_request(monkeypatch, lambda *a, **kw: {"total": 0})
    with pytest.raises(adapters.SourceError) as exc_info:
        adapters.fetch(
            {"type": "workday", "host": "ex.wd1.myworkdayjobs.com", "tenant": "ex", "site": "Careers"},
            default_search_terms=["termA"],
            rate_limiter=adapters.RateLimiter(0.0),
        )
    assert exc_info.value.fetch_status == "parse_error"


def test_search_pager_resets_streak_per_term(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []

    def fake_req(url: str, data: bytes | None = None, **kw: Any) -> dict[str, Any]:
        body = json.loads((data or b"{}").decode("utf-8"))
        kw_val = body["keywords"]
        frm = int(body["from"])
        if not kw_val:
            return {"refineSearch": {"totalHits": 100, "data": {"jobs": [{"jobId": "p0"}]}}}
        calls.append((kw_val, frm))
        if kw_val == "first":
            return {
                "refineSearch": {
                    "totalHits": 4,
                    "data": {"jobs": [{"jobId": f"f-{frm}", "title": "unrelated"}]},
                }
            }
        return {
            "refineSearch": {
                "totalHits": 1,
                "data": {"jobs": [{"jobId": "s-0", "title": "target match"}]},
            }
        }

    _mock_request(monkeypatch, fake_req)
    rows, _meta = adapters.fetch(
        {"type": "phenom", "host": "jobs.example.test", "page_size": 1, "max_pages": 5},
        is_relevant=lambda title: "target" in title,
        default_search_terms=["first", "second"],
    )
    # "first" stops after 2 irrelevant pages, then "second" starts fresh with streak=0.
    assert ("first", 0) in calls and ("first", 1) in calls and ("first", 2) not in calls
    assert ("second", 0) in calls
    assert any(r["id"] == "s-0" for r in rows)


def test_parse_phenom(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_req(url: str, data: bytes | None = None, **kw: Any) -> dict[str, Any]:
        body = json.loads((data or b"{}").decode("utf-8"))
        if not body["keywords"]:
            return {"refineSearch": {"totalHits": 42, "data": {"jobs": [{"jobId": "p0"}]}}}
        return {
            "refineSearch": {
                "totalHits": 1,
                "data": {
                    "jobs": [
                        {
                            "jobId": "p1",
                            "reqId": "REQ-1",
                            "title": "Alpha Architect",
                            "cityStateCountry": "Denver, US",
                            "applyUrl": "https://example.test/p/1",
                            "description": "<p>Design systems.</p>",
                        }
                    ]
                },
            }
        }

    _mock_request(monkeypatch, fake_req)
    rows, meta = adapters.fetch({"type": "phenom", "host": "jobs.example.test"}, default_search_terms=["alpha"])
    assert meta["total_postings"] == 42 and meta["mode"] == "search" and meta["is_complete"] is False
    assert rows[0]["id"] == "REQ-1" and rows[0]["body"] == "Design systems."


def test_parse_avature_new_class_and_cap_999(monkeypatch: pytest.MonkeyPatch) -> None:
    html_all = """
    <article class="article article__content--result" data-total="999">
      <a href="/en_US/careers/JobDetail/Alpha-Engineer/7788">Alpha Engineer</a>
      <div class="article__header__text__subtitle">Chicago</div>
    </article>
    """
    html_kw = """
    <article class="article article__content--result" data-total="1">
      <a href="https://apply.example.test/en_US/careers/JobDetail/Alpha-Engineer/7788">Alpha Engineer</a>
      <div class="article__header__text__subtitle">Chicago</div>
    </article>
    """
    _mock_request_text(
        monkeypatch,
        lambda url, **kw: html_all if "alpha" not in url else html_kw,
    )
    rows, meta = adapters.fetch(
        {"type": "avature", "host": "apply.example.test", "locale": "en_US"},
        default_search_terms=["alpha"],
    )
    assert meta["total_postings"] == 999 and meta["total_basis"] == "capped" and meta["is_complete"] is False
    assert rows[0]["id"] == "7788" and rows[0]["location"] == "Chicago"


def test_parse_successfactors(monkeypatch: pytest.MonkeyPatch) -> None:
    html = (
        '<span class="paginationLabel">Results <b>1-1</b> of <b>1</b></span>'
        '<a href="/job/Alpha-Engineer/555/">Alpha Engineer</a>'
    )
    _mock_request_text(monkeypatch, lambda *a, **kw: html)
    rows, meta = adapters.fetch({"type": "successfactors", "host": "jobs.example.test"}, default_search_terms=["alpha"])
    assert meta["total_postings"] == 1 and meta["is_complete"] is False and rows[0]["id"] == "555"


def test_parse_amazon_with_seed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "hits": 99,
        "jobs": [
            {
                "id_icims": "amz-1",
                "title": "Alpha Builder",
                "normalized_location": "Seattle, WA",
                "job_path": "/en/jobs/amz-1",
                "description": "<p>Build cloud.</p>",
            }
        ],
    }
    _mock_request(monkeypatch, lambda *a, **kw: payload)
    rows, meta = adapters.fetch(
        {
            "type": "amazon",
            "url": "https://jobs.example.test/search.json",
            "job_url_base": "https://jobs.example.test",
        },
        default_search_terms=["alpha"],
    )
    assert meta["total_postings"] is None and meta["is_complete"] is False
    assert rows[0]["id"] == "amz-1" and rows[0]["url"] == "https://jobs.example.test/en/jobs/amz-1"


def test_parse_oracle_hcm(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_req(url: str, **kw: Any) -> dict[str, Any]:
        if "limit=1," in url:
            return {"items": [{"TotalJobsCount": 5, "requisitionList": []}]}
        return {
            "items": [
                {
                    "TotalJobsCount": 1,
                    "requisitionList": [
                        {
                            "Id": "ora-1",
                            "Title": "Alpha Consultant",
                            "PrimaryLocation": "London",
                            "ShortDescriptionStr": "<p>Advise clients.</p>",
                        }
                    ],
                }
            ]
        }

    _mock_request(monkeypatch, fake_req)
    rows, meta = adapters.fetch({"type": "oracle_hcm", "host": "hcm.example.test"}, default_search_terms=["alpha"])
    assert meta["total_postings"] == 5 and meta["is_complete"] is False
    assert rows[0]["id"] == "ora-1" and rows[0]["body"] == "Advise clients."


def test_parse_google_careers_with_seed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    html = (
        '<span class="SWhIm">123</span>'
        '<a class="WpHeLc foo" href="jobs/results/999-alpha-eng?q=x" aria-label="Learn more about Alpha Eng"></a>'
        '<p class="l103df">Place | Mountain View, CA</p>'
    )
    _mock_request_text(monkeypatch, lambda *a, **kw: html)
    rows, meta = adapters.fetch(
        {"type": "google_careers", "url": "https://careers.example.test/jobs/results/"},
        default_search_terms=["alpha"],
    )
    assert meta["total_postings"] == 123 and meta["is_complete"] is False
    assert rows[0]["id"] == "999" and rows[0]["location"] == "Mountain View, CA"


# ---------------------------------------------------------------------------
# Storage rules: dedup, idempotency, diff vs last_full_ok_date, switch, zero
# ---------------------------------------------------------------------------


def test_body_dedup_change_and_same_day_idempotency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "signals.sqlite3"
    seed_path = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "greenhouse", "slug": "acme"}}],
    )
    day_bodies = {
        "d1": [
            {"id": "1", "title": "Role A", "body": "Shared body text"},
            {"id": "2", "title": "Role B", "body": "Shared body text"},
        ],
        "d2": [
            {"id": "1", "title": "Role A", "body": "Updated body text"},
            {"id": "2", "title": "Role B", "body": "Shared body text"},
        ],
    }
    calls = [0]
    current = ["d1"]

    def fake_fetch(source: Any, is_relevant: Any = None, **kw: Any):
        calls[0] += 1
        rows = day_bodies[current[0]]
        return rows, {"total_postings": len(rows), "total_basis": "exact", "mode": "full", "is_complete": True}

    _mock_fetch(monkeypatch, fake_fetch)

    summary1, rc1 = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-23")
    assert rc1 == 0 and summary1["status_counts"]["ok"] == 1 and calls[0] == 1

    summary1_dup, rc1_dup = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-23")
    assert rc1_dup == 0 and summary1_dup["status_counts"]["skipped"] == 1 and calls[0] == 1

    conn = db.open_signals_db(db_path, read_only=True)
    assert conn.execute("SELECT COUNT(*) FROM job_descriptions").fetchone()[0] == 1
    row1 = conn.execute("SELECT body_sha256, body_updated_date FROM postings WHERE external_id = '1'").fetchone()
    row2 = conn.execute("SELECT body_sha256, body_updated_date FROM postings WHERE external_id = '2'").fetchone()
    assert row1["body_sha256"] == row2["body_sha256"]
    assert zlib.decompress(conn.execute("SELECT body_zlib FROM job_descriptions").fetchone()[0]).decode("utf-8") == "Shared body text"
    conn.close()

    current[0] = "d2"
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-24")

    conn = db.open_signals_db(db_path, read_only=True)
    assert conn.execute("SELECT COUNT(*) FROM job_descriptions").fetchone()[0] == 2
    p1 = conn.execute("SELECT body_sha256, body_updated_date FROM postings WHERE external_id = '1'").fetchone()
    p2 = conn.execute("SELECT body_sha256, body_updated_date FROM postings WHERE external_id = '2'").fetchone()
    assert p1["body_updated_date"] == "2026-12-24" and p1["body_sha256"] != row1["body_sha256"]
    assert p2["body_updated_date"] == "2026-12-23" and p2["body_sha256"] == row2["body_sha256"]
    conn.close()


def test_opened_closed_compared_strictly_to_last_full_ok_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "signals.sqlite3"
    seed_path = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "greenhouse", "slug": "acme"}}],
    )
    script = [
        # Day 1 (full baseline): A, B
        ([{"id": "A", "title": "Role A"}, {"id": "B", "title": "Role B"}], True),
        # Day 2 (incomplete): sees transient X and persistent Y
        ([{"id": "A", "title": "Role A"}, {"id": "X", "title": "Role X"}, {"id": "Y", "title": "Role Y"}], False),
        # Day 3 (full): A and Y remain; B vanished (closed=1); X vanished (marked closed, NOT counted in closed_reqs!)
        ([{"id": "A", "title": "Role A"}, {"id": "Y", "title": "Role Y"}], True),
    ]

    def fake_fetch(*a: Any, **kw: Any):
        rows, complete = script.pop(0)
        return rows, {"total_postings": len(rows), "total_basis": "exact", "mode": "full", "is_complete": complete}

    _mock_fetch(monkeypatch, fake_fetch)
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-20")
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-21")
    s3, _ = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-22")

    assert s3["opened_reqs"] == 1  # Y only (X is closed)
    assert s3["closed_reqs"] == 1  # B only (X appeared only on incomplete day)

    conn = db.open_signals_db(db_path, read_only=True)
    x_row = conn.execute("SELECT ended_reason FROM postings WHERE external_id = 'X'").fetchone()
    b_row = conn.execute("SELECT ended_reason FROM postings WHERE external_id = 'B'").fetchone()
    assert x_row["ended_reason"] == "closed" and b_row["ended_reason"] == "closed"
    conn.close()


def test_second_location_and_missing_id_do_not_change_opened_or_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "signals.sqlite3"
    seed_path = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "greenhouse", "slug": "acme"}}],
    )
    script = [
        [{"id": "A", "title": "Engineer", "location": "NYC"}],
        # Same requisition listed in a second location: not a new opening.
        [{"id": "A", "title": "Engineer", "location": "NYC"}, {"id": "A2", "title": "Engineer", "location": "London"}],
        # A posting without an ID makes the day incomplete: nothing is closed.
        [{"id": "", "title": "Engineer", "location": "NYC"}],
    ]

    def fake_fetch(*a: Any, **kw: Any):
        rows = script.pop(0)
        return rows, {"total_postings": len(rows), "total_basis": "exact", "mode": "full", "is_complete": True}

    _mock_fetch(monkeypatch, fake_fetch)
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-20")
    s2, _ = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-21")
    assert (s2["opened_reqs"], s2["closed_reqs"]) == (0, 0)
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-22")

    conn = db.open_signals_db(db_path, read_only=True)
    assert conn.execute("SELECT COUNT(*) FROM postings WHERE ended_reason IS NOT NULL").fetchone()[0] == 0
    day3 = conn.execute("SELECT is_complete FROM company_daily WHERE poll_date = '2026-12-22'").fetchone()
    assert day3["is_complete"] == 0
    conn.close()


def test_source_switch_clears_state_inactive_restore_and_same_day_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "signals.sqlite3"
    seed_v1 = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "greenhouse", "slug": "old"}}],
    )
    _mock_fetch(
        monkeypatch,
        lambda *a, **kw: (
            [{"id": "o1", "title": "Role One"}],
            {"total_postings": 1, "total_basis": "exact", "mode": "full", "is_complete": True},
        ),
    )
    cli.run_collect(db_path=db_path, seed_path=seed_v1, poll_date="2026-12-20")

    # Switch to inactive, then restore on a new source: must behave as a source switch.
    seed_inactive = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "inactive", "status_note": "paused", "source": {"type": "ashby", "slug": "new"}}],
    )
    cli.run_collect(db_path=db_path, seed_path=seed_inactive, poll_date="2026-12-20")

    seed_v2 = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "ashby", "slug": "new"}}],
    )
    _mock_fetch(
        monkeypatch,
        lambda *a, **kw: (
            [{"id": "n1", "title": "Role New"}],
            {"total_postings": 2, "total_basis": "exact", "mode": "search", "is_complete": False},
        ),
    )
    # Same date as old-source ok: must NOT skip because source_id changed!
    s_same_day, _ = cli.run_collect(db_path=db_path, seed_path=seed_v2, poll_date="2026-12-20")
    assert s_same_day["status_counts"]["ok"] == 1
    assert s_same_day["closed_reqs"] == 0

    conn = db.open_signals_db(db_path, read_only=True)
    old_row = conn.execute("SELECT ended_reason FROM postings WHERE external_id = 'o1'").fetchone()
    daily_inc = conn.execute("SELECT opened_reqs, closed_reqs FROM company_daily WHERE poll_date = '2026-12-20'").fetchone()
    assert old_row["ended_reason"] == "source_switched"
    assert daily_inc["opened_reqs"] is None and daily_inc["closed_reqs"] is None
    conn.close()

    # Check direct switch clears last_ok_total and last_ok_date before next fetch.
    conn_w = db.open_signals_db(db_path)
    db.sync_seed_companies(
        conn_w,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "lever", "slug": "v3"}}],
    )
    comp = conn_w.execute(
        "SELECT baseline_pending, last_ok_total, last_ok_date, last_full_ok_date FROM companies WHERE company_key = 'acme'"
    ).fetchone()
    assert comp["baseline_pending"] == 1
    assert comp["last_ok_total"] is None
    assert comp["last_ok_date"] is None
    assert comp["last_full_ok_date"] is None
    conn_w.close()


def test_mid_pagination_failure_keeps_partial_postings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "signals.sqlite3"
    seed_path = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "greenhouse", "slug": "acme"}}],
    )

    def fail_partial(*a: Any, **kw: Any):
        raise adapters.SourceError(
            "HTTP 502 on page 2",
            fetch_status="http_error",
            http_status=502,
            partial_postings=[{"id": "p1", "title": "Seen Role", "body": "partial body"}],
        )

    _mock_fetch(monkeypatch, fail_partial)
    s, rc = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-23")
    assert rc == 1 and s["status_counts"]["http_error"] == 1

    conn = db.open_signals_db(db_path, read_only=True)
    p = conn.execute("SELECT external_id, last_seen_date, ended_reason FROM postings").fetchone()
    d = conn.execute("SELECT fetch_status, is_complete FROM company_daily WHERE poll_date = '2026-12-23'").fetchone()
    assert p["external_id"] == "p1" and p["last_seen_date"] == "2026-12-23" and p["ended_reason"] is None
    assert d["fetch_status"] == "http_error" and d["is_complete"] == 0
    conn.close()


def test_suspect_zero_rules_and_incomplete_zero_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "signals.sqlite3"
    seed_path = _write_seed(
        tmp_path,
        [{"company_key": "acme", "name": "Acme", "status": "active", "source": {"type": "greenhouse", "slug": "acme"}}],
    )
    _mock_fetch(
        monkeypatch,
        lambda *a, **kw: (
            [{"id": "1", "title": "Role 1"}, {"id": "2", "title": "Role 2"}],
            {"total_postings": 2, "total_basis": "exact", "mode": "full", "is_complete": True},
        ),
    )
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-01")

    # Incomplete zero response does NOT advance consecutive_zero_days.
    _mock_fetch(
        monkeypatch,
        lambda *a, **kw: ([], {"total_postings": 0, "total_basis": "none", "mode": "full", "is_complete": False}),
    )
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-02")
    conn = db.open_signals_db(db_path, read_only=True)
    assert conn.execute("SELECT consecutive_zero_days FROM companies WHERE company_key = 'acme'").fetchone()[0] == 0
    conn.close()

    # Complete zero days 1..6 (same-day repeat does not double-increment).
    _mock_fetch(
        monkeypatch,
        lambda *a, **kw: ([], {"total_postings": 0, "total_basis": "exact", "mode": "full", "is_complete": True}),
    )
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-03")
    s_rep, _ = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-03")
    assert s_rep["status_counts"]["suspect_zero"] == 1
    conn = db.open_signals_db(db_path, read_only=True)
    assert conn.execute("SELECT consecutive_zero_days FROM companies WHERE company_key = 'acme'").fetchone()[0] == 1
    conn.close()

    # Rate limit keeps counter intact.
    def raise_429(*a: Any, **kw: Any):
        raise adapters.SourceError("HTTP 429", fetch_status="rate_limited", http_status=429)

    _mock_fetch(monkeypatch, raise_429)
    cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-04")
    conn = db.open_signals_db(db_path, read_only=True)
    assert conn.execute("SELECT consecutive_zero_days FROM companies WHERE company_key = 'acme'").fetchone()[0] == 1
    conn.close()

    _mock_fetch(
        monkeypatch,
        lambda *a, **kw: ([], {"total_postings": 0, "total_basis": "exact", "mode": "full", "is_complete": True}),
    )
    for d in ("2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08", "2026-12-09"):
        s, _ = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date=d)
        assert s["status_counts"]["suspect_zero"] == 1

    # Day 7 confirms true zero and closes postings.
    s7, rc7 = cli.run_collect(db_path=db_path, seed_path=seed_path, poll_date="2026-12-10")
    assert rc7 == 0 and s7["status_counts"]["ok"] == 1 and s7["closed_reqs"] == 2


def test_single_failure_isolation_and_stderr_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "signals.sqlite3"
    seed_path = _write_seed(
        tmp_path,
        [
            {"company_key": "good", "name": "Good", "status": "active", "source": {"type": "greenhouse", "slug": "good"}},
            {"company_key": "bad", "name": "Bad", "status": "active", "source": {"type": "ashby", "slug": "bad"}},
        ],
    )
    # Corrupt source_config_json for "bad" after initial sync to prove _fetch_one isolates prep/config errors too.
    conn = db.open_signals_db(db_path)
    db.sync_seed_companies(
        conn,
        [
            {"company_key": "good", "name": "Good", "status": "active", "source": {"type": "greenhouse", "slug": "good"}},
            {"company_key": "bad", "name": "Bad", "status": "active", "source": {"type": "ashby", "slug": "bad"}},
        ],
    )
    conn.close()

    def fake_fetch(source: dict[str, Any], is_relevant: Any = None, **kw: Any):
        if source.get("slug") == "bad":
            raise adapters.SourceError("HTTP 500", fetch_status="http_error", http_status=500)
        return (
            [{"id": "1", "title": "Engineer"}],
            {"total_postings": 1, "total_basis": "exact", "mode": "full", "is_complete": True},
        )

    _mock_fetch(monkeypatch, fake_fetch)
    rc = cli.main(["collect", "--json", "--db", str(db_path), "--seed", str(seed_path), "--date", "2026-12-23"])
    captured = capsys.readouterr()
    assert rc == 0
    stdout_lines = [ln for ln in captured.out.splitlines() if ln.strip()]
    stderr_lines = [ln for ln in captured.err.splitlines() if ln.strip()]
    assert len(stdout_lines) == 1
    payload = json.loads(stdout_lines[0])
    assert payload["status_counts"]["ok"] == 1 and payload["status_counts"]["http_error"] == 1
    assert len(stderr_lines) == 2

    # Direct _fetch_one check with malformed JSON config must return failure dict instead of raising.
    bad_res = cli._fetch_one(
        {"company_key": "corrupt", "source_id": "x:1", "source_config_json": "{not-json"},
        categories={},
        default_search_terms=(),
        rate_limiter=None,
    )
    assert bad_res["ok"] is False and bad_res["fetch_status"] == "parse_error"


def test_classification_rules_from_repo_seed() -> None:
    seed = yaml.safe_load(SEED_PATH.read_text(encoding="utf-8"))
    tax_cfg = next(iter(seed["categories"].values()))
    tax = classify.Taxonomy(tax_cfg)

    assert tax.classify("Forward Deployed Software Engineer", "palantir")["counted"] is True
    assert tax.classify("Deployed AI Engineer", "anduril")["tier"] == "1a"
    assert tax.classify("Deployment Strategist, Defense", "palantir")["tier"] == "1a"
    assert tax.classify("Deployment Engineer", "openai") == {
        "tier": "1b",
        "counted": True,
        "excluded_by": None,
        "decision": "accept",
    }
    assert tax.classify("Deployment Engineer", "google")["counted"] is False
    assert tax.classify("Deployment Engineer", "unknown-co")["decision"] == "pending"
    assert tax.classify("Cloud Deployment Engineer, Data Center", "openai")["decision"] == "excluded"
    assert tax.classify("Solutions Architect", "databricks")["tier"] == "2"
    assert tax.classify("Backend Engineer - Remote", "acme")["tier"] is None
    assert classify.normalize_title("Backend Engineer - Remote") == "backend engineer"
    assert classify.req_key("db", "Sr. Role - NYC", "Field") == classify.req_key("db", "Sr. Role - London", "Field")


@pytest.mark.parametrize(
    ("code", "headers", "expected"),
    [(429, {}, [10.0, 20.0]), (429, {"Retry-After": "7"}, [7.0, 7.0]), (503, {}, [1.0, 2.0])],
)
def test_rate_limited_host_gets_a_longer_pause_than_a_server_error(
    monkeypatch: pytest.MonkeyPatch, code: int, headers: dict[str, str], expected: list[float]
) -> None:
    def refuse(req: Any, timeout: int = 0) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, "refused", headers, None)

    monkeypatch.setattr(adapters.urllib.request, "urlopen", refuse)
    sleeps: list[float] = []
    with pytest.raises(adapters.SourceError):
        adapters._http_read("https://jobs.example/x", sleeper=sleeps.append)
    assert sleeps == expected
