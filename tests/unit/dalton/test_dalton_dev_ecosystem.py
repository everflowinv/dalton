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

from urllib.parse import parse_qs, urlparse

import pytest

from plugins.dalton_dev_ecosystem import dalton_dev_ecosystem_mcp_server as srv
from plugins.dalton_dev_ecosystem import github_collector as gc
from plugins.dalton_dev_ecosystem import reading_guide as rg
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
    assert MCP_SERVER_SIDECAR_FILES["dalton_dev_ecosystem_mcp_server.py"] == (
        "github_collector.py",
        "reading_guide.py",
    )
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


def test_pypi_long_history_switches_to_clickhouse_with_bound_params() -> None:
    seen_urls: list[str] = []
    # start = 2026-06-01 is 205 days before FIXED_TODAY (2026-12-23) > 179
    def fake_ch(url: str) -> dict[str, object]:
        seen_urls.append(url)
        return {"data": [["2026-06-01", "54455"], ["2026-12-22", "60000"]]}

    res = srv.fetch_package_downloads(
        ["My_Pkg.Foo", "requests"],
        registry="pypi",
        start="2026-06-01",
        end="2026-12-22",
        include_mirrors=False,
        today=FIXED_TODAY,
        fetch_json=fake_ch,
    )
    assert res["provider"] == "clickhouse_public_pypi"
    assert res["_sources"][0]["publisher"] == "clickhouse_public_pypi"
    assert len(seen_urls) == 2
    for url, pkg in zip(seen_urls, ["my-pkg-foo", "requests"]):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        assert parsed.hostname == "sql-clickhouse.clickhouse.com"
        assert qs["user"] == ["demo"]
        assert qs["default_format"] == ["JSONCompact"]
        assert qs["param_p"] == [pkg]
        assert qs["param_s"] == ["2026-06-01"]
        assert qs["param_e"] == ["2026-12-22"]
        sql = qs["query"][0]
        assert "{p:String}" in sql and "{s:Date}" in sql and "{e:Date}" in sql
        assert pkg not in sql
        assert "2026-06-01" not in sql
        assert "2026-12-22" not in sql
    assert res["packages"][0]["total"] == 114455
    assert "caveats" not in res
    assert res["reading"] == rg.get_reading("pypi_downloads")

    # Long history always includes mirrors, whatever was asked, and says so
    assert res["include_mirrors"] is True

    # An unknown name is an error row and does not blank the rest of the batch
    mixed = srv.fetch_package_downloads(
        ["no-such", "requests"],
        registry="pypi",
        start="2026-06-01",
        end="2026-12-22",
        today=FIXED_TODAY,
        fetch_json=lambda url: {"data": []} if "param_p=no-such" in url else fake_ch(url),
    )
    assert mixed["packages"][0]["error"] == "not_found"
    assert mixed["packages"][1]["total"] == 114455


def test_pypi_breakdown_total_includes_rows_beyond_top_20_and_normalizes_empty() -> None:
    seen_urls: list[str] = []
    rows = [[f"inst-{i:02d}", str(100 - i), "2026-12-20"] for i in range(24)]
    rows.append(["", "150", "2026-12-21"])
    expected_total = sum(100 - i for i in range(24)) + 150

    def fake_ch(url: str) -> dict[str, object]:
        seen_urls.append(url)
        return {"data": rows}

    res = srv.fetch_pypi_download_breakdown(
        "My_Pkg",
        "installer",
        start="2026-11-23",
        end="2026-12-22",
        today=FIXED_TODAY,
        fetch_json=fake_ch,
    )
    assert res["package"] == "my-pkg"
    assert res["by"] == "installer"
    assert res["provider"] == "clickhouse_public_pypi"
    assert len(res["rows"]) == 20
    assert res["rows_truncated"] is True
    assert res["total"] == expected_total
    assert res["total_groups"] == 25
    assert res["as_of"] == "2026-12-21"  # last observed day, not the requested end
    assert res["rows"][0] == {"value": "unknown", "downloads": 150, "share_pct": round(100.0 * 150 / expected_total, 2)}
    assert res["reading"] == rg.get_reading("pypi_breakdown")
    qs = parse_qs(urlparse(seen_urls[0]).query)
    assert "pypi_downloads_per_day_by_version_by_installer_by_type" in qs["query"][0]
    assert "my-pkg" not in qs["query"][0]


def test_install_channel_stats_all_four_channels() -> None:
    # 1. Homebrew: formula 404 -> cask fallback, exclude --HEAD, non-overlapping monthly avgs
    brew_urls: list[str] = []

    def fake_brew(url: str) -> dict[str, object]:
        brew_urls.append(url)
        if "/formula/" in url:
            raise gc.UpstreamHttpError(404, "not found")
        return {
            "token": "claude-code",
            "generated_date": "2026-12-22",
            "analytics": {
                "install": {
                    "30d": {"claude-code": 300, "claude-code --HEAD": 99},
                    "90d": {"claude-code": 700, "claude-code --HEAD": 150},
                    "365d": {"claude-code": 1800, "claude-code --HEAD": 300},
                }
            },
        }

    hb = srv.fetch_install_channel_stats(["claude-code"], "homebrew", today=FIXED_TODAY, fetch_json=fake_brew)
    assert len(brew_urls) == 2 and "/formula/" in brew_urls[0] and "/cask/" in brew_urls[1]
    hb_item = hb["items"][0]
    assert hb_item["kind"] == "cask"
    assert hb_item["installs_30d"] == 300
    assert hb_item["installs_90d"] == 700
    assert hb_item["installs_365d"] == 1800
    assert hb_item["monthly_avg_last_30d"] == 300
    assert hb_item["monthly_avg_31_90d"] == 200.0
    assert hb_item["monthly_avg_91_365d"] == round((1800 - 700) / 275 * 30, 2)
    assert hb_item["as_of"] == "2026-12-22"
    assert hb["reading"] == rg.get_reading("homebrew")

    # 2. Docker Hub: bare name defaults to library/
    dk_urls: list[str] = []
    dk = srv.fetch_install_channel_stats(
        ["python"],
        "docker",
        today=FIXED_TODAY,
        fetch_json=lambda u: (
            dk_urls.append(u)
            or {"pull_count": 987654, "last_updated": "2026-12-20T01:02:03Z", "date_registered": "2014-06-01T00:00:00Z"}
        ),
    )
    assert dk_urls == ["https://hub.docker.com/v2/repositories/library/python/"]
    assert dk["items"][0]["pull_count_cumulative"] == 987654
    assert dk["reading"] == rg.get_reading("docker")

    # 3. Conda: bare name defaults to conda-forge/, sums ndownloads, top 10 versions with earliest upload_time
    conda_urls: list[str] = []
    files = [
        {"version": f"1.{i}.0", "ndownloads": 100 + i, "upload_time": f"2026-01-{i + 1:02d} 00:00:00"}
        for i in range(12)
    ]
    files.append({"version": "1.11.0", "ndownloads": 10, "upload_time": "2025-12-01 00:00:00"})
    cd = srv.fetch_install_channel_stats(
        ["numpy"],
        "conda",
        today=FIXED_TODAY,
        fetch_json=lambda u: (conda_urls.append(u) or {"files": files}),
    )
    assert conda_urls == ["https://api.anaconda.org/package/conda-forge/numpy"]
    cd_item = cd["items"][0]
    assert cd_item["downloads_cumulative"] == sum(f["ndownloads"] for f in files)
    assert len(cd_item["top_versions"]) == 10
    assert cd_item["versions_truncated"] is True
    assert cd_item["top_versions"][0]["version"] == "1.11.0"
    assert cd_item["top_versions"][0]["downloads"] == 121
    assert cd_item["top_versions"][0]["earliest_upload_time"] == "2025-12-01 00:00:00"
    assert cd["reading"] == rg.get_reading("conda")

    # 4. GitHub Releases: totals, top 5 assets, top_asset_share_pct
    gh_eps: list[str] = []
    gh = srv.fetch_install_channel_stats(
        ["astral-sh/uv"],
        "github_release",
        today=FIXED_TODAY,
        fetch_json=lambda ep: (
            gh_eps.append(ep)
            or [
                {
                    "tag_name": "0.5.0",
                    "published_at": "2026-12-20T00:00:00Z",
                    "assets": [{"name": f"asset-{i}", "download_count": 100 if i == 0 else 20} for i in range(7)],
                }
            ]
        ),
    )
    assert gh_eps == ["repos/astral-sh/uv/releases?per_page=30"]
    gh_item = gh["items"][0]
    assert gh_item["downloads_total_listed"] == 220
    assert len(gh_item["releases"][0]["top_assets"]) == 5
    assert gh_item["top_asset_share_pct"] == round(100.0 * 100 / 220, 2)
    assert gh["reading"] == rg.get_reading("github_release")

    # Invalid name rejected before URL interpolation
    with pytest.raises(ValueError, match="Invalid"):
        srv.fetch_install_channel_stats(["../evil"], "docker", today=FIXED_TODAY, fetch_json=fake_brew)
    for bad in ("../evil", "owner/..", "测试/repo"):
        with pytest.raises(ValueError, match="Invalid"):
            srv.fetch_install_channel_stats([bad], "github_release", today=FIXED_TODAY, fetch_json=fake_brew)


def test_metrics_28d_yoy_share_delta_and_missing_day_nulls() -> None:
    eff_end = date(2026, 12, 22)
    start = eff_end - timedelta(days=400)  # covers 364 + 28 = 392 days

    def build_series(last_val: int, prior_val: int, yoy_val: int, peak_offset: int, peak_val: int) -> list[dict[str, object]]:
        rows = []
        for offset in range((eff_end - start).days + 1):
            d = start + timedelta(days=offset)
            days_ago = (eff_end - d).days
            if days_ago == peak_offset:
                val = peak_val
            elif days_ago < 28:
                val = last_val
            elif days_ago < 56:
                val = prior_val
            elif 364 <= days_ago < 392:
                val = yoy_val
            else:
                val = 10
            rows.append({"day": d.isoformat(), "downloads": val})
        return rows

    def fake_npm(url: str) -> dict[str, object]:
        s_str, e_str = url.split("/range/")[1].split("/")[0].split(":")
        pkg = url.rsplit("/", 1)[1]
        all_rows = (
            build_series(10, 10, 5, peak_offset=2, peak_val=130)
            if pkg == "alpha"
            else build_series(30, 10, 10, peak_offset=0, peak_val=30)
        )
        return {
            "package": pkg,
            "downloads": [r for r in all_rows if s_str <= str(r["day"]) <= e_str],
        }

    res = srv.fetch_package_downloads(
        ["alpha", "beta"],
        registry="npm",
        start=start.isoformat(),
        end=eff_end.isoformat(),
        today=FIXED_TODAY,
        fetch_json=fake_npm,
    )
    by_pkg = {p["package"]: p["metrics"] for p in res["packages"]}
    ma, mb = by_pkg["alpha"], by_pkg["beta"]
    # alpha: last_28d = 27*10 + 130 = 400, prior_28d = 280, yoy = 140
    assert ma["last_28d"] == 400
    assert ma["prior_28d"] == 280
    assert ma["change_28d_pct"] == round(100.0 * (400 - 280) / 280, 2)
    assert ma["median_day_change_28d_pct"] == 0.0  # the whole gain is one spike day
    assert mb["median_day_change_28d_pct"] == 200.0
    assert ma["same_28d_year_ago"] == 140
    assert ma["change_yoy_pct"] == round(100.0 * (400 - 140) / 140, 2)
    assert ma["peak_day"] == (eff_end - timedelta(days=2)).isoformat()
    assert ma["peak_day_share_pct"] == round(100.0 * 130 / 400, 2)
    # beta: last_28d = 840, prior_28d = 280 -> alpha share: last=400/1240, prior=50%
    assert ma["share_last_28d_pct"] == round(100.0 * 400 / 1240, 4)
    assert ma["share_prior_28d_pct"] == 50.0
    assert ma["share_change_pp"] == round(ma["share_last_28d_pct"] - 50.0, 4)
    assert mb["share_last_28d_pct"] == round(100.0 * 840 / 1240, 4)

    # A rival too new for the full range still gets 28-day shares
    newer = srv.fetch_package_downloads(
        ["alpha", "beta"],
        registry="npm",
        start=start.isoformat(),
        end=eff_end.isoformat(),
        today=FIXED_TODAY,
        fetch_json=lambda url: (
            fake_npm(url)
            if url.endswith("alpha")
            else {"downloads": [r for r in fake_npm(url)["downloads"] if r["day"] >= "2026-10-20"]}
        ),
    )
    assert newer["packages"][1]["share_pct"] is None
    assert newer["packages"][1]["metrics"]["share_change_pp"] == mb["share_change_pp"]

    # Short (<56d) window warns and nulls prior_28d / yoy
    short = srv.fetch_package_downloads(
        ["alpha"],
        registry="npm",
        start=(eff_end - timedelta(days=29)).isoformat(),
        end=eff_end.isoformat(),
        today=FIXED_TODAY,
        fetch_json=fake_npm,
    )
    assert any("56" in w for w in short["warnings"])
    assert short["packages"][0]["metrics"]["prior_28d"] is None
    assert short["packages"][0]["metrics"]["change_28d_pct"] is None
    assert short["packages"][0]["metrics"]["same_28d_year_ago"] is None

    # One missing day inside last_28d nulls last_28d, peak_day, change_28d_pct
    def fake_gap(url: str) -> dict[str, object]:
        s_str, e_str = url.split("/range/")[1].split("/")[0].split(":")
        skip_day = (eff_end - timedelta(days=5)).isoformat()
        s_d, e_d = date.fromisoformat(s_str), date.fromisoformat(e_str)
        rows = [
            {"day": (s_d + timedelta(days=i)).isoformat(), "downloads": 10}
            for i in range((e_d - s_d).days + 1)
            if (s_d + timedelta(days=i)).isoformat() != skip_day
        ]
        return {"package": "gap", "downloads": rows}

    gapped = srv.fetch_package_downloads(
        ["gap"],
        registry="npm",
        start=(eff_end - timedelta(days=60)).isoformat(),
        end=eff_end.isoformat(),
        today=FIXED_TODAY,
        fetch_json=fake_gap,
    )
    gm = gapped["packages"][0]["metrics"]
    assert gm["last_28d"] is None
    assert gm["peak_day"] is None
    assert gm["change_28d_pct"] is None
    assert gm["prior_28d"] == 280


def test_known_break_warning_only_when_window_contains_2026_08_24() -> None:
    def fake_ch(_url: str) -> dict[str, object]:
        return {"data": [["2026-08-24", "100"], ["2026-08-25", "70"]]}

    crossed = srv.fetch_package_downloads(
        ["requests"],
        registry="pypi",
        start="2026-06-01",
        end="2026-09-01",
        today=FIXED_TODAY,
        fetch_json=fake_ch,
    )
    assert any("2026-08-24" in w and "低估增长" in w for w in crossed["warnings"])

    not_crossed_after = srv.fetch_package_downloads(
        ["requests"],
        registry="pypi",
        start="2026-08-25",
        end="2026-10-01",
        today=FIXED_TODAY,
        fetch_json=lambda _u: {"package": "requests", "data": []},
    )
    assert not any("2026-08-24" in w for w in not_crossed_after["warnings"])

    not_crossed_before = srv.fetch_pypi_download_breakdown(
        "requests",
        "system",
        start="2026-08-01",
        end="2026-08-23",
        today=FIXED_TODAY,
        fetch_json=lambda _u: {"data": [["Linux", "100", "2026-08-23"]]},
    )
    assert not any("2026-08-24" in w for w in not_crossed_before["warnings"])


def test_every_tool_returns_matching_reading_guide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        srv,
        "http_get_json",
        create_autospec(
            srv.http_get_json,
            side_effect=lambda url: (
                {"package": "lodash", "downloads": [{"day": "2026-12-22", "downloads": 10}]}
                if "api.npmjs.org/downloads" in url
                else {"package": "lodash", "downloads": {"1.0.0": 10}}
                if "api.npmjs.org/versions" in url
                else {"data": [["Linux", "100", "2026-08-23"]]}
                if "sql-clickhouse" in url
                else {"pull_count": 42, "last_updated": "2026-12-22T00:00:00Z", "date_registered": "2020-01-01T00:00:00Z"}
            ),
        ),
    )
    monkeypatch.setattr(
        gc,
        "github_public_json",
        create_autospec(
            gc.github_public_json,
            side_effect=lambda ep: (
                {"full_name": "acme/cli", "stargazers_count": 10, "created_at": "2020-01-01T00:00:00Z", "archived": False}
                if ep == "repos/acme/cli"
                else []
            ),
        ),
    )

    out_pkg = srv.package_downloads(["lodash"], registry="npm", start="2026-12-22", end="2026-12-22")
    out_bd = srv.pypi_download_breakdown("requests", "system", start="2026-12-22", end="2026-12-22")
    out_nv = srv.npm_version_downloads("lodash")
    out_ic = srv.install_channel_stats(["python"], "docker")
    out_gh = srv.github_repo_stats(["acme/cli"], start="2026-12-22", end="2026-12-22")

    assert out_pkg["reading"] == rg.get_reading("npm_downloads")
    assert out_bd["reading"] == rg.get_reading("pypi_breakdown")
    assert out_nv["reading"] == rg.get_reading("npm_version_breakdown")
    assert out_ic["reading"] == rg.get_reading("docker")
    assert out_gh["reading"] == rg.get_reading("github_stars")
    for out in (out_pkg, out_bd, out_nv, out_ic, out_gh):
        assert "caveats" not in out
        assert set(out["reading"].keys()) == {"reflects", "value", "limits"}
