"""Unit tests for the universal ``dalton-earnings-calendar-sync`` skill & local CLI.

Verifies:
- Package hygiene: no person names, no personal sample files, no duplicated event
  generation helpers, declarative frontmatter (`writes_tracker_calendar`,
  `reads_owner_watchlist`, `visible_with_capabilities`).
- Per-automation isolated ledger under `state/earnings-calendar-sync/<automation_id>/`,
  auto-initialization on first run, and ledger reset on target rebind.
- Full local workflow (`self-test` -> `roll` -> `list` -> `record` -> `plan` -> `commit`
  -> `summary`) and schema compatibility with Step 1's `_validate_earnings_sync_plan`.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime
import importlib.util
from io import StringIO
import json
from pathlib import Path
import re
import sys
from typing import Any
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pytest
import yaml

from src.dalton.database.automation_reports import REPORT_PROFILES
from src.dalton.integrations import tracker_calendar as tc
from src.dalton.report_skills import clear_report_skills_cache, report_skills

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_NAME = "dalton-earnings-calendar-sync"
SKILL_ROOT = REPO_ROOT / "plugins" / "dalton" / "skills" / SKILL_NAME
CLI_PATH = SKILL_ROOT / "scripts" / "earnings_calendar_sync.py"
ET = ZoneInfo("America/New_York")
FIXED_NOW = datetime(2027, 1, 16, 7, 0, tzinfo=ET)
SCAN_DAY = "2027-01-16"
AUTO_ID = "11111111-2222-3333-4444-555555555555"
OTHER_AUTO_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_TEXT_SUFFIXES = {".py", ".md", ".yaml", ".yml", ".json", ".txt"}


def _load_cli() -> Any:
    mod_name = "dalton_earnings_calendar_sync_under_test"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {CLI_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _run(mod: Any, argv: list[str]) -> tuple[int, dict[str, Any]]:
    buf = StringIO()
    with redirect_stdout(buf):
        code = mod.main(argv)
    return code, json.loads(buf.getvalue())


def _make_workspace(tmp_path: Path, companies: list[dict[str, Any]] | None = None) -> tuple[Path, str]:
    ws = tmp_path / "home"
    ws.mkdir(parents=True, exist_ok=True)
    cov_rel = "state/watchlist_input/run-001.yaml"
    cov_path = ws / cov_rel
    cov_path.parent.mkdir(parents=True, exist_ok=True)
    rows = companies if companies is not None else [
        {
            "ticker": "AAPL",
            "name": "Apple",
            "tier": "core",
            "market": "US",
            "earnings": {"fiscal_year_end": "Sep"},
        },
        {
            "ticker": "0700.HK",
            "name": "Tencent",
            "tier": "watch",
            "market": "HK",
        },
        {
            "ticker": "MSFT",
            "name": "Microsoft",
            "tier": "watch",
            "market": "US",
        },
    ]
    cov_path.write_text(
        yaml.safe_dump({"schema_version": 1, "companies": rows}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return ws, cov_rel


def _write_inbox(ws: Path, automation_id: str, ticker: str, payload: dict[str, Any]) -> str:
    rel = f"state/earnings-calendar-sync/{automation_id}/scans/{SCAN_DAY}/inbox/{ticker}.json"
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return rel


def test_skill_package_hygiene_frontmatter_and_no_duplicated_event_builder() -> None:
    assert (SKILL_ROOT / "SKILL.md").is_file()
    assert (SKILL_ROOT / "references" / "setup-and-troubleshoot.md").is_file()
    assert (SKILL_ROOT / "references" / "source-rules.md").is_file()
    assert CLI_PATH.is_file()
    assert not (SKILL_ROOT / "references" / "watchlist_universe.json").exists()

    person_re = re.compile(r"richard|陆", re.IGNORECASE)
    for path in SKILL_ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in _TEXT_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8")
        assert person_re.search(text) is None, f"person name leaked into {path}"
        assert "dalton_office" not in text, f"legacy research host connector referenced in {path}"
        assert "everflowinv" not in text.lower(), f"everflow domain leaked into {path}"

    script_src = CLI_PATH.read_text(encoding="utf-8")
    for forbidden_fn in ("def _event_times", "def _event_fields", "def _slot_matches", "def call_research"):
        assert forbidden_fn not in script_src

    clear_report_skills_cache()
    declared = report_skills()
    assert SKILL_NAME in declared
    spec = declared[SKILL_NAME]
    assert spec.writes_tracker_calendar is True
    assert spec.reads_owner_watchlist is True
    assert spec.profiles() == ("earnings-calendar-sync",)
    assert "earnings-calendar-sync" in REPORT_PROFILES


def test_first_run_auto_init_isolated_ledgers_and_full_plan_commit_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_cli()
    monkeypatch.setattr(cli, "now_et", create_autospec(cli.now_et, return_value=FIXED_NOW))
    ws, cov_rel = _make_workspace(tmp_path)

    # 1. self-test succeeds before ledger exists (first run)
    code, st = _run(
        cli,
        ["--json", "self-test", "--workspace-dir", str(ws), "--automation-id", AUTO_ID, "--coverage-file", cov_rel],
    )
    assert code == 0
    assert st["ok"] is True
    assert st["watchlist_exists"] is False
    assert st["universe_count"] == 3
    assert st["state_dir"] == f"state/earnings-calendar-sync/{AUTO_ID}"
    assert st["report_run_id"] == f"earnings-calendar-sync-{SCAN_DAY}"

    # 2. roll auto-initializes isolated ledger with binding header
    code, rolled = _run(
        cli,
        [
            "--json",
            "roll",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--provider",
            "google",
            "--calendar-id",
            "g-cal-1",
            "--provider-account-id",
            "sub-1",
        ],
    )
    assert code == 0
    assert rolled["initialized"] is True
    assert rolled["rebound"] is False
    assert rolled["binding"] == {
        "automation_id": AUTO_ID,
        "provider": "google",
        "calendar_id": "g-cal-1",
        "provider_account_id": "sub-1",
    }
    wl_path = ws / "state" / "earnings-calendar-sync" / AUTO_ID / "watchlist.json"
    assert wl_path.is_file()
    # Other automation_id ledger stays completely isolated
    assert not (ws / "state" / "earnings-calendar-sync" / OTHER_AUTO_ID / "watchlist.json").exists()

    # 3. list orders A (AAPL) before B (MSFT) before D (0700.HK)
    code, listed = _run(
        cli,
        ["--json", "list", "--workspace-dir", str(ws), "--automation-id", AUTO_ID, "--coverage-file", cov_rel],
    )
    assert code == 0
    assert listed["count"] == 3
    assert [c["ticker"] for c in listed["remaining"]] == ["AAPL", "MSFT", "0700.HK"]

    # 4. record announced (AAPL AMC), announced (0700.HK unknown -> TBD), not_announced (MSFT)
    for ticker, rec in (
        (
            "AAPL",
            {
                "ticker": "AAPL",
                "name": "Apple",
                "status": "announced",
                "earnings_date": "2027-01-28",
                "timing": "AMC",
                "quarter_label": "FQ1 FY2027",
                "confidence": "high",
                "source_url": "https://investor.apple.com/pr-1",
                "evidence": "Official IR press release",
                "notes": None,
                "group": "A",
            },
        ),
        (
            "0700.HK",
            {
                "ticker": "0700.HK",
                "name": "Tencent",
                "status": "announced",
                "earnings_date": "2027-03-19",
                "timing": "unknown",
                "quarter_label": "2026 全年业绩",
                "confidence": "high",
                "source_url": "https://www.hkexnews.hk/pr-2",
                "evidence": "HKEX board meeting notice",
                "notes": None,
                "group": "D",
            },
        ),
        (
            "MSFT",
            {
                "ticker": "MSFT",
                "name": "Microsoft",
                "status": "not_announced",
                "earnings_date": None,
                "timing": None,
                "quarter_label": "FQ2 FY2027",
                "confidence": None,
                "source_url": None,
                "evidence": None,
                "notes": None,
                "group": "B",
            },
        ),
    ):
        rel = _write_inbox(ws, AUTO_ID, ticker, rec)
        code, r_out = _run(
            cli,
            [
                "--json",
                "record",
                "--workspace-dir",
                str(ws),
                "--automation-id",
                AUTO_ID,
                "--coverage-file",
                cov_rel,
                "--input",
                rel,
            ],
        )
        assert code == 0
        assert r_out["status"] == "recorded"

    # 5. plan produces backend-validated plan with binding and timing mapping (unknown -> TBD)
    code, planned = _run(
        cli,
        [
            "--json",
            "plan",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--provider",
            "google",
            "--calendar-id",
            "g-cal-1",
        ],
    )
    assert code == 0
    assert planned["has_changes"] is True
    plan_obj = planned["plan"]
    assert plan_obj["binding"] == {
        "automation_id": AUTO_ID,
        "provider": "google",
        "calendar_id": "g-cal-1",
    }
    by_tk = {u["ticker"]: u for u in plan_obj["upserts"]}
    assert by_tk["AAPL"]["action"] == "add"
    assert by_tk["AAPL"]["timing"] == "AMC"
    assert by_tk["0700.HK"]["action"] == "add"
    assert by_tk["0700.HK"]["timing"] == "TBD"

    # Prove Step 1 backend validator accepts this exact plan and rejects a rebound mismatch
    validated, v_err = tc._validate_earnings_sync_plan(
        plan_obj,
        expected_provider="google",
        expected_calendar_id="g-cal-1",
        expected_automation_id=AUTO_ID,
    )
    assert v_err is None and validated is not None
    assert len(validated["upserts"]) == 2
    _, mismatch_err = tc._validate_earnings_sync_plan(
        plan_obj,
        expected_provider="feishu",
        expected_calendar_id="f-cal-2",
        expected_automation_id=AUTO_ID,
    )
    assert mismatch_err is not None
    assert mismatch_err["error"] == "plan_binding_mismatch"

    # 6. commit applies backend earnings_sync result to ledger
    sync_rel = f"state/earnings-calendar-sync/{AUTO_ID}/scans/{SCAN_DAY}/sync_result.json"
    (ws / sync_rel).write_text(
        json.dumps(
            {
                "ok": True,
                "status": "ok",
                "mode": "sync",
                "provider": "google",
                "calendar_id": "g-cal-1",
                "provider_account_id": "sub-1",
                "automation_id": AUTO_ID,
                "applied": [
                    {
                        "ticker": "AAPL",
                        "action": "add",
                        "date": "2027-01-28",
                        "timing": "AMC",
                        "event_id": "ev-aapl-1",
                        "reused": False,
                    },
                    {
                        "ticker": "0700.HK",
                        "action": "add",
                        "date": "2027-03-19",
                        "timing": "TBD",
                        "event_id": "ev-0700-1",
                        "reused": False,
                    },
                ],
                "deleted": [],
                "pending_deletes": [],
                "errors": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, committed = _run(
        cli,
        [
            "--json",
            "commit",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--sync-result",
            sync_rel,
        ],
    )
    assert code == 0
    assert committed["ok"] is True
    assert committed["confirmed"] == 2
    saved_wl = json.loads(wl_path.read_text(encoding="utf-8"))
    assert {e["ticker"]: e["calendar_event_id"] for e in saved_wl["confirmed"]} == {
        "AAPL": "ev-aapl-1",
        "0700.HK": "ev-0700-1",
    }

    # 7. summary renders concise output
    code, summ = _run(
        cli,
        ["--json", "summary", "--workspace-dir", str(ws), "--automation-id", AUTO_ID, "--coverage-file", cov_rel],
    )
    assert code == 0
    assert "新增 2" in summ["text"]
    assert "Apple 2027-01-28 AMC" in summ["text"]
    assert "Tencent 2027-03-19 时间未定" in summ["text"]


def test_rebind_resets_ledger_isolates_old_deletes_and_reports_in_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_cli()
    monkeypatch.setattr(cli, "now_et", create_autospec(cli.now_et, return_value=FIXED_NOW))
    ws, cov_rel = _make_workspace(tmp_path)

    # Seed existing google ledger with confirmed event + pending delete from old target
    wl_path = ws / "state" / "earnings-calendar-sync" / AUTO_ID / "watchlist.json"
    wl_path.parent.mkdir(parents=True, exist_ok=True)
    wl_path.write_text(
        json.dumps(
            {
                "binding": {
                    "automation_id": AUTO_ID,
                    "provider": "google",
                    "calendar_id": "g-old-cal",
                },
                "updated": "2027-01-09",
                "confirmed": [
                    {
                        "ticker": "AAPL",
                        "name": "Apple",
                        "date": "2027-01-28",
                        "timing": "AMC",
                        "quarter": "FQ1 FY2027",
                        "calendar_event_id": "g-old-ev-1",
                        "source": "https://investor.apple.com",
                        "confidence": "high",
                    }
                ],
                "pending": [],
                "reported": [],
                "pending_delete_event_ids": ["g-stale-del-99"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Roll on new Feishu target resets ledger cleanly
    code, rolled = _run(
        cli,
        [
            "--json",
            "roll",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--provider",
            "feishu",
            "--calendar-id",
            "feishu-cal-new",
            "--provider-account-id",
            "ou_member",
        ],
    )
    assert code == 0
    assert rolled["rebound"] is True
    assert rolled["previous_binding"]["provider"] == "google"
    assert rolled["previous_binding"]["calendar_id"] == "g-old-cal"

    reset_wl = json.loads(wl_path.read_text(encoding="utf-8"))
    assert reset_wl["confirmed"] == []
    assert reset_wl["pending_delete_event_ids"] == []
    assert reset_wl["binding"]["provider"] == "feishu"
    assert reset_wl["binding"]["calendar_id"] == "feishu-cal-new"

    # Plan has zero old-target deletes; commit --no-changes + summary informs user about rebind
    code, planned = _run(
        cli,
        [
            "--json",
            "plan",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--provider",
            "feishu",
            "--calendar-id",
            "feishu-cal-new",
        ],
    )
    assert code == 0
    assert planned["plan"]["deletes"] == []
    assert planned["has_changes"] is False

    code, committed = _run(
        cli,
        [
            "--json",
            "commit",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--no-changes",
        ],
    )
    assert code == 0
    assert committed["ok"] is True

    code, summ = _run(
        cli,
        ["--json", "summary", "--workspace-dir", str(ws), "--automation-id", AUTO_ID, "--coverage-file", cov_rel],
    )
    assert code == 0
    assert "原日历中的历史日程已保留" in summ["text"]


def test_invalid_automation_id_rejected(tmp_path: Path) -> None:
    cli = _load_cli()
    ws, cov_rel = _make_workspace(tmp_path)
    code, out = _run(
        cli,
        [
            "--json",
            "self-test",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            "../escape",
            "--coverage-file",
            cov_rel,
        ],
    )
    assert code == 1
    assert out["ok"] is False
    assert "automation-id" in out["error"]


def test_source_rules_capability_gating_examples_and_shared_card_io_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.capabilities import CapabilityId
    from src.dalton.content_assembly import assemble_markdown_text

    skill_md = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert 'action="pause", name="dalton-my-earnings-calendar"' in skill_md
    assert 'action="resume", name="dalton-my-earnings-calendar"' in skill_md
    assert 'action="upsert", name="dalton-my-earnings-calendar", cron_expression=' in skill_md

    raw_rules = (SKILL_ROOT / "references" / "source-rules.md").read_text(encoding="utf-8")
    assert "最多检索 2 次" not in raw_rules
    for sample_tk in ("AAPL", "0700.HK", "601100.SH"):
        assert sample_tk not in raw_rules

    assembled_core = assemble_markdown_text(raw_rules, capabilities=frozenset())
    assert "dalton_cnhk" not in assembled_core
    assert "WebSearch" in assembled_core

    assembled_with_cnhk = assemble_markdown_text(
        raw_rules, capabilities=frozenset({CapabilityId.CN_HK})
    )
    assert "dalton_cnhk.filings" in assembled_with_cnhk

    # Verify earnings_calendar_sync reuses card_io.append_bytes_nofollow, require_workspace, public_error, looks_like_path_leak
    cli = _load_cli()
    append_spy = create_autospec(cli.card_io.append_bytes_nofollow, wraps=cli.card_io.append_bytes_nofollow)
    monkeypatch.setattr(cli.card_io, "append_bytes_nofollow", append_spy)
    ws, _ = _make_workspace(tmp_path)
    rel_jsonl = f"state/earnings-calendar-sync/{AUTO_ID}/scans/{SCAN_DAY}/A.jsonl"
    # Pre-seed an existing JSONL file WITHOUT a trailing newline; appending must insert '\n' first.
    jsonl_path = ws / rel_jsonl
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    jsonl_path.write_bytes(b'{"ticker": "FIRST"}')
    cli._append_jsonl(ws, rel_jsonl, {"ticker": "SECOND"})
    append_spy.assert_called_once()
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [{"ticker": "FIRST"}, {"ticker": "SECOND"}]
    assert cli.card_io.looks_like_path_leak("/Users/alice/secret") is True
    assert cli.card_io.looks_like_path_leak("plain message") is False
    assert cli.card_io.public_error(RuntimeError("boom /Users/alice/secret")) == "RuntimeError"
    assert cli.card_io.require_workspace(str(ws)) == ws


def test_out_of_universe_confirmed_deleted_pending_removed_and_reported_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_cli()
    monkeypatch.setattr(cli, "now_et", create_autospec(cli.now_et, return_value=FIXED_NOW))
    ws, cov_rel = _make_workspace(
        tmp_path,
        companies=[
            {"ticker": "AAPL", "name": "Apple", "tier": "core", "market": "US"},
            {"ticker": "MSFT", "name": "Microsoft", "tier": "watch", "market": "US"},
        ],
    )
    wl_path = ws / "state" / "earnings-calendar-sync" / AUTO_ID / "watchlist.json"
    wl_path.parent.mkdir(parents=True, exist_ok=True)
    reported_entry = {
        "ticker": "OLD_RADAR",
        "name": "Old Radar",
        "date": "2026-10-20",
        "timing": "AMC",
        "quarter": "Q3 2026",
        "calendar_event_id": "ev-old-reported",
        "source": "https://example.test/old",
        "confidence": "high",
    }
    wl_path.write_text(
        json.dumps(
            {
                "binding": {
                    "automation_id": AUTO_ID,
                    "provider": "google",
                    "calendar_id": "g-cal-1",
                },
                "updated": "2027-01-09",
                "confirmed": [
                    {
                        "ticker": "AAPL",
                        "name": "Apple",
                        "date": "2027-01-28",
                        "timing": "AMC",
                        "quarter": "FQ1 FY2027",
                        "calendar_event_id": "ev-aapl-keep",
                        "source": "https://investor.apple.com",
                        "confidence": "high",
                    },
                    {
                        "ticker": "RADAR1",
                        "name": "Radar One",
                        "date": "2027-02-10",
                        "timing": "BMO",
                        "quarter": "Q4 2026",
                        "calendar_event_id": "ev-radar-1",
                        "source": "https://example.test/r1",
                        "confidence": "high",
                    },
                    {
                        "ticker": "RADAR2",
                        "name": "Radar Two",
                        "date": "2027-02-20",
                        "timing": "AMC",
                        "quarter": "Q4 2026",
                        "calendar_event_id": "ev-radar-2",
                        "source": "https://example.test/r2",
                        "confidence": "high",
                    },
                ],
                "pending": [
                    {"ticker": "MSFT", "name": "Microsoft", "note": "下一期 FQ2 FY2027"},
                    {"ticker": "RADAR_P", "name": "Radar Pending", "note": "下一期 Q1 2027"},
                ],
                "reported": [reported_entry],
                "pending_delete_event_ids": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    code, planned = _run(
        cli,
        [
            "--json",
            "plan",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--provider",
            "google",
            "--calendar-id",
            "g-cal-1",
        ],
    )
    assert code == 0
    assert planned["has_changes"] is True
    assert planned["plan"]["upserts"] == []
    assert planned["plan"]["deletes"] == ["ev-radar-1", "ev-radar-2"]

    validated, v_err = tc._validate_earnings_sync_plan(
        planned["plan"],
        expected_provider="google",
        expected_calendar_id="g-cal-1",
        expected_automation_id=AUTO_ID,
    )
    assert v_err is None and validated is not None
    assert validated["deletes"] == ["ev-radar-1", "ev-radar-2"]

    # Partial delete: ev-radar-1 succeeds, ev-radar-2 refused -> RADAR2 stays in confirmed
    sync_rel = f"state/earnings-calendar-sync/{AUTO_ID}/scans/{SCAN_DAY}/sync_result.json"
    (ws / sync_rel).write_text(
        json.dumps(
            {
                "ok": False,
                "status": "partial_error",
                "mode": "sync",
                "provider": "google",
                "calendar_id": "g-cal-1",
                "automation_id": AUTO_ID,
                "applied": [],
                "deleted": ["ev-radar-1"],
                "pending_deletes": [],
                "errors": [
                    {
                        "code": "refused_not_owned_by_automation",
                        "event_id": "ev-radar-2",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, committed = _run(
        cli,
        [
            "--json",
            "commit",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--sync-result",
            sync_rel,
        ],
    )
    assert code == 1  # partial error in sync_result
    assert committed["removed"] == ["RADAR1", "RADAR_P"]
    assert committed["removed_count"] == 2
    assert committed["removed_deleted_count"] == 1
    saved_wl = json.loads(wl_path.read_text(encoding="utf-8"))
    assert [e["ticker"] for e in saved_wl["confirmed"]] == ["AAPL", "RADAR2"]
    assert [e["ticker"] for e in saved_wl["pending"]] == ["MSFT"]
    assert saved_wl["reported"] == [reported_entry]

    code, summ = _run(
        cli,
        [
            "--json",
            "summary",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
        ],
    )
    assert code == 0
    assert "移出名单：2 家（删除日程 1 条）" in summ["text"]


def test_out_of_universe_pending_only_removed_on_no_changes_and_zero_removed_hidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_cli()
    monkeypatch.setattr(cli, "now_et", create_autospec(cli.now_et, return_value=FIXED_NOW))
    ws, cov_rel = _make_workspace(
        tmp_path,
        companies=[{"ticker": "AAPL", "name": "Apple", "tier": "core", "market": "US"}],
    )
    wl_path = ws / "state" / "earnings-calendar-sync" / AUTO_ID / "watchlist.json"
    wl_path.parent.mkdir(parents=True, exist_ok=True)
    reported_entry = {
        "ticker": "OLD_RADAR",
        "name": "Old Radar",
        "date": "2026-10-20",
        "timing": "AMC",
        "quarter": "Q3 2026",
        "calendar_event_id": "ev-old-reported",
    }
    wl_path.write_text(
        json.dumps(
            {
                "binding": {
                    "automation_id": AUTO_ID,
                    "provider": "google",
                    "calendar_id": "g-cal-1",
                },
                "updated": "2027-01-09",
                "confirmed": [
                    {
                        "ticker": "AAPL",
                        "name": "Apple",
                        "date": "2027-01-28",
                        "timing": "AMC",
                        "quarter": "FQ1 FY2027",
                        "calendar_event_id": "ev-aapl-keep",
                    }
                ],
                "pending": [
                    {"ticker": "RADAR_P", "name": "Radar Pending", "note": "下一期 Q1 2027"}
                ],
                "reported": [reported_entry],
                "pending_delete_event_ids": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    code, planned = _run(
        cli,
        [
            "--json",
            "plan",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--provider",
            "google",
            "--calendar-id",
            "g-cal-1",
        ],
    )
    assert code == 0
    assert planned["has_changes"] is False
    assert planned["plan"]["deletes"] == []

    code, committed = _run(
        cli,
        [
            "--json",
            "commit",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--no-changes",
        ],
    )
    assert code == 0
    assert committed["ok"] is True
    assert committed["removed"] == ["RADAR_P"]
    assert committed["removed_count"] == 1
    assert committed["removed_deleted_count"] == 0
    saved_wl = json.loads(wl_path.read_text(encoding="utf-8"))
    assert saved_wl["pending"] == []
    assert [e["ticker"] for e in saved_wl["confirmed"]] == ["AAPL"]
    assert saved_wl["reported"] == [reported_entry]

    code, summ = _run(
        cli,
        [
            "--json",
            "summary",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
        ],
    )
    assert code == 0
    assert "移出名单：1 家（删除日程 0 条）" in summ["text"]

    # Re-plan & commit with nothing left to remove -> 移出名单 line is omitted
    code, planned2 = _run(
        cli,
        [
            "--json",
            "plan",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--provider",
            "google",
            "--calendar-id",
            "g-cal-1",
        ],
    )
    assert code == 0
    assert planned2["has_changes"] is False
    code, committed2 = _run(
        cli,
        [
            "--json",
            "commit",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--no-changes",
        ],
    )
    assert code == 0
    assert committed2["removed_count"] == 0
    code, summ2 = _run(
        cli,
        [
            "--json",
            "summary",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
        ],
    )
    assert code == 0
    assert "移出名单" not in summ2["text"]


def test_empty_or_unreadable_universe_prevents_out_of_universe_deletes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_cli()
    monkeypatch.setattr(cli, "now_et", create_autospec(cli.now_et, return_value=FIXED_NOW))
    ws, cov_rel = _make_workspace(tmp_path, companies=[])
    wl_path = ws / "state" / "earnings-calendar-sync" / AUTO_ID / "watchlist.json"
    wl_path.parent.mkdir(parents=True, exist_ok=True)
    initial_wl = {
        "binding": {
            "automation_id": AUTO_ID,
            "provider": "google",
            "calendar_id": "g-cal-1",
        },
        "updated": "2027-01-09",
        "confirmed": [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "date": "2027-01-28",
                "timing": "AMC",
                "quarter": "FQ1 FY2027",
                "calendar_event_id": "ev-aapl-1",
            }
        ],
        "pending": [{"ticker": "MSFT", "name": "Microsoft", "note": "下一期 Q2"}],
        "reported": [
            {
                "ticker": "OLD_RADAR",
                "name": "Old Radar",
                "date": "2026-10-20",
                "timing": "AMC",
                "quarter": "Q3 2026",
                "calendar_event_id": "ev-old-reported",
            }
        ],
        "pending_delete_event_ids": [],
    }
    wl_path.write_text(json.dumps(initial_wl, ensure_ascii=False), encoding="utf-8")

    # 1. Empty universe -> zero out-of-universe deletes and ledger untouched on commit
    code, planned = _run(
        cli,
        [
            "--json",
            "plan",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--provider",
            "google",
            "--calendar-id",
            "g-cal-1",
        ],
    )
    assert code == 0
    assert planned["has_changes"] is False
    assert planned["plan"]["deletes"] == []
    assert planned["removed_confirmed"] == []
    assert planned["removed_pending"] == []

    code, committed = _run(
        cli,
        [
            "--json",
            "commit",
            "--workspace-dir",
            str(ws),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            cov_rel,
            "--no-changes",
        ],
    )
    assert code == 0
    assert committed["removed_count"] == 0
    assert json.loads(wl_path.read_text(encoding="utf-8")) == initial_wl

    # 2. Missing coverage file -> plan fails and produces no deletes
    ws_missing = tmp_path / "home_missing"
    ws_missing.mkdir(parents=True, exist_ok=True)
    wl_missing = ws_missing / "state" / "earnings-calendar-sync" / AUTO_ID / "watchlist.json"
    wl_missing.parent.mkdir(parents=True, exist_ok=True)
    wl_missing.write_text(json.dumps(initial_wl, ensure_ascii=False), encoding="utf-8")
    code, failed_plan = _run(
        cli,
        [
            "--json",
            "plan",
            "--workspace-dir",
            str(ws_missing),
            "--automation-id",
            AUTO_ID,
            "--coverage-file",
            "state/watchlist_input/does-not-exist.yaml",
            "--provider",
            "google",
            "--calendar-id",
            "g-cal-1",
        ],
    )
    assert code == 1
    assert failed_plan["ok"] is False
    assert not (
        ws_missing / "state" / "earnings-calendar-sync" / AUTO_ID / "scans" / SCAN_DAY / "plan.json"
    ).exists()
