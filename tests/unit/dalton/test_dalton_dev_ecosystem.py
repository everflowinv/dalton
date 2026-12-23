"""Offline unit tests for `plugins/dalton_dev_ecosystem/` and shared GitHub helpers."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from plugins.dalton_dev_ecosystem import dalton_dev_ecosystem_mcp_server as srv
from plugins.dalton_dev_ecosystem import github_collector as gc
from scripts.dalton.ai_finance import ai_finance_github_momentum as momentum
from src.dalton.plugin_loader import clear_plugin_index_cache, load_plugin_index
from src.dalton.provenance.declared_sources import expand_declared_sources
from src.dalton.sandbox_mcp_sidecars import MCP_SERVER_SIDECAR_FILES

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXED_NOW = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
FIXED_TODAY = date(2026, 12, 23)


def _star_weeks(through: date, *, num_weeks: int = 5, daily_count: int = 100) -> list[dict[str, object]]:
    start = through - timedelta(days=7 * num_weeks - 8)
    weeks = []
    for index in range(num_weeks):
        week_start = start + timedelta(days=7 * index)
        counts = [daily_count if (week_start + timedelta(days=offset)) <= through else 0 for offset in range(7)]
        stamp = datetime(week_start.year, week_start.month, week_start.day, tzinfo=timezone.utc)
        weeks.append({"week": int(stamp.timestamp()), "days": counts, "total": sum(counts)})
    return weeks


def test_npm_scoped_packages_exclude_utc_today_and_compute_shares_when_aligned() -> None:
    requested_urls: list[str] = []

    def fake_fetch(url: str) -> dict[str, object]:
        requested_urls.append(url)
        if "%2Fcodex" in url:
            return {
                "package": "@openai/codex",
                "downloads": [
                    {"day": "2026-12-20", "downloads": 100},
                    {"day": "2026-12-21", "downloads": 150},
                    {"day": "2026-12-22", "downloads": 250},
                    {"day": "2026-12-23", "downloads": 999},  # incomplete UTC today must be excluded
                ],
            }
        return {
            "package": "typescript",
            "downloads": [
                {"day": "2026-12-20", "downloads": 500},
                {"day": "2026-12-21", "downloads": 500},
                {"day": "2026-12-22", "downloads": 1000},
            ],
        }

    res = srv.fetch_package_downloads(
        ["@openai/codex", "typescript"],
        registry="npm",
        start="2026-12-20",
        end="2026-12-23",
        granularity="day",
        today=FIXED_TODAY,
        fetch_json=fake_fetch,
    )

    assert requested_urls == [
        "https://api.npmjs.org/downloads/range/2026-12-20:2026-12-22/@openai%2Fcodex",
        "https://api.npmjs.org/downloads/range/2026-12-20:2026-12-22/typescript",
    ]
    assert res["ok"] is True
    assert res["effective_end"] == "2026-12-22"
    assert res["batch_total"] == 2500
    assert res["pending_recent_dates"] == ["2026-12-23"]
    assert res["missing_dates"] == ["2026-12-23"]
    by_pkg = {item["package"]: item for item in res["packages"]}
    assert by_pkg["@openai/codex"]["total"] == 500
    assert by_pkg["@openai/codex"]["share"] == 0.2
    assert by_pkg["typescript"]["total"] == 2000
    assert by_pkg["typescript"]["share"] == 0.8
    assert all(r["date"] != "2026-12-23" for r in by_pkg["@openai/codex"]["series"])


def test_default_end_is_utc_yesterday_and_mismatched_dates_omit_shares() -> None:
    def fake_fetch(url: str) -> dict[str, object]:
        if url.endswith("/a"):
            return {
                "package": "a",
                "downloads": [
                    {"day": "2026-12-20", "downloads": 10},
                    {"day": "2026-12-21", "downloads": 20},
                ],
            }
        return {
            "package": "b",
            "downloads": [{"day": "2026-12-20", "downloads": 30}],
        }

    res = srv.fetch_package_downloads(
        ["a", "b"],
        registry="npm",
        start="2026-12-20",
        today=FIXED_TODAY,
        fetch_json=fake_fetch,
    )
    assert res["end"] == "2026-12-22"
    assert res["batch_total"] is None
    assert any("identical observed dates" in w for w in res["warnings"])
    for item in res["packages"]:
        assert item["share"] is None
        assert item["share_pct"] is None


def test_weekly_granularity_compares_pre_aggregation_observed_dates() -> None:
    def fake_fetch(url: str) -> dict[str, object]:
        # Both packages produce a single ISO week 2026-W51 with 2 days observed,
        # but different actual daily dates (Dec 15-16 vs Dec 14-15).
        if url.endswith("/a"):
            return {
                "package": "a",
                "downloads": [
                    {"day": "2026-12-15", "downloads": 10},
                    {"day": "2026-12-16", "downloads": 20},
                ],
            }
        return {
            "package": "b",
            "downloads": [
                {"day": "2026-12-14", "downloads": 15},
                {"day": "2026-12-15", "downloads": 15},
            ],
        }

    res = srv.fetch_package_downloads(
        ["a", "b"],
        registry="npm",
        start="2026-12-14",
        end="2026-12-16",
        granularity="week",
        today=FIXED_TODAY,
        fetch_json=fake_fetch,
    )
    assert res["batch_total"] is None
    assert any("identical observed dates" in w for w in res["warnings"])
    for item in res["packages"]:
        assert item["share"] is None
        assert item["share_pct"] is None


def test_empty_range_gives_null_total_and_npm_chunks_over_one_year() -> None:
    res_empty = srv.fetch_package_downloads(
        ["empty-pkg"],
        registry="npm",
        start="2026-12-23",
        end="2026-12-23",
        today=FIXED_TODAY,
        fetch_json=lambda _url: {"package": "empty-pkg", "downloads": []},
    )
    assert res_empty["packages"][0]["total"] is None
    assert res_empty["batch_total"] is None

    urls: list[str] = []

    def fake_chunk(url: str) -> dict[str, object]:
        urls.append(url)
        s_str, e_str = url.split("/range/")[1].split("/")[0].split(":")
        s_day, e_day = date.fromisoformat(s_str), date.fromisoformat(e_str)
        return {
            "package": "vite",
            "downloads": [
                {"day": (s_day + timedelta(days=i)).isoformat(), "downloads": 10}
                for i in range((e_day - s_day).days + 1)
            ],
        }

    res = srv.fetch_package_downloads(
        ["vite"],
        registry="npm",
        start="2025-12-01",
        end="2026-12-22",
        granularity="week",
        today=FIXED_TODAY,
        fetch_json=fake_chunk,
    )
    assert len(urls) == 2
    assert res["packages"][0]["total"] == 387 * 10
    assert any(row["partial"] for row in res["packages"][0]["series"])


def test_pypi_canonicalizes_names_and_handles_mirrors() -> None:
    seen_urls: list[str] = []

    def fake_fetch(url: str) -> dict[str, object]:
        seen_urls.append(url)
        return {
            "package": "my-pkg-foo",
            "data": [
                {"category": "without_mirrors", "date": "2026-12-20", "downloads": 100},
                {"category": "with_mirrors", "date": "2026-12-20", "downloads": 140},
            ],
        }

    default_res = srv.fetch_package_downloads(
        ["My_Pkg.Foo", "my-pkg-foo", "MY__PKG-FOO"],
        registry="pypi",
        start="2026-12-20",
        end="2026-12-20",
        today=FIXED_TODAY,
        fetch_json=fake_fetch,
    )
    with_mirrors = srv.fetch_package_downloads(
        ["My_Pkg.Foo"],
        registry="pypi",
        start="2026-12-20",
        end="2026-12-20",
        include_mirrors=True,
        today=FIXED_TODAY,
        fetch_json=fake_fetch,
    )
    assert seen_urls == [
        "https://pypistats.org/api/packages/my-pkg-foo/overall?mirrors=false",
        "https://pypistats.org/api/packages/my-pkg-foo/overall?mirrors=true",
    ]
    assert len(default_res["packages"]) == 1
    assert default_res["packages"][0]["package"] == "my-pkg-foo"
    assert default_res["packages"][0]["total"] == 100
    assert with_mirrors["packages"][0]["total"] == 140


def test_http_403_secondary_rate_limit_and_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_403(_req: object, timeout: object = None) -> io.BytesIO:
        del timeout
        raise urllib.error.HTTPError(
            url="https://api.github.com/repos/a/b",
            code=403,
            msg="Forbidden",
            hdrs={"Retry-After": "15"},  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"message": "You have exceeded a secondary rate limit"}'),
        )

    monkeypatch.setattr(
        gc,
        "urlopen",
        create_autospec(gc.urlopen, side_effect=fake_403),
    )
    with pytest.raises(gc.UpstreamHttpError) as exc_info:
        gc.github_public_json("repos/a/b")
    assert exc_info.value.rate_limited is True
    assert exc_info.value.retry_after == 15.0


def test_pypi_all_failed_and_partial_rate_limit_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    def rate_limited(_url: str) -> dict[str, object]:
        raise gc.UpstreamHttpError(429, "HTTP 429 rate limited", retry_after=12.0, rate_limited=True)

    monkeypatch.setattr(srv, "http_get_json", create_autospec(srv.http_get_json, side_effect=rate_limited))
    all_fail = srv.package_downloads(["uv"], registry="pypi", start="2026-12-20", end="2026-12-21")
    assert all_fail["ok"] is False
    assert all_fail["error"] == "rate_limited"
    assert all_fail["retry_after_seconds"] == 12
    assert "batch_total" not in all_fail
    assert "_sources" not in all_fail

    def partial(url: str) -> dict[str, object]:
        if "/packages/uv/" in url:
            raise gc.UpstreamHttpError(429, "HTTP 429 rate limited", retry_after=5.0, rate_limited=True)
        return {
            "package": "ruff",
            "data": [{"category": "without_mirrors", "date": "2026-12-21", "downloads": 400}],
        }

    res = srv.fetch_package_downloads(
        ["uv", "ruff"],
        registry="pypi",
        start="2026-12-21",
        end="2026-12-21",
        today=FIXED_TODAY,
        fetch_json=partial,
    )
    assert res["status"] == "partial"
    assert res["batch_total"] is None
    assert any("uv (rate_limited)" in w for w in res["warnings"])
    by_pkg = {item["package"]: item for item in res["packages"]}
    assert by_pkg["uv"]["ok"] is False
    assert by_pkg["ruff"]["total"] == 400
    assert by_pkg["ruff"]["share"] is None
    assert by_pkg["ruff"]["share_pct"] is None


def test_npm_version_downloads_separates_patch_and_rust_triple_platforms() -> None:
    def fake_fetch(_url: str) -> dict[str, object]:
        return {
            "package": "@openai/codex",
            "downloads": {
                "0.50.0": 1000,
                "0.50.0-alpha.1": 200,
                "0.50.0-darwin-arm64.1": 600,
                "0.50.0-aarch64-apple-darwin": 300,
                "0.50.0-x86_64-unknown-linux-gnu": 250,
                "0.50.0-linux-x64-musl.2": 150,
                "0.49.0-rc.2": 50,
            },
        }

    res = srv.fetch_npm_version_downloads("@openai/codex", today=FIXED_TODAY, fetch_json=fake_fetch)
    assert res["base_total"] == 1250
    assert res["platform_total"] == 1300
    assert res["raw_total"] == 2550
    assert res["has_platform_versions"] is True
    assert [row["platform"] for row in res["platform_breakdown"]] == [
        "darwin-arm64",
        "aarch64-apple-darwin",
        "x86_64-unknown-linux-gnu",
        "linux-x64-musl",
    ]
    assert [row["version"] for row in res["base_versions"]] == ["0.50.0", "0.50.0-alpha.1", "0.49.0-rc.2"]


def test_github_repo_stats_scales_per_page_handles_releases_rate_limit_and_no_duplication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    through = gc.complete_through(FIXED_NOW)
    seen_endpoints: list[str] = []

    def fake_github(endpoint: str) -> object:
        seen_endpoints.append(endpoint)
        if endpoint == "repos/acme/cli":
            return {
                "full_name": "acme/cli",
                "description": "CLI tool",
                "stargazers_count": 5000,
                "forks_count": 120,
                "open_issues_count": 10,
                "created_at": "2020-01-01T00:00:00Z",
                "archived": False,
            }
        if "stargazers/history" in endpoint:
            return _star_weeks(through, num_weeks=5, daily_count=50)
        if "releases?" in endpoint:
            raise gc.UpstreamHttpError(403, "secondary rate limit", retry_after=20.0, rate_limited=True)
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    orig_pub = gc.github_public_json
    monkeypatch.setattr(gc, "github_public_json", create_autospec(orig_pub, side_effect=fake_github))
    # Use anonymous path: even if GH_TOKEN is set and gh exists, github_repo_stats calls github_public_json.
    tool_out = srv.github_repo_stats(["acme/cli"], start="2026-10-01", end="2026-12-23")
    assert "repos" not in tool_out
    assert isinstance(tool_out["data"], list) and len(tool_out["data"]) == 1
    assert any("stargazers/history?per_page=" in ep and "per_page=6" not in ep for ep in seen_endpoints)
    repo = tool_out["data"][0]
    assert repo["stars"] == 5000
    assert repo["releases_status"] == "rate_limited"
    assert repo["latest_release"] is None
    assert any("rate limit" in w for w in repo["warnings"])
    assert repo["coverage_start"] is not None
    assert "2026-10-01" in repo["missing_dates"]

    # Empty observed range (entire window in incomplete date) -> all history metrics are None.
    res_empty = gc.fetch_github_repo_stats(
        ["acme/cli"],
        start="2026-12-23",
        end="2026-12-23",
        now=FIXED_NOW,
        fetch_json=lambda ep: (
            {"full_name": "acme/cli", "stargazers_count": 5000, "created_at": "2020-01-01T00:00:00Z", "archived": False}
            if ep == "repos/acme/cli"
            else _star_weeks(through, num_weeks=3, daily_count=5)
            if "stargazers/history" in ep
            else []
        ),
    )
    empty_repo = res_empty["repos"][0]
    assert empty_repo["period_gain"] is None
    assert empty_repo["daily_gain"] is None
    assert empty_repo["gain_7d"] is None
    assert empty_repo["daily_velocity_3d"] is None
    assert empty_repo["velocity_ratio"] is None

    # Empty star-history array -> public query keeps repo metadata & releases, nulls history metrics;
    # daily report's strict history_days still raises ValueError.
    res_blank = gc.fetch_github_repo_stats(
        ["acme/cli"],
        start="2026-12-16",
        end="2026-12-22",
        now=FIXED_NOW,
        fetch_json=lambda ep: (
            {"full_name": "acme/cli", "stargazers_count": 5000, "created_at": "2020-01-01T00:00:00Z", "archived": False}
            if ep == "repos/acme/cli"
            else []
            if "stargazers/history" in ep
            else [{"tag_name": "v1.0.0", "name": "v1.0.0", "published_at": "2026-12-20T00:00:00Z", "prerelease": False, "draft": False, "html_url": "https://github.com/acme/cli/releases/tag/v1.0.0"}]
        ),
    )
    blank_repo = res_blank["repos"][0]
    assert blank_repo["ok"] is True
    assert blank_repo["stars"] == 5000
    assert blank_repo["latest_release"]["tag_name"] == "v1.0.0"
    assert blank_repo["period_gain"] is None
    assert blank_repo["gain_7d"] is None
    assert blank_repo["daily_stars"] == []
    assert any("empty list" in w for w in blank_repo["warnings"])
    with pytest.raises(ValueError, match="empty or unavailable"):
        momentum.history_days([], through, "2020-01-01T00:00:00Z")

    # Partial batch failure uses shared error_from_upstream (same error code & retry_after_seconds).
    def batch_with_429(ep: str) -> object:
        if ep == "repos/acme/limited":
            raise gc.UpstreamHttpError(403, "secondary rate limit", retry_after=17.0, rate_limited=True)
        if ep == "repos/acme/ok":
            return {"full_name": "acme/ok", "stargazers_count": 10, "created_at": "2020-01-01T00:00:00Z", "archived": False}
        return []

    batch_res = gc.fetch_github_repo_stats(["acme/ok", "acme/limited"], now=FIXED_NOW, fetch_json=batch_with_429)
    assert batch_res["status"] == "partial"
    failed_item = next(r for r in batch_res["repos"] if r["repo"] == "acme/limited")
    assert failed_item["error"] == "rate_limited"
    assert failed_item["retry_after_seconds"] == 17

    # All repos failing -> standard error, no _sources.
    monkeypatch.setattr(
        gc,
        "github_public_json",
        create_autospec(orig_pub, side_effect=gc.UpstreamHttpError(404, "HTTP 404")),
    )
    all_fail = srv.github_repo_stats(["acme/missing"])
    assert all_fail["ok"] is False
    assert all_fail["error"] == "not_found"
    assert "_sources" not in all_fail


def test_github_public_json_never_invokes_gh_or_reads_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "should-not-be-sent")
    monkeypatch.setenv("GITHUB_TOKEN", "should-not-be-sent")
    captured: dict[str, object] = {}

    def fake_open(req: object, timeout: object = None) -> io.BytesIO:
        del timeout
        captured["auth"] = req.get_header("Authorization")  # type: ignore[attr-defined]
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(gc, "urlopen", create_autospec(gc.urlopen, side_effect=fake_open))
    assert gc.github_public_json("repos/acme/cli") == {"ok": True}
    assert captured["auth"] is None


def test_daily_report_preserves_http_404_error_and_reuses_shared_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(momentum.shutil, "which", create_autospec(momentum.shutil.which, return_value=None))

    def fake_404(_req: object, timeout: object = None) -> io.BytesIO:
        del timeout
        raise urllib.error.HTTPError(
            url="https://api.github.com/repos/a/b",
            code=404,
            msg="Not Found",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b""),
        )

    monkeypatch.setattr(momentum, "urlopen", create_autospec(momentum.urlopen, side_effect=fake_404))
    with pytest.raises(urllib.error.HTTPError, match="HTTP Error 404: Not Found"):
        momentum.github_json("repos/a/b")

    assert momentum.complete_through is gc.complete_through
    assert momentum._speed is gc.compute_star_speed
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts/dalton/ai_finance/ai_finance_github_trending.py"), "--self-test"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout) == {"ok": True, "tests": 9}


def test_sidecar_registration_and_provenance_expansion() -> None:
    assert MCP_SERVER_SIDECAR_FILES["dalton_dev_ecosystem_mcp_server.py"] == ("github_collector.py",)
    clear_plugin_index_cache()
    idx = load_plugin_index()
    decl = idx.get_by_bundle_name("dalton-dev-ecosystem")
    assert decl is not None
    assert "dalton_dev_ecosystem" in idx.trusted_provenance_servers()

    body = json.dumps(
        {
            "_sources": [
                {
                    "document_id": "npm:downloads:typescript:2026-12-20:2026-12-22",
                    "route": "dev-ecosystem",
                    "source_type": "data_api",
                    "identity": "official_data",
                    "publisher": "npm",
                    "title": "npm downloads (typescript)",
                    "as_of": "2026-12-22",
                }
            ]
        }
    )
    expanded = expand_declared_sources("dalton_dev_ecosystem", "package_downloads", body, "tc-dev-2")
    assert len(expanded) == 1
    assert expanded[0].identifier == "npm:downloads:typescript:2026-12-20:2026-12-22"
