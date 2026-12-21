"""Lane 479: shadow-compare failure reason codes, undecodable formal snapshot, and the
already-paired older-than-floor duplicate conflict."""

from __future__ import annotations

import ast
import base64
import importlib.util
import io
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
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


_CFG = {
    "email_sources": {"domains": ["gs.com"], "priority_senders": []},
    "feishu_mail": {"user_folders": ["INBOX"]},
}


# ---------------------------------------------------------------------------
# 1. Reason codes: proxy -> client exception -> shift summary / report
# ---------------------------------------------------------------------------


def _user_bundle() -> dict[str, Any]:
    return {
        "mode": "dual_feishu",
        "run_mode": "production",
        "ingest_backend": "feishu_mail",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "mail_exchange_handle": "handle-x",
        "user_mailbox": {
            "access_token": "user-at-SECRET",
            "expires_at": 1_700_007_200.0,
            "mailbox_id": "me",
            "auth_epoch": 1,
            "token_generation": 1,
        },
        "public_mailbox": {
            "tenant_access_token": "tenant-at-SECRET",
            "expires_at": 1_700_007_200.0,
            "mailbox_id": "pub@example.com",
        },
    }


@pytest.mark.parametrize(
    ("backend_reply", "expected"),
    [
        # FastAPI HTTPException puts the code under ``detail``; the message must not be forwarded.
        (
            (401, {"detail": {"code": "invalid_bridge_token", "message": "Missing or invalid token SECRET"}}),
            {"ok": False, "status": 401, "code": "invalid_bridge_token"},
        ),
        # Transport failure inside _default_http_json: code -1 + exception type name.
        (
            (0, {"code": -1, "error": "URLError"}),
            {"ok": False, "status": 502, "code": "epoch_check_failed", "detail": "URLError"},
        ),
        (
            (503, {"ok": False, "code": "feishu_app_not_configured", "message": "not configured"}),
            {"ok": False, "status": 503, "code": "feishu_app_not_configured"},
        ),
        # A code outside the protocol (e.g. raw upstream OAuth text) is never forwarded.
        (
            (403, {"ok": False, "code": "shorttokSECRET", "message": "x"}),
            {"ok": False, "status": 403, "code": "backend_error"},
        ),
        # A remote body shaped like a local transport failure is not read as one.
        (
            (502, {"code": -1, "error": "SECRETbody"}),
            {"ok": False, "status": 502, "code": "epoch_check_failed"},
        ),
    ],
)
def test_proxy_check_epoch_returns_backend_code_without_message(
    backend_reply: tuple[int, dict[str, Any]], expected: dict[str, Any]
) -> None:
    proxy_mod = _load_module("test_uds_proxy_l479", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")

    http_json = create_autospec(proxy_mod._default_http_json, return_value=backend_reply)
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(
        _user_bundle(),
        backend_base_url="http://backend.local",
        admin_token="adm-tok",
        http_json_fn=http_json,
    )
    resp = proxy.handle_request({"session_secret": proxy._session_secret, "action": "check_epoch"})
    assert http_json.call_count == 1
    assert resp == expected
    assert "SECRET" not in json.dumps(resp)


def test_client_raises_proxy_call_error_with_safe_reason_code() -> None:
    fmi = _load_module("test_fmi_l479_client", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    client = fmi.FeishuMailProxyClient({"has_user_mailbox": True, "uds_socket_path": "/nonexistent"})
    replies = {
        "check_epoch": {"ok": False, "status": 502, "code": "token_refresh_failed", "detail": "URLError"},
        "list_messages": {"ok": False, "status": 403, "code": "mailbox_not_allowed", "detail": "Bearer SECRET"},
    }

    def _reply(*, action: str, mailbox: str = "", params: Any = None, timeout: float = 35.0) -> dict[str, Any]:
        _ = (mailbox, params, timeout)
        return replies[action]

    client.call = create_autospec(client.call, side_effect=_reply)
    with pytest.raises(fmi.ProxyCallError) as ei:
        client.check_epoch()
    assert isinstance(ei.value, RuntimeError)
    assert ei.value.reason_code == "token_refresh_failed"
    assert ei.value.reason_note == "status=502;detail=URLError"

    with pytest.raises(fmi.ProxyCallError) as ei2:
        client.list_messages("user")
    assert ei2.value.reason_code == "mailbox_not_allowed"
    # Unsafe free text is dropped, never persisted.
    assert ei2.value.reason_note == "status=403"
    assert "SECRET" not in str(ei2.value)


def _b64url_text(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _scan_proxy(fmi: Any, msg_ts: int) -> Any:
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-l479"
    proxy.list_messages.return_value = {"items": ["fm-rc-1"], "has_more": False, "page_token": ""}
    proxy.get_message.return_value = {
        "message_id": "fm-rc-1",
        "internal_date": str(msg_ts),
        "head_from": {"mail_address": "analyst@gs.com", "name": "Analyst A"},
        "subject": "OK",
        "smtp_message_id": "<rc-1@gs.com>",
        "body_plain_text": _b64url_text("RC_BODY"),
        "attachments": [],
    }
    return proxy


def _prod_items(fmi: Any, msg_ts: int) -> list[dict[str, Any]]:
    return [
        {
            "id": "g-rc-1",
            "source_type": "sales-notes",
            "rfc_message_id": "rc-1@gs.com",
            "body_sha256": fmi.canonical_body_sha256("RC_BODY"),
            "image_count": 0,
            "internal_date_ms": msg_ts,
        }
    ]




# ---------------------------------------------------------------------------
# 2. #11: undecodable formal snapshot is kept and fails the shift
# ---------------------------------------------------------------------------


def _setup_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Any:
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(RUNTIME_SCRIPTS_DIR))
    cli = _load_module(name, CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "WORKSPACE", tmp_path)
    monkeypatch.setattr(cli, "DB_PATH", tmp_path / "skills" / "market-digest" / "vectors.db")
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", tmp_path / "skills" / "market-digest" / "output")
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return cli


@pytest.mark.parametrize("raw", [b'{"emails": [{"id": "a\xff\xfe"}]}', b'{"emails": [ truncated'])
def test_undecodable_formal_snapshot_is_kept_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_corrupt_{len(raw)}")
    vec_conn = cli.init_feishu_db()
    try:
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_bytes(raw)
        with pytest.raises(cli.CorruptFormalSnapshotError) as ei:
            cli._load_committed_prior_snapshot(out_file, vec_conn, expected_date="2026-12-04", expected_period="AM")
        assert ei.value.code == "formal_snapshot_undecodable"
        assert out_file.read_bytes() == raw
    finally:
        vec_conn.close()


def test_undecodable_formal_snapshot_falls_back_to_committed_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_backup")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        fmi.record_batch_commit(
            vec_conn,
            batch_id="batch_l479",
            ingest_backend="feishu_mail",
            bound_provider_account_id="ou_acct_1",
            bound_auth_epoch=1,
            date_str="2026-12-04",
            period="AM",
            commit=True,
        )
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_bytes(b'{"emails": [{"id": "a\xff"}]}')
        backup = cli._committed_snapshot_backup_path(out_file)
        backup.write_text(
            json.dumps(
                {
                    "date": "2026-12-04",
                    "period": "AM",
                    "raw_chunks_indexed": 2,
                    "emails": [{"id": "feishu:user:kept-1", "subject": "Kept"}],
                    "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": "batch_l479"},
                }
            ),
            encoding="utf-8",
        )
        emails, chunks, reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["feishu:user:kept-1"]
        assert chunks == 2
        assert reason is None
        # The backup became the formal snapshot again, so a no-new-mail shift hands the host
        # a readable file.
        restored = json.loads(out_file.read_text(encoding="utf-8"))
        assert [e["id"] for e in restored["emails"]] == ["feishu:user:kept-1"]
    finally:
        vec_conn.close()


def _commit(fmi: Any, vec_conn: Any, batch_id: str, date_str: str = "2026-12-04", period: str = "AM") -> None:
    fmi.record_batch_commit(
        vec_conn,
        batch_id=batch_id,
        ingest_backend="feishu_mail",
        date_str=date_str,
        period=period,
        commit=True,
    )


def _snapshot(batch_id: str, ids: list[str], date_str: str = "2026-12-04", period: str = "AM") -> str:
    return json.dumps(
        {
            "ok": True,
            "status": "emails_fetched",
            "date": date_str,
            "period": period,
            "emails": [{"id": i, "from": "a@gs.com", "body": i} for i in ids],
            "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": batch_id},
        }
    )


def _host_config(mdi: Any, cli: Any, tmp_path: Path) -> Any:
    return mdi.PrepareConfig(
        state_root=tmp_path / "st",
        skill_dir=tmp_path / "skills" / "market-digest",
        tmtb_script=tmp_path / "tmtb.py",
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )


@pytest.mark.parametrize("side", ["cli", "host"])
def test_undecodable_formal_without_backup_blocks_candidate_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_cand_nobk_{side}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_cand")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_text('{"emails": [ truncated', encoding="utf-8")
        cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_cand.1.tmp"
        cand.write_text(_snapshot("b_cand", ["cand-1"]), encoding="utf-8")
        # A healthy sibling slot with its own committed candidate is still recovered.
        _commit(fmi, vec_conn, "b_pm", period="PM")
        pm_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_PM.json.candidate.b_pm.2.tmp"
        pm_cand.write_text(_snapshot("b_pm", ["pm-1"], period="PM"), encoding="utf-8")

        if side == "cli":
            cli._recover_committed_candidate_snapshots(cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_PM.json", vec_conn)
            pm_doc = json.loads((cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_PM.json").read_text(encoding="utf-8"))
            assert [e["id"] for e in pm_doc["emails"]] == ["pm-1"]
            with pytest.raises(cli.CorruptFormalSnapshotError):
                cli._load_committed_prior_snapshot(out_file, vec_conn, expected_date="2026-12-04", expected_period="AM")
        else:
            mdi = _load_module("test_mdi_l479_cand_nobk", SCRIPTS_DIR / "market_digest_inputs.py")
            assert mdi._recover_committed_candidate_for_date(_host_config(mdi, cli, tmp_path), "2026-12-04", "AM") is False
        assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'
        assert cand.exists()
    finally:
        vec_conn.close()


@pytest.mark.parametrize("side", ["cli", "host"])
def test_undecodable_formal_with_backup_acts_as_formal_for_candidate_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_cand_bk_{side}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_v1")
        _commit(fmi, vec_conn, "b_v2")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_bytes(b'{"emails": [{"id": "a\xff"}]}')
        cli._committed_snapshot_backup_path(out_file).write_text(_snapshot("b_v1", ["kept-1"]), encoding="utf-8")
        cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_v2.1.tmp"
        cand.write_text(_snapshot("b_v2", ["new-2"]), encoding="utf-8")

        if side == "cli":
            assert cli._recover_committed_candidate_snapshots(out_file, vec_conn) is True
        else:
            mdi = _load_module("test_mdi_l479_cand_bk", SCRIPTS_DIR / "market_digest_inputs.py")
            assert mdi._recover_committed_candidate_for_date(_host_config(mdi, cli, tmp_path), "2026-12-04", "AM") is True
        doc = json.loads(out_file.read_text(encoding="utf-8"))
        assert sorted(e["id"] for e in doc["emails"]) == ["kept-1", "new-2"]
        assert doc["mail_commit"]["batch_id"] == "b_v2"
    finally:
        vec_conn.close()




def test_utf8_corrupt_formal_with_backup_commits_new_mail_on_top_of_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_commit")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_v1")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        corrupt = b'{"emails": [{"id": "a\xff"}]}'
        out_file.write_bytes(corrupt)
        backup = cli._committed_snapshot_backup_path(out_file)
        backup.write_text(_snapshot("b_v1", ["kept-1"]), encoding="utf-8")

        # Backing up an undecodable snapshot is a no-op, never a crash or a bad backup.
        cli._preserve_committed_snapshot_backup(out_file, vec_conn)
        assert out_file.read_bytes() == corrupt
        assert json.loads(backup.read_text(encoding="utf-8"))["emails"][0]["id"] == "kept-1"

        prior_emails, prior_chunks, _reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        body_text = "L479 new research body"
        dkey, norm_rfc, body_sha = fmi.compute_mail_dedupe_key("l479-new@gs.com", body_text)
        mail_obj = {
            "id": "feishu:user:fm-new",
            "from": "analyst@gs.com",
            "subject": "New Note",
            "date": "2026-12-04",
            "body": body_text,
            "rfc_message_id": norm_rfc,
            "dedupe_key": dkey,
            "body_sha256": body_sha,
            "source": "sales-notes",
            "is_priority": False,
            "research_eligible": True,
            "internal_date_ms": 1764800000000,
            "_mime_payload": {},
            "_feishu_attachments": [],
        }
        prod_res = {
            "emails": [dict(mail_obj)],
            "staged_items": [
                {
                    "mailbox_key": "user",
                    "feishu_message_id": "fm-new",
                    "source_type": "sales-notes",
                    "mail": dict(mail_obj),
                    "staged_payload_path": None,
                    "summary": cli._build_email_summary_entry(mail_obj),
                    "internal_date_ms": mail_obj["internal_date_ms"],
                }
            ],
            "prior_emails": prior_emails,
            "prior_chunks": prior_chunks,
            "coverage": _good_cov(),
        }
        proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        proxy.ingest_backend = "feishu_mail"
        proxy.mode = "dual_feishu"
        proxy.run_mode = "production"
        proxy.check_epoch.return_value = None
        monkeypatch.setattr(cli, "embed_texts", create_autospec(cli.embed_texts, return_value=[[0.1, 0.2]]))
        monkeypatch.setattr(
            cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)
        )
        cli._commit_feishu_production_batch(
            prod_res,
            proxy=proxy,
            config={"email_sources": {"domains": ["gs.com"], "priority_senders": []}, "embedding": {"model": "stub"}},
            date_str="2026-12-04",
            period="AM",
            out_file=out_file,
            vec_conn=vec_conn,
        )
        doc = json.loads(out_file.read_text(encoding="utf-8"))
        assert sorted(e["id"] for e in doc["emails"]) == ["feishu:user:fm-new", "kept-1"]
    finally:
        vec_conn.close()


def test_feishu_production_entry_refuses_undecodable_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """L708: the Feishu production digest keeps an undecodable formal snapshot and fails the shift."""
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l487_feishu_corrupt")
    monkeypatch.setattr(cli, "JSON_MODE", True)
    fmi = cli.feishu_ingest_helpers()
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.production_source = "feishu_mail"
    proxy.shadow_source = None
    proxy.ingest_backend = "feishu_mail"
    proxy.execution_id = "exec-l487-corrupt"
    monkeypatch.setattr(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy))
    desc = {
        "uds_socket_path": "/tmp/fake-l487.sock",
        "ingest_backend": "feishu_mail",
        "mode": "dual_feishu",
        "run_mode": "production",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "has_user_mailbox": True,
        "has_public_mailbox": True,
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(desc) + "\n"))
    date_str = datetime.now(cli.timezone(cli.timedelta(hours=8))).strftime("%Y-%m-%d")
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{date_str}_AM.json"
    out_file.write_text('{"emails": [ truncated', encoding="utf-8")

    with pytest.raises(SystemExit) as ei:
        cli.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=True), {"email_sources": {"domains": ["gs.com"]}})
    assert ei.value.code == 1
    assert json.loads(capsys.readouterr().out)["code"] == "formal_snapshot_undecodable"
    assert proxy.list_messages.call_count == 0
    assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'


# ---------------------------------------------------------------------------
# 3. #16: already-paired older-than-floor message with a differing second copy
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Round 3: one reason-code list, shared backup check, Gmail entry restore, other-slot isolation
# ---------------------------------------------------------------------------


def _str_constants(node: ast.AST) -> set[str]:
    """String literals a code expression can evaluate to (``"x"``, ``a or "x"``, ``str(...)``)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.BoolOp):
        return set().union(*(_str_constants(v) for v in node.values))
    if isinstance(node, ast.IfExp):
        return _str_constants(node.body) | _str_constants(node.orelse)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and node.args:
        return _str_constants(node.args[0])
    return set()


def _backend_reason_codes() -> set[str]:
    codes: set[str] = set()
    mail = ast.parse((REPO_ROOT / "plugins/dalton_data/backend/integrations/market_digest_mail.py").read_text(encoding="utf-8"))
    for node in ast.walk(mail):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "MailExchangeError" and node.args:
            codes |= _str_constants(node.args[0])
    router = ast.parse((REPO_ROOT / "plugins/dalton_data/backend/app/market_digest_mail_router.py").read_text(encoding="utf-8"))
    for node in ast.walk(router):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if isinstance(k, ast.Constant) and k.value == "code":
                    codes |= _str_constants(v)
    execution = ast.parse((REPO_ROOT / "plugins/dalton_data/backend/database/market_digest.py").read_text(encoding="utf-8"))
    for node in ast.walk(execution):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_MESSAGES" for t in node.targets):
            assert isinstance(node.value, ast.Dict)
            codes |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
    oauth = ast.parse((REPO_ROOT / "src/dalton/services/user_integrations_oauth.py").read_text(encoding="utf-8"))
    classes = {n.name: n for n in oauth.body if isinstance(n, ast.ClassDef)}

    def _is_personal(cls: ast.ClassDef) -> bool:
        if cls.name == "PersonalIntegrationError":
            return True
        return any(isinstance(b, ast.Name) and b.id in classes and _is_personal(classes[b.id]) for b in cls.bases)

    for cls in classes.values():
        if _is_personal(cls):
            for st in cls.body:
                if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "code" for t in st.targets):
                    codes |= _str_constants(st.value)
    # ``code=`` passed at the raise site, as a literal or through a local name (``code=err_code``).
    assigned: dict[str, list[ast.expr]] = {}
    for node in ast.walk(oauth):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    assigned.setdefault(t.id, []).append(node.value)
    for node in ast.walk(oauth):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "code":
                    codes |= _str_constants(kw.value)
                    if isinstance(kw.value, ast.Name):
                        for value in assigned.get(kw.value.id, []):
                            codes |= _str_constants(value)
    return codes


def test_reason_code_list_is_shared_and_covers_backend_codes() -> None:
    codes_mod = _load_module("test_codes_l479", RUNTIME_SCRIPTS_DIR / "feishu_mail_proxy_codes.py")
    proxy_mod = _load_module("test_uds_proxy_l479_codes", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    import research_image_ingest

    allowed = codes_mod.FEISHU_MAIL_PROXY_REASON_CODES
    for check in (proxy_mod._is_proxy_reason_code, research_image_ingest.is_proxy_reason_code):
        assert Path(check.__code__.co_filename).resolve() == Path(codes_mod.is_proxy_reason_code.__code__.co_filename).resolve()
    backend = _backend_reason_codes()
    assert {"execution_not_running", "invalid_bridge_token", "unexpected_write_scopes", "refresh_ambiguous_expired"} <= backend
    missing = sorted(backend - allowed)
    assert not missing, f"add these backend reason codes to feishu_mail_proxy_codes.py: {missing}"


def test_reason_codes_cover_oauth_upstream_error_codes() -> None:
    """The backend passes ``code=upstream_err.error_code``; every ``error_code=`` in the OAuth client must survive."""
    codes_mod = _load_module("test_codes_l479_oauth", RUNTIME_SCRIPTS_DIR / "feishu_mail_proxy_codes.py")
    tree = ast.parse((REPO_ROOT / "src/dalton/integrations/oauth_clients.py").read_text(encoding="utf-8"))
    literals: set[str] = set()
    prefixes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg != "error_code":
                    continue
                for sub in ast.walk(kw.value):
                    if isinstance(sub, ast.JoinedStr) and sub.values and isinstance(sub.values[0], ast.Constant):
                        prefixes.add(sub.values[0].value)
                literals |= _str_constants(kw.value)
    assert {"malformed_response", "missing_access_token"} <= literals and {"feishu_", "http_"} <= prefixes
    rejected = sorted(c for c in literals | {p + "503" for p in prefixes} if not codes_mod.is_proxy_reason_code(c))
    assert not rejected, f"add these OAuth error codes to feishu_mail_proxy_codes.py: {rejected}"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("feishu_20024", "feishu_20024"),
        ("http_503", "http_503"),
        ("unexpected_write_scopes", "unexpected_write_scopes"),
        ("feishu_x", "backend_error"),
        ("http_5030", "backend_error"),
    ],
)
def test_proxy_keeps_feishu_error_number_and_refresh_codes(code: str, expected: str) -> None:
    proxy_mod = _load_module(f"test_uds_proxy_l479_fs_{code}", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    assert proxy_mod._backend_failure(401, {"detail": {"code": code, "message": "m"}}, "token_unavailable") == {
        "ok": False,
        "status": 401,
        "code": expected,
    }


def test_proxy_forwards_execution_check_code() -> None:
    proxy_mod = _load_module("test_uds_proxy_l479_exec", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    http_json = create_autospec(
        proxy_mod._default_http_json, return_value=(403, {"ok": False, "code": "execution_not_running", "message": "m"})
    )
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(
        _user_bundle(), backend_base_url="http://backend.local", admin_token="adm-tok", http_json_fn=http_json
    )
    resp = proxy.handle_request({"session_secret": proxy._session_secret, "action": "check_epoch"})
    assert resp == {"ok": False, "status": 403, "code": "execution_not_running"}


@pytest.mark.parametrize("side", ["cli", "host"])
@pytest.mark.parametrize("backup", ["{}", _snapshot("b_v1", ["kept-1"], date_str="2026-12-03")])
def test_backup_without_matching_date_period_and_emails_is_not_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str, backup: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_badbk_{side}_{len(backup)}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_v1")
        _commit(fmi, vec_conn, "b_v2")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_text('{"emails": [ truncated', encoding="utf-8")
        cli._committed_snapshot_backup_path(out_file).write_text(backup, encoding="utf-8")
        cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_v2.1.tmp"
        cand.write_text(_snapshot("b_v2", ["new-2"]), encoding="utf-8")
        if side == "cli":
            with pytest.raises(cli.CorruptFormalSnapshotError):
                cli._load_committed_prior_snapshot(out_file, vec_conn, expected_date="2026-12-04", expected_period="AM")
        else:
            mdi = _load_module(f"test_mdi_l479_badbk_{len(backup)}", SCRIPTS_DIR / "market_digest_inputs.py")
            assert mdi._recover_committed_candidate_for_date(_host_config(mdi, cli, tmp_path), "2026-12-04", "AM") is False
        assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'
        assert cand.exists()
    finally:
        vec_conn.close()




def _fail_backup_write(cli: Any, monkeypatch: pytest.MonkeyPatch, backup_path: Path) -> None:
    """Make writing ``backup_path`` raise ``PermissionError``; other writes go through."""
    helpers = cli.image_helpers()
    real_atomic = helpers.atomic_json

    def _atomic(path: Any, data: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path) == backup_path:
            raise PermissionError("read-only")
        return real_atomic(path, data, *args, **kwargs)

    monkeypatch.setattr(helpers, "atomic_json", create_autospec(real_atomic, side_effect=_atomic))


@pytest.mark.parametrize("fail_at", ["restore", "backup"])
def test_other_slot_restore_failure_or_uncommitted_candidate_does_not_stop_current_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fail_at: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_other_slot_{fail_at}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_old", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_old2", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_cur")
        # Previous slot: undecodable, valid backup, committed candidate; restoring it fails.
        old = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_PM.json"
        old.write_text('{"emails": [ truncated', encoding="utf-8")
        cli._committed_snapshot_backup_path(old).write_text(
            _snapshot("b_old", ["old-1"], date_str="2026-12-03", period="PM"), encoding="utf-8"
        )
        old_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_PM.json.candidate.b_old2.1.tmp"
        old_cand.write_text(_snapshot("b_old2", ["old-2"], date_str="2026-12-03", period="PM"), encoding="utf-8")
        # Earlier slot: undecodable, valid backup, only an uncommitted candidate -> left alone.
        older = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_AM.json"
        older.write_text('{"emails": [ truncated', encoding="utf-8")
        _commit(fmi, vec_conn, "b_older", date_str="2026-12-03")
        cli._committed_snapshot_backup_path(older).write_text(
            _snapshot("b_older", ["older-1"], date_str="2026-12-03"), encoding="utf-8"
        )
        (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_AM.json.candidate.b_never.1.tmp").write_text(
            _snapshot("b_never", ["x"], date_str="2026-12-03"), encoding="utf-8"
        )
        cur = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cur.write_text(_snapshot("b_cur", ["cur-1"]), encoding="utf-8")

        if fail_at == "restore":
            real_restore = cli._restore_undecodable_formal_from_backup

            def _fail_restore(out_file: Path, conn: Any) -> Any:
                if out_file == old:
                    raise PermissionError("read-only")
                return real_restore(out_file, conn)

            monkeypatch.setattr(
                cli, "_restore_undecodable_formal_from_backup", create_autospec(real_restore, side_effect=_fail_restore)
            )
        else:
            _fail_backup_write(cli, monkeypatch, cli._committed_snapshot_backup_path(old))
        emails, _chunks, reason = cli._load_committed_prior_snapshot(
            cur, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["cur-1"] and reason is None
        assert old_cand.exists()
        old_text = old.read_text(encoding="utf-8")
        if fail_at == "restore":
            assert old_text == '{"emails": [ truncated'
        else:
            # Restored and promoted; only the backup written after the promotion failed.
            assert sorted(e["id"] for e in json.loads(old_text)["emails"]) == ["old-1", "old-2"]
        assert older.read_text(encoding="utf-8") == '{"emails": [ truncated'
        assert f"WARNING: could not restore, promote or back up {old.name}" in capsys.readouterr().err
    finally:
        vec_conn.close()


# ---------------------------------------------------------------------------
# Round 4: CLI backup fallback uses the shared check; host writes back only for a committed candidate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "backup",
    [
        "{}",
        _snapshot("b_v1", ["kept-1"], period="PM"),
        _snapshot("b_v1", ["kept-1"], date_str="2026-12-03"),
        json.dumps({"date": "2026-12-04", "period": "AM", "emails": [{"id": "x"}], "mail_commit": "b_v1"}),
        json.dumps({"date": "2026-12-04", "period": "AM", "emails": [{"id": "x"}], "mail_commit": None}),
    ],
)
def test_cli_backup_fallback_skips_unusable_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup: str) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_fallback_{tmp_path.name}")
    vec_conn = cli.init_feishu_db()
    try:
        _commit(cli.feishu_ingest_helpers(), vec_conn, "b_v1")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cli._committed_snapshot_backup_path(out_file).write_text(backup, encoding="utf-8")
        emails, chunks, _reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert emails == [] and chunks == 0
        # The matching committed backup is still used.
        cli._committed_snapshot_backup_path(out_file).write_text(_snapshot("b_v1", ["kept-1"]), encoding="utf-8")
        emails, _chunks, reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["kept-1"] and reason is None
    finally:
        vec_conn.close()


def test_host_does_not_restore_next_day_backup_without_committed_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_host_nocand")
    vec_conn = cli.init_feishu_db()
    try:
        _commit(cli.feishu_ingest_helpers(), vec_conn, "b_v1")
    finally:
        vec_conn.close()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
    out_file.write_text('{"emails": [ truncated', encoding="utf-8")
    cli._committed_snapshot_backup_path(out_file).write_text(_snapshot("b_v1", ["old-1"]), encoding="utf-8")
    (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_never.1.tmp").write_text(
        _snapshot("b_never", ["x"]), encoding="utf-8"
    )
    mdi = _load_module("test_mdi_l479_host_nocand", SCRIPTS_DIR / "market_digest_inputs.py")
    attempt = {
        "period": "AM",
        "started_hkt_date": "2026-12-03",
        "started_unix": datetime.now(UTC).timestamp() - 1,
        "may_cross_midnight": True,
        "mail_production_source": "feishu_mail",
    }
    doc, _raw, kind, _err = mdi._select_digest(_host_config(mdi, cli, tmp_path), attempt, None)
    assert doc is None and kind == "error"
    assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'


def test_unusable_formal_never_replaces_valid_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_empty_formal")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_old", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_new", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_cur")
        old = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_PM.json"
        old.write_text("{}", encoding="utf-8")
        backup = _snapshot("b_old", ["old-1"], date_str="2026-12-03", period="PM")
        cli._committed_snapshot_backup_path(old).write_text(backup, encoding="utf-8")
        (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_PM.json.candidate.b_new.1.tmp").write_text(
            _snapshot("b_new", ["new-1"], date_str="2026-12-03", period="PM"), encoding="utf-8"
        )
        cur = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cur.write_text(_snapshot("b_cur", ["cur-1"]), encoding="utf-8")
        cli._preserve_committed_snapshot_backup(old, vec_conn)
        assert cli._committed_snapshot_backup_path(old).read_text(encoding="utf-8") == backup
        cli._load_committed_prior_snapshot(cur, vec_conn, expected_date="2026-12-04", expected_period="AM")
        # Without the deleted legacy Gmail branch, an empty formal doc `{}` no longer blocks
        # promotion of committed Feishu candidate `b_new` (which becomes the new backup).
        promoted_backup = json.loads(cli._committed_snapshot_backup_path(old).read_text(encoding="utf-8"))
        assert promoted_backup["mail_commit"]["batch_id"] == "b_new"
    finally:
        vec_conn.close()


def test_backup_write_failure_after_promotion_warns_and_skips_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_backup_warn")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_old", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_new", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_cur")
        old = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_PM.json"
        old.write_text(_snapshot("b_old", ["old-1"], date_str="2026-12-03", period="PM"), encoding="utf-8")
        (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_PM.json.candidate.b_new.1.tmp").write_text(
            _snapshot("b_new", ["new-1"], date_str="2026-12-03", period="PM"), encoding="utf-8"
        )
        cur = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cur.write_text(_snapshot("b_cur", ["cur-1"]), encoding="utf-8")
        _fail_backup_write(cli, monkeypatch, cli._committed_snapshot_backup_path(old))
        emails, _chunks, reason = cli._load_committed_prior_snapshot(
            cur, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["cur-1"] and reason is None
        assert f"WARNING: could not restore, promote or back up {old.name}" in capsys.readouterr().err
    finally:
        vec_conn.close()


def test_promote_committed_candidate_merges_legacy_formal_without_mail_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both CLI promotion and host recovery must merge a legacy formal snapshot (no mail_commit)
    # with a committed Feishu candidate so unique email IDs from both sides survive.
    mdi = _load_module("test_mdi_round2_merge", SCRIPTS_DIR / "market_digest_inputs.py")
    legacy_doc = {
        "date": "2026-12-04",
        "period": "AM",
        "emails": [
            {"id": "legacy-only", "subject": "Legacy only"},
            {"id": "shared-1", "subject": "Shared legacy"},
        ],
    }

    for mode in ("cli", "host"):
        sub = tmp_path / mode
        sub.mkdir()
        cli = _setup_cli(sub, monkeypatch, f"test_cli_round2_merge_{mode}")
        fmi = cli.feishu_ingest_helpers()
        vec_conn = cli.init_feishu_db()
        try:
            _commit(fmi, vec_conn, "b_cand", date_str="2026-12-04", period="AM")
            out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
            out_file.write_text(json.dumps(legacy_doc), encoding="utf-8")
            cand_file = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_cand.1.tmp"
            cand_file.write_text(
                _snapshot("b_cand", ["cand-only", "shared-1"], date_str="2026-12-04", period="AM"),
                encoding="utf-8",
            )
            if mode == "cli":
                promoted = cli._promote_committed_candidates_for_file(
                    out_file,
                    [cand_file],
                    vec_conn,
                    expected_date="2026-12-04",
                    expected_period="AM",
                )
            else:
                promoted = mdi._recover_committed_candidate_for_date(
                    _host_config(mdi, cli, sub), "2026-12-04", "AM"
                )
            assert promoted is True
            merged = json.loads(out_file.read_text(encoding="utf-8"))
            ids = [e["id"] for e in merged["emails"]]
            assert set(ids) == {"legacy-only", "cand-only", "shared-1"}
            assert len(ids) == 3
            assert merged["mail_commit"]["batch_id"] == "b_cand"
            assert not cand_file.exists()
        finally:
            vec_conn.close()


def test_promote_committed_candidate_skips_mismatched_period_legacy_formal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_round3_mismatch")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_cand", date_str="2026-12-04", period="AM")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        # Body says PM while filename/expected_period is AM -> must NOT be merged.
        wrong_period_doc = {
            "date": "2026-12-04",
            "period": "PM",
            "emails": [{"id": "wrong-period-id", "subject": "Wrong slot"}],
        }
        out_file.write_text(json.dumps(wrong_period_doc), encoding="utf-8")
        cand_file = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_cand.1.tmp"
        cand_file.write_text(
            _snapshot("b_cand", ["cand-only"], date_str="2026-12-04", period="AM"),
            encoding="utf-8",
        )
        promoted = cli._promote_committed_candidates_for_file(
            out_file,
            [cand_file],
            vec_conn,
            expected_date="2026-12-04",
            expected_period="AM",
        )
        assert promoted is True
        result = json.loads(out_file.read_text(encoding="utf-8"))
        assert [e["id"] for e in result["emails"]] == ["cand-only"]
        assert result["mail_commit"]["batch_id"] == "b_cand"
        assert not cand_file.exists()
    finally:
        vec_conn.close()


# ---------------------------------------------------------------------------
# Lane 487: back on Gmail, mail a Feishu run already ingested is only labelled
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# Lane 513: shadow compare completes while execution is still running (before 403)
# ---------------------------------------------------------------------------


def _lane513_identity(owner_id: str, exec_id: str) -> dict[str, str]:
    import uuid

    return {
        "user_id": owner_id,
        "workspace_id": str(uuid.uuid4()),
        "thread_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "turn_origin_automation_id": str(uuid.uuid4()),
        "automation_execution_id": exec_id,
        "trigger_source": "automation",
    }


def _lane513_signed_bundle(
    md_mail: Any,
    *,
    identity: dict[str, str],
    backend: str,
    period: str,
    now_ts: int,
) -> dict[str, Any]:
    _ = backend
    handle = md_mail.sign_mail_exchange_handle(
        {
            "mode": "dual_feishu",
            "run_mode": "production",
            "ingest_backend": "feishu_mail",
            "user_id": identity["user_id"],
            "workspace_id": identity["workspace_id"],
            "thread_id": identity["thread_id"],
            "run_id": identity["run_id"],
            "automation_id": identity["turn_origin_automation_id"],
            "execution_id": identity["automation_execution_id"],
            "period": period,
            "bound_provider_account_id": "ou_owner_513",
            "bound_auth_epoch": 1,
            "iat": now_ts,
            "exp": now_ts + 3600,
        }
    )
    return {
        "mode": "dual_feishu",
        "run_mode": "production",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "ingest_backend": "feishu_mail",
        "mail_exchange_handle": handle,
        "user_mailbox": {
            "access_token": "user-tok-513",
            "expires_at": now_ts + 3600,
            "mailbox_id": "me",
            "auth_epoch": 1,
            "token_generation": 1,
            "provider_account_id": "ou_owner_513",
        },
        "public_mailbox": {
            "tenant_access_token": "tenant-tok-513",
            "expires_at": now_ts + 3600,
            "mailbox_id": "pub@everflow.test",
        },
    }


def _lane513_execution_row(
    identity: dict[str, str],
    *,
    period: str = "AM",
    status: str = "running",
) -> dict[str, Any]:
    return {
        "automation_execution_id": identity["automation_execution_id"],
        "automation_id": identity["turn_origin_automation_id"],
        "status": status,
        "conversation_thread_id": identity["thread_id"],
        "conversation_response_id": identity["run_id"],
        "user_id": identity["user_id"],
        "workspace_id": identity["workspace_id"],
        "name": f"Market Digest {period}",
        "metadata": {
            "report_profile": {
                "profile": f"market-digest-{period.lower()}",
                "report_targets": ["feishu:chat:oc_lane513"],
            }
        },
        "delivery_config": None,
    }


def _lane513_fake_db_connection() -> Any:
    from contextlib import asynccontextmanager

    class _FakeCursor:
        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    class _FakeTx:
        async def __aenter__(self) -> _FakeTx:
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    class _FakeConn:
        def transaction(self) -> _FakeTx:
            return _FakeTx()

        def cursor(self, *, row_factory: Any) -> _FakeCursor:
            _ = row_factory
            return _FakeCursor()

    @asynccontextmanager
    async def _get_db_connection(conn: Any = None):
        _ = conn
        yield _FakeConn()

    return _get_db_connection








# ---------------------------------------------------------------------------
# Lane 532: host shadow timeout ceiling + shadow-only post-completion grace
# ---------------------------------------------------------------------------










@pytest.mark.asyncio
@pytest.mark.parametrize(
    "formal_backend",
    ["feishu_mail"],
)
async def test_formal_mail_token_exchange_still_requires_running_even_within_grace(
    monkeypatch: pytest.MonkeyPatch,
    formal_backend: str,
) -> None:
    """Feishu dual-mailbox production handles strictly require running executions."""
    import time
    import uuid
    from unittest.mock import patch

    from plugins.dalton_data.backend.database import market_digest as md_db
    from plugins.dalton_data.backend.integrations import market_digest_mail as md_mail

    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "adm-532-secret")
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "pub@everflow.test")
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)

    now_ts = int(time.time())
    ident = _lane513_identity(owner_id, exec_id)
    bundle = _lane513_signed_bundle(
        md_mail, identity=ident, backend=formal_backend, period="PM", now_ts=now_ts
    )
    exec_row = _lane513_execution_row(ident, period="PM", status="completed")
    exec_row["completed_age_seconds"] = 10.0

    async def _load_exec_row(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any] | None:
        _ = (cur, for_update)
        return dict(exec_row) if execution_id == exec_id else None

    with (
        patch.object(
            md_db,
            "get_db_connection",
            create_autospec(md_db.get_db_connection, side_effect=_lane513_fake_db_connection()),
        ),
        patch.object(
            md_db,
            "lock_report_execution",
            create_autospec(md_db.lock_report_execution, side_effect=_load_exec_row),
        ),
    ):
        with pytest.raises(md_mail.MailExchangeError) as exc_info:
            await md_mail.exchange_market_digest_mail_token(
                mail_exchange_handle=bundle["mail_exchange_handle"],
                check_only=True,
                seen_auth_epoch=1,
                now_ts=float(now_ts),
            )
    assert exc_info.value.code == "execution_not_running"
    assert exc_info.value.status_code == 403


def test_uds_proxy_get_message_uses_batch_get_full_and_errors_when_missing() -> None:
    proxy_mod = _load_module("test_uds_proxy_batch_get", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    fmi = _load_module("test_fmi_batch_get", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")

    body_b64 = _b64url_text("Body")
    seen: list[tuple[str, str, Any]] = []

    def _fake_http_json(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: dict[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        _ = (headers, timeout)
        seen.append((method, url, dict(body) if isinstance(body, dict) else body))
        if isinstance(body, dict) and body.get("message_ids") == ["fm-1"]:
            return 200, {
                "code": 0,
                "data": {
                    "messages": [
                        {"message_id": "fm-other", "internal_date": "1732751000000"},
                        {
                            "message_id": "fm-1",
                            "internal_date": "1732752000000",
                            "head_from": {"mail_address": "analyst@gs.com", "name": "Analyst A"},
                            "subject": "Batch",
                            "smtp_message_id": "<bg-1@gs.com>",
                            "body_plain_text": body_b64,
                            "attachments": [],
                        },
                    ]
                },
            }
        return 200, {"code": 0, "data": {"messages": [{"message_id": "fm-other"}]}}

    http_json = create_autospec(proxy_mod._default_http_json, side_effect=_fake_http_json)
    bundle = {
        **_user_bundle(),
        "mode": "dual_feishu",
        "public_mailbox": {
            "tenant_access_token": "tenant-at-SECRET",
            "expires_at": 1_700_007_200.0,
            "mailbox_id": "pub@example.com",
        },
    }
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(bundle, http_json_fn=http_json)

    # Personal mailbox -> POST /user_mailboxes/me/messages/batch_get
    ok_resp = proxy.handle_request(
        {
            "session_secret": proxy._session_secret,
            "action": "get_message",
            "mailbox": "user",
            "params": {"message_id": "fm-1"},
        }
    )
    assert ok_resp["ok"] is True
    assert ok_resp["data"]["message"]["message_id"] == "fm-1"
    assert ok_resp["data"]["message"]["body_plain_text"] == body_b64
    assert seen[-1] == (
        "POST",
        f"{proxy_mod.FEISHU_MAIL_V1_BASE}/user_mailboxes/me/messages/batch_get",
        {"format": "full", "message_ids": ["fm-1"]},
    )

    # Public mailbox -> POST /user_mailboxes/pub%40example.com/messages/batch_get
    pub_resp = proxy.handle_request(
        {
            "session_secret": proxy._session_secret,
            "action": "get_message",
            "mailbox": "public",
            "params": {"message_id": "fm-1"},
        }
    )
    assert pub_resp["ok"] is True
    assert pub_resp["data"]["message"]["body_plain_text"] == body_b64
    assert seen[-1] == (
        "POST",
        f"{proxy_mod.FEISHU_MAIL_V1_BASE}/user_mailboxes/pub%40example.com/messages/batch_get",
        {"format": "full", "message_ids": ["fm-1"]},
    )

    # Missing message_id in batch_get response -> 404 feishu_upstream_error -> client RetryableMessageError(http_404)
    miss_resp = proxy.handle_request(
        {
            "session_secret": proxy._session_secret,
            "action": "get_message",
            "mailbox": "user",
            "params": {"message_id": "fm-missing"},
        }
    )
    assert miss_resp == {
        "ok": False,
        "status": 404,
        "feishu_code": None,
        "code": "feishu_upstream_error",
    }

    client = fmi.FeishuMailProxyClient({"has_user_mailbox": True, "uds_socket_path": "/nonexistent"})
    client.call = create_autospec(client.call, return_value=miss_resp)
    with pytest.raises(fmi.RetryableMessageError) as ei:
        client.get_message("user", "fm-missing")
    assert ei.value.reason_code == "http_404"



