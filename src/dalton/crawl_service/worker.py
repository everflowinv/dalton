"""One browser/stealth fetch per process: job JSON on stdin, reply on stdout.

Runs as the leader of its own process group under the crawl service (see
``runner``), so the parent can kill the whole tree. Stdlib-only at import and
scrapling imported lazily inside ``_fetch``, so even a broken environment
yields a parseable error reply instead of a child that dies silently.

Session construction mirrors ``ScraplingCrawler._tier2_fetch`` /
``_tier3_fetch`` exactly (browser: disable_resources + network_idle; stealth:
network_idle + the caller-decided CF solver) — the service must not drift
from the in-process tiers it replaced, or the same URL would behave
differently depending on where it was fetched.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
import traceback
from typing import Any

#: Wire fields of a serialized page — exactly the surface
#: ``ScraplingCrawler.crawl_with_metadata`` and its helpers read off a
#: scrapling Response, and nothing more:
#:   status           tier logic (429/terminal checks, _needs_stealth)
#:   body (body_b64)  _page_html's decode + _binary_payload's sniff
#:   encoding         _page_html's decode
#:   headers          _binary_payload's content-type check
#:   url              _binary_output's final_url
#:   title            _extract_title's css("title::text").get()
PAGE_FIELDS = ("status", "url", "encoding", "headers", "body_b64", "title")


def _serialize_page(page: Any) -> dict[str, Any]:
    """The page object reduced to the fields the backend's tier logic reads."""
    body = getattr(page, "body", b"") or b""
    if not isinstance(body, (bytes, bytearray)):
        body = str(body).encode("utf-8", errors="replace")
    headers: dict[str, str] = {}
    try:
        raw_headers = getattr(page, "headers", None) or {}
        headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
    except Exception:  # noqa: BLE001 - headers are optional to every reader
        headers = {}
    title = ""
    try:
        title = page.css("title::text").get() or ""
    except Exception:  # noqa: BLE001 - a page without parsable HTML has no title
        title = ""
    try:
        status = int(getattr(page, "status", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    encoding = getattr(page, "encoding", None)
    return {
        "status": status,
        "url": str(getattr(page, "url", "") or ""),
        "encoding": str(encoding) if encoding else None,
        "headers": headers,
        "body_b64": base64.b64encode(bytes(body)).decode("ascii"),
        "title": str(title),
    }


async def _fetch(job: dict[str, Any], *, started_at: float | None = None) -> dict[str, Any]:
    t0 = time.monotonic() if started_at is None else started_at
    from mcp_servers._browser import fetch_with_session, make_session
    from src.dalton.network import allow_fake_ip_url
    from src.tools.web.inhouse.egress_proxy import egress_proxy
    from src.tools.web.inhouse.scrapling_crawler import (
        _needs_stealth,
        _not_the_sites_page,
    )
    from src.utils.egress_guard import (
        EgressBlockedError,
        EgressResolutionError,
        pin_public_url,
    )

    url = job["url"]
    try:
        await pin_public_url(url, require_https=False)
    except EgressBlockedError as e:
        if isinstance(e, EgressResolutionError) or not await allow_fake_ip_url(url):
            raise

    timings: dict[str, float] = {}
    timeout_ms = int(job.get("timeout_ms") or 30000)
    async with egress_proxy() as proxy:
        if job.get("tier") == "browser":
            session = make_session(
                "browser",
                timeout_ms=timeout_ms,
                disable_resources=True,
                network_idle=True,
                proxy=proxy.url,
            )
            fetch_kwargs: dict[str, Any] = {}
        else:
            session = make_session(
                "stealth",
                timeout_ms=timeout_ms,
                network_idle=True,
                proxy=proxy.url,
            )
            fetch_kwargs = {
                "solve_cloudflare": bool(job.get("solve_cloudflare"))
            }
        # Wrap session lifecycle methods in place so fetch_with_session keeps
        # its exact start/fetch/shielded-close behavior without touching
        # upstream mcp_servers/_browser.py. Scrapling bundles page.goto and
        # _wait_for_page_stability (network_idle) inside session.fetch, so
        # they are timed together as fetch_ms.
        orig_start = session.start
        orig_fetch = session.fetch
        orig_close = session.close

        async def _timed_start(*args: Any, **kwargs: Any) -> Any:
            s0 = time.monotonic()
            try:
                return await orig_start(*args, **kwargs)
            finally:
                timings["launch_ms"] = round((time.monotonic() - s0) * 1000, 1)

        async def _timed_fetch(*args: Any, **kwargs: Any) -> Any:
            f0 = time.monotonic()
            try:
                return await orig_fetch(*args, **kwargs)
            finally:
                timings["fetch_ms"] = round((time.monotonic() - f0) * 1000, 1)

        async def _timed_close(*args: Any, **kwargs: Any) -> Any:
            c0 = time.monotonic()
            try:
                return await orig_close(*args, **kwargs)
            finally:
                timings["close_ms"] = round((time.monotonic() - c0) * 1000, 1)

        timings["import_ms"] = round((time.monotonic() - t0) * 1000, 1)
        session.start = _timed_start
        session.fetch = _timed_fetch
        session.close = _timed_close
        try:
            page, html_body, status = await fetch_with_session(
                session, url, **fetch_kwargs
            )
        except Exception:
            if proxy.refusal is not None:
                raise proxy.refusal from None
            raise
        if (
            proxy.refusal is not None
            and _needs_stealth(html_body, status) is not None
            and _not_the_sites_page(page, html_body)
        ):
            raise proxy.refusal from None
    return {"ok": True, "page": _serialize_page(page), "timings": timings}


def main() -> None:
    started_at = time.monotonic()
    try:
        job = json.loads(sys.stdin.read())
        reply = asyncio.run(_fetch(job, started_at=started_at))
    except BaseException as e:  # noqa: BLE001 - the reply channel is the only reporter
        reply = {
            "ok": False,
            "error_type": type(e).__name__,
            "error": f"{e}"[:2000],
            "traceback": traceback.format_exc()[-4000:],
        }
    sys.stdout.write(json.dumps(reply, ensure_ascii=False))
    sys.stdout.write("\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
