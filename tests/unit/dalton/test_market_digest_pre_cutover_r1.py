"""Pre-cutover Round 1 regression tests for A1-A8 (shadow reconciliation anti-false-green)
and B1-B6 (Feishu formal production mode data safety).
"""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any
from unittest.mock import create_autospec, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton"
RUNTIME_SCRIPTS_DIR = SCRIPTS_DIR / "research_runtime" / "scripts"
CLI_SCRIPT = SCRIPTS_DIR / "research_runtime" / "skills" / "market-digest" / "scripts" / "market_digest_cli.py"


def _load_module(name: str, path: Path) -> Any:
    if path.parent == RUNTIME_SCRIPTS_DIR and str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _good_cov(pages: int = 1, listed: int = 1) -> dict[str, Any]:
    return {
        "pages": pages,
        "listed": listed,
        "more_unfetched": False,
        "failed_reads": 0,
    }


def _make_feishu_detail(
    message_id: str,
    internal_date_ms: int,
    *,
    sender: str,
    subject: str,
    rfc_id: str,
    body: str,
    sender_name: str = "Analyst A",
) -> dict[str, Any]:
    return {
        "message_id": message_id,
        "internal_date": str(internal_date_ms),
        "head_from": {"mail_address": sender, "name": sender_name},
        "subject": subject,
        "smtp_message_id": f"<{rfc_id}>",
        "body_plain_text": base64.urlsafe_b64encode(body.encode("utf-8")).decode("ascii").rstrip("="),
        "attachments": [],
    }


def _make_prepare_config(mdi: Any, root: Path) -> Any:
    skill_dir = root / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    digest_out = skill_dir / "output"
    digest_out.mkdir(parents=True, exist_ok=True)
    tmtb_out = root / "tmtb_out"
    tmtb_out.mkdir(parents=True, exist_ok=True)
    tmtb_script = root / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    return mdi.PrepareConfig(
        state_root=root / "state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=digest_out,
        tmtb_output_dir=tmtb_out,
    )


# ===========================================================================
# Group A: Shadow reconciliation must never produce false-green reports
# ===========================================================================
















# ===========================================================================
# Group B: Feishu formal production mode data safety (B1-B3, B6)
# ===========================================================================






def test_b1_feishu_in_progress_replay_skips_already_published_and_cleans_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 (r3, Codex high 3):
    If a Feishu batch publishes its formal snapshot and crashes BEFORE finalizing staging
    (either before or after `mark_batch_snapshot_published`), the next shift replaying
    `in_progress` ledger rows MUST detect that the formal snapshot already contains those emails,
    backfill dedupe/publish markers, mark ledger rows `committed`, remove staged payload/artifacts,
    and NOT re-ingest them into the next shift's snapshot.
    """
    fmi = _load_module("test_fmi_b1_replay", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b1_replay", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(cli, "DB_PATH", tmp_path / "vectors.db")
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)

    vec_conn = cli.init_feishu_db()
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))

    # Case 1: Published batch (snapshot_published=True), crashed before _finalize_staged_feishu_messages
    dkey1, rfc1, sha1 = fmi.compute_mail_dedupe_key("replay-1@gs.com", "Replay body 1")
    mail1 = {
        "id": "feishu:user:fm-rep-1",
        "from": "analyst@gs.com",
        "subject": "Replay 1",
        "date": "2026-12-01",
        "body": "Replay body 1",
        "rfc_message_id": rfc1,
        "dedupe_key": dkey1,
        "body_sha256": sha1,
        "internal_date_ms": 1764550800000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }
    sp1 = fmi.write_staged_payload(tmp_path, "user", "fm-rep-1", mail1)
    fmi.write_staged_artifact(tmp_path, "user", "fm-rep-1", "snapshot_entry", {"summary": {"id": mail1["id"]}})
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="fm-rep-1",
        source_type="sales-notes",
        dedupe_key=dkey1,
        rfc_message_id=rfc1,
        internal_date_ms=mail1["internal_date_ms"],
        body_sha256=sha1,
        stage_mask=fmi.STAGE_ALL,
        staged_payload_path=sp1,
        status="in_progress",
        batch_id="2026-12-01_AM",
    )
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=dkey1,
        gmail_email_id=None,
        rfc_message_id=rfc1,
        body_sha256=sha1,
        source_channel="feishu_user",
        source_msg_id="user:fm-rep-1",
        batch_id="2026-12-01_AM_b1",
        commit=False,
    )
    fmi.record_batch_commit(
        vec_conn,
        batch_id="2026-12-01_AM_b1",
        ingest_backend="feishu_mail",
        date_str="2026-12-01",
        period="AM",
        snapshot_published=True,
        commit=True,
    )

    # Case 2: Formal AM snapshot already contains fm-rep-2, crashed BEFORE mark_batch_snapshot_published
    #         (and even before dedupe row existed) while ledger is still in_progress!
    dkey2, rfc2, sha2 = fmi.compute_mail_dedupe_key("replay-2@gs.com", "Replay body 2")
    mail2 = {
        "id": "feishu:user:fm-rep-2",
        "from": "analyst@gs.com",
        "subject": "Replay 2",
        "date": "2026-12-01",
        "body": "Replay body 2",
        "rfc_message_id": rfc2,
        "dedupe_key": dkey2,
        "body_sha256": sha2,
        "internal_date_ms": 1764550900000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }
    sp2 = fmi.write_staged_payload(tmp_path, "user", "fm-rep-2", mail2)
    fmi.write_staged_artifact(tmp_path, "user", "fm-rep-2", "snapshot_entry", {"summary": {"id": mail2["id"]}})
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="fm-rep-2",
        source_type="sales-notes",
        dedupe_key=dkey2,
        rfc_message_id=rfc2,
        internal_date_ms=mail2["internal_date_ms"],
        body_sha256=sha2,
        stage_mask=fmi.STAGE_ALL,
        staged_payload_path=sp2,
        status="in_progress",
        batch_id="2026-12-01_AM",
    )
    fmi.record_batch_commit(
        vec_conn,
        batch_id="2026-12-01_AM_b2",
        ingest_backend="feishu_mail",
        date_str="2026-12-01",
        period="AM",
        snapshot_published=False,
        commit=True,
    )
    am_out = tmp_path / "output" / "digest_2026-12-01_AM.json"
    am_out.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-12-01",
                "period": "AM",
                "emails": [
                    {"id": "feishu:user:fm-rep-1", "from": "analyst@gs.com", "body": "Replay body 1"},
                    {"id": "feishu:user:fm-rep-2", "from": "analyst@gs.com", "body": "Replay body 2"},
                ],
                "mail_commit": {"batch_id": "2026-12-01_AM_b2", "ingest_backend": "feishu_mail"},
            }
        ),
        encoding="utf-8",
    )

    pm_out = tmp_path / "output" / "digest_2026-12-01_PM.json"
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.ingest_backend = "feishu_mail"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "embedding": {"model": "stub"},
    }

    with patch.object(cli, "feishu_ingest_helpers", create_autospec(cli.feishu_ingest_helpers, return_value=fmi)):
        pm_res = cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg,
            date_str="2026-12-01",
            period="PM",
            out_file=pm_out,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
            commit_batch=False,
        )

    # Neither already-published AM email may enter PM staged items/emails!
    assert pm_res["emails"] == []
    assert pm_res["staged_items"] == []
    # Both ledger rows are now committed and staging files/artifacts are cleaned up
    assert ledger.get_message("user", "fm-rep-1")["status"] == "committed"
    assert ledger.get_message("user", "fm-rep-2")["status"] == "committed"
    assert not Path(sp1).exists()
    assert not Path(sp2).exists()
    assert fmi.load_staged_artifact(tmp_path, "user", "fm-rep-1", "snapshot_entry") is None
    assert fmi.load_staged_artifact(tmp_path, "user", "fm-rep-2", "snapshot_entry") is None
    # Backfilled publish flag and dedupe row for Case 2
    assert fmi.get_batch_commit(vec_conn, "2026-12-01_AM_b2")["snapshot_published"] is True
    hit2 = fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=rfc2, body_sha256=sha2)
    assert hit2 is not None
    assert fmi.is_dedupe_batch_published(vec_conn, hit2["batch_id"]) is True
    vec_conn.close()


def test_b2_cli_and_host_merge_missing_candidate_emails_before_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2 (r2):
    - Batch A (older commit) left candidate A with `{m1, m_only_a}`; Batch B (newer) formal has `{m1, m_only_b}`.
    - Both CLI and Host recovery MUST merge `m_only_a` into the formal snapshot atomically,
      mark batch A published, and THEN delete candidate A (no orphaned hidden candidate on disk).
    - Promoting newer candidate B over committed formal A that has unique emails also merges A's emails first.
    """
    fmi = _load_module("test_fmi_b2", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b2", CLI_SCRIPT)
    mdi = _load_module("test_mdi_b2", SCRIPTS_DIR / "market_digest_inputs.py")

    def _seed_scenario(root: Path) -> tuple[Path, Path, Path, sqlite3.Connection]:
        out_dir = root / "skills" / "market-digest" / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        vec_path = root / "skills" / "market-digest" / "vectors.db"
        vec_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(vec_path))
        fmi.ensure_batch_commit_table(conn)
        fmi.ensure_dedupe_table(conn)
        fmi.record_batch_commit(
            conn, batch_id="2026-12-01_AM_batchA", ingest_backend="feishu_mail",
            date_str="2026-12-01", period="AM", snapshot_published=False, commit=True,
        )
        fmi.record_batch_commit(
            conn, batch_id="2026-12-01_AM_batchB", ingest_backend="feishu_mail",
            date_str="2026-12-01", period="AM", snapshot_published=True, commit=True,
        )
        out_file = out_dir / "digest_2026-12-01_AM.json"
        out_file.write_text(
            json.dumps(
                {
                    "ok": True,
                    "status": "emails_fetched",
                    "date": "2026-12-01",
                    "period": "AM",
                    "count": 2,
                    "emails": [
                        {"id": "m1", "from": "a@gs.com", "subject": "S1", "date": "2026-12-01", "body": "B1"},
                        {"id": "m_only_b", "from": "b@gs.com", "subject": "SB", "date": "2026-12-01", "body": "BB"},
                    ],
                    "mail_commit": {"batch_id": "2026-12-01_AM_batchB", "ingest_backend": "feishu_mail"},
                }
            ),
            encoding="utf-8",
        )
        cand_a = out_dir / ".digest_2026-12-01_AM.json.candidate.2026-12-01_AM_batchA.111.tmp"
        cand_a.write_text(
            json.dumps(
                {
                    "ok": True,
                    "status": "emails_fetched",
                    "date": "2026-12-01",
                    "period": "AM",
                    "count": 2,
                    "emails": [
                        {"id": "m1", "from": "a@gs.com", "subject": "S1", "date": "2026-12-01", "body": "B1"},
                        {"id": "m_only_a", "from": "a@gs.com", "subject": "SA", "date": "2026-12-01", "body": "BA"},
                    ],
                    "mail_commit": {"batch_id": "2026-12-01_AM_batchA", "ingest_backend": "feishu_mail"},
                }
            ),
            encoding="utf-8",
        )
        return out_dir, out_file, cand_a, conn

    # 1. CLI: formal missing m_only_a -> merges m_only_a into formal AND cleans cand_a!
    cli_root_1 = tmp_path / "cli_merge"
    _od1, out1, cand1, conn1 = _seed_scenario(cli_root_1)
    monkeypatch.setattr(cli, "DATA_ROOT", cli_root_1)
    cli._promote_committed_candidates_for_file(
        out1, [cand1], conn1, expected_date="2026-12-01", expected_period="AM"
    )
    doc1 = json.loads(out1.read_text(encoding="utf-8"))
    assert {e["id"] for e in doc1["emails"]} == {"m1", "m_only_b", "m_only_a"}
    assert doc1["count"] == 3
    assert not cand1.exists()
    assert fmi.get_batch_commit(conn1, "2026-12-01_AM_batchA")["snapshot_published"] is True
    conn1.close()

    # 2. Host: formal missing m_only_a -> merges m_only_a into formal AND cleans cand_a!
    host_root_1 = tmp_path / "host_merge"
    _od3, out3, cand3, conn3 = _seed_scenario(host_root_1)
    conn3.close()
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(host_root_1))
    cfg_h1 = _make_prepare_config(mdi, host_root_1)
    assert mdi._recover_committed_candidate_for_date(cfg_h1, "2026-12-01", "AM") is True
    doc3 = json.loads(out3.read_text(encoding="utf-8"))
    assert {e["id"] for e in doc3["emails"]} == {"m1", "m_only_b", "m_only_a"}
    assert doc3["count"] == 3
    assert not cand3.exists()

    # 3. Promoting newer candidate B over formal A with unique email preserves A's email!
    cli_root_2 = tmp_path / "cli_promote_merge"
    od2 = cli_root_2 / "skills" / "market-digest" / "output"
    od2.mkdir(parents=True, exist_ok=True)
    conn2 = sqlite3.connect(str(cli_root_2 / "skills" / "market-digest" / "vectors.db"))
    fmi.ensure_batch_commit_table(conn2)
    fmi.record_batch_commit(conn2, batch_id="b-old", ingest_backend="feishu_mail", date_str="2026-12-01", period="AM", snapshot_published=True, commit=True)
    fmi.record_batch_commit(conn2, batch_id="b-new", ingest_backend="feishu_mail", date_str="2026-12-01", period="AM", snapshot_published=False, commit=True)
    out2 = od2 / "digest_2026-12-01_AM.json"
    out2.write_text(json.dumps({"ok": True, "status": "emails_fetched", "date": "2026-12-01", "period": "AM", "emails": [{"id": "old-only"}], "mail_commit": {"batch_id": "b-old"}}), encoding="utf-8")
    cand2 = od2 / ".digest_2026-12-01_AM.json.candidate.b-new.111.tmp"
    cand2.write_text(json.dumps({"ok": True, "status": "emails_fetched", "date": "2026-12-01", "period": "AM", "emails": [{"id": "new-only"}], "mail_commit": {"batch_id": "b-new"}}), encoding="utf-8")
    monkeypatch.setattr(cli, "DATA_ROOT", cli_root_2)
    cli._promote_committed_candidates_for_file(out2, [cand2], conn2, expected_date="2026-12-01", expected_period="AM")
    assert {e["id"] for e in json.loads(out2.read_text(encoding="utf-8"))["emails"]} == {"new-only", "old-only"}
    assert not cand2.exists()
    conn2.close()




# ===========================================================================
# Lane 262: Shadow initial shift window & timeout progress preservation
# ===========================================================================
























