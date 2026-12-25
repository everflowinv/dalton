"""Public ATS job-board adapters with bounded reads, retries, and rate limiting.

Only public unauthenticated endpoints used by career sites themselves are called.
Each adapter returns ALL postings returned by the source along with cleaned body
text (when available) and an explicit completeness flag in ``meta``.
"""

from __future__ import annotations

import html as _html
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 40
MAX_RESPONSE_BYTES = 80 * 1024 * 1024
MAX_RETRY_ATTEMPTS = 3
RETRY_BACKOFF_BASE_SECONDS = 1.0
RATE_LIMIT_BACKOFF_BASE_SECONDS = 10.0
MAX_RETRY_AFTER_SECONDS = 30.0
WORKDAY_MIN_INTERVAL_SECONDS = 2.5
EMPTY_PAGE_STREAK = 2

_RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})
_TAGS_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.I | re.S)
_WS_RE = re.compile(r"\s+")


class SourceError(RuntimeError):
    """Structured fetch/parse failure mapped to company_daily.fetch_status."""

    def __init__(
        self,
        message: str,
        *,
        fetch_status: str = "http_error",
        http_status: int | None = None,
        partial_postings: list[dict[str, Any]] | None = None,
    ):
        super().__init__(message)
        self.fetch_status = fetch_status
        self.http_status = http_status
        self.partial_postings = partial_postings


class RateLimiter:
    """Thread-safe minimum-interval gate for sequential ATS queues."""

    def __init__(
        self,
        min_interval_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self.min_interval = max(0.0, float(min_interval_seconds))
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._last_ts: float | None = None

    def wait(self) -> float:
        with self._lock:
            now = self._clock()
            slept = 0.0
            if self._last_ts is not None:
                remaining = self.min_interval - (now - self._last_ts)
                if remaining > 0:
                    self._sleeper(remaining)
                    slept = remaining
                    now = self._clock()
            self._last_ts = now
            return slept


def _read_bounded(resp: Any, url: str) -> bytes:
    data = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise SourceError(
            f"response exceeded {MAX_RESPONSE_BYTES} bytes ({url})",
            fetch_status="parse_error",
        )
    return data


def retry_after_seconds(
    headers: Mapping[str, str] | None,
    attempt: int,
    base_seconds: float = RETRY_BACKOFF_BASE_SECONDS,
) -> float:
    raw = headers.get("Retry-After") if headers else None
    if raw:
        try:
            return min(MAX_RETRY_AFTER_SECONDS, max(0.0, float(raw.strip())))
        except ValueError:
            pass
    return min(MAX_RETRY_AFTER_SECONDS, base_seconds * (2**attempt))


def _is_timeout_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, socket.timeout)):
        return True
    return "timed out" in str(exc).lower()


def _http_read(
    url: str,
    *,
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    accept: str = "application/json",
    rate_limiter: RateLimiter | None = None,
    max_attempts: int = MAX_RETRY_ATTEMPTS,
    sleeper: Callable[[float], None] = time.sleep,
) -> bytes:
    h = {"User-Agent": UA, "Accept": accept}
    if data is not None:
        h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)

    for attempt in range(max_attempts):
        if rate_limiter is not None:
            rate_limiter.wait()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return _read_bounded(resp, url)
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            if code in _RETRYABLE_HTTP_STATUSES and attempt + 1 < max_attempts:
                # A rate-limited host needs a real pause; the queue waits with it.
                base = RATE_LIMIT_BACKOFF_BASE_SECONDS if code == 429 else RETRY_BACKOFF_BASE_SECONDS
                sleeper(retry_after_seconds(exc.headers, attempt, base))
                continue
            status = "rate_limited" if code == 429 else "http_error"
            raise SourceError(f"HTTP {code} {url}", fetch_status=status, http_status=code) from exc
        except SourceError:
            raise
        except Exception as exc:
            if _is_timeout_error(exc):
                raise SourceError(
                    f"{type(exc).__name__}: {exc} ({url})",
                    fetch_status="timeout",
                ) from exc
            raise SourceError(
                f"{type(exc).__name__}: {exc} ({url})",
                fetch_status="http_error",
            ) from exc
    raise SourceError(f"exhausted retries for {url}", fetch_status="http_error")


def _request(
    url: str,
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    rate_limiter: RateLimiter | None = None,
) -> Any:
    raw = _http_read(
        url,
        data=data,
        headers=headers,
        timeout=timeout,
        accept="application/json",
        rate_limiter=rate_limiter,
    )
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, json.JSONDecodeError) as exc:
        raise SourceError(
            f"invalid JSON from {url}: {exc}",
            fetch_status="parse_error",
        ) from exc


def _request_text(
    url: str,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    rate_limiter: RateLimiter | None = None,
) -> str:
    raw = _http_read(
        url,
        timeout=timeout,
        accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        headers={"Accept-Language": "en-US,en;q=0.9"},
        rate_limiter=rate_limiter,
    )
    body = raw.decode("utf-8", "replace")
    if not body.strip():
        raise SourceError(f"empty body ({url})", fetch_status="parse_error")
    return body


def clean_body_text(raw: str | None) -> str:
    """Convert HTML or escaped HTML job descriptions to normalized plain text."""
    if not raw:
        return ""
    text = _html.unescape(raw)
    text = _SCRIPT_STYLE_RE.sub(" ", text)
    text = _TAGS_RE.sub(" ", text)
    text = _html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _text(fragment: str) -> str:
    return _WS_RE.sub(" ", _html.unescape(_TAGS_RE.sub(" ", fragment or ""))).strip()


def _p(
    pid: Any,
    title: Any,
    location: Any,
    url: Any,
    posted_at: Any = None,
    department: Any = "",
    body: str = "",
) -> dict[str, Any]:
    return {
        "id": "" if pid is None else str(pid),
        "title": str(title or ""),
        "location": str(location or ""),
        "url": str(url or ""),
        "posted_at": posted_at,
        "department": str(department or ""),
        "body": body,
    }


def _always(_title: str) -> bool:
    return True


def _meta(
    total: int | None,
    basis: str,
    mode: str,
    *,
    is_complete: bool,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "total_postings": total,
        "total_basis": basis if total is not None else "none",
        "mode": mode,
        "is_complete": bool(is_complete),
        "truncated": bool(truncated),
    }


def _attach_partial(exc: SourceError, rows: list[dict[str, Any]]) -> SourceError:
    if rows and not exc.partial_postings:
        exc.partial_postings = list(rows)
    return exc


class _Pager:
    """Stop search-mode pagination after EMPTY_PAGE_STREAK pages with no new relevant titles."""

    def __init__(self, is_relevant: Callable[[str], bool] | None):
        self.is_relevant = is_relevant or _always
        self.seen: dict[str, dict[str, Any]] = {}
        self.streak = 0

    def reset_streak(self) -> None:
        self.streak = 0

    def add_page(self, postings: Sequence[tuple[str, dict[str, Any]]]) -> bool:
        new_relevant = 0
        for key, rec in postings:
            if key in self.seen:
                continue
            self.seen[key] = rec
            if self.is_relevant(str(rec.get("title") or "")):
                new_relevant += 1
        self.streak = 0 if new_relevant else self.streak + 1
        return self.streak >= EMPTY_PAGE_STREAK

    @property
    def rows(self) -> list[dict[str, Any]]:
        return list(self.seen.values())


def _resolve_terms(
    cfg: Mapping[str, Any],
    default_search_terms: Sequence[str],
) -> list[str]:
    terms = cfg.get("search_terms")
    if terms:
        return [str(t) for t in terms if str(t).strip()]
    return [str(t) for t in default_search_terms if str(t).strip()]


# ---------------------------------------------------------------- full sources


def _matches_metadata_filter(job: Mapping[str, Any], flt: Mapping[str, Any] | None) -> bool:
    if not flt:
        return True
    want_name = str(flt.get("name") or "").strip().lower()
    want_contains = str(flt.get("contains") or "").strip().lower()
    if not want_name or not want_contains:
        return True
    for item in job.get("metadata") or []:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip().lower()
        val = item.get("value")
        if isinstance(val, list):
            val_text = " ".join(str(x) for x in val).lower()
        else:
            val_text = str(val or "").lower()
        if name == want_name and want_contains in val_text:
            return True
    return False


def fetch_greenhouse(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    del is_relevant, default_search_terms
    slug = cfg["slug"]
    flt = cfg.get("metadata_filter")
    d = _request(
        f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
        rate_limiter=rate_limiter,
    )
    if not isinstance(d, Mapping) or not isinstance(d.get("jobs"), list):
        raise SourceError(
            f"unexpected Greenhouse payload for {slug}",
            fetch_status="parse_error",
        )
    jobs = d["jobs"]
    is_complete = True
    meta_obj = d.get("meta")
    if isinstance(meta_obj, Mapping) and isinstance(meta_obj.get("total"), int):
        is_complete = len(jobs) == meta_obj["total"]

    out: list[dict[str, Any]] = []
    for j in jobs:
        if not _matches_metadata_filter(j, flt):
            continue
        depts = j.get("departments") or []
        dept_name = depts[0].get("name", "") if depts and isinstance(depts[0], Mapping) else ""
        out.append(
            _p(
                j.get("id"),
                j.get("title"),
                (j.get("location") or {}).get("name", ""),
                j.get("absolute_url"),
                j.get("updated_at"),
                dept_name,
                clean_body_text(j.get("content")),
            )
        )
    return out, _meta(len(out) if is_complete else None, "exact", "full", is_complete=is_complete, truncated=not is_complete)


def fetch_lever(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    del is_relevant, default_search_terms
    slug = cfg["slug"]
    d = _request(
        f"https://api.lever.co/v0/postings/{slug}?mode=json",
        rate_limiter=rate_limiter,
    )
    if not isinstance(d, list):
        raise SourceError(
            f"unexpected Lever payload for {slug}",
            fetch_status="parse_error",
        )
    out: list[dict[str, Any]] = []
    for j in d:
        cat = j.get("categories") or {}
        body_raw = j.get("descriptionPlain") or j.get("description") or ""
        out.append(
            _p(
                j.get("id"),
                j.get("text"),
                cat.get("location", ""),
                j.get("hostedUrl"),
                j.get("createdAt"),
                cat.get("team") or cat.get("department") or "",
                clean_body_text(body_raw),
            )
        )
    return out, _meta(len(out), "exact", "full", is_complete=True)


def fetch_ashby(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    del is_relevant, default_search_terms
    slug = cfg["slug"]
    d = _request(
        f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true",
        rate_limiter=rate_limiter,
    )
    if not isinstance(d, Mapping) or not isinstance(d.get("jobs"), list):
        raise SourceError(
            f"unexpected Ashby payload for {slug}",
            fetch_status="parse_error",
        )
    out: list[dict[str, Any]] = []
    for j in d["jobs"]:
        body_raw = j.get("descriptionPlain") or j.get("descriptionHtml") or ""
        out.append(
            _p(
                j.get("id"),
                j.get("title"),
                j.get("location"),
                j.get("jobUrl"),
                j.get("publishedAt"),
                j.get("department") or j.get("team") or "",
                clean_body_text(body_raw),
            )
        )
    return out, _meta(len(out), "exact", "full", is_complete=True)


def fetch_smartrecruiters(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    del is_relevant, default_search_terms
    slug = cfg["slug"]
    limit = int(cfg.get("page_size", 100))
    max_pages = int(cfg.get("max_pages", 25))
    seen: dict[str, dict[str, Any]] = {}
    total_found: int | None = None

    for page in range(max_pages):
        offset = page * limit
        url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit={limit}&offset={offset}"
        try:
            d = _request(url, rate_limiter=rate_limiter)
        except SourceError as exc:
            raise _attach_partial(exc, list(seen.values())) from exc
        if not isinstance(d, Mapping) or not isinstance(d.get("content"), list):
            raise _attach_partial(
                SourceError(f"unexpected SmartRecruiters payload for {slug}", fetch_status="parse_error"),
                list(seen.values()),
            )
        if total_found is None and isinstance(d.get("totalFound"), int):
            total_found = d["totalFound"]
        items = d["content"]
        if not items:
            break
        for j in items:
            loc_obj = j.get("location") or {}
            loc_parts = [loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")]
            loc = ", ".join(str(x).strip() for x in loc_parts if x)
            dept_obj = j.get("department") or {}
            jid = j.get("id") or j.get("refNumber")
            rec_id = "" if jid is None else str(jid)
            job_url = j.get("ref") or f"https://jobs.smartrecruiters.com/{slug}/{rec_id}"
            job_ad = j.get("jobAd") or {}
            sections = job_ad.get("sections") or {} if isinstance(job_ad, Mapping) else {}
            job_desc = sections.get("jobDescription") or {} if isinstance(sections, Mapping) else {}
            rec = _p(
                jid,
                j.get("name"),
                loc,
                job_url,
                j.get("releasedDate"),
                dept_obj.get("label") if isinstance(dept_obj, Mapping) else "",
                clean_body_text(job_desc.get("text") if isinstance(job_desc, Mapping) else ""),
            )
            if rec["id"]:
                seen[rec["id"]] = rec
        if total_found is not None and len(seen) >= total_found:
            break
        if len(items) < limit:
            break

    is_complete = total_found is not None and len(seen) >= total_found
    return list(seen.values()), _meta(total_found, "exact", "full", is_complete=is_complete, truncated=not is_complete)


def fetch_recruitee(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    del is_relevant, default_search_terms
    slug = cfg["slug"]
    d = _request(f"https://{slug}.recruitee.com/api/offers/", rate_limiter=rate_limiter)
    if not isinstance(d, Mapping) or not isinstance(d.get("offers"), list):
        raise SourceError(f"unexpected Recruitee payload for {slug}", fetch_status="parse_error")
    out: list[dict[str, Any]] = []
    for j in d["offers"]:
        body_raw = f"{j.get('description') or ''} {j.get('requirements') or ''}"
        out.append(
            _p(
                j.get("id"),
                j.get("title"),
                j.get("location") or j.get("city") or "",
                j.get("careers_url") or "",
                j.get("published_at") or j.get("created_at"),
                j.get("department") or "",
                clean_body_text(body_raw),
            )
        )
    return out, _meta(len(out), "exact", "full", is_complete=True)


def fetch_breezy(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    del is_relevant, default_search_terms
    slug = cfg["slug"]
    d = _request(f"https://{slug}.breezy.hr/json", rate_limiter=rate_limiter)
    if not isinstance(d, list):
        raise SourceError(f"unexpected Breezy payload for {slug}", fetch_status="parse_error")
    out: list[dict[str, Any]] = []
    for j in d:
        loc_obj = j.get("location") or {}
        loc = loc_obj.get("name") if isinstance(loc_obj, Mapping) else str(loc_obj or "")
        out.append(
            _p(
                j.get("id") or j.get("friendly_id"),
                j.get("name"),
                loc or "",
                j.get("url") or "",
                j.get("published_date"),
                j.get("department") or "",
                clean_body_text(j.get("description")),
            )
        )
    return out, _meta(len(out), "exact", "full", is_complete=True)


_SITEMAP_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")


def _slug_title(slug: str) -> str:
    s = urllib.parse.unquote(slug or "")
    return _WS_RE.sub(" ", s.replace("-", " ").replace("_", " ")).strip()


def fetch_sitemap(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Enumerate postings from sitemap.xml using a configurable URL regex."""
    del is_relevant, default_search_terms
    url = cfg["url"]
    pat = re.compile(cfg["job_pattern"])
    prefer = cfg.get("locale_prefer")

    body = _request_text(url, timeout=int(cfg.get("timeout", 120)), rate_limiter=rate_limiter)
    lower = body.lower()
    if "<sitemapindex" in lower:
        return [], _meta(None, "none", "full", is_complete=False, truncated=True)

    has_closing_tag = "</urlset>" in lower
    locs = [_html.unescape(u) for u in _SITEMAP_LOC.findall(body)]
    if not locs:
        raise SourceError(f"sitemap contains no <loc> entries ({url})", fetch_status="parse_error")

    best: dict[str, dict[str, Any]] = {}
    for u in locs:
        m = pat.search(u)
        if not m:
            continue
        groups = m.groupdict()
        slug = groups.get("slug") or ""
        jid = groups.get("id") or slug
        if not jid:
            continue
        if jid in best and not (prefer and prefer in u and prefer not in best[jid]["url"]):
            continue
        best[jid] = _p(jid, _slug_title(slug or jid), "", u, None, "", "")

    if not best:
        raise SourceError(
            f"sitemap has {len(locs)} URLs but none matched job_pattern ({url})",
            fetch_status="parse_error",
        )
    return list(best.values()), _meta(
        len(best) if has_closing_tag else None,
        "sitemap",
        "full",
        is_complete=has_closing_tag,
        truncated=not has_closing_tag,
    )


# -------------------------------------------------------------- search sources

_WD_TOTAL_FACETS = ("timeType", "jobFamilyGroup")
_WD_TOTAL_CAP = 2000
_WD_PAGE_SIZE = 20


def _workday_total(base: str, *, rate_limiter: RateLimiter | None = None) -> tuple[int | None, str]:
    body = json.dumps({"appliedFacets": {}, "limit": _WD_PAGE_SIZE, "offset": 0, "searchText": ""}).encode()
    d = _request(base, data=body, rate_limiter=rate_limiter)
    if not isinstance(d, Mapping) or "jobPostings" not in d or not isinstance(d.get("jobPostings"), list):
        raise SourceError(f"Workday response missing jobPostings ({base})", fetch_status="parse_error")
    total = d.get("total")
    sums: dict[str, int] = {}
    for f in d.get("facets") or []:
        vals = f.get("values") or []
        s = sum(v.get("count") or 0 for v in vals)
        if s:
            sums[f.get("facetParameter")] = s
    for name in _WD_TOTAL_FACETS:
        s = sums.get(name)
        if s and total is not None and s > total:
            return s, "facet_sum"
    if total is None:
        return None, "none"
    if total >= _WD_TOTAL_CAP:
        return total, "capped"
    return total, "exact"


def fetch_workday(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Workday CXS JSON endpoint (limit capped at 20, serialized via rate_limiter)."""
    host, tenant, site = cfg["host"], cfg["tenant"], cfg["site"]
    max_pages = int(cfg.get("max_pages", 25))
    base = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    job_base = cfg.get("job_url_base") or f"https://{host}/{site}"
    limiter = rate_limiter or RateLimiter(WORKDAY_MIN_INTERVAL_SECONDS)

    total, basis = _workday_total(base, rate_limiter=limiter)
    if cfg.get("search_terms") == []:
        # `search_terms: []` tracks the posting total only, one request per run.
        return [], {**_meta(total, basis, "search", is_complete=False), "total_only": True}
    terms = _resolve_terms(cfg, default_search_terms)
    pager = _Pager(is_relevant)
    truncated = False

    for term in terms:
        pager.reset_streak()
        for page in range(max_pages):
            body = json.dumps(
                {
                    "appliedFacets": {},
                    "limit": _WD_PAGE_SIZE,
                    "offset": page * _WD_PAGE_SIZE,
                    "searchText": term,
                }
            ).encode()
            try:
                d = _request(base, data=body, rate_limiter=limiter)
            except SourceError as exc:
                raise _attach_partial(exc, pager.rows) from exc
            if not isinstance(d, Mapping) or not isinstance(d.get("jobPostings"), list):
                raise _attach_partial(
                    SourceError(f"Workday response missing jobPostings ({base})", fetch_status="parse_error"),
                    pager.rows,
                )
            posts = d["jobPostings"]
            if not posts:
                break
            rows: list[tuple[str, dict[str, Any]]] = []
            for j in posts:
                path = j.get("externalPath") or ""
                if not path:
                    continue
                bullets = j.get("bulletFields") or []
                loc = j.get("locationsText") or (bullets[1] if len(bullets) > 1 else "")
                pid = bullets[0] if bullets else path
                rows.append((path, _p(pid, j.get("title"), loc, job_base + path, j.get("postedOn"), "", "")))
            done = pager.add_page(rows)
            if done or len(posts) < _WD_PAGE_SIZE:
                break
            if page == max_pages - 1:
                truncated = True
    return pager.rows, _meta(total, basis, "search", is_complete=False, truncated=truncated)


def _phenom_payload(host_cfg: Mapping[str, Any], keywords: str, frm: int, size: int) -> dict[str, Any]:
    return {
        "lang": host_cfg.get("lang", "en_us"),
        "deviceType": "desktop",
        "country": host_cfg.get("country", "us"),
        "pageName": "search-results",
        "ddoKey": "refineSearch",
        "sortBy": "Most relevant",
        "subsearch": "",
        "from": frm,
        "jobs": True,
        "counts": True,
        "all_fields": ["category", "country", "state", "city"],
        "size": size,
        "clearAll": False,
        "jdsource": "facets",
        "isSliderEnable": False,
        "pageId": "page1",
        "siteType": "external",
        "keywords": keywords,
        "global": True,
    }


def fetch_phenom(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    host = cfg["host"]
    url = f"https://{host}/widgets"
    size = int(cfg.get("page_size", 50))
    max_pages = int(cfg.get("max_pages", 12))

    def call(kw: str, frm: int, sz: int) -> tuple[int | None, list[dict[str, Any]]]:
        d = _request(
            url,
            data=json.dumps(_phenom_payload(cfg, kw, frm, sz)).encode(),
            rate_limiter=rate_limiter,
        )
        if not isinstance(d, Mapping) or not isinstance(d.get("refineSearch"), Mapping):
            raise SourceError(f"Phenom /widgets missing refineSearch ({host})", fetch_status="parse_error")
        ref = d["refineSearch"]
        data_obj = ref.get("data")
        if not isinstance(data_obj, Mapping) or not isinstance(data_obj.get("jobs"), list):
            raise SourceError(f"Phenom /widgets missing data.jobs ({host})", fetch_status="parse_error")
        return ref.get("totalHits"), data_obj["jobs"]

    total, probe = call("", 0, 1)
    if total is None and not probe:
        raise SourceError(f"Phenom /widgets returned no data ({host})", fetch_status="parse_error")

    pager = _Pager(is_relevant)
    truncated = False
    for term in _resolve_terms(cfg, default_search_terms):
        pager.reset_streak()
        for page in range(max_pages):
            try:
                _hits, jobs = call(term, page * size, size)
            except SourceError as exc:
                raise _attach_partial(exc, pager.rows) from exc
            if not jobs:
                break
            rows: list[tuple[str, dict[str, Any]]] = []
            for j in jobs:
                jid = j.get("jobId") or j.get("jobSeqNo") or j.get("reqId")
                if not jid:
                    continue
                loc = j.get("cityStateCountry") or j.get("location") or j.get("cityState") or ""
                body = clean_body_text(j.get("description") or j.get("descriptionTeaser"))
                rows.append(
                    (
                        str(jid),
                        _p(
                            j.get("reqId") or jid,
                            j.get("title"),
                            loc,
                            j.get("applyUrl") or "",
                            j.get("postedDate") or j.get("dateCreated"),
                            j.get("department") or j.get("category") or "",
                            body,
                        ),
                    )
                )
            done = pager.add_page(rows)
            if done or len(jobs) < size:
                break
            if page == max_pages - 1:
                truncated = True
    return pager.rows, _meta(
        total,
        "exact" if total is not None else "none",
        "search",
        is_complete=False,
        truncated=truncated,
    )


_AV_ARTICLE = re.compile(
    r'<article\b[^>]*class="[^"]*(?:article--result|article__content--result)[^"]*"[^>]*>(.*?)</article>',
    re.S | re.I,
)
_AV_DATA_TOTAL = re.compile(r'data-total="(\d+)"', re.I)
_AV_COUNT_HEADER = re.compile(r"\b\d+\s*-\s*\d+\s+of\s+(\d+)\b", re.I)
_AV_LINK = re.compile(r'<a\b[^>]*href="([^"]*/JobDetail/[^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
_AV_SUB = re.compile(r'<div class="article__header__text__subtitle">(.*?)</div>', re.S | re.I)
_AV_PAGE = 10
_AV_TOTAL_CAP = 999


def _avature_url(cfg: Mapping[str, Any], keyword: str, offset: int) -> str:
    host = cfg["host"]
    locale = cfg.get("locale", "en_US")
    kw = urllib.parse.quote(keyword)
    return f"https://{host}/{locale}/careers/SearchJobs/{kw}?jobOffset={offset}"


def _avature_parse(body: str, host: str) -> tuple[int | None, list[tuple[str, dict[str, Any]]]]:
    total: int | None = None
    m_tot = _AV_DATA_TOTAL.search(body)
    if m_tot:
        total = int(m_tot.group(1))
    else:
        m_hdr = _AV_COUNT_HEADER.search(body)
        if m_hdr:
            total = int(m_hdr.group(1))

    rows: list[tuple[str, dict[str, Any]]] = []
    for m_art in _AV_ARTICLE.finditer(body):
        frag = m_art.group(1)
        m_link = _AV_LINK.search(frag)
        if not m_link:
            continue
        href, title = m_link.group(1), _text(m_link.group(2))
        url = href if href.startswith("http") else f"https://{host}{href if href.startswith('/') else '/' + href}"
        sub = _AV_SUB.search(frag)
        loc = _text(sub.group(1)) if sub else ""
        jid = url.rstrip("/").rsplit("/", 1)[-1]
        rows.append((url, _p(jid, title, loc, url, None, "", "")))

    if not rows:
        seen_urls: set[str] = set()
        for m_link in _AV_LINK.finditer(body):
            href, title = m_link.group(1), _text(m_link.group(2))
            if not title:
                continue
            url = href if href.startswith("http") else f"https://{host}{href if href.startswith('/') else '/' + href}"
            if url in seen_urls:
                continue
            seen_urls.add(url)
            jid = url.rstrip("/").rsplit("/", 1)[-1]
            rows.append((url, _p(jid, title, "", url, None, "", "")))
    return total, rows


def fetch_avature(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    host = cfg["host"]
    max_pages = int(cfg.get("max_pages", 15))
    total, rows0 = _avature_parse(
        _request_text(_avature_url(cfg, "", 0), rate_limiter=rate_limiter),
        host,
    )
    if not rows0:
        raise SourceError(f"Avature page yielded no job cards ({host})", fetch_status="parse_error")

    basis = "capped" if (total is not None and total >= _AV_TOTAL_CAP) else ("exact" if total is not None else "none")
    pager = _Pager(is_relevant)
    truncated = False
    for term in _resolve_terms(cfg, default_search_terms):
        pager.reset_streak()
        hits = None
        for page in range(max_pages):
            try:
                body = _request_text(_avature_url(cfg, term, page * _AV_PAGE), rate_limiter=rate_limiter)
            except SourceError as exc:
                raise _attach_partial(exc, pager.rows) from exc
            hits, rows = _avature_parse(body, host)
            if not rows:
                break
            done = pager.add_page(rows)
            if done or (hits is not None and (page + 1) * _AV_PAGE >= hits):
                break
            if page == max_pages - 1:
                truncated = True
    return pager.rows, _meta(total, basis, "search", is_complete=False, truncated=truncated)


_SF_TOTAL = re.compile(r'class="paginationLabel"[^>]*>Results <b>[^<]*</b> of <b>(\d+)</b>')
_SF_LINK = re.compile(r'<a[^>]+href="((?:/[A-Za-z0-9_-]+)?/job/[^"]+)"[^>]*>(.*?)</a>', re.S)
_SF_PAGE = 25


def _sf_url(cfg: Mapping[str, Any], keyword: str, startrow: int) -> str:
    host = cfg["host"]
    q = urllib.parse.urlencode({"q": keyword, "startrow": startrow})
    return f"https://{host}/search/?{q}"


def _sf_parse(body: str, host: str) -> tuple[int | None, list[tuple[str, dict[str, Any]]]]:
    m = _SF_TOTAL.search(body)
    total = int(m.group(1)) if m else None
    rows: list[tuple[str, dict[str, Any]]] = []
    for href, frag in _SF_LINK.findall(body):
        title = _text(frag)
        if not title:
            continue
        url = f"https://{host}{href}"
        jid = href.rstrip("/").rsplit("/", 1)[-1]
        rows.append((url, _p(jid, title, "", url, None, "", "")))
    return total, rows


def fetch_successfactors(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    host = cfg["host"]
    max_pages = int(cfg.get("max_pages", 20))
    total, rows0 = _sf_parse(
        _request_text(_sf_url(cfg, "", 0), rate_limiter=rate_limiter),
        host,
    )
    if not rows0:
        raise SourceError(
            f"SuccessFactors page yielded no job links ({host}, total={total})",
            fetch_status="parse_error",
        )

    pager = _Pager(is_relevant)
    truncated = False
    for term in _resolve_terms(cfg, default_search_terms):
        pager.reset_streak()
        for page in range(max_pages):
            try:
                body = _request_text(_sf_url(cfg, term, page * _SF_PAGE), rate_limiter=rate_limiter)
            except SourceError as exc:
                raise _attach_partial(exc, pager.rows) from exc
            hits, rows = _sf_parse(body, host)
            if not rows:
                break
            done = pager.add_page(rows)
            if done or (hits is not None and (page + 1) * _SF_PAGE >= hits):
                break
            if page == max_pages - 1:
                truncated = True
    return pager.rows, _meta(
        total,
        "exact" if total is not None else "none",
        "search",
        is_complete=False,
        truncated=truncated,
    )


def fetch_amazon(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    search_url = str(cfg.get("url") or "").strip()
    if not search_url:
        raise SourceError("amazon source config requires 'url'", fetch_status="parse_error")
    job_url_base = str(cfg.get("job_url_base") or "").rstrip("/")
    max_pages = int(cfg.get("max_pages", 12))
    pager = _Pager(is_relevant)
    truncated = False
    for term in _resolve_terms(cfg, default_search_terms):
        pager.reset_streak()
        for page in range(max_pages):
            q = urllib.parse.urlencode(
                {"base_query": term, "result_limit": 20, "offset": page * 20, "sort": "recent"}
            )
            try:
                d = _request(f"{search_url}?{q}", rate_limiter=rate_limiter)
            except SourceError as exc:
                raise _attach_partial(exc, pager.rows) from exc
            if not isinstance(d, Mapping) or not isinstance(d.get("jobs"), list):
                raise _attach_partial(
                    SourceError(f"search endpoint missing jobs ({search_url})", fetch_status="parse_error"),
                    pager.rows,
                )
            jobs = d["jobs"]
            if not jobs:
                break
            rows: list[tuple[str, dict[str, Any]]] = []
            for j in jobs:
                pid = j.get("id_icims") or j.get("job_path")
                if not pid:
                    continue
                body = clean_body_text(
                    f"{j.get('description') or ''} {j.get('basic_qualifications') or ''} {j.get('preferred_qualifications') or ''}"
                )
                rows.append(
                    (
                        str(pid),
                        _p(
                            pid,
                            j.get("title"),
                            j.get("normalized_location") or j.get("location"),
                            job_url_base + (j.get("job_path") or ""),
                            j.get("posted_date"),
                            j.get("business_category") or "",
                            body,
                        ),
                    )
                )
            done = pager.add_page(rows)
            if done or len(jobs) < 20:
                break
            if page == max_pages - 1:
                truncated = True
    return pager.rows, _meta(None, "none", "search", is_complete=False, truncated=truncated)


_ORA_API = "/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
_ORA_EXPAND = "requisitionList.secondaryLocations,flexFieldsFacet.values"
_ORA_FACETS = (
    "LOCATIONS%3BWORK_LOCATIONS%3BWORKPLACE_TYPES%3BTITLES%3B"
    "CATEGORIES%3BORGANIZATIONS%3BPOSTING_DATES%3BFLEX_FIELDS"
)
_ORA_PAGE = 50


def _oracle_url(cfg: Mapping[str, Any], keyword: str, offset: int, limit: int) -> str:
    host = cfg["host"]
    site = cfg.get("site", "CX_1")
    finder = [
        f"findReqs;siteNumber={site}",
        f"facetsList={_ORA_FACETS}",
        f"limit={limit}",
        f"offset={offset}",
    ]
    if keyword:
        finder.append("keyword=" + urllib.parse.quote(keyword))
        finder.append("sortBy=RELEVANCY")
    else:
        finder.append("sortBy=POSTING_DATES_DESC")
    return f"https://{host}{_ORA_API}?onlyData=true&expand={_ORA_EXPAND}&finder=" + ",".join(finder)


def _oracle_call(
    cfg: Mapping[str, Any],
    keyword: str,
    offset: int,
    limit: int,
    *,
    rate_limiter: RateLimiter | None = None,
    require_list: bool = True,
) -> tuple[int | None, list[dict[str, Any]]]:
    d = _request(_oracle_url(cfg, keyword, offset, limit), rate_limiter=rate_limiter)
    if not isinstance(d, Mapping):
        raise SourceError(f"Oracle HCM response not a JSON object ({cfg['host']})", fetch_status="parse_error")
    items = d.get("items") or []
    if not items or not isinstance(items[0], Mapping):
        raise SourceError(
            f"Oracle HCM endpoint returned no items ({cfg['host']})",
            fetch_status="parse_error",
        )
    it = items[0]
    reqs = it.get("requisitionList")
    if require_list and not isinstance(reqs, list):
        raise SourceError(
            f"Oracle HCM response missing requisitionList ({cfg['host']})",
            fetch_status="parse_error",
        )
    return it.get("TotalJobsCount"), (reqs if isinstance(reqs, list) else [])


def fetch_oracle_hcm(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    host = cfg["host"]
    site = cfg.get("site", "CX_1")
    max_pages = int(cfg.get("max_pages", 10))
    job_base = cfg.get("job_url_base") or f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job"
    total, _probe = _oracle_call(cfg, "", 0, 1, rate_limiter=rate_limiter, require_list=False)

    pager = _Pager(is_relevant)
    truncated = False
    for term in _resolve_terms(cfg, default_search_terms):
        pager.reset_streak()
        for page in range(max_pages):
            try:
                hits, reqs = _oracle_call(cfg, term, page * _ORA_PAGE, _ORA_PAGE, rate_limiter=rate_limiter)
            except SourceError as exc:
                raise _attach_partial(exc, pager.rows) from exc
            if not reqs:
                break
            rows: list[tuple[str, dict[str, Any]]] = []
            for r in reqs:
                jid = r.get("Id")
                if not jid:
                    continue
                body = clean_body_text(r.get("ShortDescriptionStr"))
                rows.append(
                    (
                        str(jid),
                        _p(
                            jid,
                            r.get("Title"),
                            r.get("PrimaryLocation") or "",
                            f"{job_base}/{jid}",
                            r.get("PostedDate"),
                            r.get("JobFamily") or r.get("Category") or "",
                            body,
                        ),
                    )
                )
            done = pager.add_page(rows)
            if done or len(reqs) < _ORA_PAGE or (hits is not None and (page + 1) * _ORA_PAGE >= hits):
                break
            if page == max_pages - 1:
                truncated = True
    return pager.rows, _meta(
        total,
        "exact" if total is not None else "none",
        "search",
        is_complete=False,
        truncated=truncated,
    )


_GG_TOTAL = re.compile(r'<span class="SWhIm">([0-9,]+)</span>')
_GG_CARD = re.compile(
    r'<a class="WpHeLc[^"]*"[^>]*href="jobs/results/(\d+)-([^"?]+)(?:\?[^"]*)?"[^>]*'
    r'aria-label="Learn more about ([^"]*)"'
)
_GG_LOC = re.compile(r'<p class="l103df">(.*?)</p>', re.S)
_GG_PAGE = 20


def _gg_total(body: str) -> int | None:
    m = _GG_TOTAL.search(body)
    return int(m.group(1).replace(",", "")) if m else None


def fetch_google_careers(
    cfg: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    base_url = str(cfg.get("url") or "").strip()
    if not base_url:
        raise SourceError("google_careers source config requires 'url'", fetch_status="parse_error")
    if not base_url.endswith("/"):
        base_url += "/"
    max_pages = int(cfg.get("max_pages", 10))
    timeout = int(cfg.get("timeout", 60))
    body0 = _request_text(base_url, timeout=timeout, rate_limiter=rate_limiter)
    total = _gg_total(body0)
    if not _GG_CARD.search(body0):
        raise SourceError("career search page yielded no job cards", fetch_status="parse_error")

    pager = _Pager(is_relevant)
    truncated = False
    for term in _resolve_terms(cfg, default_search_terms):
        pager.reset_streak()
        for page in range(1, max_pages + 1):
            q = urllib.parse.urlencode({"q": f'"{term}"', "page": page})
            try:
                body = _request_text(base_url + "?" + q, timeout=timeout, rate_limiter=rate_limiter)
            except SourceError as exc:
                raise _attach_partial(exc, pager.rows) from exc
            cards = _GG_CARD.findall(body)
            if not cards:
                break
            locs = [_text(x) for x in _GG_LOC.findall(body)]
            if len(locs) != len(cards):
                locs = [""] * len(cards)
            rows: list[tuple[str, dict[str, Any]]] = []
            for (jid, slug, title), loc in zip(cards, locs):
                loc = loc.split("|", 1)[-1].strip() if "|" in loc else loc
                url = f"{base_url}{jid}-{slug}"
                rows.append((jid, _p(jid, _html.unescape(title), loc, url, None, "", "")))
            done = pager.add_page(rows)
            hits = _gg_total(body)
            if done or len(cards) < _GG_PAGE or (hits is not None and page * _GG_PAGE >= hits):
                break
            if page == max_pages:
                truncated = True
    return pager.rows, _meta(
        total,
        "exact" if total is not None else "none",
        "search",
        is_complete=False,
        truncated=truncated,
    )


FETCHERS: dict[str, Callable[..., tuple[list[dict[str, Any]], dict[str, Any]]]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "recruitee": fetch_recruitee,
    "breezy": fetch_breezy,
    "sitemap": fetch_sitemap,
    "workday": fetch_workday,
    "phenom": fetch_phenom,
    "avature": fetch_avature,
    "successfactors": fetch_successfactors,
    "amazon": fetch_amazon,
    "oracle_hcm": fetch_oracle_hcm,
    "google_careers": fetch_google_careers,
}

FULL_MODE_TYPES = frozenset({"greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "breezy", "sitemap"})


def fetch(
    source: Mapping[str, Any],
    is_relevant: Callable[[str], bool] | None = None,
    *,
    default_search_terms: Sequence[str] = (),
    rate_limiter: RateLimiter | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stype = str(source.get("type") or "").strip().lower()
    fn = FETCHERS.get(stype)
    if not fn:
        raise SourceError(f"unsupported source type: {stype}", fetch_status="parse_error")
    return fn(
        source,
        is_relevant,
        default_search_terms=default_search_terms,
        rate_limiter=rate_limiter,
    )
