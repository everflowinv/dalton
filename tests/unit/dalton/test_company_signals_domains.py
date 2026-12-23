"""Offline unit tests for dalton_company_signals Step 2 (domain pool & DoH TXT scanning)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "dalton_company_signals"

if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import cli  # noqa: E402
from company_signals import db, domains  # noqa: E402


def _make_client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _doh_json(status: int, answers: list[dict[str, Any]] | None = None, *, tc: bool = False) -> httpx.Response:
    payload: dict[str, Any] = {"Status": status, "TC": tc}
    if answers is not None:
        payload["Answer"] = answers
    return httpx.Response(200, json=payload)


def test_import_pool_normalizes_removes_and_restores(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    f_yaml = tmp_path / "pool.yaml"
    f_yaml.write_text(
        yaml.safe_dump(
            [
                {"domain": "EXAMPLE.COM.", "pool": "pool_a", "name": "Example Inc", "ticker": "EXM"},
                {"domain": "shared.example", "pool": "pool_a", "name": "Shared"},
                {"domain": "shared.example", "pool": "pool_b", "name": "Shared"},
            ]
        ),
        encoding="utf-8",
    )
    conn = db.open_signals_db(db_path)
    res1 = domains.import_domain_pool(conn, domains.load_domain_entries(f_yaml), import_date="2026-12-01")
    assert res1 == {"pools": 2, "upserted": 3, "removed": 0, "active_domains": 2}

    # Re-import pool_a only without example.com -> removed_date set; pool_b untouched.
    f_json = tmp_path / "pool_a_v2.json"
    f_json.write_text(
        json.dumps([{"domain": "shared.example", "pool": "pool_a", "name": "Shared Updated"}]),
        encoding="utf-8",
    )
    res2 = domains.import_domain_pool(conn, domains.load_domain_entries(f_json), import_date="2026-12-08")
    assert res2 == {"pools": 1, "upserted": 1, "removed": 1, "active_domains": 1}
    row_ex = conn.execute(
        "SELECT added_date, removed_date FROM domain_pool WHERE domain = 'example.com' AND pool = 'pool_a'"
    ).fetchone()
    assert row_ex["added_date"] == "2026-12-01" and row_ex["removed_date"] == "2026-12-08"
    row_b = conn.execute(
        "SELECT removed_date FROM domain_pool WHERE domain = 'shared.example' AND pool = 'pool_b'"
    ).fetchone()
    assert row_b["removed_date"] is None

    # Re-appear clears removed_date while preserving original added_date.
    domains.import_domain_pool(
        conn,
        [
            {"domain": "example.com", "pool": "pool_a", "name": "Example Inc", "ticker": "EXM"},
            {"domain": "shared.example", "pool": "pool_a", "name": "Shared"},
        ],
        import_date="2026-12-15",
    )
    row_ex2 = conn.execute(
        "SELECT added_date, removed_date FROM domain_pool WHERE domain = 'example.com' AND pool = 'pool_a'"
    ).fetchone()
    assert row_ex2["added_date"] == "2026-12-01" and row_ex2["removed_date"] is None
    conn.close()


def test_first_scan_baseline_next_week_add_remove_and_reappear(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    conn = db.open_signals_db(db_path)
    domains.import_domain_pool(
        conn,
        [{"domain": "acme.example", "pool": "p1", "name": "Acme"}],
        import_date="2026-12-01",
    )
    conn.close()

    long_txt = '"verify=' + ("AbCd1234" * 80) + '"'
    week_answers: dict[str, list[dict[str, Any]]] = {
        "w1": [
            {"type": 5, "data": "alias.acme.example."},  # CNAME ignored
            {"type": 16, "data": '"v=spf1 ~all"'},
            {"type": 16, "data": long_txt},
        ],
        "w2": [
            {"type": 16, "data": long_txt},
            {"type": 16, "data": '"vendor-verify=NEW_TOKEN"'},
        ],
        "w3": [
            {"type": 16, "data": '"v=spf1 ~all"'},  # reappears
            {"type": 16, "data": long_txt},
            {"type": 16, "data": '"vendor-verify=NEW_TOKEN"'},
        ],
    }
    current = ["w1"]

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.params.get("name") == "acme.example"
        assert req.url.params.get("type") == "TXT"
        return _doh_json(0, week_answers[current[0]])

    with _make_client(handler) as client:
        s1, rc1 = domains.run_domains_scan(db_path=db_path, scan_date="2026-12-01", client=client)
        assert rc1 == 0 and s1["status_counts"]["ok"] == 1 and s1["baseline_records"] == 2 and s1["added_records"] == 0

        # Same-day repeat skips already-ok domain.
        s1_dup, rc1_dup = domains.run_domains_scan(db_path=db_path, scan_date="2026-12-01", client=client)
        assert rc1_dup == 0 and s1_dup["status_counts"]["skipped"] == 1

        # Week 2: SPF disappears, NEW_TOKEN added with is_baseline=0.
        current[0] = "w2"
        s2, rc2 = domains.run_domains_scan(db_path=db_path, scan_date="2026-12-08", client=client)
        assert rc2 == 0 and s2["added_records"] == 1 and s2["removed_records"] == 1

        # Week 3: SPF reappears -> removed_date cleared.
        current[0] = "w3"
        s3, rc3 = domains.run_domains_scan(db_path=db_path, scan_date="2026-12-15", client=client)
        assert rc3 == 0 and s3["added_records"] == 0 and s3["removed_records"] == 0

    conn = db.open_signals_db(db_path, read_only=True)
    scan1 = conn.execute("SELECT is_baseline, record_count FROM domain_scans WHERE scan_date = '2026-12-01'").fetchone()
    scan2 = conn.execute("SELECT is_baseline, record_count FROM domain_scans WHERE scan_date = '2026-12-08'").fetchone()
    assert scan1["is_baseline"] == 1 and scan1["record_count"] == 2
    assert scan2["is_baseline"] == 0 and scan2["record_count"] == 2

    rows = {r["value"]: r for r in conn.execute("SELECT * FROM domain_txt WHERE domain = 'acme.example'").fetchall()}
    assert rows[long_txt]["value"] == long_txt  # exact raw value, no truncation or lowercasing
    assert rows[long_txt]["is_baseline"] == 1
    assert rows['"v=spf1 ~all"']["is_baseline"] == 1 and rows['"v=spf1 ~all"']["removed_date"] is None
    assert rows['"v=spf1 ~all"']["first_seen_date"] == "2026-12-01"
    assert rows['"vendor-verify=NEW_TOKEN"']["is_baseline"] == 0
    conn.close()


def test_failed_truncated_and_nxdomain_do_not_modify_domain_txt(tmp_path: Path) -> None:
    db_path = tmp_path / "signals.sqlite3"
    conn = db.open_signals_db(db_path)
    domains.import_domain_pool(
        conn,
        [
            {"domain": "ok.example", "pool": "p1", "name": "Ok"},
            {"domain": "late.example", "pool": "p1", "name": "Late"},
        ],
        import_date="2026-12-01",
    )
    conn.close()

    # Initial scan: ok.example has 1 TXT, late.example not yet scanned via tc failure.
    mode = ["init"]

    def handler(req: httpx.Request) -> httpx.Response:
        dom = req.url.params["name"]
        if mode[0] == "init":
            if dom == "ok.example":
                return _doh_json(0, [{"type": 16, "data": '"keep-me"'}])
            return _doh_json(0, [{"type": 16, "data": '"partial"'}], tc=True)
        if mode[0] == "fail":
            if dom == "ok.example":
                return _doh_json(2)  # SERVFAIL -> failed
            return _doh_json(0, [{"type": 16, "data": '"first-good"'}])
        return _doh_json(3)  # NXDOMAIN

    with _make_client(handler) as client:
        s1, rc1 = domains.run_domains_scan(db_path=db_path, scan_date="2026-12-01", client=client)
        assert rc1 == 0 and s1["status_counts"]["ok"] == 1 and s1["status_counts"]["failed"] == 1

        mode[0] = "fail"
        s2, rc2 = domains.run_domains_scan(db_path=db_path, scan_date="2026-12-08", client=client)
        assert rc2 == 0 and s2["status_counts"]["ok"] == 1 and s2["status_counts"]["failed"] == 1

        mode[0] = "nx"
        s3, rc3 = domains.run_domains_scan(db_path=db_path, scan_date="2026-12-15", client=client)
        assert rc3 == 0 and s3["status_counts"]["nxdomain"] == 2

    conn = db.open_signals_db(db_path, read_only=True)
    ok_txt = conn.execute("SELECT value, removed_date, is_baseline FROM domain_txt WHERE domain = 'ok.example'").fetchone()
    assert ok_txt["value"] == '"keep-me"' and ok_txt["removed_date"] is None and ok_txt["is_baseline"] == 1
    # late.example's first ok scan was on 2026-12-08 (after TC failure on 2026-12-01), so it is STILL baseline=1!
    late_txt = conn.execute("SELECT value, removed_date, is_baseline FROM domain_txt WHERE domain = 'late.example'").fetchone()
    assert late_txt["value"] == '"first-good"' and late_txt["removed_date"] is None and late_txt["is_baseline"] == 1
    conn.close()


def test_retry_on_429_respects_retry_after(tmp_path: Path) -> None:
    attempts = [0]
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        attempts[0] += 1
        if attempts[0] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return _doh_json(0, [{"type": 16, "data": '"ok-after-retry"'}])

    with _make_client(handler) as client:
        res = domains.fetch_domain_txt(client, "retry.example", sleeper=sleeps.append)
    assert res["status"] == "ok" and res["values"] == ['"ok-after-retry"']
    assert sleeps == [3.0]


def test_empty_pool_and_all_failed_exit_nonzero_and_cli_import_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "signals.sqlite3"
    rc_empty = cli.main(["domains-scan", "--db", str(db_path), "--json"])
    out_empty = json.loads(capsys.readouterr().out)
    assert rc_empty == 1 and "domains-import" in out_empty["error"]

    seed_dom = tmp_path / "domains.yaml"
    seed_dom.write_text(
        yaml.safe_dump([{"domain": "fail.example", "pool": "p1", "name": "Fail"}]),
        encoding="utf-8",
    )
    rc_imp = cli.main(["domains-import", "--file", str(seed_dom), "--db", str(db_path), "--date", "2026-12-23", "--json"])
    out_imp = json.loads(capsys.readouterr().out)
    assert rc_imp == 0 and out_imp["active_domains"] == 1

    mock_fetch = create_autospec(
        domains.fetch_domain_txt,
        return_value={"domain": "fail.example", "status": "failed", "values": [], "error_detail": "HTTP 503"},
    )
    monkeypatch.setattr(domains, "fetch_domain_txt", mock_fetch)
    rc_fail = cli.main(["domains-scan", "--db", str(db_path), "--json"])
    out_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 1 and out_fail["status_counts"]["failed"] == 1
    assert out_fail["failures"] == [{"domain": "fail.example", "error": "HTTP 503"}]


def test_late_failure_keeps_same_day_success(tmp_path: Path) -> None:
    conn = db.open_signals_db(tmp_path / "signals.sqlite3")
    common = {"domain": "acme.example", "scan_date": "2026-12-01"}
    domains.record_domain_scan(conn, **common, status="ok", values=['"a"'])
    domains.record_domain_scan(conn, **common, status="failed", values=[], error_detail="HTTP 503")
    row = conn.execute("SELECT status, is_baseline, record_count FROM domain_scans").fetchone()
    conn.close()
    assert tuple(row) == ("ok", 1, 1)
