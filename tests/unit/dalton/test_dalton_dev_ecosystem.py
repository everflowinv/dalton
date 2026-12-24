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


def test_ecosystem_rankings_pypi_filter_rank_and_break_warning() -> None:
    payload = {
        "last_update": "2026-12-01 06:58:41",
        "rows": [
            {"download_count": 2441414355, "project": "boto3"},
            {"download_count": 1960895939, "project": "packaging"},
            {"download_count": 836336898, "project": "httpx"},
            {"download_count": 500000000, "project": "aiohttp"},
        ],
    }
    res_all = srv.fetch_ecosystem_rankings(
        "pypi", limit=2, now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=lambda _u: payload)
    )
    assert res_all["ranking_source"] == "pypi"
    assert res_all["fetched_at"] == "2026-12-23T14:00:00Z"
    assert res_all["as_of"] == "2026-11-30"
    assert res_all["source_date"] == "2026-11-01..2026-11-30"
    assert res_all["source_generated_at"] == "2026-12-01 06:58:41"
    assert res_all["windows"] == {"month": {"start_date": "2026-11-01", "end_date": "2026-11-30"}}
    assert res_all["_sources"][0]["identity"] == "derived"
    assert res_all["_sources"][0]["detail"] == "third_party_derived"
    assert res_all["_sources"][0]["as_of_basis"] == "observation_date"
    assert res_all["total_matched"] == 4
    assert res_all["truncated"] is True
    assert [r["rank"] for r in res_all["rows"]] == [1, 2]
    assert res_all["rows"][0] == {"rank": 1, "name": "boto3", "downloads_month": 2441414355}
    assert res_all["warnings"] == []
    assert res_all["reading"] == rg.get_reading("rankings_pypi")
    assert "连续几周" not in res_all["reading"]["value"]
    assert "连续几个月" in res_all["reading"]["value"]

    res_filtered = srv.fetch_ecosystem_rankings(
        "pypi", query="HTTP", limit=10, now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=lambda _u: payload)
    )
    assert res_filtered["total_matched"] == 2
    assert res_filtered["truncated"] is False
    assert [(r["rank"], r["name"]) for r in res_filtered["rows"]] == [(3, "httpx"), (4, "aiohttp")]

    # September 1 dump covers previous calendar month (2026-08-01..2026-08-31), crossing 2026-08-24.
    crossing = srv.fetch_ecosystem_rankings(
        "pypi",
        now=FIXED_NOW,
        fetch_json=create_autospec(srv.http_get_json, side_effect=lambda _u: {"last_update": "2026-09-01 06:58:00", "rows": payload["rows"]}),
    )
    assert crossing["source_date"] == "2026-08-01..2026-08-31"
    assert any("2026-08-24" in w for w in crossing["warnings"])


def test_ecosystem_rankings_npm_shape_and_optional_dependents() -> None:
    seen: list[str] = []
    payload = {
        "total": 220294,
        "time": "2026-12-24T07:35:52.114Z",
        "objects": [
            {
                "downloads": {"weekly": 3155308, "monthly": 11106099},
                "dependents": 2,
                "searchScore": 291.2032,
                "package": {
                    "name": "@scalar/agent-chat",
                    "version": "0.12.69",
                    "date": "2026-12-18T13:04:19.444Z",
                    "description": "Agent chat components",
                    "links": {"npm": "https://www.npmjs.com/package/@scalar/agent-chat"},
                },
            },
            {
                "downloads": {"weekly": 100, "monthly": 400},
                "searchScore": 12.5,
                "package": {
                    "name": "tiny-agent",
                    "version": "0.1.0",
                    "date": "2026-12-01T00:00:00.000Z",
                    "description": "",
                    "links": {},
                },
            },
        ],
    }

    def fake_get(url: str) -> dict[str, object]:
        seen.append(url)
        return payload

    res = srv.fetch_ecosystem_rankings("npm", query="agent", limit=2, now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=fake_get))
    qs = parse_qs(urlparse(seen[0]).query)
    assert qs["text"] == ["agent"]
    assert qs["size"] == ["2"]
    assert res["total_matched"] == 220294
    assert res["truncated"] is True
    assert res["as_of"] is None
    assert res["source_date"] is None
    assert res["_sources"][0]["as_of_basis"] == "request_date"
    assert res["_sources"][0]["as_of"] == "2026-12-23"
    assert res["rows"][0]["downloads_weekly"] == 3155308
    assert res["rows"][0]["downloads_monthly"] == 11106099
    assert res["rows"][0]["dependents"] == 2
    assert res["rows"][0]["latest_published_at"] == "2026-12-18T13:04:19.444Z"
    assert "dependents" not in res["rows"][1]
    assert res["reading"] == rg.get_reading("rankings_npm")


def test_ecosystem_rankings_vscode_empty_and_query_payload() -> None:
    captured_bodies: list[dict[str, object]] = []

    def fake_post(url: str, body: dict[str, object], *, headers: dict[str, str] | None = None) -> dict[str, object]:
        assert url == srv._VSCODE_QUERY_URL
        assert headers is not None and "api-version=3.0-preview.1" in headers["Accept"]
        captured_bodies.append(body)
        return {
            "results": [
                {
                    "extensions": [
                        {
                            "publisher": {"publisherName": "ms-python"},
                            "extensionName": "python",
                            "displayName": "Python",
                            "shortDescription": "Python language support",
                            "lastUpdated": "2026-12-17T11:12:47.69Z",
                            "publishedDate": "2016-01-21T00:00:00Z",
                            "versions": [{"version": "2026.15.2026121701"}],
                            "statistics": [
                                {"statisticName": "install", "value": 250212035.0},
                                {"statisticName": "updateCount", "value": 1267069616.0},
                                {"statisticName": "downloadCount", "value": 3681653.0},
                                {"statisticName": "trendingdaily", "value": 0.00090367},
                                {"statisticName": "trendingweekly", "value": 0.2459169},
                                {"statisticName": "trendingmonthly", "value": 1.3749522},
                                {"statisticName": "averagerating", "value": 4.2156},
                                {"statisticName": "ratingcount", "value": 640.0},
                            ],
                        }
                    ],
                    "resultMetadata": [
                        {"metadataType": "ResultCount", "metadataItems": [{"name": "TotalCount", "count": 132220}]}
                    ],
                }
            ]
        }

    res_empty = srv.fetch_ecosystem_rankings("vscode", limit=1, now=FIXED_NOW, post_json=create_autospec(srv.http_post_json, side_effect=fake_post))
    criteria_empty = captured_bodies[0]["filters"][0]["criteria"]  # type: ignore[index]
    assert all(c["filterType"] != 10 for c in criteria_empty)
    assert captured_bodies[0]["filters"][0]["sortBy"] == 4  # type: ignore[index]
    assert res_empty["total_matched"] == 132220
    assert res_empty["truncated"] is True
    row0 = res_empty["rows"][0]
    assert row0["rank"] == 1
    assert row0["name"] == "ms-python.python"
    assert row0["version"] == "2026.15.2026121701"
    assert row0["installs"] == 250212035
    assert row0["trending_monthly"] == 1.3749522
    assert row0["rating_count"] == 640
    assert res_empty["source_date"] is None
    assert res_empty["reading"] == rg.get_reading("rankings_vscode")

    srv.fetch_ecosystem_rankings("vscode", query="copilot", limit=5, now=FIXED_NOW, post_json=create_autospec(srv.http_post_json, side_effect=fake_post))
    criteria_q = captured_bodies[1]["filters"][0]["criteria"]  # type: ignore[index]
    assert {"filterType": 10, "value": "copilot"} in criteria_q


def test_ecosystem_rankings_homebrew_cask_and_formula_merge_windows() -> None:
    def fake_cask(url: str) -> dict[str, object]:
        if "/30d.json" in url:
            return {
                "start_date": "2026-11-24",
                "end_date": "2026-12-24",
                "items": [
                    {"number": 1, "cask": "codex", "count": "515,884", "percent": "8.82"},
                    {"number": 2, "cask": "claude-code", "count": "292,755", "percent": "5"},
                ],
            }
        if "/90d.json" in url:
            return {
                "start_date": "2026-09-25",
                "end_date": "2026-12-24",
                "items": [
                    {"number": 1, "cask": "codex", "count": "1,283,055", "percent": "11.25"},
                    {"number": 2, "cask": "claude-code", "count": "442,601", "percent": "3.88"},
                ],
            }
        return {
            "start_date": "2025-12-24",
            "end_date": "2026-12-24",
            "items": [{"number": 1, "cask": "codex", "count": "2,002,681", "percent": "6.44"}],
        }

    cask = srv.fetch_ecosystem_rankings(
        "homebrew_cask", query="code", limit=10, now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=fake_cask)
    )
    assert cask["total_matched"] == 2
    assert cask["truncated"] is False
    assert cask["source_date"] == "2026-12-24"
    assert cask["windows"]["30d"] == {"start_date": "2026-11-24", "end_date": "2026-12-24"}
    assert cask["rows"][0] == {
        "rank": 1,
        "name": "codex",
        "installs_30d": 515884,
        "installs_90d": 1283055,
        "installs_365d": 2002681,
        "percent_30d": 8.82,
    }
    assert cask["rows"][1]["installs_365d"] is None
    assert cask["reading"] == rg.get_reading("rankings_homebrew")

    def fake_formula(url: str) -> dict[str, object]:
        assert "/analytics/install/" in url
        count = "611,685" if "/30d.json" in url else ("1,647,494" if "/90d.json" in url else "5,574,145")
        return {
            "start_date": "2026-11-24",
            "end_date": "2026-12-24",
            "items": [
                {"number": 1, "formula": "ca-certificates", "count": count, "percent": "1.85"},
                {"number": 2, "formula": "openssl@4", "count": "563,124", "percent": "1.71"},
            ],
        }

    formula = srv.fetch_ecosystem_rankings(
        "homebrew_formula", query="ssl", limit=5, now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=fake_formula)
    )
    assert [(r["rank"], r["name"]) for r in formula["rows"]] == [(2, "openssl@4")]
    assert formula["reading"] == rg.get_reading("rankings_homebrew")


def test_ecosystem_rankings_huggingface_shape_and_search() -> None:
    seen: list[str] = []
    payload = [
        {
            "id": "mistralai/NemoChonk-Nano-95B-A7B-Preview",
            "likes": 2577,
            "trendingScore": 2209,
            "downloads": 34632,
            "pipeline_tag": "image-text-to-text",
            "library_name": "transformers",
            "createdAt": "2026-12-16T13:29:19.000Z",
        },
        {
            "modelId": "meta-models/Muse-Glimmer-1.5-30B",
            "likes": 1698,
            "trendingScore": 1426,
            "downloads": 45627,
            "pipeline_tag": "image-text-to-text",
            "createdAt": "2026-12-10T21:32:05.000Z",
        },
    ]

    def fake_get(url: str) -> list[dict[str, object]]:
        seen.append(url)
        return payload

    res = srv.fetch_ecosystem_rankings("huggingface", query="qwen", limit=2, now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=fake_get))
    qs = parse_qs(urlparse(seen[0]).query)
    assert qs["sort"] == ["trendingScore"]
    assert qs["direction"] == ["-1"]
    assert qs["limit"] == ["2"]
    assert qs["search"] == ["qwen"]
    assert res["total_matched"] is None
    assert res["truncated"] is True
    assert res["rows"][0]["downloads_30d"] == 34632
    assert "downloads" not in res["rows"][0]
    assert res["rows"][0]["trending_score"] == 2209
    assert res["rows"][0]["pipeline_tag"] == "image-text-to-text"
    assert res["rows"][1]["name"] == "meta-models/Muse-Glimmer-1.5-30B"
    assert res["reading"] == rg.get_reading("rankings_huggingface")


def test_ecosystem_rankings_validation_empty_and_upstream_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    # Parameter validation
    bad_src = srv.ecosystem_rankings(source="unknown")
    assert bad_src["ok"] is False and bad_src["error"] == "invalid_argument"

    missing_q = srv.ecosystem_rankings(source="npm", query="   ")
    assert missing_q["ok"] is False and missing_q["error"] == "invalid_argument"

    for bad_limit in (0, -5, 201, True, "10"):
        out = srv.ecosystem_rankings(source="pypi", limit=bad_limit)  # type: ignore[arg-type]
        assert out["ok"] is False and out["error"] == "invalid_argument"

    # Empty results across every source
    empty_pypi = srv.fetch_ecosystem_rankings(
        "pypi", query="zzz-no-match", now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=lambda _u: {"last_update": "2026-12-01 00:00:00", "rows": []})
    )
    empty_npm = srv.fetch_ecosystem_rankings(
        "npm", query="zzz-no-match", now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=lambda _u: {"total": 0, "time": "2026-12-24T00:00:00Z", "objects": []})
    )
    empty_vs = srv.fetch_ecosystem_rankings(
        "vscode",
        query="zzz-no-match",
        now=FIXED_NOW,
        post_json=create_autospec(srv.http_post_json, side_effect=lambda _u, _b, headers=None: {"results": [{"extensions": [], "resultMetadata": [{"metadataType": "ResultCount", "metadataItems": [{"name": "TotalCount", "count": 0}]}]}]}),
    )
    empty_hb = srv.fetch_ecosystem_rankings(
        "homebrew_cask", query="zzz-no-match", now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=lambda _u: {"start_date": "2026-11-24", "end_date": "2026-12-24", "items": []})
    )
    empty_hf = srv.fetch_ecosystem_rankings(
        "huggingface", query="zzz-no-match", limit=10, now=FIXED_NOW, fetch_json=create_autospec(srv.http_get_json, side_effect=lambda _u: [])
    )
    for out in (empty_pypi, empty_npm, empty_vs, empty_hb, empty_hf):
        assert out["rows"] == []
        assert out["truncated"] is False
        assert "看相对同类和连续" in out["reading"]["value"]

    # Upstream 429 and 5xx envelopes
    def fake_429(_url: str) -> dict[str, object]:
        raise gc.UpstreamHttpError(429, "HTTP 429 rate limited", retry_after=9.0, rate_limited=True)

    monkeypatch.setattr(srv, "http_get_json", create_autospec(srv.http_get_json, side_effect=fake_429))
    err_429 = srv.ecosystem_rankings(source="pypi")
    assert err_429["ok"] is False
    assert err_429["error"] == "rate_limited"
    assert err_429["retry_after_seconds"] == 9
    assert "_sources" not in err_429

    def fake_503(_url: str, _body: object, *, headers: object = None) -> dict[str, object]:
        del headers
        raise gc.UpstreamHttpError(503, "HTTP 503 service unavailable")

    monkeypatch.setattr(srv, "http_post_json", create_autospec(srv.http_post_json, side_effect=fake_503))
    err_503 = srv.ecosystem_rankings(source="vscode")
    assert err_503["ok"] is False
    assert err_503["error"] == "upstream_error"
    assert "_sources" not in err_503


def test_http_post_json_sends_json_and_classifies_429(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    orig_urlopen = gc.urlopen

    def fake_open(req: object, timeout: object = None) -> io.BytesIO:
        del timeout
        captured["method"] = req.get_method()  # type: ignore[attr-defined]
        captured["content_type"] = req.get_header("Content-type")  # type: ignore[attr-defined]
        captured["data"] = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(gc, "urlopen", create_autospec(orig_urlopen, side_effect=fake_open))
    assert gc.http_post_json("https://example.com/q", {"a": 1}) == {"ok": True}
    assert captured == {"method": "POST", "content_type": "application/json", "data": {"a": 1}}

    def fake_429(_req: object, timeout: object = None) -> io.BytesIO:
        del timeout
        raise urllib.error.HTTPError(
            url="https://example.com/q",
            code=429,
            msg="Too Many Requests",
            hdrs={"Retry-After": "7"},  # type: ignore[arg-type]
            fp=io.BytesIO(b"slow down"),
        )

    monkeypatch.setattr(gc, "urlopen", create_autospec(orig_urlopen, side_effect=fake_429))
    with pytest.raises(gc.UpstreamHttpError) as exc_info:
        gc.http_post_json("https://example.com/q", {"a": 1})
    assert exc_info.value.rate_limited is True
    assert exc_info.value.retry_after == 7.0


_RECORDED_TRENDING_HTML = """
<html><body>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/Leonxlnx/cinetic" class="Link">
      <span class="text-normal">Leonxlnx /</span> cinetic
    </a>
  </h2>
  <p class="col-9 color-fg-muted my-1 tmp-pr-4">
    Cinematic launch films &amp; motion design from code (gained 100 stars this week? no).
  </p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">TypeScript</span>
    <a href="/Leonxlnx/cinetic/stargazers" class="Link"> 11,890</a>
    <span class="d-inline-block float-sm-right">9,219 stars this week</span>
  </div>
</article>
<article class="Box-row">
  <h2>Broken card without repo link</h2>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/deepseek-ai/3FS" class="Link">
      <span class="text-normal">deepseek-ai /</span> 3FS
    </a>
  </h2>
  <p class="col-9 color-fg-muted my-1 tmp-pr-4">100 stars this week mentioned in desc only.</p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">C++</span>
    <a href="/deepseek-ai/3FS/stargazers" class="Link"> 12,612</a>
  </div>
</article>
</body></html>
"""


def test_ecosystem_rankings_github_trending_parse_filter_and_markup_errors() -> None:
    seen_urls: list[str] = []

    def fake_text(url: str) -> str:
        seen_urls.append(url)
        return _RECORDED_TRENDING_HTML

    res = srv.fetch_ecosystem_rankings("github_trending", limit=10, now=FIXED_NOW, fetch_text=create_autospec(srv.http_get_text, side_effect=fake_text))
    assert seen_urls == ["https://github.com/trending?since=weekly"]
    assert res["total_matched"] == 2
    assert res["truncated"] is False
    assert res["source_date"] is None
    assert res["_sources"][0]["as_of_basis"] == "request_date"
    assert any("skipped 1 card" in w for w in res["warnings"])
    assert res["rows"][0] == {
        "rank": 1,
        "name": "Leonxlnx/cinetic",
        "description": "Cinematic launch films & motion design from code (gained 100 stars this week? no).",
        "language": "TypeScript",
        "stars": 11890,
        "stars_this_week": 9219,
        "url": "https://github.com/Leonxlnx/cinetic",
    }
    # Original card position (3, skipping broken card #2) preserved, and desc text never leaks into stars_this_week.
    assert res["rows"][1]["rank"] == 3
    assert res["rows"][1]["stars_this_week"] is None
    assert res["rows"][1]["language"] == "C++"
    assert res["reading"] == rg.get_reading("rankings_github")
    assert "星标反映关注" in " ".join(res["reading"]["limits"])
    assert "github_repo_stats" in res["reading"]["value"]

    # Substring query matches name/description, NOT programming language, and keeps original rank.
    by_desc = srv.fetch_ecosystem_rankings("github_trending", query="launch films", now=FIXED_NOW, fetch_text=create_autospec(srv.http_get_text, side_effect=fake_text))
    assert [(r["rank"], r["name"]) for r in by_desc["rows"]] == [(1, "Leonxlnx/cinetic")]

    by_name = srv.fetch_ecosystem_rankings("github_trending", query="3fs", now=FIXED_NOW, fetch_text=create_autospec(srv.http_get_text, side_effect=fake_text))
    assert [(r["rank"], r["name"]) for r in by_name["rows"]] == [(3, "deepseek-ai/3FS")]

    by_lang = srv.fetch_ecosystem_rankings("github_trending", query="TypeScript", now=FIXED_NOW, fetch_text=create_autospec(srv.http_get_text, side_effect=fake_text))
    assert by_lang["rows"] == []
    assert by_lang["total_matched"] == 0
    assert by_lang["truncated"] is False

    # Broken/changed page structure raises RuntimeError (not ValueError).
    with pytest.raises(RuntimeError, match="page structure changed"):
        gc.parse_github_trending_html("<html><body><div>New layout</div></body></html>")
    with pytest.raises(RuntimeError, match="page structure changed"):
        gc.parse_github_trending_html('<article class="Box-row"><h2>no repo link</h2></article>')


def test_ecosystem_rankings_github_new_single_request_and_fields() -> None:
    seen_endpoints: list[str] = []

    def fake_get(endpoint: str) -> dict[str, object]:
        seen_endpoints.append(endpoint)
        return {
            "total_count": 29163252,
            "incomplete_results": True,
            "items": [
                {
                    "full_name": "storytold/photocraft",
                    "description": "PhotoCraft: An open-source photo editor",
                    "created_at": "2026-09-30T13:37:48Z",
                    "stargazers_count": 85770,
                    "language": "Rust",
                    "topics": ["image-editor", "rust"],
                    "html_url": "https://github.com/storytold/photocraft",
                },
                {
                    "full_name": "ccch1mneyyy/dsh-Go",
                    "description": None,
                    "created_at": "2026-10-25T08:09:52Z",
                    "stargazers_count": 73538,
                    "language": "Dart",
                    "topics": [],
                },
            ],
        }

    res = srv.fetch_ecosystem_rankings(
        "github_new", query="agent", limit=2, now=FIXED_NOW, fetch_json=create_autospec(srv.github_public_json, side_effect=fake_get)
    )
    assert len(seen_endpoints) == 1
    parsed = urlparse(seen_endpoints[0])
    assert parsed.path == "search/repositories"
    qs = parse_qs(parsed.query)
    expected_cutoff = (FIXED_TODAY - timedelta(days=90)).isoformat()
    assert qs["q"] == [f"agent created:>{expected_cutoff}"]
    assert qs["sort"] == ["stars"]
    assert qs["order"] == ["desc"]
    assert qs["per_page"] == ["2"]
    assert res["total_matched"] == 29163252
    assert res["truncated"] is True
    assert any("incomplete" in w for w in res["warnings"])
    assert res["rows"][0] == {
        "rank": 1,
        "name": "storytold/photocraft",
        "description": "PhotoCraft: An open-source photo editor",
        "created_at": "2026-09-30T13:37:48Z",
        "stars": 85770,
        "language": "Rust",
        "topics": ["image-editor", "rust"],
        "url": "https://github.com/storytold/photocraft",
    }
    assert res["rows"][1]["description"] == ""
    assert res["rows"][1]["url"] == "https://github.com/ccch1mneyyy/dsh-Go"
    assert res["reading"] == rg.get_reading("rankings_github")

    # Empty query omits prefix, empty items -> truncated False.
    empty_seen: list[str] = []
    empty_res = srv.fetch_ecosystem_rankings(
        "github_new",
        limit=10,
        now=FIXED_NOW,
        fetch_json=create_autospec(srv.github_public_json, side_effect=lambda ep: empty_seen.append(ep) or {"total_count": 0, "incomplete_results": False, "items": []}),
    )
    assert parse_qs(urlparse(empty_seen[0]).query)["q"] == [f"created:>{expected_cutoff}"]
    assert empty_res["rows"] == []
    assert empty_res["truncated"] is False

    # incomplete_results=True forces truncated=True even when total_count == len(items).
    inc_res = srv.fetch_ecosystem_rankings(
        "github_new",
        limit=10,
        now=FIXED_NOW,
        fetch_json=create_autospec(srv.github_public_json, side_effect=lambda _ep: {
            "total_count": 1,
            "incomplete_results": True,
            "items": [{"full_name": "a/b", "stargazers_count": 5, "created_at": "2026-12-01T00:00:00Z"}],
        }),
    )
    assert inc_res["truncated"] is True
    assert any("incomplete" in w for w in inc_res["warnings"])

    # github_new caps limit at 100 (invalid_argument at tool boundary).
    too_big = srv.ecosystem_rankings(source="github_new", limit=101)
    assert too_big["ok"] is False and too_big["error"] == "invalid_argument"
    assert "100" in too_big["detail"]


def test_ecosystem_rankings_github_rate_limits_and_http_get_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_429_text(_url: str) -> str:
        raise gc.UpstreamHttpError(429, "HTTP 429 rate limited", retry_after=30.0, rate_limited=True)

    monkeypatch.setattr(srv, "http_get_text", create_autospec(srv.http_get_text, side_effect=fake_429_text))
    err_tr = srv.ecosystem_rankings(source="github_trending")
    assert err_tr["ok"] is False
    assert err_tr["error"] == "rate_limited"
    assert err_tr["retry_after_seconds"] == 30
    assert "_sources" not in err_tr

    def fake_403_search(_ep: str) -> dict[str, object]:
        raise gc.UpstreamHttpError(403, "HTTP 403 rate limit exceeded", retry_after=60.0, rate_limited=True)

    monkeypatch.setattr(srv, "github_public_json", create_autospec(srv.github_public_json, side_effect=fake_403_search))
    err_new = srv.ecosystem_rankings(source="github_new")
    assert err_new["ok"] is False
    assert err_new["error"] == "rate_limited"
    assert err_new["retry_after_seconds"] == 60
    assert "_sources" not in err_new

    orig_urlopen = gc.urlopen
    monkeypatch.setattr(
        gc,
        "urlopen",
        create_autospec(orig_urlopen, side_effect=lambda _req, timeout=None: io.BytesIO(b"<html>ok</html>")),
    )
    assert gc.http_get_text("https://github.com/trending?since=weekly") == "<html>ok</html>"
    with pytest.raises(ValueError, match="HTTPS"):
        gc.http_get_text("http://example.com/")


def test_ecosystem_rankings_tool_entrypoint_success_and_upstream_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_get_text = srv.http_get_text
    # Tool entrypoint success path
    monkeypatch.setattr(
        srv,
        "http_get_text",
        create_autospec(orig_get_text, return_value=_RECORDED_TRENDING_HTML),
    )
    ok_out = srv.ecosystem_rankings(source="github_trending", limit=1)
    assert ok_out["ok"] is True
    assert ok_out["status"] == "ok"
    assert ok_out["source"] == "dalton_dev_ecosystem:github_trending"
    assert ok_out["ranking_source"] == "github_trending"
    assert ok_out["count"] == 1
    assert len(ok_out["data"]) == 1
    assert ok_out["truncated"] is True
    assert ok_out["fetched_at"]
    assert ok_out["reading"] == rg.get_reading("rankings_github")
    assert ok_out["_sources"][0]["as_of_basis"] == "request_date"

    # Tool entrypoint upstream_error on changed Trending HTML structure (never invalid_argument)
    monkeypatch.setattr(
        srv,
        "http_get_text",
        create_autospec(orig_get_text, return_value="<html><body>changed</body></html>"),
    )
    bad_html = srv.ecosystem_rankings(source="github_trending")
    assert bad_html["ok"] is False
    assert bad_html["error"] == "upstream_error"
    assert "page structure changed" in bad_html["detail"]

    # Non-JSON response and oversized response raise RuntimeError -> upstream_error
    orig_urlopen = gc.urlopen
    monkeypatch.setattr(
        gc,
        "urlopen",
        create_autospec(orig_urlopen, side_effect=lambda _req, timeout=None: io.BytesIO(b"not json")),
    )
    with pytest.raises(RuntimeError, match="Non-JSON response"):
        gc.http_get_json("https://example.com/bad")

    monkeypatch.setattr(
        gc,
        "urlopen",
        create_autospec(
            orig_urlopen,
            side_effect=lambda _req, timeout=None: io.BytesIO(b"x" * (gc._MAX_RESPONSE_BYTES + 1)),
        ),
    )
    with pytest.raises(RuntimeError, match="exceeded maximum allowed size"):
        gc.http_get_json("https://example.com/huge")

    # Shared comma integer helper
    assert gc.parse_comma_int("1,283,055") == 1283055
    assert gc.parse_comma_int(True) is None
    assert gc.parse_comma_int("") is None
