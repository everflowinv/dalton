#!/usr/bin/env python3
"""Validate the AI News Daily brief and its earnings signal records.

Default/report mode always exits 0 and prints violations for iterative edits.
Only --final exits non-zero when violations remain.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

try:
    from .ai_finance_signal_memory import resolve_explicit_path
except ImportError:
    from ai_finance_signal_memory import resolve_explicit_path


def _temp(name: str) -> Path:
    return Path(__file__).resolve().parents[3] / "temp" / name


DEFAULT_MARKDOWN = _temp("ai_finance_daily.md")
DEFAULT_SCAN = _temp("ai_finance_earnings_scan.json")
DEFAULT_DISPOSITIONS = _temp("ai_finance_earnings_dispositions.json")
DEFAULT_SIGNALS = _temp("ai_finance_signal_records.json")

CARD_TITLE = "\U0001f4ca AI \u65b0\u95fb\u65e5\u62a5 \u2014 {date}"
MAIN_TITLE = "## \U0001f4ca AI \u65b0\u95fb\u65e5\u62a5"
HEADINGS = (
    "### 今日要闻",
    "### 来源说明",
)
VALID_DISPOSITIONS = {"signal", "watchlist", "reject"}
_NUMBERED = re.compile(r"(?m)^(\d+)\. ")


def check_daily_structure(markdown: str) -> str | None:
    """Return the first structural problem code, or None when the daily matches its fixed layout."""
    if markdown.count(MAIN_TITLE) != 1:
        return "main_title"
    subheadings = [
        line.strip()
        for line in markdown.splitlines()
        if line.lstrip().startswith(("### ", "#### "))
    ]
    if subheadings != list(HEADINGS):
        return "heading"
    ordered = [markdown.find(MAIN_TITLE), *[markdown.find(item) for item in HEADINGS]]
    if ordered != sorted(ordered):
        return "heading_order"
    body = markdown.split(HEADINGS[0], 1)[1].split(HEADINGS[1], 1)[0]
    numbers = [int(match) for match in _NUMBERED.findall(body)]
    if numbers and numbers[0] != 1:
        return "numbering"
    return None


def load_json(path: Path, violations: list[str]) -> dict[str, Any] | None:
    try:
        path = resolve_explicit_path(path)
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        violations.append(f"missing file: {path}")
        return None
    except json.JSONDecodeError as exc:
        violations.append(f"invalid JSON {path}: {type(exc).__name__}: {exc}")
        return None
    except ValueError as exc:
        violations.append(str(exc))
        return None
    except OSError as exc:
        violations.append(f"invalid JSON {path}: {type(exc).__name__}: {exc}")
        return None
    if not isinstance(value, dict):
        violations.append(f"JSON root must be an object: {path}")
        return None
    return value


def section(text: str, start: str, end: str | None) -> str:
    tail = text.split(start, 1)[1]
    return tail if end is None else tail.split(end, 1)[0]


def validate_markdown(path: Path, violations: list[str]) -> dict[str, int]:
    try:
        path = resolve_explicit_path(path)
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        violations.append(f"missing file: {path}")
        return {}
    except ValueError as exc:
        violations.append(str(exc))
        return {}
    except OSError as exc:
        violations.append(f"cannot read {path}: {exc}")
        return {}

    problem = check_daily_structure(text)
    if problem is not None:
        violations.append(f"daily structure invalid: {problem}")
    if any(line.lstrip().startswith("|") for line in text.splitlines()):
        violations.append("Markdown tables are not allowed")
    if problem in {"main_title", "heading", "heading_order"}:
        return {"markdown_bytes": len(text.encode("utf-8"))}

    news = section(text, HEADINGS[0], HEADINGS[1])
    news_items = len(re.findall(r"(?m)^\d+\. \*\*", news))
    if news_items > 8:
        violations.append(f"news item count exceeds 8: {news_items}")

    return {
        "markdown_bytes": len(text.encode("utf-8")),
        "news_items": news_items,
    }


def validate_records(
    scan_path: Path,
    dispositions_path: Path,
    signals_path: Path,
    violations: list[str],
) -> dict[str, int]:
    scan = load_json(scan_path, violations)
    dispositions_obj = load_json(dispositions_path, violations)
    signals_obj = load_json(signals_path, violations)
    if scan is None or dispositions_obj is None or signals_obj is None:
        return {}

    coverage = scan.get("coverage")
    records = dispositions_obj.get("records")
    signals = signals_obj.get("records")
    if not isinstance(coverage, dict):
        violations.append(f"missing object coverage in {scan_path}")
        return {}
    if not isinstance(records, list):
        violations.append(f"missing list records in {dispositions_path}")
        return {}
    if not isinstance(signals, list):
        violations.append(f"missing list records in {signals_path}")
        return {}

    expected = coverage.get("ai_candidates")
    if not isinstance(expected, int):
        violations.append("coverage.ai_candidates must be an integer")
        expected = -1
    if len(records) != expected:
        violations.append(f"disposition count mismatch: expected {expected}, got {len(records)}")

    counts = {name: 0 for name in VALID_DISPOSITIONS}
    for index, record in enumerate(records, 1):
        disposition = record.get("disposition") if isinstance(record, dict) else None
        if disposition not in VALID_DISPOSITIONS:
            violations.append(f"disposition {index} is invalid: {disposition!r}")
            continue
        counts[disposition] += 1
    if sum(counts.values()) != len(records):
        violations.append("valid disposition counts do not sum to all records")

    earnings_signals = sum(
        1 for record in signals if isinstance(record, dict) and record.get("source_type") == "earnings"
    )
    if earnings_signals != counts["signal"]:
        violations.append(
            f"earnings signal records mismatch: dispositions={counts['signal']}, signals={earnings_signals}"
        )
    _validate_signal_sets(scan, records, signals, violations)
    return {
        "ai_candidates": expected,
        "dispositions": len(records),
        "signals": counts["signal"],
        "watchlist": counts["watchlist"],
        "reject": counts["reject"],
        "earnings_signal_records": earnings_signals,
    }


def _validate_signal_sets(
    scan: dict[str, Any],
    records: list[Any],
    signals: list[Any],
    violations: list[str],
) -> None:
    """One candidate doc_id matches one disposition, and only earnings signal rows may be stored."""
    candidates = scan.get("candidates")
    candidate_ids: list[str] = []
    if not isinstance(candidates, list):
        violations.append("scan candidates must be a list")
    else:
        for candidate in candidates:
            doc_id = candidate.get("doc_id") if isinstance(candidate, dict) else None
            if not isinstance(doc_id, str) or not doc_id:
                violations.append("candidate missing doc_id")
                continue
            candidate_ids.append(doc_id)
        if len(candidate_ids) != len(set(candidate_ids)):
            violations.append("duplicate candidate doc_id")

    disposition_ids: list[str] = []
    signal_disposition_ids: list[str] = []
    blocked_ids: list[str] = []
    for index, record in enumerate(records, 1):
        doc_id = record.get("doc_id") if isinstance(record, dict) else None
        disposition = record.get("disposition") if isinstance(record, dict) else None
        if not isinstance(doc_id, str) or not doc_id:
            violations.append(f"disposition {index} missing doc_id")
            continue
        disposition_ids.append(doc_id)
        if disposition == "signal":
            signal_disposition_ids.append(doc_id)
        elif disposition in {"watchlist", "reject"}:
            blocked_ids.append(doc_id)
    if len(disposition_ids) != len(set(disposition_ids)):
        violations.append("duplicate disposition doc_id")
    if set(candidate_ids) != set(disposition_ids) or len(candidate_ids) != len(disposition_ids):
        violations.append("candidate doc_ids and dispositions are not a one-to-one set")

    earnings_ids: list[str] = []
    record_keys: list[str] = []
    for record in signals:
        if not isinstance(record, dict):
            violations.append("signal record must be an object")
            continue
        source_type = record.get("source_type")
        external_id = record.get("external_id")
        record_key = record.get("record_key")
        if isinstance(record_key, str):
            record_keys.append(record_key)
        if source_type == "earnings":
            if not isinstance(external_id, str) or not external_id:
                violations.append("earnings signal missing external_id")
            else:
                earnings_ids.append(external_id)
        else:
            violations.append(f"signal source_type must be earnings: {source_type!r}")
    if len(record_keys) != len(set(record_keys)):
        violations.append("duplicate signal record_key")
    if len(earnings_ids) != len(set(earnings_ids)) or set(earnings_ids) != set(signal_disposition_ids):
        violations.append("earnings signal records do not match the signal disposition set")
    if set(blocked_ids) & set(earnings_ids):
        violations.append("watchlist or reject entered signal records")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--markdown", type=Path, default=DEFAULT_MARKDOWN)
    parser.add_argument("--scan", type=Path, default=DEFAULT_SCAN)
    parser.add_argument("--dispositions", type=Path, default=DEFAULT_DISPOSITIONS)
    parser.add_argument("--signals", type=Path, default=DEFAULT_SIGNALS)
    parser.add_argument(
        "--final",
        action="store_true",
        help="exit non-zero if violations remain; report mode always exits zero",
    )
    args = parser.parse_args()

    violations: list[str] = []
    metrics = validate_markdown(args.markdown, violations)
    metrics.update(validate_records(args.scan, args.dispositions, args.signals, violations))
    payload = {
        "ok": not violations,
        "mode": "final" if args.final else "report",
        "violations": violations,
        "metrics": metrics,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 1 if args.final and violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
