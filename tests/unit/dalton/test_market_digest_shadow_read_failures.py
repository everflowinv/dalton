"""Lane 602: Feishu mail shadow read failure reason codes and fail-fast tests."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import create_autospec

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
    return {"pages": pages, "listed": listed, "more_unfetched": False, "failed_reads": 0}


def _setup_cli_and_fmi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> tuple[Any, Any]:
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(RUNTIME_SCRIPTS_DIR))
    cli = _load_module(name, CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS", raising=False)
    fmi = cli.feishu_ingest_helpers()
    return cli, fmi


def _make_eml(sender: str, rfc_id: str, body: str) -> bytes:
    return (
        f"From: {sender}\r\nSubject: Note\r\nMessage-ID: <{rfc_id}>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}"
    ).encode("utf-8")


@pytest.mark.parametrize(
    ("proxy_reply", "expected_code"),
    [
        ({"ok": False, "status": 403, "feishu_code": 99991672, "code": "feishu_upstream_error"}, "feishu_99991672"),
        ({"ok": False, "status": 403, "feishu_code": None, "code": "feishu_upstream_error"}, "http_403"),
        ({"ok": False, "status": 403, "feishu_code": -1, "code": "feishu_upstream_error"}, "http_403"),
        (
            {"ok": False, "status": 502, "feishu_code": -1, "code": "feishu_upstream_error", "detail": "URLError"},
            "http_502",
        ),
        ({"ok": False, "status": 400, "code": "invalid_params"}, "invalid_params"),
        ({"ok": False, "status": 403, "code": "mailbox_not_allowed"}, "mailbox_not_allowed"),
        ({"ok": False, "status": 401, "code": "feishu_20024"}, "feishu_20024"),
        ({"ok": False, "code": "fm-secret-id-1"}, "get_message_failed"),
        ({"ok": False, "status": 403, "code": "fm-secret-id-1"}, "get_message_failed"),
        ({"ok": False, "code": "bad subject SECRET body"}, "get_message_failed"),
    ],
)
def test_proxy_client_get_message_uses_proxy_reason_allowlist(
    proxy_reply: dict[str, Any], expected_code: str
) -> None:
    fmi = _load_module("test_fmi_l602_rc", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    codes_mod = _load_module("test_codes_l602_rc", RUNTIME_SCRIPTS_DIR / "feishu_mail_proxy_codes.py")
    assert (
        Path(fmi._is_proxy_reason_code.__code__.co_filename).resolve()
        == Path(codes_mod.is_proxy_reason_code.__code__.co_filename).resolve()
    )

    client = fmi.FeishuMailProxyClient({"has_user_mailbox": True, "uds_socket_path": "/nonexistent"})
    client.call = create_autospec(client.call, return_value=proxy_reply)

    with pytest.raises(fmi.RetryableMessageError) as ei:
        client.get_message("user", "fm-secret-id-1")

    assert ei.value.reason_code == expected_code
    assert fmi.read_error_code_for_exception(ei.value) == expected_code
    assert "SECRET" not in str(ei.value)
    assert "fm-secret-id-1" not in str(ei.value)


def test_retryable_message_error_does_not_turn_exception_text_into_reason_code() -> None:
    fmi = _load_module("test_fmi_l602_exc", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")

    # Arbitrary exception text (even identifier-like message IDs) must NOT become a reason code.
    exc_text_only = fmi.RetryableMessageError("fm-secret-id-1")
    assert exc_text_only.reason_code is None
    assert fmi.read_error_code_for_exception(exc_text_only) == "read_failed"

    # Non-allowlisted reason_code is also rejected.
    exc_bad_code = fmi.RetryableMessageError("err", reason_code="fm-secret-id-1")
    assert exc_bad_code.reason_code is None
    assert fmi.read_error_code_for_exception(exc_bad_code) == "read_failed"

    # Explicit parser codes are preserved.
    for parser_code in (
        "missing_internal_date",
        "missing_raw_eml",
        "invalid_raw_base64url",
        "empty_raw_eml",
        "eml_parse_failed",
        "empty_body",
    ):
        exc_ok = fmi.RetryableMessageError(parser_code, reason_code=parser_code)
        assert exc_ok.reason_code == parser_code
        assert fmi.read_error_code_for_exception(exc_ok) == parser_code


def test_build_shadow_report_caps_top_10_allowlisted_codes_and_adds_reason() -> None:
    fmi = _load_module("test_fmi_l602_rep", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    raw_mb_codes: dict[str, int] = {f"feishu_{1000 + i}": i + 1 for i in range(12)}
    raw_mb_codes["Subject: private body text"] = 30  # unsafe -> collapsed to read_failed
    raw_mb_codes["fm-secret-id-1"] = 20  # non-allowlisted -> also collapsed to read_failed

    report = fmi.build_shadow_compare_report(
        shadow_items=[],
        prod_items=[],
        date_str="2026-12-14",
        period="AM",
        ingest_backend="shadow_compare",
        shadow_coverage={
            "pages": 1,
            "listed": 5,
            "more_unfetched": True,
            "failed_reads": 5,
            "mailboxes": {
                "user": {
                    "pages": 1,
                    "listed": 5,
                    "more_unfetched": True,
                    "read_error_codes": raw_mb_codes,
                }
            },
        },
        prod_coverage=_good_cov(1, 0),
        shadow_failed_reads=5,
        shift_succeeded=True,
        execution_id="exec-l602-top10",
    )

    assert report["all_green"] is False
    cov_codes = report["shadow_coverage"]["read_error_codes"]
    mb_codes = report["shadow_coverage"]["mailboxes"]["user"]["read_error_codes"]
    assert len(cov_codes) == 10
    assert len(mb_codes) == 10
    assert "Subject: private body text" not in cov_codes
    assert "fm-secret-id-1" not in cov_codes
    assert cov_codes["read_failed"] == 50
    assert next(iter(cov_codes)) == "read_failed"
    assert "shadow_read_failed" in report["all_green_reasons"]
    assert "shadow_read_failed:read_failed" in report["all_green_reasons"]
    assert "private" not in json.dumps(report)
    assert "fm-secret-id-1" not in json.dumps(report)


def test_read_failure_codes_land_in_report_and_streak_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli, fmi = _setup_cli_and_fmi(tmp_path, monkeypatch, "test_cli_l602_codes")
    msg_ts = int(datetime(2026, 12, 14, 7, 0, tzinfo=UTC).timestamp() * 1000)
    eml_ok = _make_eml("analyst@gs.com", "ok-1@gs.com", "OK_BODY")

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-l602-codes"
    proxy._deadline_monotonic = None
    proxy.list_messages.return_value = {
        "items": ["m-raw", "m-eml", "m-api", "m-ok"],
        "has_more": False,
        "page_token": "",
    }

    def _get_msg(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        if mid == "m-raw":
            return {"message_id": mid, "internal_date": str(msg_ts)}  # missing_raw_eml
        if mid == "m-eml":
            return {"message_id": mid, "internal_date": str(msg_ts), "raw": "!!!not-base64!!!"}  # invalid_raw_base64url
        if mid == "m-api":
            raise fmi.RetryableMessageError("get_message failed (http_403)", reason_code="http_403")
        return {
            "message_id": mid,
            "internal_date": str(msg_ts),
            "raw": base64.urlsafe_b64encode(eml_ok).decode("ascii"),
        }

    proxy.get_message.side_effect = _get_msg

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }
    prod_items = [
        {
            "id": "g-1",
            "source_type": "sales-notes",
            "rfc_message_id": "ok-1@gs.com",
            "body_sha256": fmi.canonical_body_sha256("OK_BODY"),
            "image_count": 0,
            "internal_date_ms": msg_ts,
        }
    ]

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config=cfg,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=prod_items,
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=True,
        execution_id="exec-l602-codes",
    )
    report = summary["_report"]
    assert summary["failed_reads"] == 3
    assert summary["shadow_error"] == "shadow_read_failed"
    assert report["shadow_coverage"]["read_error_codes"] == {
        "http_403": 1,
        "invalid_raw_base64url": 1,
        "missing_raw_eml": 1,
    }
    assert report["shadow_coverage"]["mailboxes"]["user"]["read_error_codes"] == {
        "http_403": 1,
        "invalid_raw_base64url": 1,
        "missing_raw_eml": 1,
    }
    assert "shadow_read_failed" in report["all_green_reasons"]
    assert "shadow_read_failed:http_403" in report["all_green_reasons"]

    # Streak probe surfaces shadow_read_failed:<code> in shifts[].reasons.
    fmi.write_shadow_compare_report(tmp_path, report, shift_succeeded=True)
    streak = fmi.count_consecutive_green_shadow_shifts(
        tmp_path,
        required=6,
        expected_shifts=[("2026-12-14", "AM")],
        ingest_backend="shadow_compare_user_only",
    )
    assert streak["consecutive_green"] == 0
    assert "shadow_read_failed:http_403" in streak["shifts"][-1]["reasons"]


def test_fail_fast_after_5_consecutive_failures_stops_listing_and_keeps_primary_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli, fmi = _setup_cli_and_fmi(tmp_path, monkeypatch, "test_cli_l602_ff")
    msg_ts = int(datetime(2026, 12, 14, 7, 0, tzinfo=UTC).timestamp() * 1000)

    list_calls: list[tuple[str, str, str | None]] = []
    get_calls: list[tuple[str, str]] = []

    def _list_msgs(mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = page_size
        list_calls.append((mb, folder_id, page_token))
        page_num = int(page_token) if page_token else 1
        items = [f"{mb}-p{page_num}-m{i}" for i in range(20)]
        return {
            "items": items,
            "has_more": page_num < 50,
            "page_token": str(page_num + 1) if page_num < 50 else "",
        }

    def _get_msg(mb: str, mid: str) -> dict[str, Any]:
        get_calls.append((mb, mid))
        if mb == "user":
            if mid.endswith("-m0"):
                raise fmi.RetryableMessageError("get_message failed (http_403)", reason_code="http_403")
            return {"message_id": mid, "internal_date": str(msg_ts), "subject": "Confidential Subject"}
        raise fmi.RetryableMessageError("get_message failed (feishu_99991672)", reason_code="feishu_99991672")

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-l602-ff"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_msgs
    proxy.get_message.side_effect = _get_msg

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX", "ARCHIVE"], "public_folders": ["INBOX"]},
    }
    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user", "public"],
        config=cfg,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=[],
        ingest_backend="shadow_compare",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-l602-ff",
    )
    report = summary["_report"]

    # Each mailbox stopped on page 1 after 5 reads; ARCHIVE on user was skipped.
    assert list_calls == [("user", "INBOX", None), ("public", "INBOX", None)]
    assert len(get_calls) == 10
    assert [mb for mb, _ in get_calls] == ["user"] * 5 + ["public"] * 5

    # Primary reason stays shadow_read_failed; only the most frequent total code (feishu_99991672: 5)
    # is added as shadow_read_failed:<code> in all_green_reasons.
    assert summary["all_green"] is False
    assert summary["failed_reads"] == 10
    assert summary["shadow_error"] == "shadow_read_failed"
    assert report["shadow_error"] == "shadow_read_failed"
    assert report["shadow_coverage"]["pages"] == 2
    assert report["shadow_coverage"]["listed"] == 10
    assert report["shadow_coverage"]["more_unfetched"] is True
    assert report["shadow_coverage"]["read_error_codes"] == {
        "feishu_99991672": 5,
        "missing_raw_eml": 4,
        "http_403": 1,
    }
    assert report["shadow_coverage"]["mailboxes"]["user"] == {
        "pages": 1,
        "listed": 5,
        "more_unfetched": True,
        "read_error_codes": {"missing_raw_eml": 4, "http_403": 1},
    }
    assert report["shadow_coverage"]["mailboxes"]["public"] == {
        "pages": 1,
        "listed": 5,
        "more_unfetched": True,
        "read_error_codes": {"feishu_99991672": 5},
    }
    assert "shadow_read_failed" in report["all_green_reasons"]
    assert "shadow_read_failed:feishu_99991672" in report["all_green_reasons"]
    assert "shadow_read_failed:missing_raw_eml" not in report["all_green_reasons"]
    assert "Confidential Subject" not in json.dumps(report)
    assert "user-p1-m0" not in json.dumps(report)


def test_fail_fast_on_very_last_message_preserves_more_unfetched_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli, fmi = _setup_cli_and_fmi(tmp_path, monkeypatch, "test_cli_l602_last")
    msg_ts = int(datetime(2026, 12, 14, 7, 0, tzinfo=UTC).timestamp() * 1000)

    # Case A: exactly 5 messages on the last page of the only folder -> nothing skipped -> more_unfetched=False
    proxy_exact = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_exact.execution_id = "exec-l602-last-exact"
    proxy_exact._deadline_monotonic = None
    proxy_exact.list_messages.return_value = {
        "items": [f"m-{i}" for i in range(5)],
        "has_more": False,
        "page_token": "",
    }
    proxy_exact.get_message.return_value = {"message_id": "m", "internal_date": str(msg_ts)}  # missing_raw_eml

    cfg_1folder = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }
    sum_exact = cli._run_feishu_shadow_mailboxes(
        proxy=proxy_exact,
        shadow_mailboxes=["user"],
        config=cfg_1folder,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=[],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-l602-last-exact",
    )
    rep_exact = sum_exact["_report"]
    assert sum_exact["ok"] is False
    assert sum_exact["all_green"] is False
    assert sum_exact["failed_reads"] == 5
    assert sum_exact["shadow_error"] == "shadow_read_failed"
    assert rep_exact["shadow_coverage"]["more_unfetched"] is False
    assert rep_exact["shadow_coverage"]["mailboxes"]["user"] == {
        "pages": 1,
        "listed": 5,
        "more_unfetched": False,
        "read_error_codes": {"missing_raw_eml": 5},
    }
    assert "shadow_coverage_incomplete" not in rep_exact["all_green_reasons"]
    assert "shadow_read_failed" in rep_exact["all_green_reasons"]
    assert "shadow_read_failed:missing_raw_eml" in rep_exact["all_green_reasons"]

    # Case B: exactly 5 messages on last page of INBOX, but a second folder ARCHIVE was skipped -> more_unfetched=True
    cfg_2folders = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX", "ARCHIVE"]},
    }
    proxy_2f = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_2f.execution_id = "exec-l602-last-2f"
    proxy_2f._deadline_monotonic = None
    proxy_2f.list_messages.return_value = {
        "items": [f"m-{i}" for i in range(5)],
        "has_more": False,
        "page_token": "",
    }
    proxy_2f.get_message.return_value = {"message_id": "m", "internal_date": str(msg_ts)}

    sum_2f = cli._run_feishu_shadow_mailboxes(
        proxy=proxy_2f,
        shadow_mailboxes=["user"],
        config=cfg_2folders,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=[],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-l602-last-2f",
    )
    rep_2f = sum_2f["_report"]
    assert proxy_2f.list_messages.call_count == 1
    assert rep_2f["shadow_coverage"]["more_unfetched"] is True
    assert rep_2f["shadow_coverage"]["mailboxes"]["user"]["more_unfetched"] is True


def test_fail_fast_deep_backfill_last_message_matches_normal_finish_more_unfetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deep backfill: 5th consecutive failure on the last message of the last backfill page
    must yield the same ``more_unfetched=False`` as a normal finish at the exact same position.
    """
    cli, fmi = _setup_cli_and_fmi(tmp_path, monkeypatch, "test_cli_l602_bf_end")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    floor_ms = now_ms - 3600 * 1000
    above_floor_ms = now_ms - 60 * 1000
    eml_ok = _make_eml("news@other.example", "top-1@other.example", "TOP_NOTE")

    def _list_pages(mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (mb, folder_id, page_size)
        if page_token is None:
            return {"items": ["top-1"], "has_more": True, "page_token": "bf-p2"}
        return {"items": [f"bf-{i}" for i in range(5)], "has_more": False, "page_token": ""}

    def _get_msg(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        if mid == "top-1":
            return {
                "message_id": mid,
                "internal_date": str(above_floor_ms),
                "raw": base64.urlsafe_b64encode(eml_ok).decode("ascii"),
            }
        return {"message_id": mid, "internal_date": str(above_floor_ms)}  # missing_raw_eml

    # 1. Normal finish via scan_mailbox_folder (all 5 backfill messages return None, no fail-fast raised)
    proxy_norm = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_norm.list_messages.side_effect = _list_pages
    normal_res = fmi.scan_mailbox_folder(
        proxy=proxy_norm,
        ledger=fmi.InMemoryShadowLedger(),
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=floor_ms,
        initial_floor_ms=floor_ms,
        should_continue_past_floor=lambda: False,
        stateless_cursors=True,
        max_top_pages=1,
        max_backfill_pages=1,
        on_message_id=lambda mid: above_floor_ms if mid == "top-1" else None,
    )
    assert normal_res["pages"] == 2
    assert normal_res["listed"] == 6
    assert normal_res["more_unfetched"] is False

    # 2. Fail-fast at the exact same 5th backfill message via _run_feishu_shadow_mailboxes
    monkeypatch.setattr(
        cli,
        "_compute_shadow_initial_window_ms",
        create_autospec(cli._compute_shadow_initial_window_ms, return_value=floor_ms),
    )
    proxy_ff = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_ff.execution_id = "exec-l602-bf-end"
    proxy_ff._deadline_monotonic = None
    proxy_ff.list_messages.side_effect = _list_pages
    proxy_ff.get_message.side_effect = _get_msg

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"], "max_top_pages": 1, "max_backfill_pages": 1},
    }
    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy_ff,
        shadow_mailboxes=["user"],
        config=cfg,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=[],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-l602-bf-end",
    )
    rep = summary["_report"]
    assert rep["failed_reads"] == 5
    assert rep["shadow_coverage"]["pages"] == 2
    assert rep["shadow_coverage"]["listed"] == 6
    assert rep["shadow_coverage"]["more_unfetched"] is normal_res["more_unfetched"]
    assert rep["shadow_coverage"]["mailboxes"]["user"]["more_unfetched"] is False
    assert "shadow_coverage_incomplete" not in rep["all_green_reasons"]
    assert "shadow_read_failed:missing_raw_eml" in rep["all_green_reasons"]


def test_fail_fast_first_page_past_floor_matches_normal_finish_more_unfetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First page: scan already crossed floor_ms with nothing left to match, and the page's
    last message is the 5th consecutive failure despite ``has_more=True`` -> must yield the
    same ``more_unfetched=False`` as a normal finish at the exact same position.
    """
    cli, fmi = _setup_cli_and_fmi(tmp_path, monkeypatch, "test_cli_l602_p1_floor")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    floor_ms = now_ms - 3600 * 1000
    below_floor_ms = floor_ms - 600 * 1000
    eml_old = _make_eml("news@other.example", "old-1@other.example", "OLD_NOTE")

    page1_items = ["old-ok"] + [f"bad-{i}" for i in range(5)]

    def _list_pages(mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (mb, folder_id, page_size)
        if page_token is None:
            return {"items": page1_items, "has_more": True, "page_token": "p2"}
        raise AssertionError("page 2 must not be listed after crossing floor with nothing left to match")

    def _get_msg(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        if mid == "old-ok":
            return {
                "message_id": mid,
                "internal_date": str(below_floor_ms),
                "raw": base64.urlsafe_b64encode(eml_old).decode("ascii"),
            }
        return {"message_id": mid, "internal_date": str(below_floor_ms)}  # missing_raw_eml

    # 1. Normal finish via scan_mailbox_folder
    proxy_norm = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_norm.list_messages.side_effect = _list_pages
    normal_res = fmi.scan_mailbox_folder(
        proxy=proxy_norm,
        ledger=fmi.InMemoryShadowLedger(),
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=floor_ms,
        initial_floor_ms=floor_ms,
        should_continue_past_floor=lambda: False,
        stateless_cursors=True,
        max_top_pages=25,
        max_backfill_pages=25,
        on_message_id=lambda mid: below_floor_ms if mid == "old-ok" else None,
    )
    assert normal_res["pages"] == 1
    assert normal_res["listed"] == 6
    assert normal_res["more_unfetched"] is False

    # 2. Fail-fast at the exact same 5th failure on page 1 via _run_feishu_shadow_mailboxes
    monkeypatch.setattr(
        cli,
        "_compute_shadow_initial_window_ms",
        create_autospec(cli._compute_shadow_initial_window_ms, return_value=floor_ms),
    )
    proxy_ff = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_ff.execution_id = "exec-l602-p1-floor"
    proxy_ff._deadline_monotonic = None
    proxy_ff.list_messages.side_effect = _list_pages
    proxy_ff.get_message.side_effect = _get_msg

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }
    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy_ff,
        shadow_mailboxes=["user"],
        config=cfg,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=[],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-l602-p1-floor",
    )
    rep = summary["_report"]
    assert rep["failed_reads"] == 5
    assert rep["shadow_coverage"]["pages"] == 1
    assert rep["shadow_coverage"]["listed"] == 6
    assert rep["shadow_coverage"]["more_unfetched"] is normal_res["more_unfetched"]
    assert rep["shadow_coverage"]["mailboxes"]["user"]["more_unfetched"] is False
    assert "shadow_coverage_incomplete" not in rep["all_green_reasons"]
    assert "shadow_read_failed:missing_raw_eml" in rep["all_green_reasons"]


def test_later_list_failure_preserves_collected_coverage_and_read_error_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli, fmi = _setup_cli_and_fmi(tmp_path, monkeypatch, "test_cli_l602_list_err")
    msg_ts = int(datetime(2026, 12, 14, 7, 0, tzinfo=UTC).timestamp() * 1000)

    def _list_msgs(mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (folder_id, page_size, page_token)
        if mb == "user":
            return {"items": [f"u-{i}" for i in range(10)], "has_more": True, "page_token": "p2"}
        raise fmi.ProxyCallError("http_503", action="list_messages", status=503)

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-l602-list503"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_msgs
    proxy.get_message.return_value = {"message_id": "u", "internal_date": str(msg_ts)}  # missing_raw_eml

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"], "public_folders": ["INBOX"]},
    }
    summary, report = cli._run_shadow_branch_safely(
        fmi=fmi,
        proxy=proxy,
        shadow_source="dual_feishu",
        ingest_backend="shadow_compare",
        is_gmail_prod_shadow=True,
        shadow_failure_reason=None,
        config=cfg,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=[],
        prod_coverage=_good_cov(1, 0),
        execution_id="exec-l602-list503",
    )

    assert summary["ok"] is False
    assert summary["all_green"] is False
    assert summary["shadow_error"] == "shadow_scan_failed:ProxyCallError:http_503(status=503)"
    assert summary["failed_reads"] == 5
    assert report["failed_reads"] == 5
    assert report["shadow_coverage"]["pages"] == 1
    assert report["shadow_coverage"]["listed"] == 5
    assert report["shadow_coverage"]["more_unfetched"] is True
    assert report["shadow_coverage"]["read_error_codes"] == {"missing_raw_eml": 5}
    assert report["shadow_coverage"]["mailboxes"]["user"] == {
        "pages": 1,
        "listed": 5,
        "more_unfetched": True,
        "read_error_codes": {"missing_raw_eml": 5},
    }
    assert report["shadow_coverage"]["mailboxes"]["public"] == {
        "pages": 0,
        "listed": 0,
        "more_unfetched": True,
    }
    assert "shadow_scan_failed:ProxyCallError:http_503(status=503)" in report["all_green_reasons"]
    assert "shadow_read_failed" in report["all_green_reasons"]
    assert "shadow_read_failed:missing_raw_eml" in report["all_green_reasons"]


def test_successful_scan_is_unchanged_and_intermittent_failures_reset_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli, fmi = _setup_cli_and_fmi(tmp_path, monkeypatch, "test_cli_l602_ok")
    msg_ts = int(datetime(2026, 12, 14, 7, 0, tzinfo=UTC).timestamp() * 1000)
    eml_ok = _make_eml("analyst@gs.com", "ok-good@gs.com", "GOOD_BODY")

    # 1. Clean successful scan: all_green=True, no read_error_codes key anywhere.
    proxy_ok = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_ok.execution_id = "exec-l602-ok"
    proxy_ok._deadline_monotonic = None
    proxy_ok.list_messages.return_value = {"items": ["fm-good"], "has_more": False, "page_token": ""}
    proxy_ok.get_message.return_value = {
        "message_id": "fm-good",
        "internal_date": str(msg_ts),
        "raw": base64.urlsafe_b64encode(eml_ok).decode("ascii"),
    }
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }
    prod_items = [
        {
            "id": "g-good",
            "source_type": "sales-notes",
            "rfc_message_id": "ok-good@gs.com",
            "body_sha256": fmi.canonical_body_sha256("GOOD_BODY"),
            "image_count": 0,
            "internal_date_ms": msg_ts,
        }
    ]
    sum_ok = cli._run_feishu_shadow_mailboxes(
        proxy=proxy_ok,
        shadow_mailboxes=["user"],
        config=cfg,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=prod_items,
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-l602-ok",
    )
    rep_ok = sum_ok["_report"]
    assert sum_ok["ok"] is True
    assert sum_ok["all_green"] is True
    assert rep_ok["all_green"] is True
    assert "read_error_codes" not in rep_ok["shadow_coverage"]
    assert rep_ok["shadow_coverage"]["mailboxes"]["user"] == {
        "pages": 1,
        "listed": 1,
        "more_unfetched": False,
    }
    rep_ok["shift_succeeded"] = True
    assert fmi.is_shadow_report_eligible_green(rep_ok) is True

    # 2. 4 failures + 1 success + 4 failures + 1 success does NOT fail fast (never hits 5 consecutive).
    proxy_mix = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_mix.execution_id = "exec-l602-mix"
    proxy_mix._deadline_monotonic = None
    mids = [f"bad-{i}" for i in range(4)] + ["good-1"] + [f"bad-{i}" for i in range(4, 8)] + ["good-2"]
    proxy_mix.list_messages.return_value = {"items": mids, "has_more": False, "page_token": ""}

    def _get_mix(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        if mid.startswith("bad-"):
            return {"message_id": mid, "internal_date": str(msg_ts)}  # missing_raw_eml
        return {
            "message_id": mid,
            "internal_date": str(msg_ts),
            "raw": base64.urlsafe_b64encode(eml_ok).decode("ascii"),
        }

    proxy_mix.get_message.side_effect = _get_mix
    sum_mix = cli._run_feishu_shadow_mailboxes(
        proxy=proxy_mix,
        shadow_mailboxes=["user"],
        config=cfg,
        date_str="2026-12-14",
        period="AM",
        prod_compare_items=prod_items,
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-l602-mix",
    )
    rep_mix = sum_mix["_report"]
    assert proxy_mix.get_message.call_count == 10
    assert rep_mix["shadow_coverage"]["listed"] == 10
    assert rep_mix["shadow_coverage"]["more_unfetched"] is False
    assert rep_mix["failed_reads"] == 8
    assert rep_mix["shadow_coverage"]["read_error_codes"] == {"missing_raw_eml": 8}
    assert rep_mix["shadow_error"] == "shadow_read_failed"
