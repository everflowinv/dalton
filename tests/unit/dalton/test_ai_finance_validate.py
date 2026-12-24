"""Offline validator checks for the AI News Daily brief and earnings signal sets."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.dalton.ai_finance.ai_finance_daily_validate import (
    HEADINGS,
    validate_markdown,
    validate_records,
)

TEMPLATE = (
    "## 📊 AI 新闻日报\n\n"
    "### 今日要闻\n\n"
    "{news}\n\n"
    "### 来源说明\n\n"
    "_由 Eve 自动生成；新闻窗口为发送前 24 小时（香港时间）_\n"
)


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _bundle(
    tmp_path: Path,
    candidates: list[dict[str, object]],
    dispositions: list[dict[str, object]],
    signals: list[dict[str, object]],
) -> tuple[Path, Path, Path]:
    scan = tmp_path / "scan.json"
    disposition_path = tmp_path / "dispositions.json"
    signal_path = tmp_path / "signals.json"
    _write(scan, {"coverage": {"ai_candidates": len(dispositions)}, "candidates": candidates})
    _write(disposition_path, {"records": dispositions})
    _write(signal_path, {"records": signals})
    return scan, disposition_path, signal_path


def test_headings_are_news_and_sources_only(tmp_path: Path) -> None:
    assert HEADINGS == ("### 今日要闻", "### 来源说明")
    news = "\n".join(f"{i}. **Headline {i}** — Summary. ([src](https://example.com/{i}))" for i in range(1, 4))
    path = tmp_path / "brief.md"
    path.write_text(TEMPLATE.format(news=news), encoding="utf-8")
    violations: list[str] = []
    metrics = validate_markdown(path, violations)
    assert violations == []
    assert metrics["news_items"] == 3


def test_news_section_rejects_a_ninth_item_and_tables(tmp_path: Path) -> None:
    news = "\n".join(f"{i}. **Headline {i}** — Summary." for i in range(1, 10))
    path = tmp_path / "brief.md"
    path.write_text(TEMPLATE.format(news=news), encoding="utf-8")
    violations: list[str] = []
    validate_markdown(path, violations)
    assert any("exceeds 8" in item for item in violations)

    path.write_text(TEMPLATE.format(news="| a | b |\n| - | - |"), encoding="utf-8")
    violations = []
    validate_markdown(path, violations)
    assert "Markdown tables are not allowed" in violations


def test_candidate_and_disposition_sets_must_match(tmp_path: Path) -> None:
    scan, dispositions, signals = _bundle(
        tmp_path,
        [{"doc_id": "a"}, {"doc_id": "b"}],
        [{"doc_id": "a", "disposition": "signal"}, {"doc_id": "c", "disposition": "watchlist"}],
        [],
    )
    violations: list[str] = []
    validate_records(scan, dispositions, signals, violations)
    assert "candidate doc_ids and dispositions are not a one-to-one set" in violations

    duplicate = tmp_path / "duplicate"
    duplicate.mkdir()
    scan, dispositions, signals = _bundle(
        duplicate,
        [{"doc_id": "a"}, {"doc_id": "a"}],
        [{"doc_id": "a", "disposition": "signal"}, {"doc_id": "a", "disposition": "watchlist"}],
        [],
    )
    violations = []
    validate_records(scan, dispositions, signals, violations)
    assert "duplicate candidate doc_id" in violations

    missing = tmp_path / "missing"
    missing.mkdir()
    scan, dispositions, signals = _bundle(
        missing,
        [{"doc_id": "a"}, {"doc_id": "b"}],
        [{"doc_id": "a", "disposition": "signal"}],
        [{"source_type": "earnings", "external_id": "a", "record_key": "earnings:a"}],
    )
    violations = []
    validate_records(scan, dispositions, signals, violations)
    assert "candidate doc_ids and dispositions are not a one-to-one set" in violations


def test_signal_dispositions_are_exactly_the_earnings_records(tmp_path: Path) -> None:
    scan, dispositions, signals = _bundle(
        tmp_path,
        [{"doc_id": "a"}],
        [{"doc_id": "a", "disposition": "signal"}],
        [],
    )
    violations: list[str] = []
    validate_records(scan, dispositions, signals, violations)
    assert "earnings signal records do not match the signal disposition set" in violations

    watched = tmp_path / "watched"
    watched.mkdir()
    scan, dispositions, signals = _bundle(
        watched,
        [{"doc_id": "a"}, {"doc_id": "b"}],
        [
            {"doc_id": "a", "disposition": "signal"},
            {"doc_id": "b", "disposition": "watchlist"},
        ],
        [
            {"source_type": "earnings", "external_id": "a", "record_key": "earnings:a"},
            {"source_type": "earnings", "external_id": "b", "record_key": "earnings:b"},
        ],
    )
    violations = []
    validate_records(scan, dispositions, signals, violations)
    assert "watchlist or reject entered signal records" in violations

    illegal = tmp_path / "illegal"
    illegal.mkdir()
    scan, dispositions, signals = _bundle(
        illegal,
        [{"doc_id": "a"}],
        [{"doc_id": "a", "disposition": "archive"}],
        [],
    )
    violations = []
    validate_records(scan, dispositions, signals, violations)
    assert any("is invalid" in item for item in violations)


def test_github_signal_records_are_rejected(tmp_path: Path) -> None:
    scan, dispositions, signals = _bundle(
        tmp_path,
        [],
        [],
        [{"source_type": "github", "external_id": "acme/widget", "record_key": "github:acme/widget:2026-11-11"}],
    )
    violations: list[str] = []
    validate_records(scan, dispositions, signals, violations)
    assert any("source_type must be earnings" in item for item in violations)
