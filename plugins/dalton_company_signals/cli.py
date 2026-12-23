#!/usr/bin/env python3
"""CLI for the company signals plugin (Step 1: daily collection & SQLite storage)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

import yaml

# Allow running directly via `python plugins/dalton_company_signals/cli.py`.
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from company_signals import adapters, classify, db, domains  # noqa: E402

DEFAULT_CONCURRENCY = 4
_STATUS_KEYS = (
    "ok",
    "skipped",
    "suspect_zero",
    "rate_limited",
    "http_error",
    "timeout",
    "parse_error",
)


def load_seed(seed_path: Path) -> dict[str, Any]:
    if not seed_path.is_file():
        raise FileNotFoundError(f"seed file not found: {seed_path}")
    data = yaml.safe_load(seed_path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"seed file must be a YAML mapping: {seed_path}")
    return dict(data)


def _prepare_company_payload(
    company_key: str,
    raw_postings: Sequence[Mapping[str, Any]],
    categories: Mapping[str, classify.Taxonomy],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    prepared: list[dict[str, Any]] = []
    for p in raw_postings:
        ext_id = str(p.get("id") or "")
        if not ext_id:
            continue
        title = str(p.get("title") or "")
        department = str(p.get("department") or "")
        body_sha256, raw_chars, body_zlib = db.compress_body(str(p.get("body") or ""))
        prepared.append(
            {
                "external_id": ext_id,
                "req_key": classify.req_key(company_key, title, department),
                "title": title,
                "department": department,
                "location": str(p.get("location") or ""),
                "url": str(p.get("url") or ""),
                "role_bucket": classify.role_bucket(title, department),
                "categories": classify.match_categories(title, company_key, categories),
                "body_sha256": body_sha256,
                "raw_chars": raw_chars,
                "body_zlib": body_zlib,
            }
        )
    cat_counts = classify.summarize_categories(prepared, sorted(categories.keys()))
    return prepared, cat_counts


def _fetch_one(
    company_row: Mapping[str, Any],
    *,
    categories: Mapping[str, classify.Taxonomy],
    default_search_terms: Sequence[str],
    rate_limiter: adapters.RateLimiter | None,
) -> dict[str, Any]:
    company_key = str(company_row.get("company_key") or "")
    source_id = company_row.get("source_id")
    mode = "search"
    try:
        source_cfg = json.loads(str(company_row.get("source_config_json") or "{}"))
        if not isinstance(source_cfg, Mapping):
            raise ValueError("source_config_json must decode to an object")
        mode = "full" if source_cfg.get("type") in adapters.FULL_MODE_TYPES else "search"

        def is_relevant(title: str) -> bool:
            if not categories:
                return True
            return any(
                tax.classify(title, company_key)["tier"] in classify.HEADLINE_TIERS
                for tax in categories.values()
            )

        raw_postings, meta = adapters.fetch(
            source_cfg,
            is_relevant if categories else None,
            default_search_terms=default_search_terms,
            rate_limiter=rate_limiter,
        )
        prepared, cat_counts = _prepare_company_payload(company_key, raw_postings, categories)
        if len(prepared) < len(raw_postings):
            # Postings without an ID were dropped, so absence no longer means closed.
            meta = {**meta, "is_complete": False}
        return {
            "ok": True,
            "company_key": company_key,
            "source_id": str(source_id),
            "postings": prepared,
            "meta": meta,
            "category_counts": cat_counts,
        }
    except adapters.SourceError as exc:
        partial_prepared: list[dict[str, Any]] = []
        if exc.partial_postings:
            try:
                partial_prepared, _ = _prepare_company_payload(
                    company_key, exc.partial_postings, categories
                )
            except Exception:
                partial_prepared = []
        return {
            "ok": False,
            "company_key": company_key,
            "source_id": str(source_id) if source_id is not None else None,
            "fetch_status": exc.fetch_status,
            "http_status": exc.http_status,
            "error_detail": str(exc),
            "mode": mode,
            "partial_postings": partial_prepared,
        }
    except Exception as exc:
        return {
            "ok": False,
            "company_key": company_key,
            "source_id": str(source_id) if source_id is not None else None,
            "fetch_status": "parse_error",
            "http_status": None,
            "error_detail": f"{type(exc).__name__}: {exc}",
            "mode": mode,
            "partial_postings": [],
        }


def _select_companies(
    conn: Any,
    company_filter: set[str] | None,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT company_key, name, source_id, source_type, source_config_json, status
          FROM companies
         WHERE status = 'active'
           AND source_id IS NOT NULL
         ORDER BY company_key
        """
    ).fetchall()
    selected: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if company_filter:
            if (
                item["company_key"].lower() not in company_filter
                and item["name"].lower() not in company_filter
            ):
                continue
        selected.append(item)
    return selected


def run_collect(
    *,
    db_path: Path,
    seed_path: Path,
    poll_date: str | None = None,
    company_arg: str | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    workday_min_interval: float = adapters.WORKDAY_MIN_INTERVAL_SECONDS,
) -> tuple[dict[str, Any], int]:
    t0 = time.monotonic()
    effective_date = poll_date or db.today_et()
    seed = load_seed(seed_path)
    raw_categories = seed.get("categories") or {}
    categories = {
        str(cid): classify.Taxonomy(cfg or {})
        for cid, cfg in raw_categories.items()
        if isinstance(cfg, Mapping)
    }
    default_search_terms = [str(t) for t in (seed.get("default_search_terms") or []) if str(t).strip()]
    seed_companies = list(seed.get("companies") or [])

    conn = db.open_signals_db(db_path)
    try:
        db.sync_seed_companies(conn, seed_companies)
        company_filter = (
            {x.strip().lower() for x in company_arg.split(",") if x.strip()}
            if company_arg
            else None
        )
        active = _select_companies(conn, company_filter)

        status_counts = {k: 0 for k in _STATUS_KEYS}
        failures: list[dict[str, Any]] = []
        opened_total = 0
        closed_total = 0
        workday_queue: list[dict[str, Any]] = []
        parallel_queue: list[dict[str, Any]] = []

        for row in active:
            if db.should_skip_today(conn, row["company_key"], effective_date, row["source_id"]):
                status_counts["skipped"] += 1
                continue
            if row["source_type"] == "workday":
                workday_queue.append(row)
            else:
                parallel_queue.append(row)

        attempted = len(workday_queue) + len(parallel_queue)
        completed = 0

        def _commit_result(result: dict[str, Any]) -> None:
            nonlocal opened_total, closed_total, completed
            completed += 1
            if result["ok"]:
                outcome = db.record_company_success(
                    conn,
                    company_key=result["company_key"],
                    source_id=result["source_id"],
                    poll_date=effective_date,
                    postings=result["postings"],
                    meta=result["meta"],
                    category_counts=result["category_counts"],
                )
                status = outcome["status"]
                status_counts[status] = status_counts.get(status, 0) + 1
                opened_total += outcome["opened_reqs"]
                closed_total += outcome["closed_reqs"]
                print(
                    f"[{completed}/{attempted}] {result['company_key']} {status} "
                    f"(opened={outcome['opened_reqs']} closed={outcome['closed_reqs']})",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                outcome = db.record_company_failure(
                    conn,
                    company_key=result["company_key"],
                    source_id=result["source_id"],
                    poll_date=effective_date,
                    fetch_status=result["fetch_status"],
                    http_status=result["http_status"],
                    error_detail=result["error_detail"],
                    mode=result["mode"],
                    partial_postings=result.get("partial_postings") or (),
                )
                st = outcome["status"]
                status_counts[st] = status_counts.get(st, 0) + 1
                failures.append(
                    {
                        "company": result["company_key"],
                        "status": st,
                        "http_status": result["http_status"],
                        "error": result["error_detail"],
                    }
                )
                print(
                    f"[{completed}/{attempted}] {result['company_key']} {st} "
                    f"({result['error_detail']})",
                    file=sys.stderr,
                    flush=True,
                )

        if attempted:
            effective_concurrency = max(1, concurrency)
            max_parallel_inflight = effective_concurrency * 2
            workday_limiter = adapters.RateLimiter(workday_min_interval)
            parallel_iter = iter(parallel_queue)
            wd_iter = iter(workday_queue)
            parallel_inflight: set[Future[dict[str, Any]]] = set()
            wd_inflight: Future[dict[str, Any]] | None = None

            with ThreadPoolExecutor(max_workers=effective_concurrency) as pool, ThreadPoolExecutor(
                max_workers=1
            ) as wd_pool:

                def _refill_parallel() -> None:
                    while len(parallel_inflight) < max_parallel_inflight:
                        nxt = next(parallel_iter, None)
                        if nxt is None:
                            break
                        parallel_inflight.add(
                            pool.submit(
                                _fetch_one,
                                nxt,
                                categories=categories,
                                default_search_terms=default_search_terms,
                                rate_limiter=None,
                            )
                        )

                def _submit_next_wd() -> Future[dict[str, Any]] | None:
                    nxt = next(wd_iter, None)
                    if nxt is None:
                        return None
                    return wd_pool.submit(
                        _fetch_one,
                        nxt,
                        categories=categories,
                        default_search_terms=default_search_terms,
                        rate_limiter=workday_limiter,
                    )

                _refill_parallel()
                wd_inflight = _submit_next_wd()

                while parallel_inflight or wd_inflight is not None:
                    wait_set = set(parallel_inflight)
                    if wd_inflight is not None:
                        wait_set.add(wd_inflight)
                    done, _ = wait(wait_set, return_when=FIRST_COMPLETED)
                    for fut in done:
                        if fut is wd_inflight:
                            wd_inflight = _submit_next_wd()
                        else:
                            parallel_inflight.discard(fut)
                            _refill_parallel()
                        _commit_result(fut.result())

        all_failed = (
            attempted > 0
            and status_counts["ok"] == 0
            and status_counts["suspect_zero"] == 0
        )
        summary = {
            "ok": not all_failed,
            "poll_date": effective_date,
            "db_path": str(db_path),
            "status_counts": status_counts,
            "opened_reqs": opened_total,
            "closed_reqs": closed_total,
            "duration_seconds": round(time.monotonic() - t0, 3),
            "failures": failures,
        }
        return summary, (1 if all_failed else 0)
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Company signals collector CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    collect_p = sub.add_parser("collect", help="Collect postings into signals SQLite database")
    collect_p.add_argument("--json", action="store_true", help="Emit single-line JSON summary")
    collect_p.add_argument("--company", help="Comma-separated company_key or name filter")
    collect_p.add_argument("--db", help="Override SQLite database path")
    collect_p.add_argument("--seed", help="Override seed YAML path")
    collect_p.add_argument("--date", help="Override poll date (YYYY-MM-DD, America/New_York)")
    collect_p.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)

    dom_imp_p = sub.add_parser("domains-import", help="Import domain list (YAML or JSON) into domain_pool")
    dom_imp_p.add_argument("--file", required=True, help="Path to YAML or JSON domain list file")
    dom_imp_p.add_argument("--db", help="Override SQLite database path")
    dom_imp_p.add_argument("--date", help="Override import date (YYYY-MM-DD, America/New_York)")
    dom_imp_p.add_argument("--json", action="store_true", help="Emit single-line JSON summary")

    dom_scan_p = sub.add_parser("domains-scan", help="Scan active domain_pool domains for TXT records via DoH")
    dom_scan_p.add_argument("--db", help="Override SQLite database path")
    dom_scan_p.add_argument("--concurrency", type=int, default=domains.DEFAULT_CONCURRENCY)
    dom_scan_p.add_argument("--json", action="store_true", help="Emit single-line JSON summary")

    args = parser.parse_args(argv)
    if args.command == "collect":
        db_path = Path(args.db).expanduser() if args.db else db.resolve_signals_db_path()
        seed_path = Path(args.seed).expanduser() if args.seed else db.resolve_seed_path()
        summary, exit_code = run_collect(
            db_path=db_path,
            seed_path=seed_path,
            poll_date=args.date,
            company_arg=args.company,
            concurrency=args.concurrency,
        )
        if args.json:
            print(json.dumps(summary, ensure_ascii=False))
        else:
            sc = summary["status_counts"]
            print(
                f"collect {summary['poll_date']}: ok={sc['ok']} skipped={sc['skipped']} "
                f"suspect_zero={sc['suspect_zero']} failed={len(summary['failures'])} "
                f"opened={summary['opened_reqs']} closed={summary['closed_reqs']} "
                f"duration={summary['duration_seconds']}s"
            )
        return exit_code

    if args.command == "domains-import":
        db_path = Path(args.db).expanduser() if args.db else db.resolve_signals_db_path()
        entries = domains.load_domain_entries(Path(args.file).expanduser())
        conn = db.open_signals_db(db_path)
        try:
            res = domains.import_domain_pool(conn, entries, import_date=args.date)
        finally:
            conn.close()
        summary = {"ok": True, "db_path": str(db_path), "import_date": args.date or db.today_et(), **res}
        if args.json:
            print(json.dumps(summary, ensure_ascii=False))
        else:
            print(
                f"domains-import {summary['import_date']}: pools={res['pools']} "
                f"upserted={res['upserted']} removed={res['removed']} active={res['active_domains']}"
            )
        return 0

    if args.command == "domains-scan":
        db_path = Path(args.db).expanduser() if args.db else db.resolve_signals_db_path()
        summary, exit_code = domains.run_domains_scan(
            db_path=db_path,
            concurrency=args.concurrency,
        )
        if args.json:
            print(json.dumps(summary, ensure_ascii=False))
        else:
            if not summary.get("ok") and summary.get("error"):
                print(summary["error"], file=sys.stderr)
            else:
                sc = summary["status_counts"]
                print(
                    f"domains-scan {summary['scan_date']}: ok={sc['ok']} nxdomain={sc['nxdomain']} "
                    f"failed={sc['failed']} skipped={sc['skipped']} "
                    f"baseline={summary['baseline_records']} added={summary['added_records']} removed={summary['removed_records']} "
                    f"duration={summary['duration_seconds']}s"
                )
        return exit_code
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
