"""Shared HTTP/date helpers, anonymous GitHub API fetch, GitHub Trending HTML parsing,
star-history parsing, and velocity math.

Used by `dalton_dev_ecosystem_mcp_server.py` (anonymous HTTPS only) and the
AI-finance daily scripts under `scripts/dalton/ai_finance/` (which pass their own fetch function).
"""

from __future__ import annotations

import html as html_lib
import json
import re
import time
import urllib.error
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.request import Request, urlopen

from mcp_servers._envelope import error_from_upstream

_REPO_RE = re.compile(r"^(?!\.{1,2}/)[A-Za-z0-9_.-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+$")
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_DEFAULT_TIMEOUT_S = 25.0
_MAX_HISTORY_PER_PAGE = 100


class UpstreamHttpError(RuntimeError):
    """Sanitized HTTPS error carrying HTTP status and optional Retry-After wait."""

    def __init__(
        self,
        status: int,
        detail: str,
        *,
        retry_after: float | None = None,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.retry_after = retry_after
        self.rate_limited = rate_limited


def parse_retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        value = float(str(raw).strip())
        return value if value >= 0 else None
    except ValueError:
        return None


def validate_iso_date(value: str, *, today: date) -> date:
    cleaned = str(value or "").strip()
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"日期须为 YYYY-MM-DD 格式: {value!r}") from exc
    if parsed.isoformat() != cleaned:
        raise ValueError(f"日期须为 YYYY-MM-DD 格式: {value!r}")
    if parsed > today:
        raise ValueError(f"日期不能晚于今天 ({today.isoformat()}): {cleaned}")
    return parsed


def _http_request_bytes(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
    accept: str = "application/json",
) -> bytes:
    """Fetch raw bytes over anonymous HTTPS and classify 429 / 403 rate-limit responses."""
    if not url.startswith("https://"):
        raise ValueError("Only HTTPS official endpoints are permitted")
    deadline = time.monotonic() + float(timeout)
    req_headers = {
        "User-Agent": "DaltonDevEcosystem/0.1",
        "Accept": accept,
    }
    if headers:
        req_headers.update(headers)
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=float(timeout)) as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Request timed out: {url}")
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_RESPONSE_BYTES:
                    raise RuntimeError(
                        f"Upstream response from {url} exceeded maximum allowed size ({_MAX_RESPONSE_BYTES} bytes)"
                    )
                chunks.append(chunk)
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(4096).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        retry_after = parse_retry_after(exc.headers)
        remaining = exc.headers.get("X-RateLimit-Remaining") if exc.headers else None
        is_rate_limit = exc.code == 429 or (
            exc.code == 403
            and (
                retry_after is not None
                or remaining == "0"
                or "secondary rate limit" in body.lower()
            )
        )
        detail = f"HTTP {exc.code} from {url}" + (f": {body[:200]}" if body else "")
        raise UpstreamHttpError(
            exc.code,
            detail,
            retry_after=retry_after,
            rate_limited=is_rate_limit,
        ) from exc


def _http_request_json(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
) -> Any:
    """Fetch JSON over anonymous HTTPS and classify 429 / 403 rate-limit responses."""
    raw = _http_request_bytes(
        url,
        method=method,
        data=data,
        headers=headers,
        timeout=timeout,
        accept="application/json",
    )
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise RuntimeError(f"Non-JSON response from {url}: {exc}") from exc


def http_get_text(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
) -> str:
    """GET UTF-8 text/HTML over anonymous HTTPS with shared size cap and rate-limit handling."""
    raw = _http_request_bytes(
        url,
        method="GET",
        headers=headers,
        timeout=timeout,
        accept="text/html,application/xhtml+xml,*/*;q=0.8",
    )
    return raw.decode("utf-8", errors="replace")


_TRENDING_ARTICLE_RE = re.compile(r'<article\s+class="Box-row">(.*?)</article>', re.DOTALL)
_TRENDING_REPO_RE = re.compile(r'<h2[^>]*>.*?<a[^>]*href="/([^"/]+/[^"/]+)"', re.DOTALL)
_TRENDING_DESC_RE = re.compile(r'<p\s+class="col-9[^"]*"[^>]*>(.*?)</p>', re.DOTALL)
_TRENDING_LANG_RE = re.compile(r'itemprop="programmingLanguage"[^>]*>([^<]+)<')
_TRENDING_STARS_RE = re.compile(r'href="/[^"]+/stargazers"[^>]*>(.*?)</a>', re.DOTALL)
_TRENDING_STATS_SPAN_RE = re.compile(r'<span[^>]*class="[^"]*float-sm-right[^"]*"[^>]*>(.*?)</span>', re.DOTALL)
_TRENDING_GAINED_RE = re.compile(r"([\d,]+)\s+stars?\s+this\s+week", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def parse_comma_int(raw: Any) -> int | None:
    """Parse an integer or comma-grouped integer string; return None otherwise."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.replace(",", "").strip()
        if not raw:
            return None
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def _strip_html_text(fragment: str) -> str:
    return " ".join(html_lib.unescape(_HTML_TAG_RE.sub("", fragment)).split())


def parse_github_trending_html(page_html: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse GitHub Trending weekly HTML into ``(rows, warnings)``.

    Preserves each card's original page position as ``rank`` and only extracts
    weekly star gains from the ``float-sm-right`` stats element. Raises
    ``RuntimeError`` when the page structure no longer matches.
    """
    articles = _TRENDING_ARTICLE_RE.findall(page_html or "")
    if not articles:
        raise RuntimeError(
            'GitHub Trending page structure changed: no repository rows found (<article class="Box-row">)'
        )
    rows: list[dict[str, Any]] = []
    skipped = 0
    for pos, article in enumerate(articles, start=1):
        repo_match = _TRENDING_REPO_RE.search(article)
        if not repo_match:
            skipped += 1
            continue
        full_name = repo_match.group(1).strip()
        if not _REPO_RE.fullmatch(full_name):
            skipped += 1
            continue
        desc_match = _TRENDING_DESC_RE.search(article)
        lang_match = _TRENDING_LANG_RE.search(article)
        stars_match = _TRENDING_STARS_RE.search(article)
        stats_span_match = _TRENDING_STATS_SPAN_RE.search(article)
        gained_match = (
            _TRENDING_GAINED_RE.search(_strip_html_text(stats_span_match.group(1)))
            if stats_span_match
            else None
        )
        stars_text = _strip_html_text(stars_match.group(1)) if stars_match else None
        rows.append(
            {
                "rank": pos,
                "name": full_name,
                "description": _strip_html_text(desc_match.group(1)) if desc_match else "",
                "language": html_lib.unescape(lang_match.group(1)).strip() if lang_match else None,
                "stars": parse_comma_int(stars_text),
                "stars_this_week": parse_comma_int(gained_match.group(1)) if gained_match else None,
                "url": f"https://github.com/{full_name}",
            }
        )
    if not rows:
        raise RuntimeError(
            "GitHub Trending page structure changed: failed to parse any repository entries"
        )
    warnings: list[str] = []
    if skipped:
        warnings.append(f"GitHub Trending: skipped {skipped} card(s) that could not be parsed.")
    return rows, warnings


def http_get_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
) -> Any:
    """GET JSON over anonymous HTTPS and classify 429 / 403 rate-limit responses."""
    return _http_request_json(url, method="GET", headers=headers, timeout=timeout)


def http_post_json(
    url: str,
    body: Any,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
) -> Any:
    """POST JSON over anonymous HTTPS and classify 429 / 403 rate-limit responses."""
    payload = json.dumps(body).encode("utf-8")
    post_headers: dict[str, str] = {"Content-Type": "application/json"}
    if headers:
        post_headers.update(headers)
    return _http_request_json(url, method="POST", data=payload, headers=post_headers, timeout=timeout)


def github_public_json(endpoint: str) -> Any:
    """Anonymous HTTPS GitHub REST API call (never invokes `gh` or reads tokens)."""
    return http_get_json(
        f"https://api.github.com/{endpoint}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "DaltonDevEcosystem/0.1"},
    )


def complete_through(now: datetime) -> date:
    """Return the latest completed GitHub star-history bucket date (12h UTC buffer)."""
    return (now.astimezone(timezone.utc) - timedelta(hours=12)).date() - timedelta(days=1)


def parse_star_history_weeks(history: Any, through: date) -> dict[date, int]:
    """Validate and flatten GitHub weekly `stargazers/history` buckets up to `through`."""
    if not isinstance(history, list) or not history:
        raise ValueError("GitHub star history is empty or unavailable")
    days: dict[date, int] = {}
    for week in history:
        counts = week.get("days")
        if not isinstance(counts, list) or len(counts) != 7:
            raise ValueError("GitHub star history has an incomplete week")
        if any(type(value) is not int or value < 0 for value in counts):
            raise ValueError("GitHub star history has invalid counts")
        if sum(counts) != week.get("total"):
            raise ValueError("GitHub star history weekly total does not match days")
        start = datetime.fromtimestamp(week["week"], timezone.utc).date()
        for offset, count in enumerate(counts):
            day = start + timedelta(days=offset)
            if day <= through:
                days[day] = count
    return days


def compute_star_speed(days: Mapping[date, int], end: date) -> tuple[float, float, float | None]:
    """Return `(recent_3d_avg, prior_3d_avg, velocity_ratio)` ending at `end`."""
    recent = sum(days[end - timedelta(days=i)] for i in range(3)) / 3
    baseline = sum(days[end - timedelta(days=i)] for i in range(3, 6)) / 3
    ratio = recent / baseline if baseline else None
    return recent, baseline, ratio


def github_repo(
    full_name: str,
    *,
    fetch_json: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch normalized metadata for one GitHub repository."""
    getter = fetch_json if fetch_json is not None else github_public_json
    data = getter(f"repos/{full_name}")
    return {
        "full_name": data.get("full_name", full_name),
        "description": data.get("description") or "",
        "stars": data.get("stargazers_count"),
        "forks": data.get("forks_count"),
        "open_issues": data.get("open_issues_count"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "pushed_at": data.get("pushed_at"),
        "homepage": data.get("homepage"),
        "license": (data.get("license") or {}).get("spdx_id"),
        "topics": data.get("topics") or [],
        "archived": bool(data.get("archived")),
    }


def _normalize_repo_list(repos: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(repos, str):
        raw_items = [part.strip() for part in repos.split(",") if part.strip()]
    elif isinstance(repos, (list, tuple)):
        raw_items = [str(part or "").strip() for part in repos if str(part or "").strip()]
    else:
        raise ValueError("repos must be a repository string or list of 'owner/repo' strings")
    if not raw_items:
        raise ValueError("repos must contain at least one 'owner/repo'")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_items:
        if not _REPO_RE.fullmatch(item):
            raise ValueError(f"Invalid GitHub repository name (expected 'owner/repo'): {item!r}")
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


def _history_per_page(start_date: date, through: date) -> int:
    span_days = max(0, (through - start_date).days)
    return min(_MAX_HISTORY_PER_PAGE, max(6, (span_days // 7) + 2))


def _fetch_single_repo_stats(
    full_name: str,
    *,
    start_date: date,
    end_date: date,
    through: date,
    fetch_json: Callable[[str], Any],
) -> dict[str, Any]:
    effective_end = min(end_date, through)
    window_has_completed = start_date <= effective_end
    incomplete_start = max(start_date, through + timedelta(days=1))
    incomplete_dates = (
        [
            (incomplete_start + timedelta(days=offset)).isoformat()
            for offset in range((end_date - incomplete_start).days + 1)
        ]
        if incomplete_start <= end_date
        else []
    )
    per_page = _history_per_page(start_date, through)
    repo_url = f"https://github.com/{full_name}"
    history_endpoint = f"repos/{full_name}/stargazers/history?per_page={per_page}"
    releases_endpoint = f"repos/{full_name}/releases?per_page=5"

    meta = github_repo(full_name, fetch_json=fetch_json)
    warnings: list[str] = []

    raw_history = fetch_json(history_endpoint)
    if isinstance(raw_history, list) and not raw_history:
        all_days: dict[date, int] = {}
        warnings.append("GitHub star history returned an empty list; star-history metrics are null.")
    else:
        all_days = parse_star_history_weeks(raw_history, through)
    coverage_start = min(all_days).isoformat() if all_days else None

    created_raw = str(meta.get("created_at") or "")
    created_date = date.fromisoformat(created_raw[:10]) if len(created_raw) >= 10 else None

    daily_stars: list[dict[str, Any]] = []
    missing_dates: list[str] = []
    if window_has_completed:
        for offset in range((effective_end - start_date).days + 1):
            day = start_date + timedelta(days=offset)
            if day in all_days:
                daily_stars.append({"date": day.isoformat(), "stars": all_days[day]})
            elif created_date is not None and day < created_date:
                continue
            else:
                missing_dates.append(day.isoformat())

    period_gain = sum(row["stars"] for row in daily_stars) if daily_stars else None
    daily_gain = all_days.get(effective_end) if window_has_completed else None

    gain_7d: int | None = None
    if window_has_completed and all(effective_end - timedelta(days=i) in all_days for i in range(7)):
        gain_7d = sum(all_days[effective_end - timedelta(days=i)] for i in range(7))

    daily_velocity_3d = prior_daily_velocity_3d = velocity_ratio = velocity_change_pct = None
    if window_has_completed and all(effective_end - timedelta(days=i) in all_days for i in range(6)):
        recent, baseline, ratio = compute_star_speed(all_days, effective_end)
        daily_velocity_3d = round(recent, 2)
        prior_daily_velocity_3d = round(baseline, 2)
        velocity_ratio = round(ratio, 4) if ratio is not None else None
        velocity_change_pct = round((ratio - 1) * 100, 1) if ratio is not None else None

    recent_releases: list[dict[str, Any]] = []
    releases_status = "ok"
    try:
        raw_releases = fetch_json(releases_endpoint)
        if isinstance(raw_releases, list):
            recent_releases = [
                {
                    "tag_name": item.get("tag_name"),
                    "name": item.get("name") or item.get("tag_name"),
                    "published_at": item.get("published_at"),
                    "prerelease": bool(item.get("prerelease")),
                    "draft": bool(item.get("draft")),
                    "html_url": item.get("html_url"),
                }
                for item in raw_releases
                if isinstance(item, dict)
            ]
    except UpstreamHttpError as exc:
        if exc.status == 404:
            releases_status = "not_found"
        elif exc.rate_limited:
            releases_status = "rate_limited"
            wait_note = f" (retry_after={exc.retry_after}s)" if exc.retry_after is not None else ""
            warnings.append(f"releases not fetched due to rate limit{wait_note}: {exc}")
        else:
            releases_status = "error"
            warnings.append(f"releases not fetched: {exc}")
    except Exception as exc:
        releases_status = "error"
        warnings.append(f"releases not fetched: {type(exc).__name__}: {exc}")

    latest_release = next((rel for rel in recent_releases if not rel.get("draft")), None)

    if incomplete_dates:
        warnings.append(
            f"Incomplete GitHub bucket date(s) excluded (not treated as 0): {', '.join(incomplete_dates)}"
        )
    if missing_dates:
        warnings.append(f"Missing GitHub star-history date(s): {', '.join(missing_dates)}")

    as_of = daily_stars[-1]["date"] if daily_stars else None
    return {
        "ok": True,
        "repo": meta["full_name"],
        "url": repo_url,
        "description": meta["description"],
        "stars": meta["stars"],
        "forks": meta["forks"],
        "open_issues": meta["open_issues"],
        "created_at": meta["created_at"],
        "updated_at": meta["updated_at"],
        "pushed_at": meta["pushed_at"],
        "homepage": meta["homepage"],
        "license": meta["license"],
        "topics": meta["topics"],
        "archived": meta["archived"],
        "as_of": as_of,
        "coverage_start": coverage_start,
        "complete_through": through.isoformat(),
        "requested_start": start_date.isoformat(),
        "requested_end": end_date.isoformat(),
        "effective_end": effective_end.isoformat() if window_has_completed else None,
        "daily_gain": daily_gain,
        "period_gain": period_gain,
        "gain_7d": gain_7d,
        "daily_velocity_3d": daily_velocity_3d,
        "prior_daily_velocity_3d": prior_daily_velocity_3d,
        "velocity_ratio": velocity_ratio,
        "velocity_change_pct": velocity_change_pct,
        "daily_stars": daily_stars,
        "missing_dates": missing_dates,
        "incomplete_dates": incomplete_dates,
        "releases_status": releases_status,
        "latest_release": latest_release,
        "recent_releases": recent_releases,
        "source_urls": [
            repo_url,
            f"https://api.github.com/{history_endpoint}",
            f"https://api.github.com/{releases_endpoint}",
        ],
        "warnings": warnings,
    }


def fetch_github_repo_stats(
    repos: str | list[str] | tuple[str, ...],
    start: str | None = None,
    end: str | None = None,
    *,
    now: datetime | None = None,
    fetch_json: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch GitHub stars, completed-day star history, and recent releases via anonymous HTTPS."""
    repo_list = _normalize_repo_list(repos)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = current.date()
    through = complete_through(current)
    end_date = validate_iso_date(end, today=today) if end and str(end).strip() else through
    start_date = (
        validate_iso_date(start, today=today)
        if start and str(start).strip()
        else end_date - timedelta(days=29)
    )
    if start_date > end_date:
        raise ValueError("start must not be later than end")

    getter = fetch_json if fetch_json is not None else github_public_json
    results: list[dict[str, Any]] = []
    source_urls: list[str] = []
    all_missing: set[str] = set()
    all_incomplete: set[str] = set()
    first_upstream_error: UpstreamHttpError | None = None

    for name in repo_list:
        try:
            row = _fetch_single_repo_stats(
                name,
                start_date=start_date,
                end_date=end_date,
                through=through,
                fetch_json=getter,
            )
            results.append(row)
            source_urls.extend(row["source_urls"])
            all_missing.update(row["missing_dates"])
            all_incomplete.update(row["incomplete_dates"])
        except UpstreamHttpError as exc:
            if first_upstream_error is None or (exc.rate_limited and not first_upstream_error.rate_limited):
                first_upstream_error = exc
            status = 429 if exc.rate_limited else exc.status
            results.append(
                {
                    "ok": False,
                    "repo": name,
                    "url": f"https://github.com/{name}",
                    **error_from_upstream(str(exc), status=status, retry_after=exc.retry_after),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "ok": False,
                    "repo": name,
                    "url": f"https://github.com/{name}",
                    "error": "upstream_error",
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )

    succeeded = [r for r in results if r.get("ok")]
    if not succeeded:
        if first_upstream_error is not None:
            raise first_upstream_error
        first_err = results[0]
        raise RuntimeError(str(first_err.get("detail") or first_err.get("error") or "GitHub query failed"))

    as_of = max((r["as_of"] for r in succeeded if r.get("as_of")), default=None)
    return {
        "ok": True,
        "status": "ok" if len(succeeded) == len(results) else "partial",
        "source": "github",
        "as_of": as_of,
        "complete_through": through.isoformat(),
        "requested_start": start_date.isoformat(),
        "requested_end": end_date.isoformat(),
        "missing_dates": sorted(all_missing),
        "incomplete_dates": sorted(all_incomplete),
        "source_urls": list(dict.fromkeys(source_urls)),
        "repos": results,
    }
