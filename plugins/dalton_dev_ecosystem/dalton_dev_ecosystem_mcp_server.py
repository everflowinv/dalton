#!/usr/bin/env python3
"""Dalton public developer ecosystem MCP server (`dalton_dev_ecosystem`).

Anonymous, keyless stdio MCP server providing:
- `package_downloads`: npm (`api.npmjs.org/downloads`) and PyPI (`pypistats.org/api`)
  download time series, period totals, and within-batch share.
- `npm_version_downloads`: trailing 7-day npm downloads per version
  (`api.npmjs.org/versions/<package>/last-week`), separating platform-suffixed versions.
- `github_repo_stats`: GitHub repository stars, completed-day star history/velocity,
  and recent releases over anonymous HTTPS (via `github_collector.py`).

Emits top-level `_sources` provenance compatible with
`src.dalton.provenance.declared_sources.expand_declared_sources`.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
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
        fetch_github_repo_stats,
        http_get_json,
        validate_iso_date,
    )
except ImportError:
    from plugins.dalton_dev_ecosystem.github_collector import (
        UpstreamHttpError,
        fetch_github_repo_stats,
        http_get_json,
        validate_iso_date,
    )

from mcp_servers._envelope import cooldown_fields, error_from_upstream, make_error, make_response
from mcp_servers._schemas import OBJECT, RECORDS, envelope_schema, output_model

mcp = MCPServer("dalton_dev_ecosystem")

_RecordsOut = output_model("DaltonDevEcosystemRecordsOutput", envelope_schema(RECORDS))
_ObjectOut = output_model("DaltonDevEcosystemObjectOutput", envelope_schema(OBJECT))

_NPM_API_BASE = "https://api.npmjs.org"
_PYPISTATS_API_BASE = "https://pypistats.org/api"
_NPM_MAX_WINDOW_DAYS = 365
_RECENT_PENDING_DAYS = 2

_NPM_PKG_RE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$", re.IGNORECASE)
_PYPI_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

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

CAVEATS: tuple[str, ...] = (
    "下载量包含自动化构建（CI/CD、镜像同步、机器人），不等于真实用户数。",
    "有其他安装方式的工具（如独立二进制、Homebrew、apt、conda、uv tool 等）会被少算。",
    "包之间可能互相依赖，被多个上层包依赖的核心包在同批合计中会被重复计数。",
    "UTC 当天及最近 1-2 天未发布的日期会列入 missing_dates / pending_recent_dates，不会当作 0 处理。",
)


def _error_envelope_from_http(exc: UpstreamHttpError, source: str) -> dict[str, Any]:
    status = 429 if exc.rate_limited else exc.status
    return {
        "ok": False,
        "status": "error",
        "source": source,
        **error_from_upstream(str(exc), status=status, retry_after=exc.retry_after),
    }


def _normalize_packages(packages: str | list[str] | tuple[str, ...], registry: str) -> list[str]:
    if isinstance(packages, str):
        raw = [item.strip() for item in packages.split(",") if item.strip()]
    elif isinstance(packages, (list, tuple)):
        raw = [str(item or "").strip() for item in packages if str(item or "").strip()]
    else:
        raise ValueError("packages must be a package name or list of package names")
    if not raw:
        raise ValueError("packages must contain at least one package name")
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
) -> dict[str, Any]:
    return {
        "document_id": identifier[:200],
        "identifier": identifier[:200],
        "route": "dev-ecosystem",
        "source_type": "data_api",
        "identity": "official_data",
        "detail": "official_data",
        "tier": 1,
        "publisher": publisher,
        "provider": f"dalton_dev_ecosystem:{publisher}",
        "title": title[:300],
        "as_of": (as_of or "")[:10],
        "as_of_basis": "observation_date",
        "url": url,
        "private": False,
        "independent": True,
    }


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
    """Fetch npm or PyPI package downloads with totals, strict shares, and missing-date flags."""
    getter = fetch_json if fetch_json is not None else http_get_json
    reg = str(registry or "").strip().lower()
    if reg not in ("npm", "pypi"):
        raise ValueError(f"registry must be 'npm' or 'pypi', got {registry!r}")
    gran = str(granularity or "").strip().lower()
    if gran not in ("day", "week"):
        raise ValueError(f"granularity must be 'day' or 'week', got {granularity!r}")
    pkg_list = _normalize_packages(packages, reg)

    eff_today = today or datetime.now(timezone.utc).date()
    utc_yesterday = eff_today - timedelta(days=1)
    end_date = validate_iso_date(end, today=eff_today) if end and str(end).strip() else utc_yesterday
    start_date = (
        validate_iso_date(start, today=eff_today)
        if start and str(start).strip()
        else end_date - timedelta(days=29)
    )
    if start_date > end_date:
        raise ValueError("start must not be later than end")

    excluded_today = end_date >= eff_today
    effective_end = min(end_date, utc_yesterday)
    expected_dates = _date_range(start_date, effective_end)
    warnings: list[str] = []
    if excluded_today:
        warnings.append(
            f"UTC today ({eff_today.isoformat()}) is incomplete and excluded from series and totals."
        )
    if reg == "pypi" and (eff_today - start_date).days > 180:
        warnings.append("pypistats.org retains roughly 180 days of daily history; earlier dates may be missing.")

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
            if exc.rate_limited:
                items.append(
                    {
                        "ok": False,
                        "package": pkg,
                        "error": "rate_limited",
                        "detail": str(exc),
                        **cooldown_fields(exc.retry_after),
                    }
                )
            else:
                items.append(
                    {
                        "ok": False,
                        "package": pkg,
                        **error_from_upstream(str(exc), status=exc.status, retry_after=exc.retry_after),
                    }
                )
            continue
        except Exception as exc:
            items.append(
                {
                    "ok": False,
                    "package": pkg,
                    "error": "upstream_error",
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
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
        items.append(
            {
                "ok": True,
                "package": pkg,
                "total": total,
                "share": None,
                "share_pct": None,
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
        warnings.append(
            "Shares omitted because packages do not cover identical observed dates."
        )
    else:
        batch_total = sum(int(item["total"]) for item in succeeded)
        if batch_total > 0:
            for item in succeeded:
                item["share"] = round(item["total"] / batch_total, 6)
                item["share_pct"] = round(100.0 * item["total"] / batch_total, 2)

    if all_pending:
        warnings.append(
            f"Latest date(s) not yet published (not treated as 0): {', '.join(sorted(all_pending))}"
        )

    dedup_urls = list(dict.fromkeys(all_urls))
    publisher = "npm" if reg == "npm" else "pypistats"
    sources = [
        _make_source(
            identifier=f"{reg}:downloads:{','.join(pkg_list)}:{start_date.isoformat()}:{end_date.isoformat()}",
            publisher=publisher,
            title=f"{publisher} downloads ({', '.join(pkg_list[:3])})",
            as_of=observed_max,
            url=dedup_urls[0] if dedup_urls else (_NPM_API_BASE if reg == "npm" else _PYPISTATS_API_BASE),
        )
    ]
    return {
        "_sources": sources,
        "ok": True,
        "status": "ok" if not failed else "partial",
        "registry": reg,
        "granularity": gran,
        "include_mirrors": bool(include_mirrors) if reg == "pypi" else None,
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
        "effective_end": effective_end.isoformat() if start_date <= effective_end else None,
        "as_of": observed_max,
        "batch_total": batch_total,
        "missing_dates": sorted(all_missing),
        "pending_recent_dates": sorted(all_pending),
        "source_urls": dedup_urls,
        "packages": items,
        "warnings": warnings,
        "caveats": list(CAVEATS),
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
        "caveats": list(CAVEATS),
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
    """Compare npm or PyPI download counts, totals, and within-batch share.

    Caveats: downloads include automated builds (not user counts); alternative install
    channels are undercounted; interdependent packages double-count shared dependencies;
    UTC today and missing recent days are flagged and never treated as 0.

    Args:
        packages: One or more package names (e.g. `['@openai/codex', 'typescript']` or `'requests'`).
        registry: `'npm'` (scoped packages fetched individually; ~1y per request) or `'pypi'`
            (canonicalized names, ~180d history, mirrors excluded by default; 429/403 rate
            limits return `rate_limited`, never 0).
        start: Optional start date `YYYY-MM-DD` (default: 29 days before `end`).
        end: Optional end date `YYYY-MM-DD` (default: UTC yesterday).
        granularity: `'day'` or `'week'` (ISO week with `partial` flag for incomplete weeks).
        include_mirrors: PyPI only; whether to include mirror downloads (default `False`).

    Returns:
        dict: Standard envelope with per-package rows in `data`, plus `as_of`, `batch_total`,
            `source_urls`, `missing_dates`, `pending_recent_dates`, `warnings`, `caveats`, `_sources`.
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
def npm_version_downloads(package: str) -> _ObjectOut:
    """Fetch trailing 7-day npm downloads per version, separating platform-suffixed versions.

    Useful when a package (e.g. `@openai/codex`) publishes platform binaries as separate
    versions of the same package, where naive summation double-counts.

    Args:
        package: npm package name (supports scoped packages like `'@openai/codex'`).

    Returns:
        dict: Standard envelope with version breakdown in `data`, plus `_sources`.
    """
    try:
        res = fetch_npm_version_downloads(package=package)
        sources = res.pop("_sources")
        env = make_response(
            data=res,
            source="dalton_dev_ecosystem:npm",
            symbol=res["package"],
            count=res["base_versions_count"] + res["platform_versions_count"],
        )
        return {"ok": True, "status": "ok", "_sources": sources, **env}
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
def github_repo_stats(
    repos: list[str] | str,
    start: str | None = None,
    end: str | None = None,
) -> _RecordsOut:
    """Fetch GitHub star totals, completed-day star history, and recent releases (anonymous HTTPS).

    Recent incomplete GitHub date buckets are flagged in `incomplete_dates` and never treated as 0.
    Rate-limited releases do not fail star stats and are flagged in per-repo `warnings`.

    Args:
        repos: One or more `'owner/repo'` names (e.g. `['openai/codex', 'astral-sh/uv']`).
        start: Optional start date `YYYY-MM-DD` (default: 29 days before `end`).
        end: Optional end date `YYYY-MM-DD` (default: latest completed GitHub bucket date).

    Returns:
        dict: Standard envelope with per-repo rows in `data`, plus `as_of`, `source_urls`,
            `missing_dates`, `incomplete_dates`, `caveats`, `_sources`.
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
        return {"_sources": sources, **res, "caveats": list(CAVEATS), **env}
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


if __name__ == "__main__":
    mcp.run()
