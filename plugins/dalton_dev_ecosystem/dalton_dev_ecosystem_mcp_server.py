#!/usr/bin/env python3
"""Dalton public developer ecosystem MCP server (`dalton_dev_ecosystem`).

Anonymous, keyless stdio MCP server providing:
- `package_downloads`: npm (`api.npmjs.org/downloads`), PyPI (`pypistats.org/api`, ~180d),
  and long-history PyPI (`sql-clickhouse.clickhouse.com`, 2017+) download series,
  28d/YoY metrics, within-batch share, and reading notes.
- `pypi_download_breakdown`: PyPI ClickHouse breakdowns by installer, system, country, or version.
- `npm_version_downloads`: trailing 7-day npm downloads per version, separating platform suffixes.
- `install_channel_stats`: Homebrew, Docker Hub, Conda, and GitHub release asset download stats.
- `github_repo_stats`: GitHub repository stars, completed-day star history/velocity, and releases.
- `ecosystem_rankings`: Public ranking/trending snapshots (PyPI, npm, VS Code, Homebrew, Hugging Face, GitHub).

Emits top-level `_sources` provenance compatible with
`src.dalton.provenance.declared_sources.expand_declared_sources`.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlencode

try:
    from _bootstrap import MCPServer
except ModuleNotFoundError:
    from mcp_servers._bootstrap import MCPServer

try:
    from github_collector import (
        UpstreamHttpError,
        _normalize_repo_list,
        fetch_github_repo_stats,
        github_public_json,
        http_get_json,
        http_get_text,
        http_post_json,
        parse_comma_int,
        parse_github_trending_html,
        validate_iso_date,
    )
except ImportError:
    from plugins.dalton_dev_ecosystem.github_collector import (
        UpstreamHttpError,
        _normalize_repo_list,
        fetch_github_repo_stats,
        github_public_json,
        http_get_json,
        http_get_text,
        http_post_json,
        parse_comma_int,
        parse_github_trending_html,
        validate_iso_date,
    )

try:
    from reading_guide import get_reading, known_break_warnings
except ImportError:
    from plugins.dalton_dev_ecosystem.reading_guide import (
        get_reading,
        known_break_warnings,
    )

from mcp_servers._envelope import cooldown_fields, error_from_upstream, make_error, make_response
from mcp_servers._schemas import OBJECT, RECORDS, envelope_schema, output_model

mcp = MCPServer("dalton_dev_ecosystem")

_RecordsOut = output_model("DaltonDevEcosystemRecordsOutput", envelope_schema(RECORDS))
_ObjectOut = output_model("DaltonDevEcosystemObjectOutput", envelope_schema(OBJECT))

_NPM_API_BASE = "https://api.npmjs.org"
_PYPISTATS_API_BASE = "https://pypistats.org/api"
_CLICKHOUSE_API_BASE = "https://sql-clickhouse.clickhouse.com/"
_HOMEBREW_API_BASE = "https://formulae.brew.sh/api"
_DOCKER_HUB_API_BASE = "https://hub.docker.com/v2/repositories"
_ANACONDA_API_BASE = "https://api.anaconda.org/package"
_TOP_PYPI_URL = "https://hugovk.github.io/top-pypi-packages/top-pypi-packages-30-days.min.json"
_NPM_SEARCH_URL = "https://registry.npmjs.org/-/v1/search"
_VSCODE_QUERY_URL = "https://marketplace.visualstudio.com/_apis/public/gallery/extensionquery"
_HF_MODELS_URL = "https://huggingface.co/api/models"
_GITHUB_TRENDING_WEEKLY_URL = "https://github.com/trending?since=weekly"
_GITHUB_NEW_LOOKBACK_DAYS = 90
_GITHUB_NEW_MAX_LIMIT = 100

_RANKINGS_DEFAULT_LIMIT = 50
_RANKINGS_MAX_LIMIT = 200
_RANKINGS_READING_KEYS: dict[str, str] = {
    "pypi": "rankings_pypi",
    "npm": "rankings_npm",
    "vscode": "rankings_vscode",
    "homebrew_cask": "rankings_homebrew",
    "homebrew_formula": "rankings_homebrew",
    "huggingface": "rankings_huggingface",
    "github_trending": "rankings_github",
    "github_new": "rankings_github",
}
_RANKINGS_PUBLISHERS: dict[str, str] = {
    "pypi": "top_pypi_packages",
    "npm": "npm",
    "vscode": "vscode_marketplace",
    "homebrew_cask": "homebrew",
    "homebrew_formula": "homebrew",
    "huggingface": "huggingface",
    "github_trending": "GitHub",
    "github_new": "GitHub",
}
_VSCODE_QUERY_FLAGS = 768  # IncludeStatistics (256) | IncludeLatestVersionOnly (512)
_VSCODE_QUERY_HEADERS: dict[str, str] = {
    "Accept": "application/json;api-version=3.0-preview.1",
}

_NPM_MAX_WINDOW_DAYS = 365
_PYPISTATS_HISTORY_DAYS = 179
_RECENT_PENDING_DAYS = 2
_PYPI_BREAKDOWN_TOP_N = 20
_CONDA_TOP_VERSIONS = 10
_GITHUB_RELEASE_LIMIT = 30
_GITHUB_TOP_ASSETS = 5

_NPM_PKG_RE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$", re.IGNORECASE)
_PYPI_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_HOMEBREW_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9@._+-]*$", re.IGNORECASE)
_SLASH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")

_PYPI_BREAKDOWN_TABLES: dict[str, tuple[str, str]] = {
    "installer": ("pypi.pypi_downloads_per_day_by_version_by_installer_by_type", "installer"),
    "system": ("pypi.pypi_downloads_per_day_by_version_by_system", "system"),
    "country": ("pypi.pypi_downloads_per_day_by_version_by_country", "country_code"),
    "version": ("pypi.pypi_downloads_per_day_by_version", "version"),
}

_INSTALL_CHANNEL_PUBLISHERS: dict[str, str] = {
    "homebrew": "homebrew",
    "docker": "docker_hub",
    "conda": "anaconda",
    "github_release": "GitHub",
}

_PLATFORM_OS = r"(?:darwin|linux|win32|windows|freebsd|openbsd|netbsd|sunos|aix|android|macos|osx)"
_PLATFORM_ARCH = r"(?:arm64|aarch64|x64|x86_64|ia32|x86|armv7|armv6|arm|ppc64|s390x|riscv64|universal|loong64)"
_PLATFORM_VENDOR = r"(?:apple|unknown|pc)"
_PLATFORM_ABI = r"(?:musl|gnu|msvc|gnueabihf)"
_PLATFORM_SUFFIX_RE = re.compile(
    rf"(?:^|[-._+])(?P<plat>"
    rf"{_PLATFORM_ARCH}[-._]{_PLATFORM_VENDOR}[-._]{_PLATFORM_OS}(?:[-._]{_PLATFORM_ABI})?"
    rf"|{_PLATFORM_OS}(?:[-._]{_PLATFORM_ARCH})?(?:[-._]{_PLATFORM_ABI})?"
    rf"|{_PLATFORM_ARCH}[-._]{_PLATFORM_OS}(?:[-._]{_PLATFORM_ABI})?"
    rf")(?:[._-]\d+)?$",
    re.IGNORECASE,
)


def _error_envelope_from_http(exc: UpstreamHttpError, source: str) -> dict[str, Any]:
    status = 429 if exc.rate_limited else exc.status
    return {
        "ok": False,
        "status": "error",
        "source": source,
        **error_from_upstream(str(exc), status=status, retry_after=exc.retry_after),
    }


def _split_names(raw_input: str | list[str] | tuple[str, ...], label: str) -> list[str]:
    if isinstance(raw_input, str):
        raw = [item.strip() for item in raw_input.split(",") if item.strip()]
    elif isinstance(raw_input, (list, tuple)):
        raw = [str(item or "").strip() for item in raw_input if str(item or "").strip()]
    else:
        raise ValueError(f"{label} must be a name or list of names")
    if not raw:
        raise ValueError(f"{label} must contain at least one name")
    return raw


def _normalize_packages(packages: str | list[str] | tuple[str, ...], registry: str) -> list[str]:
    raw = _split_names(packages, "packages")
    pattern = _NPM_PKG_RE if registry == "npm" else _PYPI_PKG_RE
    seen: set[str] = set()
    cleaned: list[str] = []
    for name in raw:
        if not pattern.fullmatch(name):
            raise ValueError(f"Invalid {registry} package name: {name!r}")
        canonical = re.sub(r"[-_.]+", "-", name).lower() if registry == "pypi" else name
        if canonical not in seen:
            seen.add(canonical)
            cleaned.append(canonical)
    return cleaned


def _encode_npm_package(package: str) -> str:
    return quote(package, safe="@")


def _date_range(start_date: date, end_date: date) -> list[str]:
    if start_date > end_date:
        return []
    return [
        (start_date + timedelta(days=offset)).isoformat()
        for offset in range((end_date - start_date).days + 1)
    ]


def _classify_missing_dates(
    expected_dates: list[str],
    observed_dates: set[str],
    today: date,
) -> tuple[list[str], list[str]]:
    missing = [day for day in expected_dates if day not in observed_dates]
    cutoff = (today - timedelta(days=_RECENT_PENDING_DAYS)).isoformat()
    pending_recent = [day for day in missing if day >= cutoff]
    return missing, pending_recent


def _aggregate_weekly(daily_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for row in daily_rows:
        day = date.fromisoformat(row["date"])
        iso_year, iso_week, _ = day.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        entry = buckets.setdefault(
            week_key,
            {
                "week": week_key,
                "week_start": row["date"],
                "week_end": row["date"],
                "downloads": 0,
                "days_observed": 0,
            },
        )
        if row["date"] < entry["week_start"]:
            entry["week_start"] = row["date"]
        if row["date"] > entry["week_end"]:
            entry["week_end"] = row["date"]
        entry["downloads"] += int(row["downloads"])
        entry["days_observed"] += 1
    result = []
    for key in sorted(buckets):
        item = buckets[key]
        item["partial"] = item["days_observed"] < 7
        result.append(item)
    return result


def _make_source(
    *,
    identifier: str,
    publisher: str,
    title: str,
    as_of: str | None,
    url: str,
    as_of_basis: str = "observation_date",
    identity: str = "official_data",
    detail: str | None = None,
) -> dict[str, Any]:
    return {
        "document_id": identifier[:200],
        "identifier": identifier[:200],
        "route": "dev-ecosystem",
        "source_type": "data_api",
        "identity": identity,
        "detail": detail or identity,
        "tier": 1,
        "publisher": publisher,
        "provider": f"dalton_dev_ecosystem:{publisher}",
        "title": title[:300],
        "as_of": (as_of or "")[:10],
        "as_of_basis": as_of_basis,
        "url": url,
        "private": False,
        "independent": True,
    }


def _resolve_window(start: str | None, end: str | None, today: date) -> tuple[date, date, date]:
    """Return (start, end, effective_end); defaults to the 30 days ending UTC yesterday."""
    yesterday = today - timedelta(days=1)
    end_date = validate_iso_date(end, today=today) if end and str(end).strip() else yesterday
    start_date = (
        validate_iso_date(start, today=today) if start and str(start).strip() else end_date - timedelta(days=29)
    )
    if start_date > end_date:
        raise ValueError("start must not be later than end")
    return start_date, end_date, min(end_date, yesterday)


def _clickhouse_pypi_url(sql: str, package: str, start_date: date, end_date: date) -> str:
    params = {
        "user": "demo",
        "default_format": "JSONCompact",
        "param_p": package,
        "param_s": start_date.isoformat(),
        "param_e": end_date.isoformat(),
        "query": sql,
    }
    return f"{_CLICKHOUSE_API_BASE}?{urlencode(params)}"


def _previous_calendar_month(ref_date: date) -> tuple[date, date]:
    last_day = ref_date.replace(day=1) - timedelta(days=1)
    first_day = last_day.replace(day=1)
    return first_day, last_day


def _extract_vscode_stats(raw_stats: Any) -> dict[str, Any]:
    stats: dict[str, Any] = {}
    if isinstance(raw_stats, list):
        for entry in raw_stats:
            if not isinstance(entry, dict):
                continue
            stat_name = entry.get("statisticName")
            if isinstance(stat_name, str):
                stats[stat_name] = entry.get("value")
    return stats


def _stat_int(stats: Mapping[str, Any], key: str) -> int | None:
    val = stats.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return int(round(val))


def _stat_float(stats: Mapping[str, Any], key: str) -> float | None:
    val = stats.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _fetch_rankings_pypi(
    query: str | None,
    limit: int,
    getter: Callable[[str], Any],
) -> tuple[
    list[dict[str, Any]],
    int,
    bool,
    str | None,
    str | None,
    str | None,
    list[str],
    list[str],
    dict[str, dict[str, str | None]] | None,
]:
    payload = getter(_TOP_PYPI_URL)
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        raise RuntimeError("Unexpected top-pypi-packages response")
    needle = query.lower() if query else None
    matched: list[dict[str, Any]] = []
    for rank, row in enumerate(payload["rows"], start=1):
        if not isinstance(row, dict):
            continue
        project = str(row.get("project") or "").strip()
        if not project:
            continue
        if needle and needle not in project.lower():
            continue
        matched.append(
            {
                "rank": rank,
                "name": project,
                "downloads_month": parse_comma_int(row.get("download_count")),
            }
        )
    generated_at = str(payload.get("last_update") or "").strip() or None
    as_of: str | None = None
    source_date: str | None = None
    windows: dict[str, dict[str, str | None]] | None = None
    warnings: list[str] = []
    if generated_at and len(generated_at) >= 10:
        try:
            gen_date = date.fromisoformat(generated_at[:10])
            win_start, win_end = _previous_calendar_month(gen_date)
            as_of = win_end.isoformat()
            source_date = f"{win_start.isoformat()}..{win_end.isoformat()}"
            windows = {
                "month": {
                    "start_date": win_start.isoformat(),
                    "end_date": win_end.isoformat(),
                }
            }
            warnings.extend(known_break_warnings("pypi", win_start, win_end))
        except ValueError:
            pass
    truncated = len(matched) > limit
    return (
        matched[:limit],
        len(matched),
        truncated,
        as_of,
        source_date,
        generated_at,
        [_TOP_PYPI_URL],
        warnings,
        windows,
    )


def _fetch_rankings_npm(
    query: str | None,
    limit: int,
    getter: Callable[[str], Any],
) -> tuple[list[dict[str, Any]], int | None, bool, str | None, str | None, list[str], list[str]]:
    if not query:
        raise ValueError("query is required for source='npm'")
    url = f"{_NPM_SEARCH_URL}?{urlencode({'text': query, 'size': limit})}"
    payload = getter(url)
    if not isinstance(payload, dict) or not isinstance(payload.get("objects"), list):
        raise RuntimeError("Unexpected npm search response")
    rows: list[dict[str, Any]] = []
    for rank, obj in enumerate(payload["objects"][:limit], start=1):
        if not isinstance(obj, dict):
            continue
        pkg = obj.get("package") if isinstance(obj.get("package"), dict) else {}
        name = str(pkg.get("name") or "").strip()
        if not name:
            continue
        dl = obj.get("downloads") if isinstance(obj.get("downloads"), dict) else {}
        links = pkg.get("links") if isinstance(pkg.get("links"), dict) else {}
        row: dict[str, Any] = {
            "rank": rank,
            "name": name,
            "version": pkg.get("version"),
            "downloads_weekly": parse_comma_int(dl.get("weekly")),
            "downloads_monthly": parse_comma_int(dl.get("monthly")),
            "latest_published_at": pkg.get("date"),
            "search_score": obj.get("searchScore"),
            "description": pkg.get("description") or "",
            "url": links.get("npm") or f"https://www.npmjs.com/package/{name}",
        }
        dependents = parse_comma_int(obj.get("dependents"))
        if dependents is not None:
            row["dependents"] = dependents
        rows.append(row)
    total_matched = parse_comma_int(payload.get("total"))
    truncated = (
        total_matched > len(rows)
        if total_matched is not None
        else len(payload["objects"]) > limit
    )
    # npm search `time` is response timestamp, not a stats observation date.
    return rows, total_matched, truncated, None, None, [url], []


def _fetch_rankings_vscode(
    query: str | None,
    limit: int,
    poster: Callable[..., Any],
) -> tuple[list[dict[str, Any]], int | None, bool, str | None, str | None, list[str], list[str]]:
    criteria: list[dict[str, Any]] = [
        {"filterType": 8, "value": "Microsoft.VisualStudio.Code"},
    ]
    if query:
        criteria.append({"filterType": 10, "value": query})
    criteria.append({"filterType": 12, "value": "4096"})
    body = {
        "filters": [
            {
                "criteria": criteria,
                "pageNumber": 1,
                "pageSize": limit,
                "sortBy": 4,
                "sortOrder": 0,
            }
        ],
        "assetTypes": [],
        "flags": _VSCODE_QUERY_FLAGS,
    }
    payload = poster(_VSCODE_QUERY_URL, body, headers=_VSCODE_QUERY_HEADERS)
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list) or not payload["results"]:
        raise RuntimeError("Unexpected VS Code Marketplace response")
    result0 = payload["results"][0]
    if not isinstance(result0, dict) or not isinstance(result0.get("extensions"), list):
        raise RuntimeError("Unexpected VS Code Marketplace results shape")
    exts = result0["extensions"]
    rows: list[dict[str, Any]] = []
    for rank, ext in enumerate(exts[:limit], start=1):
        if not isinstance(ext, dict):
            continue
        pub_obj = ext.get("publisher") if isinstance(ext.get("publisher"), dict) else {}
        publisher = str(pub_obj.get("publisherName") or "").strip()
        ext_name = str(ext.get("extensionName") or "").strip()
        full_name = f"{publisher}.{ext_name}" if publisher and ext_name else (ext_name or publisher)
        if not full_name:
            continue
        stats = _extract_vscode_stats(ext.get("statistics"))
        versions = ext.get("versions") if isinstance(ext.get("versions"), list) else []
        latest_version = versions[0].get("version") if versions and isinstance(versions[0], dict) else None
        rows.append(
            {
                "rank": rank,
                "name": full_name,
                "display_name": ext.get("displayName") or ext_name or full_name,
                "publisher": publisher or None,
                "extension_name": ext_name or None,
                "version": latest_version,
                "installs": _stat_int(stats, "install"),
                "update_count": _stat_int(stats, "updateCount"),
                "download_count": _stat_int(stats, "downloadCount"),
                "trending_daily": _stat_float(stats, "trendingdaily"),
                "trending_weekly": _stat_float(stats, "trendingweekly"),
                "trending_monthly": _stat_float(stats, "trendingmonthly"),
                "average_rating": _stat_float(stats, "averagerating"),
                "rating_count": _stat_int(stats, "ratingcount"),
                "last_updated": ext.get("lastUpdated"),
                "published_date": ext.get("publishedDate"),
                "description": ext.get("shortDescription") or "",
                "url": f"https://marketplace.visualstudio.com/items?itemName={full_name}",
            }
        )
    total_matched: int | None = None
    metadata = result0.get("resultMetadata")
    if isinstance(metadata, list):
        for group in metadata:
            if not isinstance(group, dict) or group.get("metadataType") != "ResultCount":
                continue
            for item in group.get("metadataItems") or []:
                if isinstance(item, dict) and item.get("name") == "TotalCount":
                    total_matched = parse_comma_int(item.get("count"))
                    break
    truncated = total_matched > len(rows) if total_matched is not None else len(exts) > limit
    return rows, total_matched, truncated, None, None, [_VSCODE_QUERY_URL], []


def _fetch_rankings_homebrew(
    src_key: str,
    query: str | None,
    limit: int,
    getter: Callable[[str], Any],
) -> tuple[list[dict[str, Any]], int, bool, str | None, str | None, list[str], list[str], dict[str, dict[str, str | None]]]:
    category, name_field = (
        ("cask-install", "cask") if src_key == "homebrew_cask" else ("install", "formula")
    )
    urls = {
        period: f"{_HOMEBREW_API_BASE}/analytics/{category}/{period}.json"
        for period in ("30d", "90d", "365d")
    }
    payloads: dict[str, dict[str, Any]] = {}
    windows: dict[str, dict[str, str | None]] = {}
    for period, url in urls.items():
        data = getter(url)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise RuntimeError(f"Unexpected Homebrew analytics response for {category}/{period}")
        payloads[period] = data
        windows[period] = {
            "start_date": str(data.get("start_date") or "").strip() or None,
            "end_date": str(data.get("end_date") or "").strip() or None,
        }

    def _index_counts(period: str) -> dict[str, int | None]:
        counts: dict[str, int | None] = {}
        for item in payloads[period]["items"]:
            if not isinstance(item, dict):
                continue
            item_name = str(item.get(name_field) or "").strip()
            if item_name:
                counts[item_name] = parse_comma_int(item.get("count"))
        return counts

    counts_90d = _index_counts("90d")
    counts_365d = _index_counts("365d")
    needle = query.lower() if query else None
    matched: list[dict[str, Any]] = []
    for idx, item in enumerate(payloads["30d"]["items"], start=1):
        if not isinstance(item, dict):
            continue
        item_name = str(item.get(name_field) or "").strip()
        if not item_name:
            continue
        if needle and needle not in item_name.lower():
            continue
        rank_raw = parse_comma_int(item.get("number"))
        raw_pct = item.get("percent")
        try:
            pct_30d = float(raw_pct) if raw_pct is not None and not isinstance(raw_pct, bool) else None
        except (TypeError, ValueError):
            pct_30d = None
        matched.append(
            {
                "rank": rank_raw if rank_raw is not None else idx,
                "name": item_name,
                "installs_30d": parse_comma_int(item.get("count")),
                "installs_90d": counts_90d.get(item_name),
                "installs_365d": counts_365d.get(item_name),
                "percent_30d": pct_30d,
            }
        )
    end_30d = windows["30d"]["end_date"]
    truncated = len(matched) > limit
    return matched[:limit], len(matched), truncated, end_30d, end_30d, list(urls.values()), [], windows


def _fetch_rankings_huggingface(
    query: str | None,
    limit: int,
    getter: Callable[[str], Any],
) -> tuple[list[dict[str, Any]], int | None, bool, str | None, str | None, list[str], list[str]]:
    params: dict[str, Any] = {"sort": "trendingScore", "direction": -1, "limit": limit}
    if query:
        params["search"] = query
    url = f"{_HF_MODELS_URL}?{urlencode(params)}"
    payload = getter(url)
    if not isinstance(payload, list):
        raise RuntimeError("Unexpected Hugging Face models response")
    rows: list[dict[str, Any]] = []
    for rank, item in enumerate(payload[:limit], start=1):
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or item.get("modelId") or "").strip()
        if not model_id:
            continue
        rows.append(
            {
                "rank": rank,
                "name": model_id,
                "downloads_30d": parse_comma_int(item.get("downloads")),
                "likes": parse_comma_int(item.get("likes")),
                "trending_score": item.get("trendingScore"),
                "pipeline_tag": item.get("pipeline_tag"),
                "library_name": item.get("library_name"),
                "created_at": item.get("createdAt"),
                "url": f"https://huggingface.co/{model_id}",
            }
        )
    # The API omits a total count; a full page may have more rows behind it.
    truncated = len(payload) >= limit
    return rows, None, truncated, None, None, [url], []


def _fetch_rankings_github_trending(
    query: str | None,
    limit: int,
    text_getter: Callable[[str], str],
) -> tuple[list[dict[str, Any]], int, bool, str | None, str | None, list[str], list[str]]:
    page_html = text_getter(_GITHUB_TRENDING_WEEKLY_URL)
    all_rows, warnings = parse_github_trending_html(page_html)
    needle = query.lower() if query else None
    if needle:
        matched = [
            row
            for row in all_rows
            if needle in row["name"].lower() or needle in row["description"].lower()
        ]
    else:
        matched = all_rows
    truncated = len(matched) > limit
    return matched[:limit], len(matched), truncated, None, None, [_GITHUB_TRENDING_WEEKLY_URL], warnings


def _fetch_rankings_github_new(
    query: str | None,
    limit: int,
    today: date,
    getter: Callable[[str], Any],
) -> tuple[list[dict[str, Any]], int | None, bool, str | None, str | None, list[str], list[str]]:
    cutoff = (today - timedelta(days=_GITHUB_NEW_LOOKBACK_DAYS)).isoformat()
    q_expr = f"{query} created:>{cutoff}" if query else f"created:>{cutoff}"
    endpoint = f"search/repositories?{urlencode({'q': q_expr, 'sort': 'stars', 'order': 'desc', 'per_page': limit})}"
    url = f"https://api.github.com/{endpoint}"
    payload = getter(endpoint)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise RuntimeError("Unexpected GitHub search repositories response")
    items = payload["items"]
    rows: list[dict[str, Any]] = []
    for rank, item in enumerate(items[:limit], start=1):
        if not isinstance(item, dict):
            continue
        full_name = str(item.get("full_name") or "").strip()
        if not full_name:
            continue
        raw_topics = item.get("topics")
        topics = [str(t) for t in raw_topics if t] if isinstance(raw_topics, list) else []
        rows.append(
            {
                "rank": rank,
                "name": full_name,
                "description": item.get("description") or "",
                "created_at": item.get("created_at"),
                "stars": parse_comma_int(item.get("stargazers_count")),
                "language": item.get("language"),
                "topics": topics,
                "url": item.get("html_url") or f"https://github.com/{full_name}",
            }
        )
    total_matched = parse_comma_int(payload.get("total_count"))
    warnings: list[str] = []
    incomplete = payload.get("incomplete_results") is True
    if incomplete:
        warnings.append("GitHub search marked results as incomplete (upstream timeout/cap).")
    truncated = incomplete or (
        total_matched > len(rows) if total_matched is not None else len(items) > limit
    )
    return rows, total_matched, truncated, None, None, [url], warnings


def fetch_ecosystem_rankings(
    source: str,
    query: str | None = None,
    limit: int = _RANKINGS_DEFAULT_LIMIT,
    *,
    now: datetime | None = None,
    fetch_json: Callable[[str], Any] | None = None,
    post_json: Callable[..., Any] | None = None,
    fetch_text: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Fetch stateless public developer ecosystem rankings/trending lists."""
    src_key = str(source or "").strip().lower()
    if src_key not in _RANKINGS_READING_KEYS:
        raise ValueError(
            f"source must be one of {list(_RANKINGS_READING_KEYS)}, got {source!r}"
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= _RANKINGS_MAX_LIMIT):
        raise ValueError(f"limit must be an integer between 1 and {_RANKINGS_MAX_LIMIT}, got {limit!r}")
    if src_key == "github_new" and limit > _GITHUB_NEW_MAX_LIMIT:
        raise ValueError(
            f"limit must be at most {_GITHUB_NEW_MAX_LIMIT} for source='github_new', got {limit!r}"
        )
    cleaned_query = str(query).strip() or None if query is not None else None
    getter = fetch_json if fetch_json is not None else http_get_json
    poster = post_json if post_json is not None else http_post_json
    text_getter = fetch_text if fetch_text is not None else http_get_text
    fetched_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    fetched_at = fetched_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    windows: dict[str, dict[str, str | None]] | None = None
    source_generated_at: str | None = None
    if src_key == "pypi":
        rows, total_matched, truncated, as_of, source_date, source_generated_at, urls, warnings, windows = (
            _fetch_rankings_pypi(cleaned_query, limit, getter)
        )
    elif src_key == "npm":
        rows, total_matched, truncated, as_of, source_date, urls, warnings = _fetch_rankings_npm(
            cleaned_query, limit, getter
        )
    elif src_key == "vscode":
        rows, total_matched, truncated, as_of, source_date, urls, warnings = _fetch_rankings_vscode(
            cleaned_query, limit, poster
        )
    elif src_key in ("homebrew_cask", "homebrew_formula"):
        rows, total_matched, truncated, as_of, source_date, urls, warnings, windows = _fetch_rankings_homebrew(
            src_key, cleaned_query, limit, getter
        )
    elif src_key == "github_trending":
        rows, total_matched, truncated, as_of, source_date, urls, warnings = _fetch_rankings_github_trending(
            cleaned_query, limit, text_getter
        )
    elif src_key == "github_new":
        gh_getter = fetch_json if fetch_json is not None else github_public_json
        rows, total_matched, truncated, as_of, source_date, urls, warnings = _fetch_rankings_github_new(
            cleaned_query, limit, fetched_dt.date(), gh_getter
        )
    else:
        rows, total_matched, truncated, as_of, source_date, urls, warnings = _fetch_rankings_huggingface(
            cleaned_query, limit, getter
        )

    publisher = _RANKINGS_PUBLISHERS[src_key]
    src_identity = "derived" if src_key == "pypi" else "official_data"
    src_detail = "third_party_derived" if src_key == "pypi" else "official_data"
    src_as_of_basis = "observation_date" if as_of else "request_date"
    sources = [
        _make_source(
            identifier=f"rankings:{src_key}:{cleaned_query or 'all'}:{as_of or fetched_at[:10]}",
            publisher=publisher,
            title=f"{publisher} rankings" + (f" ({cleaned_query})" if cleaned_query else ""),
            as_of=as_of or fetched_at[:10],
            url=urls[0],
            as_of_basis=src_as_of_basis,
            identity=src_identity,
            detail=src_detail,
        )
    ]
    result: dict[str, Any] = {
        "_sources": sources,
        "ok": True,
        "status": "ok",
        "ranking_source": src_key,
        "provider": publisher,
        "query": cleaned_query,
        "limit": limit,
        "fetched_at": fetched_at,
        "as_of": as_of,
        "source_date": source_date,
        "total_matched": total_matched,
        "truncated": bool(truncated),
        "source_urls": urls,
        "warnings": warnings,
        "reading": get_reading(_RANKINGS_READING_KEYS[src_key]),
        "rows": rows,
    }
    if source_generated_at is not None:
        result["source_generated_at"] = source_generated_at
    if windows is not None:
        result["windows"] = windows
    return result


def _fetch_npm_daily_range(
    package: str,
    start_date: date,
    end_date: date,
    *,
    fetch_json: Callable[[str], Any],
) -> tuple[dict[str, int], list[str]]:
    if start_date > end_date:
        return {}, []
    encoded = _encode_npm_package(package)
    by_day: dict[str, int] = {}
    urls: list[str] = []
    cur = start_date
    while cur <= end_date:
        chunk_end = min(end_date, cur + timedelta(days=_NPM_MAX_WINDOW_DAYS - 1))
        url = f"{_NPM_API_BASE}/downloads/range/{cur.isoformat()}:{chunk_end.isoformat()}/{encoded}"
        urls.append(url)
        payload = fetch_json(url)
        if not isinstance(payload, dict) or not isinstance(payload.get("downloads"), list):
            raise ValueError(f"Unexpected npm downloads response for {package}")
        for row in payload["downloads"]:
            if not isinstance(row, dict):
                continue
            day = str(row.get("day") or "").strip()
            count = row.get("downloads")
            if not day or isinstance(count, bool) or not isinstance(count, int):
                continue
            if start_date.isoformat() <= day <= end_date.isoformat():
                by_day[day] = count
        cur = chunk_end + timedelta(days=1)
    return by_day, urls


def _fetch_pypi_daily_range(
    package: str,
    start_date: date,
    end_date: date,
    *,
    include_mirrors: bool,
    fetch_json: Callable[[str], Any],
) -> tuple[dict[str, int], list[str]]:
    if start_date > end_date:
        return {}, []
    encoded = quote(package, safe="")
    mirrors_flag = "true" if include_mirrors else "false"
    target_category = "with_mirrors" if include_mirrors else "without_mirrors"
    url = f"{_PYPISTATS_API_BASE}/packages/{encoded}/overall?{urlencode({'mirrors': mirrors_flag})}"
    payload = fetch_json(url)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError(f"Unexpected pypistats response for {package}")
    by_day: dict[str, int] = {}
    for row in payload["data"]:
        if not isinstance(row, dict) or row.get("category") != target_category:
            continue
        day = str(row.get("date") or "").strip()
        count = row.get("downloads")
        if not day or isinstance(count, bool) or not isinstance(count, int):
            continue
        if start_date.isoformat() <= day <= end_date.isoformat():
            by_day[day] = count
    return by_day, [url]


def _fetch_pypi_clickhouse_daily_range(
    package: str,
    start_date: date,
    end_date: date,
    *,
    fetch_json: Callable[[str], Any],
) -> tuple[dict[str, int], list[str]]:
    if start_date > end_date:
        return {}, []
    sql = (
        "SELECT toString(date), sum(count) "
        "FROM pypi.pypi_downloads_per_day "
        "WHERE project = {p:String} AND date >= {s:Date} AND date <= {e:Date} "
        "GROUP BY date ORDER BY date"
    )
    url = _clickhouse_pypi_url(sql, package, start_date, end_date)
    payload = fetch_json(url)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError(f"Unexpected ClickHouse PyPI response for {package}")
    start_iso = start_date.isoformat()
    end_iso = end_date.isoformat()
    by_day: dict[str, int] = {}
    for row in payload["data"]:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        day = str(row[0] or "").strip()
        count = parse_comma_int(row[1])
        if not day or count is None:
            continue
        if start_iso <= day <= end_iso:
            by_day[day] = by_day.get(day, 0) + count
    if not by_day:
        raise UpstreamHttpError(404, f"No PyPI downloads recorded for {package} in this range; check the name and dates")
    return by_day, [url]


def _complete_window(by_day: dict[str, int], window_end: date, length: int = 28) -> list[int] | None:
    """Daily values of the window ending on ``window_end``, or None when a day is missing."""
    days = [(window_end - timedelta(days=offset)).isoformat() for offset in range(length - 1, -1, -1)]
    if not all(day in by_day for day in days):
        return None
    return [by_day[day] for day in days]


def _compute_package_metrics(by_day: dict[str, int], effective_end: date, *, has_window: bool) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "last_28d": None,
        "prior_28d": None,
        "change_28d_pct": None,
        "median_day_change_28d_pct": None,
        "same_28d_year_ago": None,
        "change_yoy_pct": None,
        "peak_day": None,
        "peak_day_share_pct": None,
        "share_last_28d_pct": None,
        "share_prior_28d_pct": None,
        "share_change_pp": None,
    }
    if not has_window:
        return empty
    recent_days, prior_days, year_ago_days = (
        _complete_window(by_day, effective_end - timedelta(days=back)) for back in (0, 28, 364)
    )
    last_28d, prior_28d, same_28d_year_ago = (
        None if days is None else sum(days) for days in (recent_days, prior_days, year_ago_days)
    )

    change_28d_pct = (
        round(100.0 * (last_28d - prior_28d) / prior_28d, 2)
        if last_28d is not None and prior_28d is not None and prior_28d > 0
        else None
    )
    median_day_change_28d_pct: float | None = None
    if recent_days is not None and prior_days is not None:
        recent, before = statistics.median(recent_days), statistics.median(prior_days)
        if before > 0:
            median_day_change_28d_pct = round(100.0 * (recent - before) / before, 2)
    change_yoy_pct = (
        round(100.0 * (last_28d - same_28d_year_ago) / same_28d_year_ago, 2)
        if last_28d is not None and same_28d_year_ago is not None and same_28d_year_ago > 0
        else None
    )

    peak_day: str | None = None
    peak_day_share_pct: float | None = None
    if last_28d is not None:
        last_days = [(effective_end - timedelta(days=offset)).isoformat() for offset in range(27, -1, -1)]
        best_day = last_days[0]
        best_val = by_day[best_day]
        for day in last_days[1:]:
            if by_day[day] > best_val:
                best_day = day
                best_val = by_day[day]
        peak_day = best_day
        peak_day_share_pct = round(100.0 * best_val / last_28d, 2) if last_28d > 0 else None

    return {
        "last_28d": last_28d,
        "prior_28d": prior_28d,
        "change_28d_pct": change_28d_pct,
        "median_day_change_28d_pct": median_day_change_28d_pct,
        "same_28d_year_ago": same_28d_year_ago,
        "change_yoy_pct": change_yoy_pct,
        "peak_day": peak_day,
        "peak_day_share_pct": peak_day_share_pct,
        "share_last_28d_pct": None,
        "share_prior_28d_pct": None,
        "share_change_pp": None,
    }


def _record_batch_error(items: list[dict[str, Any]], key: str, name: str, exc: Exception) -> None:
    if isinstance(exc, UpstreamHttpError):
        if exc.rate_limited:
            items.append(
                {
                    "ok": False,
                    key: name,
                    "error": "rate_limited",
                    "detail": str(exc),
                    **cooldown_fields(exc.retry_after),
                }
            )
        else:
            items.append(
                {
                    "ok": False,
                    key: name,
                    **error_from_upstream(str(exc), status=exc.status, retry_after=exc.retry_after),
                }
            )
    else:
        items.append(
            {
                "ok": False,
                key: name,
                "error": "upstream_error",
                "detail": f"{type(exc).__name__}: {exc}",
            }
        )


def fetch_package_downloads(
    packages: str | list[str] | tuple[str, ...],
    registry: str = "npm",
    start: str | None = None,
    end: str | None = None,
    granularity: str = "day",
    include_mirrors: bool = False,
    *,
    today: date | None = None,
    fetch_json: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch npm or PyPI package downloads with totals, metrics, shares, and reading notes."""
    getter = fetch_json if fetch_json is not None else http_get_json
    reg = str(registry or "").strip().lower()
    if reg not in ("npm", "pypi"):
        raise ValueError(f"registry must be 'npm' or 'pypi', got {registry!r}")
    gran = str(granularity or "").strip().lower()
    if gran not in ("day", "week"):
        raise ValueError(f"granularity must be 'day' or 'week', got {granularity!r}")
    pkg_list = _normalize_packages(packages, reg)

    eff_today = today or datetime.now(timezone.utc).date()
    start_date, end_date, effective_end = _resolve_window(start, end, eff_today)
    excluded_today = end_date >= eff_today
    has_window = start_date <= effective_end
    expected_dates = _date_range(start_date, effective_end)
    use_clickhouse = reg == "pypi" and (eff_today - start_date).days > _PYPISTATS_HISTORY_DAYS
    provider = "npm" if reg == "npm" else ("clickhouse_public_pypi" if use_clickhouse else "pypistats")

    warnings: list[str] = []
    if excluded_today:
        warnings.append(
            f"UTC today ({eff_today.isoformat()}) is incomplete and excluded from series and totals."
        )
    if use_clickhouse:
        warnings.append(
            "长历史取自 ClickHouse 公开库，计数含镜像，比默认的不含镜像口径略高，不要和 179 天内默认查询的数字混用。"
        )
    if reg == "pypi" and has_window:
        warnings.extend(known_break_warnings("pypi", start_date, effective_end))
    if len(expected_dates) < 56:
        warnings.append("窗口不足 56 天，算不出 28 天变化；要看趋势，把 start 设到 56 天以前。")

    items: list[dict[str, Any]] = []
    all_urls: list[str] = []
    all_missing: set[str] = set()
    all_pending: set[str] = set()
    if excluded_today:
        all_missing.add(eff_today.isoformat())
        all_pending.add(eff_today.isoformat())
    observed_max: str | None = None
    observed_date_sets: set[tuple[str, ...]] = set()
    first_upstream_error: UpstreamHttpError | None = None

    for pkg in pkg_list:
        try:
            if reg == "npm":
                by_day, urls = _fetch_npm_daily_range(pkg, start_date, effective_end, fetch_json=getter)
            elif use_clickhouse:
                by_day, urls = _fetch_pypi_clickhouse_daily_range(
                    pkg, start_date, effective_end, fetch_json=getter
                )
            else:
                by_day, urls = _fetch_pypi_daily_range(
                    pkg,
                    start_date,
                    effective_end,
                    include_mirrors=include_mirrors,
                    fetch_json=getter,
                )
        except UpstreamHttpError as exc:
            if first_upstream_error is None or (exc.rate_limited and not first_upstream_error.rate_limited):
                first_upstream_error = exc
            _record_batch_error(items, "package", pkg, exc)
            continue
        except Exception as exc:
            _record_batch_error(items, "package", pkg, exc)
            continue

        all_urls.extend(urls)
        daily_rows = [{"date": day, "downloads": by_day[day]} for day in sorted(by_day)]
        observed_dates = set(by_day.keys())
        observed_date_sets.add(tuple(sorted(observed_dates)))
        missing, pending_recent = _classify_missing_dates(expected_dates, observed_dates, eff_today)
        if excluded_today:
            missing.append(eff_today.isoformat())
            pending_recent.append(eff_today.isoformat())
        all_missing.update(missing)
        all_pending.update(pending_recent)
        pkg_as_of = daily_rows[-1]["date"] if daily_rows else None
        if pkg_as_of and (observed_max is None or pkg_as_of > observed_max):
            observed_max = pkg_as_of
        total = sum(row["downloads"] for row in daily_rows) if daily_rows else None
        series = daily_rows if gran == "day" else _aggregate_weekly(daily_rows)
        metrics = _compute_package_metrics(by_day, effective_end, has_window=has_window)
        items.append(
            {
                "ok": True,
                "package": pkg,
                "total": total,
                "share": None,
                "share_pct": None,
                "metrics": metrics,
                "as_of": pkg_as_of,
                "days_observed": len(daily_rows),
                "missing_dates": missing,
                "pending_recent_dates": pending_recent,
                "series": series,
                "source_urls": urls,
            }
        )

    succeeded = [item for item in items if item.get("ok")]
    if not succeeded:
        if first_upstream_error is not None:
            raise first_upstream_error
        first_err = items[0]
        raise RuntimeError(str(first_err.get("detail") or first_err.get("error") or "Download query failed"))

    failed = [item for item in items if not item.get("ok")]
    empty_pkgs = [item["package"] for item in succeeded if item["total"] is None]

    batch_total: int | None = None
    if failed:
        reasons = "; ".join(f"{item['package']} ({item.get('error')})" for item in failed)
        warnings.append(f"Shares omitted because package(s) failed: {reasons}.")
    elif empty_pkgs:
        warnings.append(
            f"Shares omitted because package(s) have no observations in range: {', '.join(empty_pkgs)}."
        )
    elif len(observed_date_sets) > 1:
        warnings.append("Full-range shares omitted because packages do not cover identical observed dates.")
    else:
        batch_total = sum(int(item["total"]) for item in succeeded)
        if batch_total > 0:
            for item in succeeded:
                item["share"] = round(item["total"] / batch_total, 6)
                item["share_pct"] = round(100.0 * item["total"] / batch_total, 2)

    if not failed and len(succeeded) > 1:
        # Each 28-day sum is null unless every day is present, so the windows already line up.
        for field in ("last_28d", "prior_28d"):
            values = [item["metrics"][field] for item in succeeded]
            if None not in values and sum(values) > 0:
                for item, value in zip(succeeded, values, strict=True):
                    item["metrics"][f"share_{field}_pct"] = round(100.0 * value / sum(values), 4)
        for item in succeeded:
            last, prior = (item["metrics"][f"share_{field}_pct"] for field in ("last_28d", "prior_28d"))
            if last is not None and prior is not None:
                item["metrics"]["share_change_pp"] = round(last - prior, 4)

    if all_pending:
        warnings.append(
            f"Latest date(s) not yet published (not treated as 0): {', '.join(sorted(all_pending))}"
        )

    dedup_urls = list(dict.fromkeys(all_urls))
    fallback_url = (
        _NPM_API_BASE
        if reg == "npm"
        else (_CLICKHOUSE_API_BASE if use_clickhouse else _PYPISTATS_API_BASE)
    )
    sources = [
        _make_source(
            identifier=f"{reg}:downloads:{','.join(pkg_list)}:{start_date.isoformat()}:{end_date.isoformat()}",
            publisher=provider,
            title=f"{provider} downloads ({', '.join(pkg_list[:3])})",
            as_of=observed_max,
            url=dedup_urls[0] if dedup_urls else fallback_url,
        )
    ]
    reading_key = "npm_downloads" if reg == "npm" else "pypi_downloads"
    return {
        "_sources": sources,
        "ok": True,
        "status": "ok" if not failed else "partial",
        "registry": reg,
        "provider": provider,
        "granularity": gran,
        "include_mirrors": (use_clickhouse or bool(include_mirrors)) if reg == "pypi" else None,
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
        "effective_end": effective_end.isoformat() if has_window else None,
        "as_of": observed_max,
        "batch_total": batch_total,
        "missing_dates": sorted(all_missing),
        "pending_recent_dates": sorted(all_pending),
        "source_urls": dedup_urls,
        "packages": items,
        "warnings": warnings,
        "reading": get_reading(reading_key),
    }


def fetch_pypi_download_breakdown(
    package: str,
    by: str,
    start: str | None = None,
    end: str | None = None,
    *,
    today: date | None = None,
    fetch_json: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch top-20 PyPI download breakdown from ClickHouse public tables."""
    by_key = str(by or "").strip().lower()
    if by_key not in _PYPI_BREAKDOWN_TABLES:
        raise ValueError(
            f"by must be one of {list(_PYPI_BREAKDOWN_TABLES)}, got {by!r}"
        )
    pkg_list = _normalize_packages(package, "pypi")
    if len(pkg_list) != 1:
        raise ValueError("package must be a single PyPI package name")
    canonical_pkg = pkg_list[0]
    table_name, col_name = _PYPI_BREAKDOWN_TABLES[by_key]

    eff_today = today or datetime.now(timezone.utc).date()
    start_date, end_date, effective_end = _resolve_window(start, end, eff_today)
    excluded_today = end_date >= eff_today
    has_window = start_date <= effective_end
    warnings: list[str] = []
    if excluded_today:
        warnings.append(
            f"UTC today ({eff_today.isoformat()}) is incomplete and excluded from breakdown totals."
        )
    if has_window:
        warnings.extend(known_break_warnings("pypi", start_date, effective_end))

    totals: dict[str, int] = defaultdict(int)
    as_of: str | None = None
    urls: list[str] = []
    if has_window:
        sql = (
            f"SELECT {col_name}, sum(count), toString(max(date)) "
            f"FROM {table_name} "
            "WHERE project = {p:String} AND date >= {s:Date} AND date <= {e:Date} "
            f"GROUP BY {col_name}"
        )
        url = _clickhouse_pypi_url(sql, canonical_pkg, start_date, effective_end)
        urls.append(url)
        getter = fetch_json if fetch_json is not None else http_get_json
        payload = getter(url)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError(f"Unexpected ClickHouse PyPI breakdown response for {canonical_pkg}")
        for row in payload["data"]:
            if not isinstance(row, (list, tuple)) or len(row) < 3:
                continue
            val = str(row[0] if row[0] is not None else "").strip() or "unknown"
            count = parse_comma_int(row[1])
            if count is None:
                continue
            totals[val] += count
            as_of = max(as_of or "", str(row[2]))

    total = sum(totals.values()) if totals else None
    if has_window and not totals:
        warnings.append("No downloads recorded in this range; check the package name and dates.")
    ranked = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))
    rows_truncated = len(ranked) > _PYPI_BREAKDOWN_TOP_N
    rows = [
        {
            "value": val,
            "downloads": count,
            "share_pct": round(100.0 * count / total, 2) if total else None,
        }
        for val, count in ranked[:_PYPI_BREAKDOWN_TOP_N]
    ]
    sources = [
        _make_source(
            identifier=f"pypi:breakdown:{canonical_pkg}:{by_key}:{start_date.isoformat()}:{effective_end.isoformat()}",
            publisher="clickhouse_public_pypi",
            title=f"PyPI {by_key} breakdown ({canonical_pkg})",
            as_of=as_of,
            url=urls[0] if urls else _CLICKHOUSE_API_BASE,
        )
    ]
    return {
        "_sources": sources,
        "ok": True,
        "status": "ok",
        "package": canonical_pkg,
        "by": by_key,
        "provider": "clickhouse_public_pypi",
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
        "effective_end": effective_end.isoformat() if has_window else None,
        "as_of": as_of,
        "total": total,
        "total_groups": len(ranked),
        "rows_truncated": rows_truncated,
        "source_urls": urls,
        "warnings": warnings,
        "reading": get_reading("pypi_breakdown"),
        "rows": rows,
    }


def classify_npm_version(version: str) -> str | None:
    """Return the detected platform suffix (incl. Rust triples & `.N` builds) or None."""
    cleaned = str(version or "").strip()
    if "-" not in cleaned:
        return None
    prerelease = cleaned.split("-", 1)[1]
    match = _PLATFORM_SUFFIX_RE.search(prerelease)
    return match.group("plat").lower() if match else None


def fetch_npm_version_downloads(
    package: str,
    *,
    today: date | None = None,
    top_n: int = 100,
    fetch_json: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch trailing 7-day npm downloads per version, separating platform-suffixed versions."""
    cleaned_pkg = str(package or "").strip()
    if not _NPM_PKG_RE.fullmatch(cleaned_pkg):
        raise ValueError(f"Invalid npm package name: {package!r}")
    cap = max(1, min(int(top_n), 500))
    eff_today = today or datetime.now(timezone.utc).date()
    url = f"{_NPM_API_BASE}/versions/{_encode_npm_package(cleaned_pkg)}/last-week"
    getter = fetch_json if fetch_json is not None else http_get_json
    payload = getter(url)
    if not isinstance(payload, dict) or not isinstance(payload.get("downloads"), dict):
        raise ValueError(f"Unexpected npm versions response for {cleaned_pkg}")

    base_versions: list[dict[str, Any]] = []
    platform_versions: list[dict[str, Any]] = []
    platform_totals: dict[str, int] = defaultdict(int)
    for ver, raw_count in payload["downloads"].items():
        if isinstance(raw_count, bool) or not isinstance(raw_count, int):
            continue
        platform = classify_npm_version(ver)
        if platform is not None:
            platform_versions.append({"version": ver, "platform": platform, "downloads": raw_count})
            platform_totals[platform] += raw_count
        else:
            base_versions.append({"version": ver, "downloads": raw_count})

    base_versions.sort(key=lambda row: (-row["downloads"], row["version"]))
    platform_versions.sort(key=lambda row: (-row["downloads"], row["version"]))
    base_total = sum(row["downloads"] for row in base_versions)
    platform_total = sum(row["downloads"] for row in platform_versions)
    raw_total = base_total + platform_total
    has_platform = bool(platform_versions)

    warnings: list[str] = []
    if has_platform:
        warnings.append(
            "Detected platform-suffixed versions (e.g. darwin-arm64 / aarch64-apple-darwin / linux-x64). "
            "Packages publishing platform binaries as versions cause raw_total to double-count."
        )

    platform_breakdown = [
        {"platform": plat, "downloads": count}
        for plat, count in sorted(platform_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    sources = [
        _make_source(
            identifier=f"npm:versions:{cleaned_pkg}:last-week:{eff_today.isoformat()}",
            publisher="npm",
            title=f"npm version downloads {cleaned_pkg} (last-week)",
            as_of=eff_today.isoformat(),
            url=url,
        )
    ]
    return {
        "_sources": sources,
        "ok": True,
        "status": "ok",
        "package": payload.get("package") or cleaned_pkg,
        "window": "last-week",
        "as_of": eff_today.isoformat(),
        "as_of_basis": "request_date (npm /versions/.../last-week omits an explicit end date)",
        "raw_total": raw_total,
        "base_total": base_total,
        "platform_total": platform_total,
        "has_platform_versions": has_platform,
        "platform_breakdown": platform_breakdown,
        "base_versions_count": len(base_versions),
        "platform_versions_count": len(platform_versions),
        "base_versions_truncated": len(base_versions) > cap,
        "platform_versions_truncated": len(platform_versions) > cap,
        "base_versions": base_versions[:cap],
        "platform_versions": platform_versions[:cap],
        "source_urls": [url],
        "missing_dates": [],
        "warnings": warnings,
        "reading": get_reading("npm_version_breakdown"),
    }


def _normalize_channel_names(names: str | list[str] | tuple[str, ...], channel: str) -> list[str]:
    if channel == "github_release":
        return _normalize_repo_list(names)
    raw = _split_names(names, "names")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        if channel == "homebrew":
            if not _HOMEBREW_NAME_RE.fullmatch(item):
                raise ValueError(f"Invalid homebrew formula/cask name: {item!r}")
            canonical = item.lower()
        elif channel == "docker":
            candidate = item if "/" in item else f"library/{item}"
            if not _SLASH_NAME_RE.fullmatch(candidate):
                raise ValueError(f"Invalid docker repository name: {item!r}")
            canonical = candidate
        else:
            candidate = item if "/" in item else f"conda-forge/{item}"
            if not _SLASH_NAME_RE.fullmatch(candidate):
                raise ValueError(f"Invalid conda package name: {item!r}")
            canonical = candidate
        if canonical not in seen:
            seen.add(canonical)
            cleaned.append(canonical)
    return cleaned


def _fetch_homebrew_item(name: str, getter: Callable[[str], Any]) -> dict[str, Any]:
    formula_url = f"{_HOMEBREW_API_BASE}/formula/{quote(name, safe='')}.json"
    kind = "formula"
    url = formula_url
    try:
        payload = getter(formula_url)
    except UpstreamHttpError as exc:
        if exc.status != 404:
            raise
        cask_url = f"{_HOMEBREW_API_BASE}/cask/{quote(name, safe='')}.json"
        kind = "cask"
        url = cask_url
        payload = getter(cask_url)
    if not isinstance(payload, dict):
        raise ValueError(f"Unexpected Homebrew response for {name}")
    analytics = payload.get("analytics")
    install_map = analytics.get("install") if isinstance(analytics, dict) else None
    install_map = install_map if isinstance(install_map, dict) else {}

    def _exact_count(bucket_name: str) -> int | None:
        bucket = install_map.get(bucket_name)
        if not isinstance(bucket, dict):
            return None
        raw = bucket.get(name)
        return raw if isinstance(raw, int) and not isinstance(raw, bool) else None

    i30 = _exact_count("30d")
    i90 = _exact_count("90d")
    i365 = _exact_count("365d")
    monthly_avg_last_30d = i30
    monthly_avg_31_90d = round((i90 - i30) / 2, 2) if i90 is not None and i30 is not None else None
    monthly_avg_91_365d = round((i365 - i90) / 275 * 30, 2) if i365 is not None and i90 is not None else None
    gen_date = str(payload.get("generated_date") or "").strip() or None
    return {
        "ok": True,
        "name": name,
        "kind": kind,
        "installs_30d": i30,
        "installs_90d": i90,
        "installs_365d": i365,
        "monthly_avg_last_30d": monthly_avg_last_30d,
        "monthly_avg_31_90d": monthly_avg_31_90d,
        "monthly_avg_91_365d": monthly_avg_91_365d,
        "as_of": gen_date,
        "source_urls": [url],
    }


def _fetch_docker_item(name: str, getter: Callable[[str], Any], eff_today: date) -> dict[str, Any]:
    namespace, repo = name.split("/", 1)
    url = f"{_DOCKER_HUB_API_BASE}/{quote(namespace, safe='')}/{quote(repo, safe='')}/"
    payload = getter(url)
    if not isinstance(payload, dict):
        raise ValueError(f"Unexpected Docker Hub response for {name}")
    raw_pulls = payload.get("pull_count")
    pulls = raw_pulls if isinstance(raw_pulls, int) and not isinstance(raw_pulls, bool) else None
    return {
        "ok": True,
        "name": name,
        "pull_count_cumulative": pulls,
        "last_updated": payload.get("last_updated"),
        "date_registered": payload.get("date_registered"),
        "as_of": eff_today.isoformat(),
        "source_urls": [url],
    }


def _fetch_conda_item(name: str, getter: Callable[[str], Any], eff_today: date) -> dict[str, Any]:
    owner, pkg = name.split("/", 1)
    url = f"{_ANACONDA_API_BASE}/{quote(owner, safe='')}/{quote(pkg, safe='')}"
    payload = getter(url)
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        raise ValueError(f"Unexpected Anaconda response for {name}")
    downloads_cumulative = 0
    by_version: dict[str, dict[str, Any]] = {}
    for entry in payload["files"]:
        if not isinstance(entry, dict):
            continue
        nd = entry.get("ndownloads")
        if isinstance(nd, bool) or not isinstance(nd, int):
            continue
        downloads_cumulative += nd
        ver = str(entry.get("version") or "unknown").strip() or "unknown"
        upload_time = str(entry.get("upload_time") or "").strip() or None
        bucket = by_version.setdefault(
            ver, {"version": ver, "downloads": 0, "earliest_upload_time": None}
        )
        bucket["downloads"] += nd
        if upload_time is not None and (
            bucket["earliest_upload_time"] is None or upload_time < bucket["earliest_upload_time"]
        ):
            bucket["earliest_upload_time"] = upload_time
    ranked = sorted(by_version.values(), key=lambda row: (-row["downloads"], row["version"]))
    return {
        "ok": True,
        "name": name,
        "downloads_cumulative": downloads_cumulative,
        "versions_count": len(ranked),
        "versions_truncated": len(ranked) > _CONDA_TOP_VERSIONS,
        "top_versions": ranked[:_CONDA_TOP_VERSIONS],
        "as_of": eff_today.isoformat(),
        "source_urls": [url],
    }


def _fetch_github_release_item(name: str, getter: Callable[[str], Any], eff_today: date) -> dict[str, Any]:
    endpoint = f"repos/{name}/releases?per_page={_GITHUB_RELEASE_LIMIT}"
    url = f"https://api.github.com/{endpoint}"
    payload = getter(endpoint)
    if not isinstance(payload, list):
        raise ValueError(f"Unexpected GitHub releases response for {name}")
    releases: list[dict[str, Any]] = []
    downloads_total_listed = 0
    top_asset_downloads = 0
    top_asset_name: str | None = None

    for item in payload:
        if not isinstance(item, dict):
            continue
        assets_raw = item.get("assets") if isinstance(item.get("assets"), list) else []
        assets: list[dict[str, Any]] = []
        rel_downloads = 0
        for asset in assets_raw:
            if not isinstance(asset, dict):
                continue
            dl = asset.get("download_count")
            if isinstance(dl, bool) or not isinstance(dl, int):
                continue
            asset_name = str(asset.get("name") or "")
            rel_downloads += dl
            assets.append({"name": asset_name, "downloads": dl})
            if dl > top_asset_downloads or (dl == top_asset_downloads and top_asset_name is None and dl > 0):
                top_asset_downloads = dl
                top_asset_name = asset_name
        assets.sort(key=lambda row: (-row["downloads"], row["name"]))
        downloads_total_listed += rel_downloads
        pub_at = str(item.get("published_at") or "").strip() or None
        releases.append(
            {
                "tag_name": item.get("tag_name"),
                "published_at": pub_at,
                "downloads": rel_downloads,
                "top_assets": assets[:_GITHUB_TOP_ASSETS],
            }
        )

    top_asset_share_pct = (
        round(100.0 * top_asset_downloads / downloads_total_listed, 2)
        if downloads_total_listed > 0
        else None
    )
    return {
        "ok": True,
        "name": name,
        "releases_count": len(releases),
        "downloads_total_listed": downloads_total_listed,
        "top_asset_name": top_asset_name,
        "top_asset_share_pct": top_asset_share_pct,
        "releases": releases,
        "as_of": eff_today.isoformat(),
        "source_urls": [url],
    }


def fetch_install_channel_stats(
    names: str | list[str] | tuple[str, ...],
    channel: str,
    *,
    today: date | None = None,
    fetch_json: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch install/download stats from Homebrew, Docker Hub, Conda, or GitHub Releases."""
    ch = str(channel or "").strip().lower()
    if ch not in _INSTALL_CHANNEL_PUBLISHERS:
        raise ValueError(
            f"channel must be one of {list(_INSTALL_CHANNEL_PUBLISHERS)}, got {channel!r}"
        )
    name_list = _normalize_channel_names(names, ch)
    eff_today = today or datetime.now(timezone.utc).date()
    getter = (
        fetch_json
        if fetch_json is not None
        else (github_public_json if ch == "github_release" else http_get_json)
    )

    items: list[dict[str, Any]] = []
    all_urls: list[str] = []
    first_upstream_error: UpstreamHttpError | None = None

    for name in name_list:
        try:
            if ch == "homebrew":
                row = _fetch_homebrew_item(name, getter)
            elif ch == "docker":
                row = _fetch_docker_item(name, getter, eff_today)
            elif ch == "conda":
                row = _fetch_conda_item(name, getter, eff_today)
            else:
                row = _fetch_github_release_item(name, getter, eff_today)
            items.append(row)
            all_urls.extend(row["source_urls"])
        except UpstreamHttpError as exc:
            if first_upstream_error is None or (exc.rate_limited and not first_upstream_error.rate_limited):
                first_upstream_error = exc
            _record_batch_error(items, "name", name, exc)
        except Exception as exc:
            _record_batch_error(items, "name", name, exc)

    succeeded = [item for item in items if item.get("ok")]
    if not succeeded:
        if first_upstream_error is not None:
            raise first_upstream_error
        first_err = items[0]
        raise RuntimeError(str(first_err.get("detail") or first_err.get("error") or "Channel query failed"))

    failed = [item for item in items if not item.get("ok")]
    warnings: list[str] = []
    if failed:
        reasons = "; ".join(f"{item['name']} ({item.get('error')})" for item in failed)
        warnings.append(f"Partial result; failed item(s): {reasons}.")

    publisher = _INSTALL_CHANNEL_PUBLISHERS[ch]
    as_of = max((str(item["as_of"]) for item in succeeded if item.get("as_of")), default=None)
    dedup_urls = list(dict.fromkeys(all_urls))
    sources = [
        _make_source(
            identifier=f"{ch}:stats:{item['name']}:{item.get('as_of') or eff_today.isoformat()}",
            publisher=publisher,
            title=f"{publisher} stats ({item['name']})",
            as_of=item.get("as_of"),
            url=item["source_urls"][0],
        )
        for item in succeeded
    ]
    return {
        "_sources": sources,
        "ok": True,
        "status": "ok" if not failed else "partial",
        "channel": ch,
        "provider": publisher,
        "as_of": as_of,
        "source_urls": dedup_urls,
        "warnings": warnings,
        "reading": get_reading(ch),
        "items": items,
    }


@mcp.tool()
def package_downloads(
    packages: list[str] | str,
    registry: str = "npm",
    start: str | None = None,
    end: str | None = None,
    granularity: str = "day",
    include_mirrors: bool = False,
) -> _RecordsOut:
    """Compare npm or PyPI downloads, 28d/YoY metrics, and batch share.

    PyPI windows starting over 179 days ago come from ClickHouse public history
    (2017+, mirrors included); shorter ones from pypistats.

    Args:
        packages: Package name(s) (e.g. `['@openai/codex', 'typescript']`).
        registry: `'npm'` or `'pypi'`.
        start: `YYYY-MM-DD` (default: 29d before `end`; 28d change needs a 56d+ window, YoY 392d+).
        end: `YYYY-MM-DD` (default: UTC yesterday; UTC today excluded).
        granularity: `'day'` or `'week'` (ISO weeks; an incomplete one has `partial: true`).
        include_mirrors: Count mirror downloads; PyPI windows within 179 days only (default `False`).

    Returns:
        dict: `{data, count, source, provider, include_mirrors, as_of, batch_total, missing_dates,
            pending_recent_dates, source_urls, warnings, reading, _sources}`.
            Each row has `ok`, `package`, `total`, `share_pct`, `series`, `metrics`:
            `last_28d`, `prior_28d`, `change_28d_pct`, `median_day_change_28d_pct` (change in the daily median),
            `same_28d_year_ago` (364 days back),
            `change_yoy_pct`, `peak_day`, `peak_day_share_pct`, `share_last_28d_pct`,
            `share_prior_28d_pct`, `share_change_pp`; null when a day in the window is missing.
            Error: `{ok: false, error, detail}`.
    """
    try:
        res = fetch_package_downloads(
            packages=packages,
            registry=registry,
            start=start,
            end=end,
            granularity=granularity,
            include_mirrors=include_mirrors,
        )
        items = res.pop("packages")
        env = make_response(
            data=items,
            source=f"dalton_dev_ecosystem:{res['registry']}",
            count=len(items),
            incomplete=bool(res["missing_dates"] or res["status"] == "partial"),
        )
        return {**res, **env}
    except UpstreamHttpError as exc:
        return _error_envelope_from_http(exc, f"dalton_dev_ecosystem:{registry}")
    except ValueError as exc:
        return {
            "ok": False,
            "status": "error",
            "source": f"dalton_dev_ecosystem:{registry}",
            **make_error("invalid_argument", str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": f"dalton_dev_ecosystem:{registry}",
            **make_error("upstream_error", str(exc)),
        }


@mcp.tool()
def pypi_download_breakdown(
    package: str,
    by: str,
    start: str | None = None,
    end: str | None = None,
) -> _RecordsOut:
    """Break down PyPI downloads by installer, system (OS), country, or version (ClickHouse).

    Args:
        package: Single PyPI package name (canonicalized automatically).
        by: `'installer'`, `'system'`, `'country'`, or `'version'`.
        start: `YYYY-MM-DD` (default: 29d before `end`).
        end: `YYYY-MM-DD` (default: UTC yesterday; UTC today excluded).

    Returns:
        dict: `{data, count, source, provider, package, by, total, total_groups,
            rows_truncated, start, end, effective_end, as_of, source_urls, warnings,
            reading, _sources}`. `data` has top 20 `{value, downloads, share_pct}`;
            `total` covers all groups; empty values become `'unknown'`. Error: `{ok: false, error, detail}`.
    """
    try:
        res = fetch_pypi_download_breakdown(
            package=package,
            by=by,
            start=start,
            end=end,
        )
        rows = res.pop("rows")
        env = make_response(
            data=rows,
            source="dalton_dev_ecosystem:pypi",
            count=len(rows),
            truncated=res["rows_truncated"],
        )
        return {**res, **env}
    except UpstreamHttpError as exc:
        return _error_envelope_from_http(exc, "dalton_dev_ecosystem:pypi")
    except ValueError as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "dalton_dev_ecosystem:pypi",
            **make_error("invalid_argument", str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "dalton_dev_ecosystem:pypi",
            **make_error("upstream_error", str(exc)),
        }


@mcp.tool()
def npm_version_downloads(package: str) -> _ObjectOut:
    """Fetch trailing 7-day npm downloads per version, separating platform-suffixed builds.

    Use when a package (e.g. `@openai/codex`) ships platform binaries as separate versions
    and naive sums double-count; compare using `base_total`.

    Args:
        package: npm package name (supports scoped names like `'@openai/codex'`).

    Returns:
        dict: `{ok, status, data, count, symbol, source, reading, _sources}`. `data` holds
            `base_total`, `platform_total`, `raw_total`, `base_versions`,
            `platform_versions`, `platform_breakdown`, and `warnings`.
            On error: `{ok: false, error, detail}`.
    """
    try:
        res = fetch_npm_version_downloads(package=package)
        sources = res.pop("_sources")
        reading = res.pop("reading")
        env = make_response(
            data=res,
            source="dalton_dev_ecosystem:npm",
            symbol=res["package"],
            count=res["base_versions_count"] + res["platform_versions_count"],
        )
        return {"ok": True, "status": "ok", "_sources": sources, "reading": reading, **env}
    except UpstreamHttpError as exc:
        return _error_envelope_from_http(exc, "dalton_dev_ecosystem:npm")
    except ValueError as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "dalton_dev_ecosystem:npm",
            **make_error("invalid_argument", str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "dalton_dev_ecosystem:npm",
            **make_error("upstream_error", str(exc)),
        }


@mcp.tool()
def install_channel_stats(
    names: list[str] | str,
    channel: str,
) -> _RecordsOut:
    """Fetch install/download counts outside npm/PyPI; partial batch success allowed.

    Args:
        names: Name(s) in that channel: Homebrew formula or cask (formula tried first),
            Docker `'namespace/repo'` (bare name means `library/<name>`), Conda `'channel/package'`
            (bare name means `conda-forge/<name>`), GitHub `'owner/repo'`.
        channel: `'homebrew'`, `'docker'`, `'conda'`, or `'github_release'`.

    Returns:
        dict: `{data, count, source, channel, provider, as_of, source_urls, warnings,
            reading, _sources}`. Each row has `ok`, `name`, plus homebrew: `kind`,
            `installs_30d`, `installs_90d`, `installs_365d`, `monthly_avg_last_30d`,
            `monthly_avg_31_90d`, `monthly_avg_91_365d`; docker: `pull_count_cumulative`;
            conda: `downloads_cumulative`, `top_versions`; github_release (latest 30):
            `downloads_total_listed`, `top_asset_share_pct`, `releases`.
            Error: `{ok: false, error, detail}`.
    """
    try:
        res = fetch_install_channel_stats(names=names, channel=channel)
        items = res.pop("items")
        env = make_response(
            data=items,
            source=f"dalton_dev_ecosystem:{res['channel']}",
            count=len(items),
            incomplete=(res["status"] == "partial"),
        )
        return {**res, **env}
    except UpstreamHttpError as exc:
        return _error_envelope_from_http(exc, f"dalton_dev_ecosystem:{channel}")
    except ValueError as exc:
        return {
            "ok": False,
            "status": "error",
            "source": f"dalton_dev_ecosystem:{channel}",
            **make_error("invalid_argument", str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": f"dalton_dev_ecosystem:{channel}",
            **make_error("upstream_error", str(exc)),
        }


@mcp.tool()
def github_repo_stats(
    repos: list[str] | str,
    start: str | None = None,
    end: str | None = None,
) -> _RecordsOut:
    """Fetch GitHub stars, completed-day star history, and recent releases (anonymous HTTPS).

    Use for early discovery of new tools/topics; confirm traction with download or install tools.

    Args:
        repos: One or more `'owner/repo'` names (e.g. `['openai/codex', 'astral-sh/uv']`).
        start: Start date `YYYY-MM-DD` (default: 29 days before `end`).
        end: End date `YYYY-MM-DD` (default: latest completed day).

    Returns:
        dict: `{data, count, source, as_of, source_urls, missing_dates,
            incomplete_dates, reading, _sources}`. Rate-limited releases do not fail
            star stats and appear in per-repo `warnings`. On error: `{ok: false, error, detail}`.
    """
    try:
        res = fetch_github_repo_stats(repos=repos, start=start, end=end)
        repos_rows = res.pop("repos")
        sources = [
            _make_source(
                identifier=f"github:{item['repo']}:{res['complete_through']}",
                publisher="GitHub",
                title=f"GitHub {item['repo']} stats & releases",
                as_of=item.get("as_of") or res["complete_through"],
                url=item["url"],
            )
            for item in repos_rows
            if item.get("ok")
        ]
        env = make_response(
            data=repos_rows,
            source="dalton_dev_ecosystem:github",
            count=len(repos_rows),
            incomplete=bool(res["missing_dates"] or res["incomplete_dates"] or res["status"] == "partial"),
        )
        return {"_sources": sources, **res, "reading": get_reading("github_stars"), **env}
    except UpstreamHttpError as exc:
        return _error_envelope_from_http(exc, "dalton_dev_ecosystem:github")
    except ValueError as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "dalton_dev_ecosystem:github",
            **make_error("invalid_argument", str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "dalton_dev_ecosystem:github",
            **make_error("upstream_error", str(exc)),
        }


@mcp.tool()
def ecosystem_rankings(
    source: str,
    query: str | None = None,
    limit: int = _RANKINGS_DEFAULT_LIMIT,
) -> _RecordsOut:
    """Fetch public developer ecosystem rankings and trending lists (anonymous HTTPS).

    Stateless, keyless snapshots (`limit` 1..200; `'github_new'` max 100, anonymous
    10 req/min, 1 request per call). `query` is required for `'npm'`.

    Args:
        source: `'pypi'`, `'npm'`, `'vscode'`, `'homebrew_cask'`, `'homebrew_formula'`,
            `'huggingface'`, `'github_trending'` (weekly), or `'github_new'` (90d).
        query: Filter (`pypi`/Homebrew name; `github_trending` name/desc, not language)
            or search text (`npm`/`vscode`/`huggingface`/`github_new`).
        limit: Max rows to return (1..200; max 100 for `'github_new'`, default 50).

    Returns:
        dict: `{data, count, source, ranking_source, query, limit, fetched_at, as_of,
            source_date, total_matched, truncated, source_urls, warnings, reading,
            _sources}`. Each row has `rank`, `name`, and source metrics.
            Error: `{ok: false, error, detail}`.
    """
    try:
        res = fetch_ecosystem_rankings(source=source, query=query, limit=limit)
        rows = res.pop("rows")
        env = make_response(
            data=rows,
            source=f"dalton_dev_ecosystem:{res['ranking_source']}",
            count=len(rows),
            truncated=res["truncated"],
        )
        return {**res, **env}
    except UpstreamHttpError as exc:
        return _error_envelope_from_http(exc, f"dalton_dev_ecosystem:{source}")
    except ValueError as exc:
        return {
            "ok": False,
            "status": "error",
            "source": f"dalton_dev_ecosystem:{source}",
            **make_error("invalid_argument", str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": f"dalton_dev_ecosystem:{source}",
            **make_error("upstream_error", str(exc)),
        }


if __name__ == "__main__":
    mcp.run()
