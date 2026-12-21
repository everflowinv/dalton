"""Unit tests for Personal Mail Batch 2 Step 2 (market-digest / funda-ai / image ingest Feishu mail)
plus regression tests for Step 1 r4 Codex prerequisite fixes (disconnect drain timeout & bridge fence).

All external services use ``create_autospec`` test doubles. Zero tokens or mail bodies are logged.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch
import uuid

from fastapi import FastAPI
import httpx
from PIL import Image
import pytest

from plugins.dalton_data.backend.app import market_digest_mail_router as md_mail_router
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import (
    IntegrationRow,
    IntegrationStatus,
)
from plugins.dalton_data.backend.integrations import market_digest_mail as md_mail
from src.dalton.integrations.constants import FEISHU_MAIL_READONLY_SCOPES
from src.dalton.integrations.feishu_mail import (
    FeishuPublicMailboxClientProtocol,
    TenantAccessToken,
)
from src.dalton.services.user_integrations_oauth import FreshAccessToken
from plugins.dalton_data.backend.tools import market_digest_tools as md_tools

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton"

from scripts.dalton.research_runtime.host_connectors import (
    market_digest_internal as _mdi_routes_mod,
)


def _make_market_digest_routes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    state_root: Path | None = None,
    prepare_config: Path | None = None,
    backend_internal_url: str | None = None,
    admin_token: str | None = None,
) -> _mdi_routes_mod.MarketDigestInternalRoutes:
    if state_root is None:
        monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    else:
        monkeypatch.setenv("DALTON_MARKET_DIGEST_STATE_ROOT", str(state_root))
    if prepare_config is None:
        monkeypatch.delenv("DALTON_MARKET_DIGEST_PREPARE_CONFIG", raising=False)
    else:
        monkeypatch.setenv("DALTON_MARKET_DIGEST_PREPARE_CONFIG", str(prepare_config))
    if backend_internal_url is None:
        monkeypatch.delenv("DALTON_BACKEND_INTERNAL_URL", raising=False)
    else:
        monkeypatch.setenv("DALTON_BACKEND_INTERNAL_URL", backend_internal_url)
    if admin_token is None:
        monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    else:
        monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", admin_token)
    return _mdi_routes_mod.MarketDigestInternalRoutes()

RUNTIME_SCRIPTS_DIR = SCRIPTS_DIR / "research_runtime" / "scripts"
MD_CLI_PATH = (
    SCRIPTS_DIR / "research_runtime" / "skills" / "market-digest" / "scripts" / "market_digest_cli.py"
)


def _load_module(name: str, path: Path) -> Any:
    if path.parent == RUNTIME_SCRIPTS_DIR and str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_feishu_detail(
    *,
    message_id: str = "fm-1",
    internal_date_ms: int = 1764144000000,
    sender: str,
    subject: str,
    body_text: str,
    smtp_message_id: str | None = "<msg-1@gs.com>",
    reply_to: list[dict[str, str]] | None = None,
    html_body: str | None = None,
    inline_png_cid: str | None = None,
    inline_png_bytes: bytes | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    disp_name, addr = parseaddr(sender)
    head_from: dict[str, str] = {"mail_address": addr or sender}
    if disp_name:
        head_from["name"] = disp_name
    elif addr:
        head_from["name"] = "FUNDA AI" if addr.lower() == "fundaai@substack.com" else "Analyst A"

    atts: list[dict[str, Any]] = list(attachments or [])
    if inline_png_cid and inline_png_bytes is not None:
        atts.append(
            {
                "id": f"att-{inline_png_cid}",
                "filename": "chart.png",
                "cid": inline_png_cid,
                "is_inline": True,
                "body": _make_b64url(inline_png_bytes).rstrip("="),
            }
        )

    detail: dict[str, Any] = {
        "message_id": message_id,
        "internal_date": str(internal_date_ms),
        "head_from": head_from,
        "to": [{"mail_address": "research@example.com", "name": "Research Desk"}],
        "subject": subject,
        "attachments": atts,
    }
    if smtp_message_id is not None:
        detail["smtp_message_id"] = smtp_message_id
    if reply_to:
        detail["reply_to"] = reply_to
    if body_text:
        detail["body_plain_text"] = _make_b64url(body_text.encode("utf-8")).rstrip("=")
    if html_body:
        detail["body_html"] = _make_b64url(html_body.encode("utf-8")).rstrip("=")
    return detail


def _make_png_bytes(width: int = 200, height: int = 160) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _make_b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _sample_owner_identity(owner_id: str, exec_id: str) -> dict[str, str]:
    return {
        "user_id": owner_id,
        "workspace_id": str(uuid.uuid4()),
        "thread_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "turn_origin_automation_id": str(uuid.uuid4()),
        "automation_execution_id": exec_id,
    }


def _sample_feishu_conn_row(
    owner_id: str,
    *,
    account_id: str = "ou_owner_feishu_1",
    auth_epoch: int = 7,
    token_generation: int = 3,
    status: IntegrationStatus = IntegrationStatus.CONNECTED,
) -> IntegrationRow:
    now = datetime.now(UTC)
    return IntegrationRow(
        user_id=owner_id,
        provider="feishu",
        service="mail",
        oauth_client_id="cli_feishu_app",
        provider_account_id=account_id,
        provider_union_id=None,
        provider_email="owner@everflowinv.com",
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        auth_epoch=auth_epoch,
        authorized_at=now - timedelta(days=1),
        token_generation=token_generation,
        status=status,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=2),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={},
        has_access_token=True,
        has_refresh_token=True,
        created_at=now - timedelta(days=1),
        updated_at=now,
        access_token="u-at-init",
        refresh_token="u-rt-init",
    )


# ---------------------------------------------------------------------------
# 1. Settings & Backend Mail-Bundle Modes + Mail-Token Independent Refresh
# ---------------------------------------------------------------------------






@pytest.mark.asyncio
async def test_mail_token_endpoint_independent_refresh_epoch_check_and_public_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    admin_tok = "bridge-admin-tok-999"
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", admin_tok)
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "funda@everflowinv.com")

    app = FastAPI()
    app.include_router(md_mail_router.router)
    app.dependency_overrides = {}

    now = datetime.now(UTC)
    ident = _sample_owner_identity(owner_id, exec_id)
    conn_row = _sample_feishu_conn_row(owner_id, account_id="ou_owner_1", auth_epoch=5, token_generation=3)

    dual_handle = md_mail.sign_mail_exchange_handle(
        {
            "mode": "dual_feishu",
            "run_mode": "production",
            "ingest_backend": "feishu_mail",
            "user_id": owner_id,
            "workspace_id": ident["workspace_id"],
            "thread_id": ident["thread_id"],
            "run_id": ident["run_id"],
            "automation_id": ident["turn_origin_automation_id"],
            "execution_id": exec_id,
            "period": "AM",
            "bound_provider_account_id": "ou_owner_1",
            "bound_auth_epoch": 5,
            "iat": int(now.timestamp()),
            "exp": int(now.timestamp()) + 7500,
        },
        admin_token=admin_tok,
    )

    pub_client = create_autospec(FeishuPublicMailboxClientProtocol, instance=True)
    pub_client.mailbox_id = "funda@everflowinv.com"
    pub_client.get_tenant_access_token.return_value = TenantAccessToken(
        access_token="tenant-at-refreshed",
        expires_at=now + timedelta(seconds=7200),
        expire_seconds=7200,
        app_id="cli_app",
    )
    refreshed_user = FreshAccessToken(
        access_token="user-at-refreshed",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_owner_1",
        auth_epoch=5,
        token_generation=4,
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        expires_at=now + timedelta(seconds=7200),
    )

    transport = httpx.ASGITransport(app=app)
    with (
        patch("src.dalton.capabilities.has_capability", autospec=True, return_value=True),
        patch.object(
            md_mail,
            "authorize_market_digest_execution",
            create_autospec(md_mail.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(
            integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
        patch.object(
            integrations_db,
            "get_connection",
            create_autospec(integrations_db.get_connection, return_value=conn_row),
        ) as mock_get_conn,
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=refreshed_user),
        ) as mock_fresh,
        patch.object(
            md_mail_router,
            "get_router_public_mailbox_client",
            create_autospec(md_mail_router.get_router_public_mailbox_client, return_value=pub_client),
        ),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Refresh ONLY tenant token (independent of user token)
            r1 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Research-Admin-Token": admin_tok},
                json={
                    "mail_exchange_handle": dual_handle,
                    "refresh_user": False,
                    "refresh_tenant": True,
                    "check_only": False,
                    "seen_auth_epoch": 5,
                },
            )
            assert r1.status_code == 200
            assert r1.headers.get("cache-control") == "no-store"
            d1 = r1.json()
            assert d1["ok"] is True
            assert "user_mailbox" not in d1
            assert d1["public_mailbox"]["tenant_access_token"] == "tenant-at-refreshed"
            assert mock_fresh.call_count == 0

            # 2. Refresh ONLY user token
            r2 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Research-Admin-Token": admin_tok},
                json={
                    "mail_exchange_handle": dual_handle,
                    "refresh_user": True,
                    "refresh_tenant": False,
                    "check_only": False,
                    "seen_auth_epoch": 5,
                    "seen_token_generation": 3,
                },
            )
            assert r2.status_code == 200
            d2 = r2.json()
            assert d2["user_mailbox"]["access_token"] == "user-at-refreshed"
            assert "public_mailbox" not in d2
            assert mock_fresh.call_count == 1

            # 3. Epoch rotated/disconnected -> 403 integration_epoch_revoked
            mock_get_conn.return_value = _sample_feishu_conn_row(
                owner_id, account_id="ou_owner_1", auth_epoch=6, status=IntegrationStatus.CONNECTED
            )
            r3 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Research-Admin-Token": admin_tok},
                json={
                    "mail_exchange_handle": dual_handle,
                    "check_only": True,
                    "seen_auth_epoch": 5,
                },
            )
            assert r3.status_code == 403
            assert r3.json()["code"] == "integration_epoch_revoked"



# ---------------------------------------------------------------------------
# 2. Parent UDS Read-Only Proxy: 403 write block, 7250s independent renewal,
#    periodic epoch check, 1 req/s attachment rate limit, and _RUNTIME_KEYS strip
# ---------------------------------------------------------------------------


def test_uds_readonly_proxy_7250s_independent_refresh_write_block_and_epoch_wipe() -> None:
    proxy_mod = _load_module(
        "test_feishu_mail_uds_proxy_mod",
        SCRIPTS_DIR / "feishu_mail_uds_proxy.py",
    )
    fake_now = [1_700_000_000.0]
    slept: list[float] = []
    backend_calls: list[dict[str, Any]] = []
    feishu_calls: list[tuple[str, str, str]] = []

    def _fake_http_json(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: dict[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        if url.endswith("/mail-token"):
            assert body is not None
            backend_calls.append(dict(body))
            if body.get("check_only") and fake_now[0] >= 1_700_008_000.0:
                return 403, {"ok": False, "code": "integration_epoch_revoked"}
            resp: dict[str, Any] = {"ok": True, "epoch_valid": True}
            if body.get("refresh_tenant"):
                resp["public_mailbox"] = {
                    "tenant_access_token": f"tenant-new-{int(fake_now[0])}",
                    "expires_at": fake_now[0] + 7200.0,
                    "mailbox_id": "funda@everflowinv.com",
                }
            if body.get("refresh_user"):
                resp["user_mailbox"] = {
                    "access_token": f"user-new-{int(fake_now[0])}",
                    "expires_at": fake_now[0] + 7200.0,
                    "mailbox_id": "me",
                    "auth_epoch": 5,
                    "token_generation": 9,
                }
            return 200, resp
        feishu_calls.append((method, url, headers.get("Authorization", "")))
        return 200, {"code": 0, "data": {"items": [], "has_more": False}}

    bundle = {
        "mode": "dual_feishu",
        "run_mode": "production",
        "ingest_backend": "feishu_mail",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "mail_exchange_handle": "signed-handle-abc",
        "user_mailbox": {
            "access_token": "user-init-at",
            "expires_at": fake_now[0] + 7200.0,
            "mailbox_id": "me",
            "auth_epoch": 5,
            "token_generation": 1,
        },
        "public_mailbox": {
            "tenant_access_token": "tenant-init-at",
            "expires_at": fake_now[0] + 2000.0,  # 33 min initial remaining lifetime (§7.1(2) item 5)
            "mailbox_id": "funda@everflowinv.com",
        },
    }

    with proxy_mod.FeishuMailReadOnlyUdsProxy(
        bundle,
        backend_base_url="http://backend.local",
        admin_token="adm-tok",
        http_json_fn=_fake_http_json,
        clock_fn=lambda: fake_now[0],
        sleep_fn=lambda s: slept.append(s),
    ) as proxy:
        desc = proxy.child_descriptor()
        # Verify 0600 UDS socket was created
        sock_p = Path(desc["uds_socket_path"])
        assert sock_p.exists()
        assert (sock_p.stat().st_mode & 0o777) == 0o600
        # Child descriptor contains ZERO tokens or admin secrets
        dumped = json.dumps(desc)
        assert "user-init-at" not in dumped
        assert "tenant-init-at" not in dumped
        assert "adm-tok" not in dumped
        assert "signed-handle-abc" not in dumped

        def _req(action: str, mailbox: str = "", params: dict[str, Any] | None = None) -> dict[str, Any]:
            return proxy.handle_request(
                {
                    "session_secret": desc["session_secret"],
                    "action": action,
                    "mailbox": mailbox,
                    "params": params or {},
                }
            )

        # 1. Write / unknown action blocked with 403
        for forbidden_action in ("send_message", "delete_message", "create_draft", "raw_post"):
            r_write = _req(forbidden_action, mailbox="user")
            assert r_write["ok"] is False and r_write["status"] == 403

        # Mailbox override attempt blocked with 403
        r_override = _req(
            "list_messages",
            mailbox="user",
            params={"mailbox_id": "other@everflowinv.com"},
        )
        assert r_override["ok"] is False and r_override["status"] == 403

        # 2. At t=+1750s (tenant remaining = 250s < 300s, user remaining = 5450s):
        #    ONLY tenant refreshes!
        fake_now[0] += 1750.0
        r_pub = _req("list_messages", mailbox="public", params={"folder_id": "INBOX"})
        assert r_pub["ok"] is True
        assert any(c.get("refresh_tenant") is True and c.get("refresh_user") is False for c in backend_calls)
        assert not any(c.get("refresh_user") is True for c in backend_calls)
        assert "Bearer tenant-new-" in feishu_calls[-1][2]

        # 3. At t=+7000s (user remaining = 200s < 300s, tenant remaining = 1950s):
        #    ONLY user refreshes! (Covers > 7,200s shift seamlessly)
        backend_calls.clear()
        fake_now[0] += 5250.0
        r_usr = _req("list_messages", mailbox="user", params={"folder_id": "INBOX"})
        assert r_usr["ok"] is True
        assert any(c.get("refresh_user") is True and c.get("refresh_tenant") is False for c in backend_calls)
        assert "Bearer user-new-" in feishu_calls[-1][2]

        # 4. At t=+7250s: still works with renewed tokens!
        fake_now[0] += 250.0
        r_still_ok = _req("list_folders", mailbox="user")
        assert r_still_ok["ok"] is True

        # 5. Attachment download URL enforces 1 req/s rate limit
        _req("get_attachment_download_url", mailbox="user", params={"message_id": "m1", "attachment_ids": ["a1"]})
        _req("get_attachment_download_url", mailbox="user", params={"message_id": "m1", "attachment_ids": ["a2"]})
        assert any(s >= 0.9 for s in slept)

        # 6. Epoch revocation wipes tokens and rejects all subsequent calls
        fake_now[0] = 1_700_008_500.0
        r_rev = _req("check_epoch")
        assert r_rev["ok"] is False and r_rev["code"] == "integration_epoch_revoked"
        assert proxy.is_revoked is True
        assert proxy._user_token == "" and proxy._tenant_token == ""
    assert not sock_p.exists()


def test_market_digest_inputs_strips_mail_bundle_from_attempt_json(tmp_path: Path) -> None:
    mdi = _load_module("test_market_digest_inputs_s2", SCRIPTS_DIR / "market_digest_inputs.py")
    assert "mail_bundle" in mdi._RUNTIME_KEYS
    attempt = {
        "schema": mdi.SCHEMA,
        "execution_id": uuid.uuid4().hex,
        "period": "AM",
        "started_hkt_date": "2026-11-28",
        "mail_bundle": {
            "user_mailbox": {"access_token": "SECRET_USER_TOK"},
            "public_mailbox": {"tenant_access_token": "SECRET_TENANT_TOK"},
        },
    }
    mdi._persist(tmp_path, attempt)
    saved_file = tmp_path / "attempts" / "AM" / "2026-11-28.json"
    raw_text = saved_file.read_text(encoding="utf-8")
    assert "SECRET_USER_TOK" not in raw_text
    assert "SECRET_TENANT_TOK" not in raw_text
    assert "mail_bundle" not in raw_text
    # Still restored in memory after persist
    assert "mail_bundle" in attempt


@pytest.mark.asyncio
async def test_bridge_prepare_accepts_legacy_2key_and_v2_mail_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_mod = _mdi_routes_mod
    bridge = _make_market_digest_routes(
        monkeypatch,
        admin_token="adm-tok-123",
        backend_internal_url="http://backend.local",
        state_root=tmp_path,
        prepare_config=tmp_path / "prepare.json",
    )

    exec_id = str(uuid.uuid4())
    loaded_cfg = SimpleNamespace(state_root=tmp_path)
    captured_calls: list[dict[str, Any]] = []

    def _fake_prepare(config: Any, period: str, execution_id: str, **kwargs: Any) -> dict[str, Any]:
        captured_calls.append({"period": period, "execution_id": execution_id, **kwargs})
        return {
            "schema": 1,
            "ok": True,
            "usable": True,
            "preparation_status": "ready",
            "period": period,
            "started_hkt_date": "2026-11-28",
            "authoritative_date": "2026-11-28",
            "execution_id": uuid.uuid4().hex,
            "automation_execution_id": execution_id,
        }

    with (
        patch.object(
            bridge_mod,
            "_load_market_digest_prepare_config",
            create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=loaded_cfg),
        ),
        patch.object(
            bridge_mod,
            "_call_prepare_execution_inputs",
            create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_fake_prepare),
        ),
    ):
        # 1. Legacy 2-key request is rejected (v2 only)
        st1, p1 = await bridge.handle_prepare(
            {"period": "AM", "automation_execution_id": exec_id}
        )
        assert st1 == 400 and p1["code"] == "invalid_request"
        assert captured_calls == []

        # 2. v2 schema_version=2 request accepted & mail_bundle forwarded
        v2_body = {
            "schema_version": 2,
            "period": "PM",
            "automation_execution_id": exec_id,
            "mail_bundle": {
                "mode": "dual_feishu",
                "run_mode": "production",
                "production_source": "feishu_mail",
                "shadow_source": None,
                "ingest_backend": "feishu_mail",
                "mail_exchange_handle": "h.sig",
                "user_mailbox": {
                    "access_token": "u-at",
                    "expires_at": 1_800_000_000,
                    "mailbox_id": "me",
                },
                "public_mailbox": {
                    "tenant_access_token": "t-at",
                    "expires_at": 1_800_000_000,
                    "mailbox_id": "funda@everflowinv.com",
                },
            },
        }
        st2, p2 = await bridge.handle_prepare(v2_body)
        assert st2 == 200 and p2["ok"] is True
        assert captured_calls[-1]["mail_bundle"]["mode"] == "dual_feishu"
        assert captured_calls[-1]["backend_base_url"] == "http://backend.local"

        # 3. Unknown key rejected with 400
        st3, p3 = await bridge.handle_prepare({**v2_body, "extra": 1})
        assert st3 == 400 and p3["code"] == "unknown_field"

        # 4. Retired mode rejected with 400
        bad_v2 = {
            **v2_body,
            "mail_bundle": {**v2_body["mail_bundle"], "ingest_backend": "retired_mode"},
        }
        st4, p4 = await bridge.handle_prepare(bad_v2)
        assert st4 == 400 and p4["code"] == "invalid_mail_bundle"


# ---------------------------------------------------------------------------
# 3. Backfill Dedupe Keys, Min-of-3 Initial Watermark, Independent Page Budgets
# ---------------------------------------------------------------------------




def test_initial_watermark_min_of_three_and_two_segment_independent_page_budgets(
    tmp_path: Path,
) -> None:
    fmi = _load_module("test_fmi_scan", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    vec_conn = sqlite3.connect(str(tmp_path / "vectors.db"))
    vec_conn.execute(
        "CREATE TABLE email_chunks (id INTEGER PRIMARY KEY, date TEXT, created_at TEXT)"
    )
    fmi.ensure_dedupe_table(vec_conn)

    now_ms = int(datetime(2026, 11, 28, 12, 0, tzinfo=UTC).timestamp() * 1000)
    # Prod last batch was 5 days ago (e.g. market holiday / downtime), shadow had an unmerged Feishu-only mail 6 days ago!
    prod_ts = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
    shadow_only_ms = int(datetime(2026, 11, 22, 10, 0, tzinfo=UTC).timestamp() * 1000)
    vec_conn.execute(
        "INSERT INTO email_chunks (date, created_at) VALUES (?, ?)",
        ("2026-11-23", prod_ts.isoformat()),
    )
    vec_conn.commit()

    shadow_ledger = fmi.FeishuLedger(fmi.shadow_ledger_path(tmp_path))
    shadow_ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="f-only-1",
        source_type="sales-notes",
        dedupe_key="rfc:feishu-only@gs.com",
        rfc_message_id="feishu-only@gs.com",
        internal_date_ms=shadow_only_ms,
        status="shadow_recorded",
    )

    wm = fmi.compute_initial_production_watermark_ms(tmp_path, vec_conn, "user", now_ms=now_ms)
    # Candidate 1: now - 48h (Nov 26 12:00)
    # Candidate 2: prod_ts - 48h (Nov 21 12:00) -> EARLIEST!
    # Candidate 3: shadow_only_ms - 1h (Nov 22 09:00)
    assert wm == int(prod_ts.timestamp() * 1000) - fmi.OVERLAP_48H_MS

    # If shadow_only is even earlier (Nov 20 10:00), shadow_only - 1h wins!
    earlier_shadow_ms = int(datetime(2026, 11, 20, 10, 0, tzinfo=UTC).timestamp() * 1000)
    shadow_ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="f-only-0",
        source_type="sales-notes",
        dedupe_key="rfc:feishu-earlier@gs.com",
        rfc_message_id="feishu-earlier@gs.com",
        internal_date_ms=earlier_shadow_ms,
        status="shadow_recorded",
    )
    wm2 = fmi.compute_initial_production_watermark_ms(tmp_path, vec_conn, "user", now_ms=now_ms)
    assert wm2 == earlier_shadow_ms - fmi.SHADOW_ONLY_LOOKBACK_1H_MS
    vec_conn.close()

    # ---- Two-segment independent page budgets (max_top_pages=2, max_backfill_pages=2) ----
    prod_ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    base_ms = 1_700_000_000_000
    initial_wm = base_ms - 10 * 3600 * 1000  # floor = initial_wm - 48h = base_ms - 58h

    # Construct 6 pages of backlog + newly arriving top mail on shift 2
    pages_shift1 = {
        None: (["m1", "m2"], "p2", True),
        "p2": (["m3", "m4"], "p3", True),
        "p3": (["m5", "m6"], "p4", True),
        "p4": (["m7", "m8"], "p5", True),
        "p5": (["m9", "m10"], "p6", True),
        "p6": (["m11"], None, False),
    }
    ts_map = {
        "m_new1": base_ms + 3600 * 1000,
        "m1": base_ms,
        "m2": base_ms - 1 * 3600 * 1000,
        "m3": base_ms - 5 * 3600 * 1000,
        "m4": base_ms - 10 * 3600 * 1000,
        "m5": base_ms - 20 * 3600 * 1000,
        "m6": base_ms - 30 * 3600 * 1000,
        "m7": base_ms - 40 * 3600 * 1000,
        "m8": base_ms - 50 * 3600 * 1000,
        "m9": base_ms - 55 * 3600 * 1000,
        "m10": base_ms - 60 * 3600 * 1000,  # crosses floor (base_ms - 58h)!
        "m11": base_ms - 70 * 3600 * 1000,
    }

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    current_pages = [pages_shift1]

    def _list_msgs(_mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        items, nxt, has_more = current_pages[0][page_token]
        return {"items": items, "page_token": nxt or "", "has_more": has_more}

    fake_proxy.list_messages.side_effect = _list_msgs

    seen_shift1: list[str] = []
    res1 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=prod_ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=2,
        max_backfill_pages=2,
        on_message_id=lambda mid: (seen_shift1.append(mid) or ts_map[mid]),
    )
    # Shift 1: Segment 1 consumed 2 top pages (p1, p2) -> initialized backfill at p3;
    # Segment 2 consumed 2 backfill pages (p3, p4) -> saved backfill cursor at p5!
    assert res1["top_pages"] == 2
    assert res1["backfill_pages"] == 2
    assert res1["more_unfetched"] is True
    cur1 = prod_ledger.get_cursor("user", "INBOX")
    assert cur1 is not None
    assert cur1["backfill_page_token"] == "p5"
    assert cur1["candidate_new_watermark_ms"] == base_ms
    assert cur1["watermark_internal_date_ms"] == initial_wm  # NOT advanced yet!

    # Shift 2: New top mail arrived ("m_new1"), followed by m1 (reaches candidate - 10min junction!)
    pages_shift2 = {
        None: (["m_new1", "m2"], "p_top2", True),  # m2 is 1h before base_ms -> crosses junction!
        "p5": (["m9", "m10"], "p6", True),  # m10 crosses backfill floor!
        "p6": (["m11"], None, False),
    }
    current_pages[0] = pages_shift2
    seen_shift2: list[str] = []
    res2 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=prod_ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=2,
        max_backfill_pages=2,
        on_message_id=lambda mid: (seen_shift2.append(mid) or ts_map[mid]),
    )
    assert "m_new1" in seen_shift2
    assert "m10" in seen_shift2
    assert res2["more_unfetched"] is False
    cur2 = prod_ledger.get_cursor("user", "INBOX")
    assert cur2 is not None
    # Both top junction & backfill floor reached -> watermark advances to m_new1 & cursors cleared!
    assert cur2["watermark_internal_date_ms"] == ts_map["m_new1"]
    assert cur2["top_resume_page_token"] is None
    assert cur2["backfill_page_token"] is None
    assert cur2["candidate_new_watermark_ms"] is None


# ---------------------------------------------------------------------------
# 4. 3-Stage Idempotent Commit (including STAGE_IMAGE_QUEUE crash replay),
#    funda_ai.Store.index_pending backlog retry, shadow compare & rollback relabel
# ---------------------------------------------------------------------------


def test_3stage_commit_crash_replay_before_and_after_image_queue_and_index_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_3stage", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    png = _make_png_bytes()
    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)
    details = {
        ("user", "u-msg-1"): _make_feishu_detail(
            message_id="u-msg-1",
            internal_date_ms=now_ms,
            sender="analyst@gs.com",
            subject="GS Semi Update",
            body_text="AI server demand remains strong.",
            smtp_message_id="<gs-semi-1@gs.com>",
            html_body='<html><body><p>Chart:</p><img src="cid:chart1" width="400" height="300"/></body></html>',
            inline_png_cid="chart1",
            inline_png_bytes=png,
        ),
        ("public", "p-msg-1"): _make_feishu_detail(
            message_id="p-msg-1",
            internal_date_ms=now_ms + 1000,
            sender="fundaai@substack.com",
            subject="FUNDA AI Weekly Deep Dive",
            body_text="Detailed analysis https://fundaai.substack.com/p/weekly-deep-dive",
            smtp_message_id="<funda-1@substack.com>",
            html_body='<html><body><a href="https://fundaai.substack.com/p/weekly-deep-dive">Read</a><img src="cid:fchart1" width="400" height="300"/></body></html>',
            inline_png_cid="fchart1",
            inline_png_bytes=png,
        ),
    }

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.bound_provider_account_id = "ou_test_stage"
    fake_proxy.bound_auth_epoch = 3
    fake_proxy.ingest_backend = "feishu_mail"
    fake_proxy.mode = "dual_feishu"
    fake_proxy.run_mode = "production"
    fake_proxy.list_messages.side_effect = lambda mb, **_kw: {
        "items": ["u-msg-1"] if mb == "user" else ["p-msg-1"],
        "has_more": False,
        "page_token": "",
    }
    fake_proxy.get_message.side_effect = lambda mb, mid: details[(mb, mid)]
    fake_proxy.check_epoch.return_value = None

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "gmail": {"label_name": "MARKET-DIGEST", "label_id": "Label_1", "max_results": 50},
    }
    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        return [[0.1] * funda_ai.DIMS for _ in texts]

    # Inject crash BEFORE STAGE_IMAGE_QUEUE -> neither dedupe nor committed nor live chunks/queue written!
    def _fault_before_img(point: str) -> None:
        if point == "before_stage_image_queue":
            raise RuntimeError("injected crash before STAGE_IMAGE_QUEUE")

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(RuntimeError, match="injected crash before STAGE_IMAGE_QUEUE"):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
                inject_fault_fn=_fault_before_img,
            )

    prod_ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    rec_mid = prod_ledger.get_message("user", "u-msg-1")
    assert rec_mid is not None
    assert rec_mid["status"] == "in_progress"
    assert rec_mid["stage_mask"] == fmi.STAGE_EMAIL_CHUNKS
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id="<gs-semi-1@gs.com>", body_sha256="") is None
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert not out_file.exists()

    # Inject crash AFTER STAGE_IMAGE_QUEUE (before STAGE_DIGEST_SNAPSHOT) -> Step 0 replays stage 2, stops before 3
    # Live image queue MUST still be empty (staged artifact only, reader-invisible until commit!).
    def _fault_after_img(point: str) -> None:
        if point == "after_stage_image_queue":
            raise RuntimeError("injected crash after STAGE_IMAGE_QUEUE")

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(RuntimeError, match="injected crash after STAGE_IMAGE_QUEUE"):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
                inject_fault_fn=_fault_after_img,
            )
    # Staged image artifact persisted in reader-invisible staged_artifacts; live queue still empty!
    assert fmi.load_staged_artifact(tmp_path, "user", "u-msg-1", "image_job") is not None
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert not out_file.exists()
    assert prod_ledger.get_message("user", "u-msg-1")["status"] == "in_progress"

    # Next run with no fault: Step 0 completes u-msg-1 AND processes public p-msg-1 (funda-ai)!
    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        res = cli._run_feishu_production_mailboxes(
            proxy=fake_proxy,
            mailboxes=["user", "public"],
            config=cfg,
            date_str="2026-11-28",
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    assert len(res["emails"]) == 2
    assert prod_ledger.get_message("user", "u-msg-1")["status"] == "committed"
    assert prod_ledger.get_message("public", "p-msg-1")["status"] == "committed"
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id="<gs-semi-1@gs.com>", body_sha256="") is not None
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id="<funda-1@substack.com>", body_sha256="") is not None
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] >= 1
    # Both sales-notes and funda-ai image jobs published to live queue ONLY after commit
    assert len(list((tmp_path / "state" / "research-images" / "queue").glob("*.json"))) == 2

    # funda_ai.Store.index_pending: simulate transient embedding failure -> returns partial;
    # next shift with 0 new emails still retries and completes indexing!
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=RuntimeError("gemini 503"))
    ):
        funda_fail = cli.run_funda_index_pending(cfg, received_count=1)
    assert funda_fail["ok"] is False and funda_fail["status"] == "partial"

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        funda_retry = cli.run_funda_index_pending(cfg, received_count=0)
    assert funda_retry["ok"] is True
    assert funda_retry["status"] == "ok"
    assert funda_retry["indexed_this_run"] == 1
    vec_conn.close()




# ---------------------------------------------------------------------------
# 5. research_image_ingest: kind=='feishu' via UDS proxy & channel_paused
# ---------------------------------------------------------------------------


def test_research_image_ingest_feishu_proxy_and_channel_paused_preserves_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra_dir = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
    if extra_dir.is_dir():
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_dir))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    import research_images
    import research_image_ingest

    proxy_mod = _load_module("test_uds_proxy_img", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    png_bytes = _make_png_bytes()

    store = research_images.ImageStore(tmp_path)
    # Stub embedding so zero external network calls happen
    import numpy as np

    def _fake_store_embed(*_args: Any, **_kw: Any) -> Any:
        return np.ones(research_images.DIMS, dtype=np.float32)

    store.embed = create_autospec(store.embed, side_effect=_fake_store_embed)

    feishu_job_payload = {
        "mime_payload": {"payload": {"mimeType": "text/plain", "headers": [], "body": {}}},
        "mailbox_key": "public",
        "feishu_message_id": "fm-img-1",
        "attachments": [
            {"id": "att-1", "filename": "revenue_chart.png", "mime_type": "image/png", "cid": ""}
        ],
    }
    enq = research_images.enqueue(
        "sales-notes",
        "feishu:public:fm-img-1",
        "feishu",
        feishu_job_payload,
        {
            "title": "Chart Note",
            "date": "2026-11-28",
            "original_source": "gs@gs.com",
            "mailbox_key": "public",
            "feishu_message_id": "fm-img-1",
        },
        root=tmp_path,
    )
    job_file = tmp_path / "state" / "research-images" / "queue" / f"{enq['job']}.json"

    # 1. During rollback (proxy_ctx=None), public mailbox kind=='feishu' marks channel_paused and preserves attempts == 0!
    res_paused = research_image_ingest.process(store, source="sales-notes", proxy_ctx=None)
    assert res_paused["ok"] is True
    assert res_paused["paused"] == 1
    assert res_paused["errors"] == 0
    saved_job = json.loads(job_file.read_text(encoding="utf-8"))
    assert saved_job["attempts"] == 0
    assert saved_job["results"]["feishu_att:att-1"]["status"] == "channel_paused"

    # 2. When Feishu proxy is active, downloads via parent UDS proxy in memory & indexes!
    def _fake_http_json(method: str, url: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
        assert "attachments/download_url" in url
        return 200, {"code": 0, "data": {"download_urls": [{"download_url": "https://feishu.cdn/signed"}]}}

    def _fake_http_bytes(url: str, **_kw: Any) -> tuple[int, bytes]:
        assert url == "https://feishu.cdn/signed"
        return 200, png_bytes

    bundle = {
        "mode": "public_only",
        "run_mode": "production",
        "ingest_backend": "feishu_mail",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "mail_exchange_handle": "h",
        "user_mailbox": None,
        "public_mailbox": {
            "tenant_access_token": "t-at",
            "expires_at": 9_999_999_999,
            "mailbox_id": "research@company.com",
        },
    }
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(
        bundle,
        http_json_fn=_fake_http_json,
        http_bytes_fn=_fake_http_bytes,
    )
    desc = {
        **proxy.child_descriptor(),
        "uds_socket_path": "/tmp/inproc-test.sock",
    }

    def _inproc_proxy_fetch(
        proxy_ctx: dict[str, Any], mailbox_key: str, feishu_message_id: str, attachment_id: str
    ) -> bytes:
        resp = proxy.handle_request(
            {
                "session_secret": proxy_ctx["session_secret"],
                "action": "get_attachment_download_url",
                "mailbox": mailbox_key,
                "params": {
                    "message_id": feishu_message_id,
                    "attachment_ids": [attachment_id],
                    "download_bytes": True,
                },
            }
        )
        assert resp["ok"] is True
        return base64.b64decode(resp["data"]["content_b64"].encode("ascii"))

    with patch.object(
        research_image_ingest,
        "_call_feishu_attachment_proxy",
        create_autospec(
            research_image_ingest._call_feishu_attachment_proxy,
            side_effect=_inproc_proxy_fetch,
        ),
    ):
        res_ok = research_image_ingest.process(
            store,
            source="sales-notes",
            proxy_ctx=desc,
        )
    assert res_ok["ok"] is True
    assert res_ok["indexed"] == 1
    assert res_ok["pending_jobs"] == 0


# ---------------------------------------------------------------------------
# 6. Market Digest Tools: Legacy vs v2 Prepare & Read Epoch Check
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# 7. Step 2 Round 2 Regression Tests (Items 2-8)
# ---------------------------------------------------------------------------




@pytest.mark.asyncio
async def test_s2_r2_item3_live_fetch_auth_validation_and_alarm_on_disconnect_or_switch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Item 3 (updated for 2026-11-28 decision):
    Live fetching always uses the current valid authorization; mid-shift disconnect, revocation,
    or account/epoch switch immediately stops the shift's token exchange and logs ALARM."""
    import logging

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "adm-secret-item3")
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "funda@everflowinv.com")

    now = datetime.now(UTC)
    fresh_ep1 = FreshAccessToken(
        access_token="u-at-ep1",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_acct_1",
        auth_epoch=1,
        token_generation=1,
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        expires_at=now + timedelta(seconds=3600),
    )
    fresh_ep2 = FreshAccessToken(
        access_token="u-at-ep2",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_acct_2",
        auth_epoch=2,
        token_generation=1,
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        expires_at=now + timedelta(seconds=3600),
    )
    conn_ep1 = _sample_feishu_conn_row(owner_id, account_id="ou_acct_1", auth_epoch=1)
    conn_ep2 = _sample_feishu_conn_row(owner_id, account_id="ou_acct_2", auth_epoch=2)
    ident = _sample_owner_identity(owner_id, exec_id)

    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "pub@everflow.test")
    pub_client = create_autospec(FeishuPublicMailboxClientProtocol, instance=True)
    pub_client.mailbox_id = "pub@everflow.test"
    pub_client.get_tenant_access_token.return_value = TenantAccessToken(
        access_token="tenant-at-ep1",
        expires_at=now + timedelta(seconds=7200),
        expire_seconds=7200,
        app_id="cli_app",
    )
    # 1. Active shift starts with current valid auth (ou_acct_1, epoch 1)
    with (
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=fresh_ep1),
        ),
        patch.object(
            integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
        patch.object(
            integrations_db,
            "get_connection",
            create_autospec(integrations_db.get_connection, return_value=conn_ep1),
        ),
    ):
        b1 = await md_mail.build_market_digest_mail_bundle(
            identity=ident, period="AM", public_client=pub_client
        )
    assert b1 is not None
    assert b1["user_mailbox"]["provider_account_id"] == "ou_acct_1"
    assert b1["user_mailbox"]["auth_epoch"] == 1
    handle_ep1 = b1["mail_exchange_handle"]

    # 2. Mid-shift account switch / disconnect: exchanging old handle MUST fail & emit ALARM
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        with (
            patch.object(
                md_mail,
                "authorize_market_digest_execution",
                create_autospec(md_mail.authorize_market_digest_execution, return_value={"ok": True}),
            ),
            patch.object(
                integrations_db,
                "is_integration_epoch_revoked",
                create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
            ),
            patch.object(
                integrations_db,
                "get_connection",
                create_autospec(integrations_db.get_connection, return_value=conn_ep2),
            ),
        ):
            with pytest.raises(md_mail.MailExchangeError) as exc_switch:
                await md_mail.exchange_market_digest_mail_token(
                    mail_exchange_handle=handle_ep1,
                    check_only=True,
                )
    assert exc_switch.value.code == "integration_epoch_revoked"
    assert any("ALARM:" in rec.message for rec in caplog.records)

    # 3. Next shift can start cleanly using the newly active account/epoch (ou_acct_2, epoch 2)
    ident_next = _sample_owner_identity(owner_id, str(uuid.uuid4()))
    with (
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=fresh_ep2),
        ),
        patch.object(
            integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
        patch.object(
            integrations_db,
            "get_connection",
            create_autospec(integrations_db.get_connection, return_value=conn_ep2),
        ),
    ):
        b2 = await md_mail.build_market_digest_mail_bundle(
            identity=ident_next, period="PM", public_client=pub_client
        )
    assert b2 is not None
    assert b2["user_mailbox"]["provider_account_id"] == "ou_acct_2"
    assert b2["user_mailbox"]["auth_epoch"] == 2


def test_s2_r2_item4_staged_invisible_on_epoch_fail_and_parent_rejects_uncommitted_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 4: Before epoch check passes, vector DB/image queue/formal snapshot are untouched;
    parent `_select_digest` rejects uncommitted snapshot without valid epoch-bound `mail_commit`,
    and `_resume` completes staged batch under original epoch."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r2_item4", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.bound_provider_account_id = "ou_item4"
    fake_proxy.bound_auth_epoch = 7
    fake_proxy.ingest_backend = "feishu_mail"
    fake_proxy.mode = "user_only"
    fake_proxy.run_mode = "production"
    fake_proxy.list_messages.return_value = {"items": ["u-item4-1"], "has_more": False, "page_token": ""}
    fake_proxy.get_message.return_value = _make_feishu_detail(
        message_id="u-item4-1",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="GS Semi Note",
        body_text="HBM demand remains strong across hyperscalers.",
        smtp_message_id="<gs-item4@gs.com>",
        html_body='<html><body><img src="cid:img4" width="300" height="200"/></body></html>',
        inline_png_cid="img4",
        inline_png_bytes=_make_png_bytes(),
    )
    # Simulate epoch revoked right at final pre-commit epoch check!
    fake_proxy.check_epoch.side_effect = fmi.EpochRevokedError("integration_epoch_revoked")

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        return [[0.1] * funda_ai.DIMS for _ in texts]

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(fmi.EpochRevokedError):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
            )

    # All 3 live reader-visible outputs MUST remain empty!
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert vec_conn.execute("SELECT COUNT(*) FROM ingested_mail_dedupe").fetchone()[0] == 0
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert not out_file.exists()
    vec_conn.close()

    # Part B: Parent `_select_digest` rejects uncommitted snapshot without valid epoch-bound `mail_commit`
    mdi = _load_module("test_mdi_s2_r2_item4", SCRIPTS_DIR / "market_digest_inputs.py")
    digest_dir = tmp_path / "parent_digest_out"
    digest_dir.mkdir(parents=True)
    snap_path = digest_dir / "digest_2026-11-28_AM.json"
    snap_path.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "emails": [{"id": "e1", "from": "a@gs.com", "subject": "S", "body": "B"}],
            }
        ),
        encoding="utf-8",
    )
    prepare_cfg = SimpleNamespace(digest_output_dir=digest_dir)
    attempt = {
        "period": "AM",
        "started_hkt_date": "2026-11-28",
        "started_unix": 0.0,
        "may_cross_midnight": False,
        "mail_production_source": "feishu_mail",
    }
    doc, _raw, kind, err = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc is None and kind == "error" and err == "uncommitted_mail_batch"

    # Snapshot with missing batch_id in mail_commit is also rejected
    snap_path.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "emails": [{"id": "e1", "from": "a@gs.com", "subject": "S", "body": "B"}],
                "mail_commit": {
                    "committed": True,
                    "ingest_backend": "feishu_mail",
                },
            }
        ),
        encoding="utf-8",
    )
    doc2, _raw2, kind2, err2 = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc2 is None and kind2 == "error" and err2 == "uncommitted_mail_batch"

    # Even with JSON `committed: True`, missing SQLite email_batch_commits row MUST be rejected!
    snap_path.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "emails": [{"id": "e1", "from": "a@gs.com", "subject": "S", "body": "B"}],
                "mail_commit": {
                    "committed": True,
                    "batch_id": "batch-ok-r2-item4",
                    "ingest_backend": "feishu_mail",
                },
            }
        ),
        encoding="utf-8",
    )
    doc_uncommitted, _raw_u, kind_u, err_u = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc_uncommitted is None and kind_u == "error" and err_u == "uncommitted_mail_batch"

    # Once the single persisted SQLite email_batch_commits record is written, recovery accepts it!
    vdb_path = prepare_cfg.digest_output_dir.parent / "vectors.db"
    vconn = sqlite3.connect(str(vdb_path))
    fmi.ensure_batch_commit_table(vconn)
    fmi.record_batch_commit(
        vconn,
        batch_id="batch-ok-r2-item4",
        ingest_backend="feishu_mail",
        bound_provider_account_id="ou_1",
        bound_auth_epoch=7,
        date_str="2026-11-28",
        period="AM",
        commit=True,
    )
    vconn.close()
    doc3, _raw3, kind3, err3 = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc3 is not None and kind3 == "file" and err3 is None




def test_s2_r2_item6_fixed_top_junction_floor_and_continuous_incoming_mail_during_resume(
    tmp_path: Path,
) -> None:
    """Item 6: Persist fixed top_target_floor_ms across multi-shift top resumes; preserve uncovered
    top gap when deep backfill finishes first, and catch continuous incoming mail without skipping."""
    fmi = _load_module("test_fmi_s2_r2_item6", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))

    t0 = 2_000_000_000_000
    hour = 3_600_000
    initial_wm = t0 - 10 * hour

    # Live mailbox list (newest first) that grows with continuous incoming mail between shifts!
    mailbox_msgs: list[tuple[str, int]] = [
        ("m1", t0 - 1 * hour),
        ("m2", t0 - 2 * hour),
        ("m3", t0 - 3 * hour),
        ("m4", t0 - 70 * hour),  # below initial_wm - 48h -> finishes deep backfill
    ]
    ts_map = dict(mailbox_msgs)
    all_seen: set[str] = set()

    def _list_from_mailbox(
        _mb: str,
        *,
        folder_id: str = "INBOX",
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        _ = folder_id, page_size
        # Page tokens point to a specific message ID (cursor after previous item) so prepending
        # newer messages does not lose the resume position.
        if page_token is None:
            idx = 0
        else:
            ids_now = [m[0] for m in mailbox_msgs]
            idx = ids_now.index(page_token)
        item = mailbox_msgs[idx][0]
        next_tok = mailbox_msgs[idx + 1][0] if idx + 1 < len(mailbox_msgs) else ""
        return {"items": [item], "has_more": bool(next_tok), "page_token": next_tok}

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.list_messages.side_effect = _list_from_mailbox

    # Shift 1 (budget: top=1, backfill=1): scans m1 -> sets backfill_tok="m2", candidate_wm=t(m1);
    # backfill scans m2 -> sets backfill_tok="m3".
    fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=1,
        max_backfill_pages=1,
        on_message_id=lambda mid: (all_seen.add(mid) or ts_map[mid]),
    )
    c1 = ledger.get_cursor("user", "INBOX")
    assert c1 is not None and c1["backfill_page_token"] == "m3"
    assert c1["candidate_new_watermark_ms"] == ts_map["m1"]

    # Between Shift 1 and Shift 2: 2 new messages (new2, new1) arrive at the top!
    mailbox_msgs = [("new2", t0 + 2 * hour), ("new1", t0 + 1 * hour)] + mailbox_msgs
    ts_map.update({"new2": t0 + 2 * hour, "new1": t0 + 1 * hour})

    # Shift 2 (budget: top=1, backfill=2):
    # - Top scans new2 (stops before fixed junction floor t(m1)-10m!) -> persists top_resume_tok="new1"
    #   AND fixed top_target_floor_ms = t(m1) - 10m!
    # - Backfill scans m3, m4 -> FINISHES deep backfill while top_resume_tok is STILL pending!
    fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=1,
        max_backfill_pages=2,
        on_message_id=lambda mid: (all_seen.add(mid) or ts_map[mid]),
    )
    c2 = ledger.get_cursor("user", "INBOX")
    assert c2 is not None
    assert c2["backfill_page_token"] is None  # deep backfill finished first!
    assert c2["top_resume_page_token"] == "new1"  # uncovered top gap preserved!
    assert c2["top_target_floor_ms"] == ts_map["m1"] - fmi.TOP_JUNCTION_OVERLAP_10M_MS
    assert c2["watermark_internal_date_ms"] == initial_wm  # watermark held until top debt closed!

    # Between Shift 2 and Shift 3: ANOTHER continuous incoming message (new3) arrives at the top!
    mailbox_msgs = [("new3", t0 + 3 * hour)] + mailbox_msgs
    ts_map["new3"] = t0 + 3 * hour

    # Shift 3 (budget: top=6, backfill=2):
    # Resumes top_resume_tok="new1" down to FIXED top_target_floor_ms (catching new1, m1, m2),
    # then sweeps page 1 with remaining budget to catch continuous incoming mail new3 down to new1!
    r3 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=6,
        max_backfill_pages=2,
        on_message_id=lambda mid: (all_seen.add(mid) or ts_map[mid]),
    )
    # EVERY single message (including new1 in the resumed gap AND new3 arrived during resume) was seen!
    assert {"new3", "new2", "new1", "m1", "m2", "m3", "m4"}.issubset(all_seen)
    c3 = r3["cursor"]
    assert c3["top_resume_page_token"] is None
    assert c3["top_target_floor_ms"] is None
    assert c3["watermark_internal_date_ms"] == ts_map["new3"]




def test_s2_r2_item8_self_test_requires_mailboxes_and_redacts_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 8: self-test checks each required mailbox per mode, fails when proxy descriptor missing,
    and emits only status & stable error codes (no Gemini key prefix, no raw SDK exception text)."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    secret_key = "AIzaSySUPERSECRETKEY1234567890"
    monkeypatch.setenv("GEMINI_API_KEY", secret_key)
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r2_item8", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.JSON_MODE = True

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "sections": [],
    }
    args = SimpleNamespace(mail_proxy_stdin=False)

    # Use create_autospec on real google.genai.Client & google.genai.models.Models
    # (no handwritten **kwargs stubs) while preserving sensitive SDK exception redaction test.
    import google.genai as real_genai
    from google.genai.models import Models as RealGenaiModels

    fake_models = create_autospec(RealGenaiModels, instance=True)
    fake_models.embed_content.side_effect = RuntimeError("RAW_SDK_ERROR_LEAK api_key=AIzaSySUPERSECRET")
    fake_client_inst = create_autospec(real_genai.Client, instance=True)
    fake_client_inst.models = fake_models
    fake_client_cls = create_autospec(real_genai.Client, return_value=fake_client_inst)

    # 1. JSON mode: exits non-zero (1) on failure and emits fixed error codes without secrets
    with patch.object(real_genai, "Client", fake_client_cls):
        with pytest.raises(SystemExit) as exc_json:
            cli.cmd_self_test(args, cfg)
    assert exc_json.value.code == 1

    out_text = capsys.readouterr().out
    payload = json.loads(out_text)
    assert payload["ok"] is False
    assert payload["backend"] == "feishu_mail"
    checks = payload["checks"]
    # Both required mailboxes for feishu_mail failed explicitly when proxy descriptor is missing!
    assert checks["feishu_user_mailbox"] == {"ok": False, "error_code": "missing_mail_proxy_descriptor"}
    assert checks["feishu_public_mailbox"] == {"ok": False, "error_code": "missing_mail_proxy_descriptor"}
    # No key prefix and no raw SDK exception text anywhere in output!
    assert "key_prefix" not in checks["gemini_api_key"]
    assert checks["gemini_api_key"] == {"ok": True, "configured": True}
    assert checks["gemini_embedding"] == {"ok": False, "error_code": "gemini_embedding_failed"}
    assert "AIzaSy" not in out_text
    assert "RAW_SDK_ERROR_LEAK" not in out_text

    # 2. Default text mode: ALSO exits non-zero (1) and displays the same fixed error codes (no leaks)
    cli.JSON_MODE = False
    with patch.object(real_genai, "Client", fake_client_cls):
        with pytest.raises(SystemExit) as exc_txt:
            cli.cmd_self_test(args, cfg)
    assert exc_txt.value.code == 1

    txt_out = capsys.readouterr().out
    assert "missing_mail_proxy_descriptor" in txt_out
    assert "gemini_embedding_failed" in txt_out
    assert "AIzaSy" not in txt_out
    assert "RAW_SDK_ERROR_LEAK" not in txt_out






def test_s2_r3_item4_snapshot_merge_requires_batch_commit_and_pending_replay_recovers_uniformly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R3 Item 4 (updated for 2026-11-28 decision + R5 Item 3d):
    1. `_load_committed_prior_snapshot` accepts committed Feishu batches (regardless of execution/epoch)
       and pure Gmail snapshots, and rejects uncommitted Feishu JSON lacking an `email_batch_commits` row.
    2. Step 0 pending `in_progress` replay resumes unfinished staged research mail uniformly across
       executions without rejecting by prior execution/epoch."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r3_item4", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    vec_conn = cli.init_feishu_db()
    snap_path = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"

    # Part A: `_load_committed_prior_snapshot`
    # A1. Uncommitted Feishu snapshot (missing email_batch_commits row) -> rejected (returns empty)
    uncommitted_snap = {
        "ok": True,
        "status": "emails_fetched",
        "date": "2026-11-28",
        "period": "AM",
        "raw_chunks_indexed": 3,
        "emails": [
            {
                "id": "feishu:user:uncommitted-1",
                "from": "analyst@gs.com",
                "subject": "Uncommitted Note",
                "body": "UNCOMMITTED_BODY",
                "mailbox_key": "user",
                "source_channel": "feishu_user",
            }
        ],
        "mail_commit": {
            "ingest_backend": "feishu_mail",
            "batch_id": "batch_missing_in_db",
        },
    }
    snap_path.write_text(json.dumps(uncommitted_snap), encoding="utf-8")
    p_emails, p_chunks, p_reason = cli._load_committed_prior_snapshot(snap_path, vec_conn)
    assert p_emails == []
    assert p_chunks == 0
    assert p_reason == "uncommitted_mail_batch"

    # A2. Once batch_id is committed in SQLite, personal Feishu + Gmail entries are BOTH merged!
    fmi.record_batch_commit(
        vec_conn,
        batch_id="batch_committed_ok",
        ingest_backend="feishu_mail",
        bound_provider_account_id="ou_acct_1",
        bound_auth_epoch=1,
        date_str="2026-11-28",
        period="AM",
        commit=True,
    )
    committed_snap = {
        **uncommitted_snap,
        "emails": [
            {
                "id": "feishu:user:committed-1",
                "from": "analyst@gs.com",
                "subject": "Committed Personal Research",
                "body": "COMMITTED_PERSONAL_BODY",
                "mailbox_key": "user",
                "source_channel": "feishu_user",
                "source_account_id": "ou_acct_1",
            },
            {"id": "gmail-1", "from": "analyst@gs.com", "subject": "Gmail Note", "body": "GMAIL_OK"},
        ],
        "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": "batch_committed_ok"},
    }
    snap_path.write_text(json.dumps(committed_snap), encoding="utf-8")
    p_emails2, p_chunks2, p_reason2 = cli._load_committed_prior_snapshot(snap_path, vec_conn)
    assert [e["id"] for e in p_emails2] == ["feishu:user:committed-1", "gmail-1"]
    assert p_chunks2 == 3
    assert p_reason2 is None

    # Part B: Step 0 pending `in_progress` replay resumes prior staged research mail uniformly!
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)
    pending_mail = {
        "id": "feishu:user:pending-msg-1",
        "from": "analyst@gs.com",
        "subject": "Pending Staged Research",
        "date": "2026-11-28",
        "body": "PENDING_RESEARCH_BODY_REPLAYED",
        "rfc_message_id": "<pending-1@gs.com>",
        "dedupe_key": "rfc:<pending-1@gs.com>",
        "body_sha256": fmi.canonical_body_sha256("PENDING_RESEARCH_BODY_REPLAYED"),
        "internal_date_ms": now_ms - 5000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }
    staged_path = fmi.write_staged_payload(
        tmp_path,
        "user",
        "pending-msg-1",
        pending_mail,
    )
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="pending-msg-1",
        source_type="sales-notes",
        dedupe_key=pending_mail["dedupe_key"],
        rfc_message_id=pending_mail["rfc_message_id"],
        internal_date_ms=pending_mail["internal_date_ms"],
        body_sha256=pending_mail["body_sha256"],
        stage_mask=0,
        staged_payload_path=staged_path,
        status="in_progress",
        batch_id="2026-11-28_AM",
        bound_provider_account_id="ou_acct_1",
        bound_auth_epoch=1,
    )

    proxy_next = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_next.execution_id = "exec-run-2"
    proxy_next.bound_provider_account_id = "ou_acct_1"
    proxy_next.bound_auth_epoch = 2
    proxy_next.ingest_backend = "feishu_mail"
    proxy_next.mode = "dual_feishu"
    proxy_next.run_mode = "production"
    proxy_next.check_epoch.return_value = None
    proxy_next.list_messages.return_value = {"items": ["fresh-msg-2"], "has_more": False, "page_token": ""}
    proxy_next.get_message.return_value = _make_feishu_detail(
        message_id="fresh-msg-2",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="Fresh Note",
        body_text="FRESH_RESEARCH_BODY",
        smtp_message_id="<fresh-2@gs.com>",
    )
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_PM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        return [[0.1] * funda_ai.DIMS for _ in texts]

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        res = cli._run_feishu_production_mailboxes(
            proxy=proxy_next,
            mailboxes=["user"],
            config=cfg,
            date_str="2026-11-28",
            period="PM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )

    assert sorted(e["id"] for e in res["emails"]) == ["feishu:user:fresh-msg-2", "feishu:user:pending-msg-1"]
    pending_rec = ledger.get_message("user", "pending-msg-1")
    assert pending_rec is not None and pending_rec["status"] == "committed"
    assert not Path(staged_path).exists()
    vec_conn.close()


def test_s2_r3_item5_per_message_invisible_until_batch_commit_and_recovery_rebuilds_full_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R3 Item 5:
    1. When msg-1 finishes all 3 staging stages and the process crashes BEFORE batch commit
       (e.g. during msg-2 or at batch-level epoch check), msg-1 MUST remain invisible to readers
       (email_chunks/email_batch_commits/image_queue/formal snapshot all empty), MUST NOT be
       marked `committed`, and MUST keep its staged payload & snapshot_entry artifact on disk.
    2. On recovery with the same original epoch, msg-1 is NOT skipped: its summary is rebuilt
       from the persisted `snapshot_entry` artifact (without re-embedding), msg-2 completes, and
       ONLY AFTER batch commit succeeds are both marked `committed`, staging deleted, and rows
       opened to `research_library` readers via `email_batch_commits`.
    """
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r3_item5", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai
    import research_library as rl

    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)
    png = _make_png_bytes()
    details = {
        ("user", "u-b1"): _make_feishu_detail(
            message_id="u-b1",
            internal_date_ms=now_ms,
            sender="analyst@gs.com",
            subject="Batch Msg One",
            body_text="UNIQUE_MSG_ONE_ALPHA semiconductor supply chain check",
            smtp_message_id="<batch-1@gs.com>",
            html_body='<html><body><img src="cid:c1" width="300" height="200"/></body></html>',
            inline_png_cid="c1",
            inline_png_bytes=png,
        ),
        ("user", "u-b2"): _make_feishu_detail(
            message_id="u-b2",
            internal_date_ms=now_ms + 1000,
            sender="analyst@gs.com",
            subject="Batch Msg Two",
            body_text="UNIQUE_MSG_TWO_BETA cloud capex acceleration",
            smtp_message_id="<batch-2@gs.com>",
        ),
    }

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.execution_id = "exec-same-r3-item5"
    fake_proxy.bound_provider_account_id = "ou_batch_u"
    fake_proxy.bound_auth_epoch = 4
    fake_proxy.ingest_backend = "feishu_mail"
    fake_proxy.mode = "user_only"
    fake_proxy.run_mode = "production"
    fake_proxy.list_messages.return_value = {"items": ["u-b1", "u-b2"], "has_more": False, "page_token": ""}
    fake_proxy.get_message.side_effect = lambda mb, mid: details[(mb, mid)]
    fake_proxy.check_epoch.return_value = None

    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    embed_calls: list[list[str]] = []

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.1] * funda_ai.DIMS for _ in texts]

    # Crash right AFTER u-b1 AND u-b2 finished all 3 staging stages, BEFORE batch commit!
    def _crash_before_batch_commit(point: str) -> None:
        if point == "before_batch_commit":
            raise RuntimeError("simulated crash before batch commit")

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(RuntimeError, match="simulated crash before batch commit"):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
                inject_fault_fn=_crash_before_batch_commit,
            )

    # Before batch commit: ZERO visible rows/queues/snapshots; BOTH messages still `in_progress` with staging intact!
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert vec_conn.execute("SELECT COUNT(*) FROM email_batch_commits").fetchone()[0] == 0
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert not out_file.exists()
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    rec1 = ledger.get_message("user", "u-b1")
    rec2 = ledger.get_message("user", "u-b2")
    assert rec1 is not None and rec1["status"] == "in_progress" and rec1["stage_mask"] == fmi.STAGE_ALL
    assert rec2 is not None and rec2["status"] == "in_progress" and rec2["stage_mask"] == fmi.STAGE_ALL
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b1", "snapshot_entry") is not None
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b2", "snapshot_entry") is not None
    assert len(embed_calls) == 2

    # Also verify reader visibility gate directly: uncommitted `email_chunks` row with unknown batch_id is INVISIBLE!
    cli.store_email_chunks(
        vec_conn,
        [
            {
                "date": "2026-11-28",
                "email_id": "uncommitted-ghost",
                "message_id": "<ghost@gs.com>",
                "sender": "ghost@gs.com",
                "subject": "Ghost",
                "chunk_index": 0,
                "content": "GHOST_UNCOMMITTED_TOKEN_XYZ",
            }
        ],
        [[0.1] * funda_ai.DIMS],
        batch_id="uncommitted_batch_999",
        commit=True,
    )
    lib = rl.Library(tmp_path)
    ghost_search = lib.mail("sales-notes", "search", "GHOST_UNCOMMITTED_TOKEN_XYZ", None, None, None, 10, {"search_mode": "keyword"})
    assert ghost_search["results"] == []

    # Recovery run with same original epoch: rebuilds FULL batch from persisted snapshot_entry (0 new embed calls!)
    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        res_rec = cli._run_feishu_production_mailboxes(
            proxy=fake_proxy,
            mailboxes=["user"],
            config=cfg,
            date_str="2026-11-28",
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )

    assert len(embed_calls) == 2  # NO re-embedding on recovery!
    assert len(res_rec["emails"]) == 2
    assert out_file.exists()
    snap = json.loads(out_file.read_text(encoding="utf-8"))
    assert sorted(e["id"] for e in snap["emails"]) == ["feishu:user:u-b1", "feishu:user:u-b2"]
    assert "committed" not in snap["mail_commit"]
    assert fmi.get_batch_commit(vec_conn, snap["mail_commit"]["batch_id"]) is not None
    # Committed batch is NOW visible to research_library reader!
    vis_search = lib.mail("sales-notes", "search", "UNIQUE_MSG_ONE_ALPHA", None, None, None, 10, {"search_mode": "keyword"})
    assert len(vis_search["results"]) == 1
    # Messages marked committed and staging removed ONLY after batch commit!
    assert ledger.get_message("user", "u-b1")["status"] == "committed"
    assert ledger.get_message("user", "u-b2")["status"] == "committed"
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b1", "snapshot_entry") is None
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b2", "snapshot_entry") is None
    assert len(list((tmp_path / "state" / "research-images" / "queue").glob("*.json"))) == 1
    vec_conn.close()




def test_s2_r3_item7_dual_cursor_same_shift_completion_retains_uncovered_until_page1_sweep(
    tmp_path: Path,
) -> None:
    """S2 R3 Item 7 ('两个游标同班收尾'):
    When a shift starts with BOTH `top_resume_page_token` and `backfill_page_token` active,
    new mail arrives at page 1, and BOTH old top resume and deep backfill finish in the same
    shift without remaining top budget to sweep from page 1:
    - This shift MUST return `more_unfetched=True` and persist uncovered `top_target_floor_ms`;
    - The next shift sweeps from page 1 down to that persisted floor, catches the new top mail,
      clears the cursor, and returns `more_unfetched=False`.
    """
    fmi = _load_module("test_fmi_s2_r3_item7", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))

    t0 = 2_000_000_000_000
    minute = 60_000
    hour = 3_600_000
    old_wm = t0 - 10 * hour
    cand_wm = t0 - 1 * hour
    top_floor = t0 - 2 * hour
    bf_floor = old_wm - fmi.OVERLAP_48H_MS

    # Pre-seed BOTH active cursors at start of shift
    ledger.upsert_cursor(
        "user",
        "INBOX",
        watermark_internal_date_ms=old_wm,
        top_resume_page_token="top_p2",
        top_target_floor_ms=top_floor,
        backfill_page_token="bf_p2",
        backfill_target_floor_ms=bf_floor,
        candidate_new_watermark_ms=cand_wm,
    )

    ts_map = {
        "brand_new_top": t0 + 5 * minute,  # arrived on page 1 while resuming!
        "top_old_tail": top_floor - minute,  # ends old top resume on top_p2
        "bf_old_tail": bf_floor - minute,  # ends deep backfill on bf_p2
    }
    pages = {
        None: {"items": ["brand_new_top", "top_old_tail"], "has_more": False, "page_token": ""},
        "top_p2": {"items": ["top_old_tail"], "has_more": False, "page_token": ""},
        "bf_p2": {"items": ["bf_old_tail"], "has_more": False, "page_token": ""},
    }
    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.list_messages.side_effect = lambda _mb, **kw: pages[kw.get("page_token")]

    seen_s1: list[str] = []
    res1 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=old_wm,
        max_top_pages=1,
        max_backfill_pages=1,
        on_message_id=lambda mid: (seen_s1.append(mid), ts_map[mid])[1],
    )
    # Both cursors finished in the same shift, NEVER touching page 1 -> MUST remain uncovered!
    assert seen_s1 == ["top_old_tail", "bf_old_tail"]
    assert "brand_new_top" not in seen_s1
    assert res1["more_unfetched"] is True
    c1 = res1["cursor"]
    assert c1["backfill_page_token"] is None
    assert c1["top_resume_page_token"] is None
    assert c1["top_target_floor_ms"] is not None  # persisted uncovered state!
    assert c1["watermark_internal_date_ms"] == cand_wm

    # Next shift sweeps from page 1 down to persisted top_target_floor_ms -> catches brand_new_top!
    seen_s2: list[str] = []
    res2 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=old_wm,
        max_top_pages=2,
        max_backfill_pages=1,
        on_message_id=lambda mid: (seen_s2.append(mid), ts_map[mid])[1],
    )
    assert "brand_new_top" in seen_s2
    assert res2["more_unfetched"] is False
    c2 = res2["cursor"]
    assert c2["top_target_floor_ms"] is None
    assert c2["watermark_internal_date_ms"] == ts_map["brand_new_top"]




# ===========================================================================
# S2 Round 4 Tests (Items 1, 3, 4, 5, 6, 7)
# ===========================================================================












def test_s2_r4_item7_self_test_unsupported_backend_exits_nonzero_json_and_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R4 Item 7: All self-test failures (including `unsupported_backend` from env var or
    proxy descriptor) go through the SAME unified output & non-zero exit path in both JSON
    and text modes, displaying the fixed error code `unsupported_backend` in text mode.
    """
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r4_item7", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    args_stdin = SimpleNamespace(mail_proxy_stdin=True)
    bad_desc = {"uds_socket_path": "/tmp/fake.sock", "ingest_backend": "feishu_typo_mode"}

    # 1. JSON mode via proxy descriptor -> exit 1 & structured error_code
    cli.JSON_MODE = True
    with patch.object(sys, "stdin", io.StringIO(json.dumps(bad_desc) + "\n")):
        with pytest.raises(SystemExit) as exc_json:
            cli.cmd_self_test(args_stdin, cfg)
    assert exc_json.value.code == 1
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["ok"] is False
    assert out_json["backend"] == "feishu_typo_mode"
    assert out_json["checks"]["backend"]["error_code"] == "unsupported_backend"

    # 2. Text mode via proxy descriptor -> exit 1 & fixed error code (never `ERROR: unknown`)
    cli.JSON_MODE = False
    with patch.object(sys, "stdin", io.StringIO(json.dumps(bad_desc) + "\n")):
        with pytest.raises(SystemExit) as exc_txt:
            cli.cmd_self_test(args_stdin, cfg)
    assert exc_txt.value.code == 1
    out_txt = capsys.readouterr().out
    assert "[FAIL] backend: unsupported_backend" in out_txt
    assert "ERROR: unknown" not in out_txt

    # 3. Unknown mode from proxy descriptor stdin (text mode) -> exit 1 & fixed error code
    bad_desc2 = {"uds_socket_path": "/tmp/fake.sock", "ingest_backend": "bogus_proxy_mode"}
    with patch.object(sys, "stdin", io.StringIO(json.dumps(bad_desc2) + "\n")):
        with pytest.raises(SystemExit) as exc_proxy:
            cli.cmd_self_test(args_stdin, cfg)
    assert exc_proxy.value.code == 1
    out_proxy = capsys.readouterr().out
    assert "backend: bogus_proxy_mode" in out_proxy
    assert "[FAIL] backend: unsupported_backend" in out_proxy


# ---------------------------------------------------------------------------
# 10. Step 2 Round 5 Regression Tests (2026-11-28 decision + Items 3a/3b/3d/3e/3f)
# ---------------------------------------------------------------------------


def test_s2_r5_item3a_prepare_to_save_get_finalize_end_to_end_personal_mail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R5 Item 3a: Full flow prepare -> output/save -> output/get -> output/finalize
    succeeds cleanly for a Feishu personal-mailbox batch because `_bound_inputs` reads by date
    without execution-ID restrictions."""
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))

    mdi = _load_module("test_mdi_s2_r5_item3a", SCRIPTS_DIR / "market_digest_inputs.py")
    mdo = _load_module("test_mdo_s2_r5_item3a", SCRIPTS_DIR / "market_digest_outputs.py")
    cli = _load_module("test_cli_s2_r5_item3a", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    # Initialize vectors.db (provides `chunks` + `email_batch_commits`)
    vconn = cli.init_feishu_db()
    batch_id = "batch_r5_3a_ok"
    fmi.record_batch_commit(
        vconn,
        batch_id=batch_id,
        ingest_backend="feishu_mail",
        bound_provider_account_id="ou_r5_3a",
        bound_auth_epoch=2,
        date_str="2026-11-28",
        period="AM",
        commit=True,
    )
    vconn.close()

    state_root = tmp_path / "input_state"
    body_root = tmp_path / "body_state"
    memory_dir = tmp_path / "market_memory"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    # Write committed formal digest JSON produced by a Feishu personal-mailbox shift
    digest_json = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"
    digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": batch_id},
                "emails": [
                    {
                        "id": "feishu:user:r5-3a-1",
                        "from": "analyst@gs.com",
                        "subject": "GS Semi Morning Note",
                        "body": "HBM4 ramp on schedule for 2H26.",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                        "source_account_id": "ou_r5_3a",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
    )
    now_hkt = datetime(2026, 11, 28, 9, 0, tzinfo=_tz(timedelta(hours=8)))
    exec_id = str(uuid.uuid4())

    def _stub_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        if any("tmtb" in str(a) for a in argv):
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "count": 0, "new_count": 0, "docs": [], "pending_snippets": []}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=None,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=digest_json.read_text(encoding="utf-8"),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=None,
            still_running=False,
        )

    # 1. Prepare binds execution_id to the Feishu personal-mail batch
    prep_res = mdi.prepare_execution_inputs(
        prep_cfg,
        "AM",
        exec_id,
        now=now_hkt,
        runner=_stub_runner,
        mail_bundle=None,
    )
    assert prep_res["ok"] is True
    assert prep_res["preparation_status"] in ("ready", "ready_degraded")
    assert prep_res["authoritative_date"] == "2026-11-28"

    # 2. output/save -> output/get -> output/finalize all succeed through `_bound_inputs`!
    out_cfg = mdo.OutputConfig(
        input_state_root=state_root,
        body_state_root=body_root,
        market_memory_dir=memory_dir,
        index_db_path=cli.DB_PATH,
        embedding_model="gemini-embedding-2-preview",
    )
    md_body = (
        "# \U0001f4ca \u5e02\u573a\u6668\u62a5 \u2014 2026-11-28\n\n"
        "## \U0001f525 \u6838\u5fc3\u89c2\u70b9\n"
        "- GS: HBM4 ramp on schedule for 2H26.\n\n"
        "## \U0001f4dd \u6765\u6e90\n"
        "- GS Semi Morning Note (analyst@gs.com)\n"
    )
    saved = mdo.save_output(out_cfg, exec_id, "AM", md_body)
    assert saved["ok"] is True, saved
    body_sha = saved["body_sha256"]

    fetched = mdo.get_output(out_cfg, exec_id, "AM", include_body=True)
    assert fetched["ok"] is True, fetched
    assert fetched["body_sha256"] == body_sha
    assert "HBM4 ramp" in fetched["markdown"]

    def _embedder(texts: list[str], _model: str) -> list[list[float]]:
        return [[0.25, 0.5, 0.75] for _ in texts]

    finalized = mdo.finalize_output(out_cfg, exec_id, "AM", body_sha, embedder=_embedder)
    assert finalized["ok"] is True, finalized
    assert finalized["code"] == "finalized"
    assert (memory_dir / "2026-11-28.md").is_file()




def test_s2_r5_item3d_commit_after_funda_and_image_queue_and_uncommitted_json_not_merged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R5 Item 3d:
    1. `email_batch_commits` is written strictly AFTER `funda-ai` archiving and live image queue
       publishing (if crash happens right before `record_batch_commit`, `email_batch_commits` is
       empty while `funda-ai`/queue/JSON may exist, and readers see 0 committed rows).
    2. Both `cmd_digest` and `cmd_catchup_feishu` refuse to merge an uncommitted prior JSON whose
       `mail_commit.batch_id` is absent from `email_batch_commits`."""
    from datetime import timezone as _tz
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r5_item3d", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    # Part 1: Verify exact ordering via event trace inside `_commit_feishu_production_batch`
    events: list[str] = []
    orig_capture = funda_ai.Store.capture
    orig_queue = cli.queue_feishu_sales_images
    orig_record_commit = fmi.record_batch_commit

    def _traced_capture(
        self_store: Any,
        mail: Any,
        raw: Any = None,
        received_at: Any = None,
        *,
        enqueue_images: bool = True,
    ) -> Any:
        events.append("funda_archive")
        return orig_capture(self_store, mail, raw=raw, received_at=received_at, enqueue_images=enqueue_images)

    def _traced_queue(email: Any, date_str: str) -> Any:
        events.append("image_queue_publish")
        return orig_queue(email, date_str)

    def _traced_commit(
        conn: sqlite3.Connection,
        *,
        batch_id: str,
        ingest_backend: str,
        bound_provider_account_id: str = "",
        bound_auth_epoch: int = 0,
        execution_id: str = "",
        date_str: str = "",
        period: str = "",
        snapshot_published: bool | int = True,
        commit: bool = True,
    ) -> None:
        events.append("batch_commit_record")
        return orig_record_commit(
            conn,
            batch_id=batch_id,
            ingest_backend=ingest_backend,
            bound_provider_account_id=bound_provider_account_id,
            bound_auth_epoch=bound_auth_epoch,
            execution_id=execution_id,
            date_str=date_str,
            period=period,
            snapshot_published=snapshot_published,
            commit=commit,
        )

    funda_detail = _make_feishu_detail(
        message_id="m-funda",
        internal_date_ms=now_ms,
        sender="fundaai@substack.com",
        subject="Funda Order Test",
        body_text="FUNDA_ORDER_BODY_3D macro view",
        smtp_message_id="<funda-order-3d@substack.com>",
    )
    sales_detail = _make_feishu_detail(
        message_id="m-sales",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="Sales Order Test",
        body_text="SALES_ORDER_BODY_3D semi check",
        smtp_message_id="<sales-order-3d@gs.com>",
        html_body='<html><body><img src="cid:ord1" width="300" height="200"/></body></html>',
        inline_png_cid="ord1",
        inline_png_bytes=_make_png_bytes(),
    )
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = str(uuid.uuid4())
    proxy.ingest_backend = "feishu_mail"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.bound_provider_account_id = "ou_3d"
    proxy.bound_auth_epoch = 1
    proxy.check_epoch.return_value = None
    proxy.list_messages.return_value = {"items": ["m-funda", "m-sales"], "has_more": False, "page_token": ""}
    proxy.get_message.side_effect = lambda _mb, mid: funda_detail if mid == "m-funda" else sales_detail

    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com", "substack.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    with (
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(funda_ai.Store, "capture", create_autospec(funda_ai.Store.capture, side_effect=_traced_capture)),
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, side_effect=_traced_queue)),
        patch.object(fmi, "record_batch_commit", create_autospec(fmi.record_batch_commit, side_effect=_traced_commit)),
    ):
        cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg,
            date_str=today_hkt,
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    assert "funda_archive" in events
    assert "image_queue_publish" in events
    assert "batch_commit_record" in events
    assert events.index("funda_archive") < events.index("batch_commit_record")
    assert events.index("image_queue_publish") < events.index("batch_commit_record")
    vec_conn.close()

    # Part 2: Uncommitted prior JSON is ignored by BOTH `cmd_digest` AND `cmd_catchup_feishu`!
    pm_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    uncommitted_pm = {
        "ok": True,
        "status": "emails_fetched",
        "date": today_hkt,
        "period": "PM",
        "raw_chunks_indexed": 5,
        "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": "never_committed_batch_3d"},
        "emails": [
            {"id": "feishu:user:ghost-uncommitted", "from": "a@gs.com", "subject": "Ghost", "body": "DO_NOT_MERGE_GHOST"}
        ],
    }
    pm_file.write_text(json.dumps(uncommitted_pm), encoding="utf-8")
    desc = {
        "schema_version": 2,
        "execution_id": str(uuid.uuid4()),
        "ingest_backend": "feishu_mail",
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "uds_socket_path": "/tmp/fake-3d.sock",
        "session_secret": "s",
        "has_user_mailbox": True,
        "has_public_mailbox": False,
        "bound_provider_account_id": "ou_3d",
        "bound_auth_epoch": 1,
    }
    fresh_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fresh_proxy.execution_id = desc["execution_id"]
    fresh_proxy.ingest_backend = "feishu_mail"
    fresh_proxy.mode = "user_only"
    fresh_proxy.run_mode = "production"
    fresh_proxy.production_source = "feishu_mail"
    fresh_proxy.shadow_source = None
    fresh_proxy.has_user_mailbox = True
    fresh_proxy.has_public_mailbox = False
    fresh_proxy.bound_provider_account_id = "ou_3d"
    fresh_proxy.bound_auth_epoch = 1
    fresh_proxy.check_epoch.return_value = None
    fresh_proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}

    cli.JSON_MODE = True
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fresh_proxy)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok"})),
    ):
        cli.cmd_catchup_feishu(SimpleNamespace(period="PM", mail_proxy_stdin=True), cfg)
    cu_res = json.loads(capsys.readouterr().out)
    assert cu_res.get("skipped_prior_reason") == "uncommitted_mail_batch"
    assert cu_res["caught_up_count"] == 0

    # Also verify `cmd_digest` with a fresh email does NOT merge the uncommitted ghost entry!
    fresh_proxy.list_messages.side_effect = (
        lambda mb, *_a, **_kw: {"items": ["pm-fresh-1"] if mb == "user" else [], "has_more": False, "page_token": ""}
    )
    fresh_proxy.get_message.return_value = _make_feishu_detail(
        message_id="pm-fresh-1",
        internal_date_ms=now_ms + 5000,
        sender="analyst@gs.com",
        subject="Fresh PM Note",
        body_text="FRESH_PM_ONLY_3D",
        smtp_message_id="<fresh-pm-3d@gs.com>",
    )
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fresh_proxy)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok"})),
    ):
        cli.cmd_digest(SimpleNamespace(period="PM", hours=12, no_index=False, mail_proxy_stdin=True), cfg)
    dig_res = json.loads(capsys.readouterr().out)
    assert dig_res["ok"] is True
    pm_after = json.loads(pm_file.read_text(encoding="utf-8"))
    assert [e["id"] for e in pm_after["emails"]] == ["feishu:user:pm-fresh-1"]
    assert "DO_NOT_MERGE_GHOST" not in pm_file.read_text(encoding="utf-8")




def test_s2_r5_item3f_self_test_empty_bad_proxy_and_corrupt_config_unified_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R5 Item 3f: `self-test` routes empty proxy descriptor stdin, invalid proxy descriptor
    JSON, AND corrupt `config.json` through the unified JSON/text output path with non-zero exit."""
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r5_item3f", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.CONFIG_PATH = tmp_path / "config.json"

    # Case 1: Corrupt config.json via `main()` in JSON and text modes
    cli.CONFIG_PATH.write_text("{corrupt json!!!", encoding="utf-8")
    with patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test"]):
        with pytest.raises(SystemExit) as exc_cfg_json:
            cli.main()
    assert exc_cfg_json.value.code == 1
    out_cfg_json = json.loads(capsys.readouterr().out)
    assert out_cfg_json["ok"] is False
    assert out_cfg_json["checks"]["config"]["error_code"] == "config_invalid_json"

    with patch.object(sys, "argv", ["market_digest_cli.py", "self-test"]):
        with pytest.raises(SystemExit) as exc_cfg_txt:
            cli.main()
    assert exc_cfg_txt.value.code == 1
    out_cfg_txt = capsys.readouterr().out
    assert "[FAIL] config: config_invalid_json" in out_cfg_txt

    # Write valid config.json for proxy descriptor tests
    cli.CONFIG_PATH.write_text(
        json.dumps(
            {
                "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
                "embedding": {"model": "gemini-embedding-2-preview"},
            }
        ),
        encoding="utf-8",
    )

    # Case 2: Empty `--mail-proxy-stdin` (JSON & text)
    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("")),
    ):
        with pytest.raises(SystemExit) as exc_empty_json:
            cli.main()
    assert exc_empty_json.value.code == 1
    out_empty_json = json.loads(capsys.readouterr().out)
    assert out_empty_json["ok"] is False
    assert out_empty_json["checks"]["mail_proxy_descriptor"]["error_code"] == "missing_mail_proxy_descriptor"

    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("   \n")),
    ):
        with pytest.raises(SystemExit) as exc_empty_txt:
            cli.main()
    assert exc_empty_txt.value.code == 1
    assert "[FAIL] mail_proxy_descriptor: missing_mail_proxy_descriptor" in capsys.readouterr().out

    # Case 3: Malformed JSON in `--mail-proxy-stdin` (JSON & text)
    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("{bad-proxy-json\n")),
    ):
        with pytest.raises(SystemExit) as exc_bad_json:
            cli.main()
    assert exc_bad_json.value.code == 1
    out_bad_json = json.loads(capsys.readouterr().out)
    assert out_bad_json["ok"] is False
    assert out_bad_json["checks"]["mail_proxy_descriptor"]["error_code"] == "malformed_mail_proxy_descriptor"

    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("[1, 2, 3]\n")),
    ):
        with pytest.raises(SystemExit) as exc_bad_txt:
            cli.main()
    assert exc_bad_txt.value.code == 1
    assert "[FAIL] mail_proxy_descriptor: malformed_mail_proxy_descriptor" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 11. Step 2 Round 6 Regression Tests (Items 2, 3, 4, 5, 7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s2_r6_item2_tool_prepare_reuses_batch_after_disconnect_and_saves_finalizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R6 Item 2:
    1. `market_digest_inputs` tool (`action='prepare'`) checks & binds any reusable same-day
       same-period batch BEFORE requesting a Feishu mail token.
    2. After the owner disconnects Feishu mail, a new automation execution calling `prepare`
       via the tool still binds the reusable batch, reads stored research data, saves draft
       output, reads it back, and finalizes output without calling `build_market_digest_mail_bundle`.
    3. For a period with NO reusable batch yet, `prepare` discovers `mail_fetch_required`,
       requests the Feishu token, and refuses when disconnected.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_1 = str(uuid.uuid4())
    exec_2 = str(uuid.uuid4())
    exec_3_pm = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "adm-secret-r6")

    mdi = _load_module("test_mdi_s2_r6_item2", SCRIPTS_DIR / "market_digest_inputs.py")
    mdo = _load_module("test_mdo_s2_r6_item2", SCRIPTS_DIR / "market_digest_outputs.py")
    bridge_mod = _mdi_routes_mod
    cli = _load_module("test_cli_s2_r6_item2", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    vconn = cli.init_feishu_db()
    batch_id = f"{today_hkt}_AM_r6_item2"
    fmi.record_batch_commit(
        vconn,
        batch_id=batch_id,
        ingest_backend="feishu_mail",
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    vconn.close()

    state_root = tmp_path / "input_state"
    body_root = tmp_path / "body_state"
    memory_dir = tmp_path / "market_memory"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    digest_json = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": batch_id},
                "emails": [
                    {
                        "id": "feishu:user:r6-i2-1",
                        "from": "analyst@gs.com",
                        "subject": "GS Reusable Research Note",
                        "body": "REUSABLE_RESEARCH_BODY_R6_ITEM2",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
    )
    prep_cfg_path = tmp_path / "prepare_config.json"
    prep_cfg_path.write_text("{}", encoding="utf-8")

    def _seed_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        if any("tmtb" in str(a) for a in argv):
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "count": 0, "new_count": 0, "docs": [], "pending_snippets": []}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=None,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=digest_json.read_text(encoding="utf-8"),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=None,
            still_running=False,
        )

    # Step A: Exec 1 prepares the AM batch cleanly
    res1 = mdi.prepare_execution_inputs(
        prep_cfg,
        "AM",
        exec_1,
        now=now_hkt,
        runner=_seed_runner,
    )
    assert res1["ok"] is True and res1["usable"] is True

    # Wire real ResearchDataBridge handlers to the tool's `_post_json`
    bridge = _make_market_digest_routes(
        monkeypatch,
        state_root=state_root,
        prepare_config=prep_cfg_path,
        backend_internal_url="http://backend.local",
        admin_token="adm-secret-r6",
    )

    def _bridge_call_prepare(
        config: Any,
        period: str,
        execution_id: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
            host_env_file: Any = None,
    ) -> dict[str, Any]:
        return mdi.prepare_execution_inputs(
            config,
            period,
            execution_id,
            now=now_hkt,
            runner=_seed_runner,
            mail_bundle=mail_bundle,
            backend_base_url=backend_base_url,
            admin_token=admin_token,
            reuse_only=reuse_only,
        )

    async def _route_to_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        _ = timeout
        with (
            patch.object(
                bridge_mod,
                "_load_market_digest_prepare_config",
                create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg),
            ),
            patch.object(
                bridge_mod,
                "_call_prepare_execution_inputs",
                create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call_prepare),
            ),
        ):
            if path == md_tools._PREPARE_PATH:
                return await bridge.handle_prepare(dict(body))
            if path == md_tools._READ_PATH:
                return await bridge.handle_read(dict(body))
        return 404, {"ok": False, "code": "not_found"}

    tools = md_tools.create_market_digest_tools()
    md_tool = tools[0]
    ident_2 = _sample_owner_identity(owner_id, exec_2)
    ident_3 = _sample_owner_identity(owner_id, exec_3_pm)

    # Step B & C: Owner is DISCONNECTED (build_market_digest_mail_bundle raises MailExchangeError).
    # New execution `exec_2` calls tool prepare(AM) -> reuses existing batch WITHOUT calling bundle builder!
    disconnected_bundle_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        side_effect=md_mail.MailExchangeError("feishu_mail_auth_unavailable", "Owner disconnected."),
    )
    with (
        patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident_2)),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep2_out = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep2_out["ok"] is True, prep2_out
        assert prep2_out["usable"] is True
        assert prep2_out["reused"] is True
        assert prep2_out["batch_id"] == f"AM/{today_hkt}"
        assert disconnected_bundle_mock.call_count == 0

        read2_out = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "read"}, config={"configurable": {}})
        )
        assert read2_out["ok"] is True, read2_out
        assert "REUSABLE_RESEARCH_BODY_R6_ITEM2" in read2_out["text"]

    # Save -> Get -> Finalize using `exec_2` binding succeeds end-to-end!
    out_cfg = mdo.OutputConfig(
        input_state_root=state_root,
        body_state_root=body_root,
        market_memory_dir=memory_dir,
        index_db_path=cli.DB_PATH,
        embedding_model="gemini-embedding-2-preview",
    )
    body_text = (
        f"# \U0001f4ca \u5e02\u573a\u6668\u62a5 \u2014 {today_hkt}\n\n"
        "## \U0001f525 \u6838\u5fc3\u89c2\u70b9\n"
        "- GS Reusable Research Note: HBM4 ramp on schedule.\n\n"
        "## \U0001f4dd \u6765\u6e90\n"
        "- GS Reusable Research Note (analyst@gs.com)\n"
    )
    save_res = mdo.save_output(out_cfg, exec_2, "AM", body_text)
    assert save_res["ok"] is True, save_res
    body_sha = save_res["body_sha256"]
    get_res = mdo.get_output(out_cfg, exec_2, "AM", include_body=True)
    assert get_res["ok"] is True and "HBM4" in get_res["markdown"], get_res

    def _embedder(texts: list[str], _model: str) -> list[list[float]]:
        return [[0.25, 0.5, 0.75] for _ in texts]

    fin_res = mdo.finalize_output(out_cfg, exec_2, "AM", body_sha, embedder=_embedder)
    assert fin_res["ok"] is True and fin_res["code"] == "finalized", fin_res
    assert (memory_dir / f"{today_hkt}.md").is_file()

    # Step D: PM shift has NO reusable batch -> reuse check returns mail_fetch_required ->
    # tool calls build_market_digest_mail_bundle -> disconnected error refuses fetch!
    with (
        patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident_3)),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep3_out = json.loads(
            await md_tool.ainvoke({"period": "PM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep3_out["ok"] is False
        assert prep3_out["code"] == "feishu_mail_auth_unavailable"
        assert disconnected_bundle_mock.call_count == 1


def test_s2_r6_item3_committed_prior_snapshot_preserved_across_interrupted_incremental_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R6 Item 3:
    1. New snapshot does NOT overwrite the prior committed snapshot before `email_batch_commits`
       is persisted; interrupting after writing candidate snapshot and before `record_batch_commit`
       leaves the prior committed snapshot intact, and restart rebuilds a snapshot containing
       BOTH prior committed and new emails.
    2. Even if formal JSON WAS replaced on disk before `email_batch_commits` was written
       (simulated crash after JSON replace, before commit record), `_load_committed_prior_snapshot`
       rejects the uncommitted JSON and recovers the prior committed emails from the committed
       backup so restart rebuilds a snapshot containing ALL previously committed + new emails.
    """
    from datetime import timezone as _tz
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r6_item3", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    detail_1 = _make_feishu_detail(
        message_id="m1",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="Batch 1 Committed Note",
        body_text="BATCH_1_COMMITTED_BODY_ALPHA",
        smtp_message_id="<r6-i3-1@gs.com>",
    )
    detail_2 = _make_feishu_detail(
        message_id="m2",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="Batch 2 Incremental Note",
        body_text="BATCH_2_INCREMENTAL_BODY_BETA",
        smtp_message_id="<r6-i3-2@gs.com>",
    )
    detail_3 = _make_feishu_detail(
        message_id="m3",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="Batch 3 Incremental Note",
        body_text="BATCH_3_INCREMENTAL_BODY_GAMMA",
        smtp_message_id="<r6-i3-3@gs.com>",
    )

    def _make_proxy(items: list[str], detail_map: dict[str, dict[str, Any]]) -> Any:
        p = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        p.execution_id = str(uuid.uuid4())
        p.ingest_backend = "feishu_mail"
        p.mode = "user_only"
        p.run_mode = "production"
        p.has_user_mailbox = True
        p.has_public_mailbox = False
        p.check_epoch.return_value = None
        p.list_messages.return_value = {"items": items, "has_more": False, "page_token": ""}
        p.get_message.side_effect = lambda _mb, mid: detail_map[mid]
        return p

    vec_conn = cli.init_db()
    # Batch 1 commits E1 normally
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        cli._run_feishu_production_mailboxes(
            proxy=_make_proxy(["m1"], {"m1": detail_1}),
            mailboxes=["user"],
            config=cfg,
            date_str=today_hkt,
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    snap_after_b1 = json.loads(out_file.read_text(encoding="utf-8"))
    assert [e["id"] for e in snap_after_b1["emails"]] == ["feishu:user:m1"]
    b1_id = snap_after_b1["mail_commit"]["batch_id"]
    assert fmi.get_batch_commit(vec_conn, b1_id) is not None

    # Batch 2 (incremental) interrupts AFTER candidate snapshot is written, BEFORE record_batch_commit
    def _crash_before_commit(point: str) -> None:
        if point == "after_candidate_snapshot_before_batch_commit":
            raise RuntimeError("crash after candidate snapshot before commit record")

    prior_e, prior_c, _ = cli._load_committed_prior_snapshot(out_file, vec_conn)
    assert [e["id"] for e in prior_e] == ["feishu:user:m1"]
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        with pytest.raises(RuntimeError, match="crash after candidate snapshot before commit record"):
            cli._run_feishu_production_mailboxes(
                proxy=_make_proxy(["m2"], {"m2": detail_2}),
                mailboxes=["user"],
                config=cfg,
                date_str=today_hkt,
                period="AM",
                out_file=out_file,
                prior_emails=prior_e,
                prior_chunks=prior_c,
                vec_conn=vec_conn,
                inject_fault_fn=_crash_before_commit,
            )

    # Prior committed formal JSON was NOT overwritten!
    snap_after_crash = json.loads(out_file.read_text(encoding="utf-8"))
    assert snap_after_crash["mail_commit"]["batch_id"] == b1_id
    assert [e["id"] for e in snap_after_crash["emails"]] == ["feishu:user:m1"]

    # Restart via cmd_catchup_feishu -> replays staged m2 AND retains committed m1!
    vec_conn.close()
    proxy_restart_2 = _make_proxy([], {"m2": detail_2})
    proxy_desc_json = json.dumps({
        "uds_socket_path": "/tmp/fake-r6-i3.sock",
        "ingest_backend": "feishu_mail",
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "has_user_mailbox": True,
        "has_public_mailbox": False,
    })
    with (
        patch.object(sys, "stdin", io.StringIO(proxy_desc_json + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy_restart_2)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "ok", "indexed": 0})),
    ):
        cli.cmd_catchup_feishu(SimpleNamespace(period="AM", mail_proxy_stdin=True), cfg)
    _ = capsys.readouterr()

    snap_after_b2 = json.loads(out_file.read_text(encoding="utf-8"))
    assert sorted(e["id"] for e in snap_after_b2["emails"]) == ["feishu:user:m1", "feishu:user:m2"]
    b2_id = snap_after_b2["mail_commit"]["batch_id"]
    vec_conn = cli.init_db()
    assert fmi.get_batch_commit(vec_conn, b2_id) is not None

    # Part 2: Simulate "替换 JSON 后、写提交记录前中断":
    # Stage m3 (in_progress) and overwrite formal out_file with uncommitted Batch 3 JSON before commit record!
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        with pytest.raises(RuntimeError, match="crash after candidate snapshot before commit record"):
            cli._run_feishu_production_mailboxes(
                proxy=_make_proxy(["m3"], {"m3": detail_3}),
                mailboxes=["user"],
                config=cfg,
                date_str=today_hkt,
                period="AM",
                out_file=out_file,
                prior_emails=snap_after_b2["emails"],
                prior_chunks=snap_after_b2["raw_chunks_indexed"],
                vec_conn=vec_conn,
                inject_fault_fn=_crash_before_commit,
            )
    # Force-overwrite formal out_file with an uncommitted JSON (simulating crash after JSON replace, before commit)
    out_file.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "raw_chunks_indexed": 99,
                "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": "uncommitted_replaced_b3"},
                "emails": [{"id": "feishu:user:ghost-uncommitted", "from": "a@gs.com", "subject": "Ghost", "body": "GHOST"}],
            }
        ),
        encoding="utf-8",
    )
    # `_load_committed_prior_snapshot` MUST reject the uncommitted out_file AND recover committed [m1, m2]!
    rec_emails, _rec_chunks, rec_err = cli._load_committed_prior_snapshot(out_file, vec_conn)
    assert rec_err is None
    assert sorted(e["id"] for e in rec_emails) == ["feishu:user:m1", "feishu:user:m2"]
    vec_conn.close()

    # Restart via cmd_catchup_feishu -> rebuilt snapshot contains ALL THREE (m1, m2, m3) and NO ghost!
    proxy_restart_3 = _make_proxy([], {"m3": detail_3})
    with (
        patch.object(sys, "stdin", io.StringIO(proxy_desc_json + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy_restart_3)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "ok", "indexed": 0})),
    ):
        cli.cmd_catchup_feishu(SimpleNamespace(period="AM", mail_proxy_stdin=True), cfg)
    _ = capsys.readouterr()

    snap_after_b3 = json.loads(out_file.read_text(encoding="utf-8"))
    assert sorted(e["id"] for e in snap_after_b3["emails"]) == [
        "feishu:user:m1",
        "feishu:user:m2",
        "feishu:user:m3",
    ]


def test_s2_r6_item4_sales_domain_whitelist_boundary_matching_and_empty_rejects() -> None:
    """S2 R6 Item 4:
    1. Parses email addresses from `From`, `X-Original-From`, and `Reply-To` and enforces
       exact domain-boundary matching (`@example.com` or subdomain `@sub.example.com`).
    2. Rejects substring matches in domains or display names (`evilgs.com`, `gs.com.evil.org`,
       `"gs.com Desk" <attacker@evil.com>`, `"analyst@gs.com" <attacker@evil.com>`).
    3. Empty whitelist rejects normal sell-side mail while preserving `funda-ai` routing.
    """
    fmi = _load_module("test_fmi_s2_r6_item4", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    domains = ["gs.com", "@morganstanley.com"]

    # Positive matches across all three headers (exact + subdomain + case-insensitive)
    assert fmi.matches_sales_domains({"from": "Analyst <analyst@gs.com>"}, domains) is True
    assert fmi.matches_sales_domains({"from": "DESK@RESEARCH.GS.COM"}, domains) is True
    assert (
        fmi.matches_sales_domains(
            {"from": "fwd@internal.local", "_x_original_from": '"MS Asia" <note@equity.morganstanley.com>'},
            domains,
        )
        is True
    )
    assert (
        fmi.matches_sales_domains(
            {"from": "fwd@internal.local", "_reply_to": "other@noise.org, Sales <sales@gs.com>"},
            domains,
        )
        is True
    )

    # Substring / display-name spoofing MUST be rejected
    assert fmi.matches_sales_domains({"from": "attacker@evilgs.com"}, domains) is False
    assert fmi.matches_sales_domains({"from": "attacker@gs.com.evil.org"}, domains) is False
    assert fmi.matches_sales_domains({"from": '"gs.com Research" <attacker@evil.com>'}, domains) is False
    assert fmi.matches_sales_domains({"from": '"analyst@gs.com" <attacker@evil.com>'}, domains) is False
    assert fmi.matches_sales_domains({"from": "gs.com@evil.com"}, domains) is False
    assert (
        fmi.matches_sales_domains(
            {
                "from": "spam@evil.com",
                "_x_original_from": '"morganstanley.com" <x@notms.com>',
                "_reply_to": "fake@mygs.com",
            },
            domains,
        )
        is False
    )

    # Empty whitelist rejects normal sell-side mail, but preserves `funda-ai` classification
    normal_mail = {"from": "analyst@gs.com", "subject": "GS Semi Note"}
    funda_mail = {"from": "fundaai@substack.com", "subject": "Funda AI Daily"}
    assert fmi.matches_sales_domains(normal_mail, []) is False
    assert fmi.matches_sales_domains(normal_mail, ["", "   "]) is False
    assert (
        fmi.classify_feishu_mail(
            normal_mail,
            mailbox_key="user",
            domains=[],
            is_funda_fn=lambda _m: False,
        )
        is None
    )
    assert (
        fmi.classify_feishu_mail(
            normal_mail,
            mailbox_key="public",
            domains=[],
            is_funda_fn=lambda _m: False,
        )
        is None
    )
    assert (
        fmi.classify_feishu_mail(
            funda_mail,
            mailbox_key="user",
            domains=[],
            is_funda_fn=lambda _m: True,
        )
        == "funda-ai"
    )
    assert (
        fmi.classify_feishu_mail(
            funda_mail,
            mailbox_key="public",
            domains=[],
            is_funda_fn=lambda _m: True,
        )
        == "funda-ai"
    )




def test_s2_r6_item7_self_test_invalid_utf8_and_null_sections_unified_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R6 Item 7: `self-test` with invalid UTF-8 bytes in `config.json` OR valid JSON with
    `sections: null` both go through the unified fixed error output and exit code 1 (both JSON
    and text modes; zero uncaught `UnicodeDecodeError` or `TypeError`)."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r6_item7", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.CONFIG_PATH = tmp_path / "config.json"
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Case 1: Invalid UTF-8 bytes in config.json (JSON & text)
    cli.CONFIG_PATH.write_bytes(b"\xff\xfe\x80\x81not-valid-utf8")
    with patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test"]):
        with pytest.raises(SystemExit) as exc_utf8_json:
            cli.main()
    assert exc_utf8_json.value.code == 1
    out_utf8_json = json.loads(capsys.readouterr().out)
    assert out_utf8_json["ok"] is False
    assert out_utf8_json["checks"]["config"]["ok"] is False
    assert out_utf8_json["checks"]["config"]["error_code"] == "config_invalid_utf8"

    with patch.object(sys, "argv", ["market_digest_cli.py", "self-test"]):
        with pytest.raises(SystemExit) as exc_utf8_txt:
            cli.main()
    assert exc_utf8_txt.value.code == 1
    assert "[FAIL] config: config_invalid_utf8" in capsys.readouterr().out

    # Case 2: Valid JSON with `"sections": null` (JSON & text)
    cli.CONFIG_PATH.write_text(
        json.dumps(
            {
                "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
                "embedding": {"model": "gemini-embedding-2-preview"},
                "sections": None,
            }
        ),
        encoding="utf-8",
    )
    with patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test"]):
        with pytest.raises(SystemExit) as exc_null_json:
            cli.main()
    assert exc_null_json.value.code == 1
    out_null_json = json.loads(capsys.readouterr().out)
    assert out_null_json["ok"] is False
    assert out_null_json["checks"]["config"]["ok"] is False
    assert out_null_json["checks"]["config"]["error_code"] == "config_invalid_schema"

    with patch.object(sys, "argv", ["market_digest_cli.py", "self-test"]):
        with pytest.raises(SystemExit) as exc_null_txt:
            cli.main()
    assert exc_null_txt.value.code == 1
    assert "[FAIL] config: config_invalid_schema" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_cutover_item1_reuse_only_reuses_persisted_mail_missing_tmtb_after_owner_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cutover Item 1 (`market_digest_inputs.py:3338`):
    1. A persisted mail batch that only lacks TMTB (`phase == 'digest_finished'` or
       `phase == 'tmtb_claimed'`) is NOT misclassified as `mail_fetch_required` under `reuse_only=True`.
    2. After the owner disconnects Feishu mail, `prepare` (both bound retry and new execution via
       `market_digest_inputs` tool) is NOT blocked by token acquisition failure: it reuses the
       persisted mail batch, marks missing TMTB as degraded/missing, and serves stored mail on read.
    3. A genuinely unpersisted Feishu `digest_claimed` batch still returns `mail_fetch_required`.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_bound_am = str(uuid.uuid4())
    exec_new_am = str(uuid.uuid4())
    exec_bound_pm = str(uuid.uuid4())
    exec_unpersisted = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "adm-secret-cutover-i1")

    mdi = _load_module("test_mdi_cutover_i1", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _mdi_routes_mod
    cli = _load_module("test_cli_cutover_i1", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    vconn = cli.init_feishu_db()
    am_batch_id = f"{today_hkt}_AM_cutover_i1"
    pm_batch_id = f"{today_hkt}_PM_cutover_i1"
    fmi.record_batch_commit(
        vconn,
        batch_id=am_batch_id,
        ingest_backend="feishu_mail",
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    fmi.record_batch_commit(
        vconn,
        batch_id=pm_batch_id,
        ingest_backend="feishu_mail",
        date_str=today_hkt,
        period="PM",
        commit=True,
    )
    vconn.close()

    state_root = tmp_path / "input_state"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    am_digest_json = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    am_digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": am_batch_id},
                "emails": [
                    {
                        "id": "feishu:user:cutover-i1-am",
                        "from": "analyst@gs.com",
                        "subject": "AM Persisted Mail Waiting Only On TMTB",
                        "body": "PERSISTED_AM_MAIL_BODY_NO_TMTB",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pm_digest_json = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    pm_digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "PM",
                "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": pm_batch_id},
                "emails": [
                    {
                        "id": "feishu:user:cutover-i1-pm",
                        "from": "analyst@ms.com",
                        "subject": "PM Persisted Mail After TMTB Claim Crash",
                        "body": "PERSISTED_PM_MAIL_BODY_TMTB_CLAIMED",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
    )
    prep_cfg_path = tmp_path / "prepare_config.json"
    prep_cfg_path.write_text("{}", encoding="utf-8")

    # Seed Case A (AM): persisted mail in `phase="digest_finished"` (TMTB not claimed yet)
    am_attempt = mdi._new_attempt(prep_cfg, "AM", today_hkt, now_hkt)
    am_attempt["mail_production_source"] = "feishu_mail"
    mdi._attach_state(am_attempt, state_root)
    am_doc = json.loads(am_digest_json.read_text(encoding="utf-8"))
    mdi._accept_mail_metadata(
        am_attempt,
        outcome="emails_fetched",
        authoritative_date=today_hkt,
        emails=am_doc["emails"],
        funda_ingestion=None,
        image_ingestion=None,
    )
    assert am_attempt["phase"] == "digest_finished"
    mdi._persist(state_root, am_attempt)
    mdi._bind_attempt(state_root, exec_bound_am, "AM", am_attempt)

    # Seed Case B (PM): persisted mail in `phase="tmtb_claimed"` (TMTB claimed & exited with no output)
    pm_attempt = mdi._new_attempt(prep_cfg, "PM", today_hkt, now_hkt)
    pm_attempt["mail_production_source"] = "feishu_mail"
    mdi._attach_state(pm_attempt, state_root)
    pm_doc = json.loads(pm_digest_json.read_text(encoding="utf-8"))
    mdi._accept_mail_metadata(
        pm_attempt,
        outcome="emails_fetched",
        authoritative_date=today_hkt,
        emails=pm_doc["emails"],
        funda_ingestion=None,
        image_ingestion=None,
    )
    pm_attempt["phase"] = "tmtb_claimed"
    pm_attempt["tmtb"]["claimed"] = True
    pm_attempt["tmtb"]["still_running"] = False
    mdi._persist(state_root, pm_attempt)
    mdi._bind_attempt(state_root, exec_bound_pm, "PM", pm_attempt)

    tmtb_calls: list[list[str]] = []

    def _tmtb_unavailable_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        if any("tmtb" in str(a) for a in argv):
            tmtb_calls.append(list(argv))
            return mdi.ChildResult(
                returncode=1,
                stdout=json.dumps({"ok": False, "status": "alphaengine_unavailable"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=None,
                still_running=False,
            )
        raise AssertionError(f"Digest CLI must NOT be re-invoked for persisted mail: {argv}")

    # Wire real ResearchDataBridge handlers to the tool's `_post_json`
    bridge = _make_market_digest_routes(
        monkeypatch,
        state_root=state_root,
        prepare_config=prep_cfg_path,
        backend_internal_url="http://backend.local",
        admin_token="adm-secret-cutover-i1",
    )

    def _bridge_call_prepare(
        config: Any,
        period: str,
        execution_id: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
            host_env_file: Any = None,
    ) -> dict[str, Any]:
        return mdi.prepare_execution_inputs(
            config,
            period,
            execution_id,
            now=now_hkt,
            runner=_tmtb_unavailable_runner,
            mail_bundle=mail_bundle,
            backend_base_url=backend_base_url,
            admin_token=admin_token,
            reuse_only=reuse_only,
        )

    async def _route_to_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        _ = timeout
        with (
            patch.object(
                bridge_mod,
                "_load_market_digest_prepare_config",
                create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg),
            ),
            patch.object(
                bridge_mod,
                "_call_prepare_execution_inputs",
                create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call_prepare),
            ),
        ):
            if path == md_tools._PREPARE_PATH:
                return await bridge.handle_prepare(dict(body))
            if path == md_tools._READ_PATH:
                return await bridge.handle_read(dict(body))
        return 404, {"ok": False, "code": "not_found"}

    tools = md_tools.create_market_digest_tools()
    md_tool = tools[0]

    # Owner is DISCONNECTED: any call to build_market_digest_mail_bundle raises MailExchangeError!
    disconnected_bundle_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        side_effect=md_mail.MailExchangeError("feishu_mail_auth_unavailable", "Owner disconnected."),
    )

    # Case A1: Bound execution (`exec_bound_am`) with `phase='digest_finished'` calls tool prepare(AM)
    # -> MUST NOT request token, finishes with missing TMTB marked degraded, and serves persisted mail!
    with (
        patch.object(
            md_tools,
            "extract_automation_turn_identity",
            create_autospec(md_tools.extract_automation_turn_identity, return_value=_sample_owner_identity(owner_id, exec_bound_am)),
        ),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep_am = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep_am["ok"] is True, prep_am
        assert prep_am["usable"] is True
        assert prep_am["preparation_status"] == "ready_degraded"
        assert prep_am["digest_invoked"] is False
        assert prep_am["emails_count"] == 1
        assert prep_am["tmtb"]["degraded"] is True
        assert prep_am["tmtb"]["status"] == "alphaengine_unavailable"
        assert disconnected_bundle_mock.call_count == 0
        assert len(tmtb_calls) == 1

        read_am = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "read"}, config={"configurable": {}})
        )
        assert read_am["ok"] is True, read_am
        assert "PERSISTED_AM_MAIL_BODY_NO_TMTB" in read_am["text"]

    # Case B: Unbound NEW execution (`exec_new_am`) hitting `existing` in `phase='tmtb_claimed'` (PM)
    # -> MUST bind & reuse persisted PM mail, mark TMTB missing (`unresolved_no_output`), zero token calls!
    with (
        patch.object(
            md_tools,
            "extract_automation_turn_identity",
            create_autospec(md_tools.extract_automation_turn_identity, return_value=_sample_owner_identity(owner_id, exec_new_am)),
        ),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep_pm = json.loads(
            await md_tool.ainvoke({"period": "PM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep_pm["ok"] is True, prep_pm
        assert prep_pm["usable"] is True
        assert prep_pm["preparation_status"] == "ready_degraded"
        assert prep_pm["digest_invoked"] is False
        assert prep_pm["tmtb_invoked"] is False
        assert prep_pm["emails_count"] == 1
        assert prep_pm["tmtb"]["degraded"] is True
        assert prep_pm["tmtb"]["status"] == "unresolved_no_output"
        assert disconnected_bundle_mock.call_count == 0

        read_pm = json.loads(
            await md_tool.ainvoke({"period": "PM", "action": "read"}, config={"configurable": {}})
        )
        assert read_pm["ok"] is True, read_pm
        assert "PERSISTED_PM_MAIL_BODY_TMTB_CLAIMED" in read_pm["text"]

    # Case C: Genuinely unpersisted Feishu `digest_claimed` batch STILL returns `mail_fetch_required`
    state_root_c = tmp_path / "input_state_unpersisted"
    out_dir_c = tmp_path / "digest_out_empty"
    out_dir_c.mkdir(parents=True, exist_ok=True)
    cfg_c = mdi.PrepareConfig(
        state_root=state_root_c,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=out_dir_c,
    )
    unp_attempt = mdi._new_attempt(cfg_c, "AM", today_hkt, now_hkt)
    unp_attempt["mail_production_source"] = "feishu_mail"
    mdi._attach_state(unp_attempt, state_root_c)
    mdi._persist(state_root_c, unp_attempt)
    mdi._bind_attempt(state_root_c, exec_unpersisted, "AM", unp_attempt)

    res_unp = mdi.prepare_execution_inputs(
        cfg_c,
        "AM",
        exec_unpersisted,
        now=now_hkt,
        runner=_tmtb_unavailable_runner,
        reuse_only=True,
    )
    assert res_unp["ok"] is False
    assert res_unp["preparation_status"] == "mail_fetch_required"




def test_cutover_item3_in_progress_replay_reclassifies_sales_notes_with_current_whitelist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cutover Item 3 (`market_digest_cli.py:1470`):
    When replaying `in_progress` rows from `feishu_prod_ledger.sqlite`, ALWAYS re-evaluate
    classification against the CURRENT whitelist (never reuse stale `rec['source_type']` or
    fallback to `'sales-notes'`). Removed/spoofed domains are dropped, staged files cleaned, and
    ledger rows marked ignored; empty whitelist rejects sales-notes while preserving `funda-ai`.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_cutover_i3", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"

    # Build 3 structured messages previously staged under an older/looser whitelist with source_type='sales-notes'
    detail_removed = _make_feishu_detail(
        message_id="m-removed",
        internal_date_ms=now_ms,
        sender="analyst@old-broker.com",
        subject="Old Broker Note",
        body_text="OLD_BROKER_BODY_MUST_BE_REJECTED",
        smtp_message_id="<c3-removed@old-broker.com>",
    )
    detail_spoofed = _make_feishu_detail(
        message_id="m-spoofed",
        internal_date_ms=now_ms,
        sender='"GS Research gs.com" <spam@evil.net>',
        subject="Spoofed Display Name Note",
        body_text="SPOOFED_BODY_MUST_BE_REJECTED",
        smtp_message_id="<c3-spoofed@evil.net>",
    )
    detail_allowed = _make_feishu_detail(
        message_id="m-allowed",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="Allowed GS Note",
        body_text="ALLOWED_GS_BODY_MUST_PASS",
        smtp_message_id="<c3-allowed@gs.com>",
    )

    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    staged_paths: dict[str, str] = {}
    for mid, detail in (
        ("m-removed", detail_removed),
        ("m-spoofed", detail_spoofed),
        ("m-allowed", detail_allowed),
    ):
        parsed = fmi.parse_feishu_message(
            detail,
            mailbox_key="user",
            feishu_message_id=mid,
        )
        sp = fmi.write_staged_payload(tmp_path, "user", mid, parsed)
        staged_paths[mid] = sp
        # Seed pre-existing staged artifact to ensure rejected rows also clean staged artifacts
        fmi.write_staged_artifact(tmp_path, "user", mid, "snapshot_entry", {"summary": {"id": parsed["id"]}})
        ledger.upsert_message(
            mailbox_key="user",
            feishu_message_id=mid,
            source_type="sales-notes",  # stale ledger classification!
            dedupe_key=parsed["dedupe_key"],
            rfc_message_id=parsed["rfc_message_id"],
            internal_date_ms=parsed["internal_date_ms"],
            body_sha256=parsed["body_sha256"],
            stage_mask=fmi.STAGE_DIGEST_SNAPSHOT,
            staged_payload_path=sp,
            status="in_progress",
            batch_id="old-batch",
        )

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = str(uuid.uuid4())
    proxy.ingest_backend = "feishu_mail"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.has_user_mailbox = True
    proxy.has_public_mailbox = False
    proxy.check_epoch.return_value = None
    proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}

    # Current whitelist ONLY allows gs.com (old-broker.com removed; evil.net spoofed)
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    vec_conn = cli.init_db()
    with (
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
        patch.object(
            cli,
            "embed_texts",
            create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts]),
        ),
    ):
        cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg,
            date_str=today_hkt,
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )

    snap = json.loads(out_file.read_text(encoding="utf-8"))
    assert [e["id"] for e in snap["emails"]] == ["feishu:user:m-allowed"]
    chunk_eids = {r[0] for r in vec_conn.execute("SELECT DISTINCT email_id FROM email_chunks").fetchall()}
    assert chunk_eids == {"feishu:user:m-allowed"}

    for rejected_id in ("m-removed", "m-spoofed"):
        rec = ledger.get_message("user", rejected_id)
        assert rec is not None
        assert rec["status"] == "committed"
        assert rec["source_type"] == "ignored"
        assert not Path(staged_paths[rejected_id]).exists()
        assert fmi.load_staged_artifact(tmp_path, "user", rejected_id, "snapshot_entry") is None

    # Part B: Empty current whitelist MUST reject an `in_progress` sales-notes row while keeping funda-ai!
    detail_empty_wl_sales = _make_feishu_detail(
        message_id="m-empty-wl",
        internal_date_ms=now_ms,
        sender="analyst@gs.com",
        subject="GS Note Under Empty Whitelist",
        body_text="EMPTY_WL_SALES_MUST_BE_REJECTED",
        smtp_message_id="<c3-empty-wl@gs.com>",
    )
    parsed_ew = fmi.parse_feishu_message(
        detail_empty_wl_sales,
        mailbox_key="user",
        feishu_message_id="m-empty-wl",
    )
    sp_ew = fmi.write_staged_payload(tmp_path, "user", "m-empty-wl", parsed_ew)
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="m-empty-wl",
        source_type="sales-notes",
        dedupe_key=parsed_ew["dedupe_key"],
        rfc_message_id=parsed_ew["rfc_message_id"],
        internal_date_ms=parsed_ew["internal_date_ms"],
        body_sha256=parsed_ew["body_sha256"],
        stage_mask=0,
        staged_payload_path=sp_ew,
        status="in_progress",
        batch_id="old-batch-2",
    )
    cfg_empty = {
        "email_sources": {"domains": [], "priority_senders": []},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    out_file_b = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    with (
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
        patch.object(
            cli,
            "embed_texts",
            create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts]),
        ),
    ):
        res_empty = cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg_empty,
            date_str=today_hkt,
            period="PM",
            out_file=out_file_b,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    assert res_empty["emails"] == []
    rec_ew = ledger.get_message("user", "m-empty-wl")
    assert rec_ew is not None and rec_ew["source_type"] == "ignored" and rec_ew["status"] == "committed"
    assert not Path(sp_ew).exists()
    vec_conn.close()




@pytest.mark.asyncio
async def test_r2_reuse_only_recovers_committed_candidate_after_owner_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Codex line 7):
    When a personal Feishu batch commits SQLite `email_batch_commits` and writes a candidate
    snapshot but crashes BEFORE replacing the formal `digest_<date>_<period>.json`, and the
    owner subsequently disconnects:
    `prepare` (`reuse_only=True`) MUST verify and recover the committed candidate BEFORE
    requesting Feishu tokens, continue TMTB, and succeed with zero calls to
    `build_market_digest_mail_bundle`.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "adm-secret-r2-cand")

    mdi = _load_module("test_mdi_r2_cand", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _mdi_routes_mod
    cli = _load_module("test_cli_r2_cand", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    batch_id = f"{today_hkt}_AM_cand_committed"
    vconn = cli.init_feishu_db()
    fmi.record_batch_commit(
        vconn,
        batch_id=batch_id,
        ingest_backend="feishu_mail",
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    vconn.close()

    # Formal file is MISSING; ONLY the SQLite-committed candidate snapshot sits on disk!
    formal_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    cand_file = cli.DIGEST_OUTPUT_DIR / f".digest_{today_hkt}_AM.json.candidate.{batch_id}.9999.tmp"
    cand_file.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": batch_id},
                "emails": [
                    {
                        "id": "feishu:user:cand-only-1",
                        "from": "analyst@gs.com",
                        "subject": "Committed Candidate Before Replace",
                        "body": "COMMITTED_CANDIDATE_MAIL_RECOVERED_AFTER_DISCONNECT",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert not formal_file.exists()

    state_root = tmp_path / "input_state"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    prep_cfg.tmtb_output_dir.mkdir(parents=True, exist_ok=True)

    # Prior attempt was interrupted in `digest_claimed` right after SQLite commit and before os.replace
    attempt = mdi._new_attempt(prep_cfg, "AM", today_hkt, now_hkt)
    attempt["started_unix"] = cand_file.stat().st_mtime - 2.0
    attempt["mail_production_source"] = "feishu_mail"
    attempt["phase"] = "digest_claimed"
    attempt["digest"]["claimed"] = True
    attempt["digest"]["spawned"] = True
    attempt["digest"]["still_running"] = False
    mdi._mkdir(state_root)
    mdi._persist(state_root, attempt)
    mdi._bind_attempt(state_root, exec_id, "AM", attempt)

    def _tmtb_only_runner(argv: list[str], **kwargs: Any) -> Any:
        _ = kwargs
        assert "tmtb_fetch.py" in " ".join(argv), f"digest must not re-run: {argv}"
        tmtb_path = prep_cfg.tmtb_output_dir / f"tmtb_{today_hkt}_AM.json"
        tmtb_path.write_text(
            json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}),
            encoding="utf-8",
        )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(tmtb_path)}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=45001,
            still_running=False,
        )

    server_obj = _make_market_digest_routes(
        monkeypatch,
        state_root=state_root,
        prepare_config=tmp_path / "prep_cand.json",
        backend_internal_url="http://127.0.0.1:8000",
        admin_token="adm-secret-r2-cand",
    )

    def _bridge_call(
        loaded_cfg: Any,
        per: str,
        eid: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
            host_env_file: Any = None,
    ) -> dict[str, Any]:
        return mdi.prepare_execution_inputs(
            loaded_cfg,
            per,
            eid,
            now=now_hkt,
            runner=_tmtb_only_runner,
            mail_bundle=mail_bundle,
            backend_base_url=backend_base_url,
            admin_token=admin_token,
            reuse_only=reuse_only,
        )

    async def _post_via_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
        _ = timeout
        with (
            patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
            patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call)),
        ):
            if path == "/internal/market-digest/prepare":
                return await server_obj.handle_prepare(dict(body))
            return await server_obj.handle_read(dict(body))

    from plugins.dalton_data.backend.tools import market_digest_tools as md_tools

    tool_obj = md_tools.create_market_digest_tools()[0]
    disconnected_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        side_effect=md_mail.MailExchangeError("feishu_mail_auth_unavailable", "Owner disconnected."),
    )
    run_cfg = {
        "configurable": {
            "user_id": owner_id,
            "workspace_id": str(uuid.uuid4()),
            "thread_id": str(uuid.uuid4()),
            "run_id": str(uuid.uuid4()),
            "turn_origin_automation_id": str(uuid.uuid4()),
            "automation_execution_id": exec_id,
            "trigger_source": "automation",
        }
    }

    with (
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_via_bridge)),
    ):
        prep_out = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config=run_cfg)
        )
        assert prep_out["ok"] is True, json.dumps(prep_out)
        assert prep_out["usable"] is True
        assert prep_out["emails_count"] == 1
        assert disconnected_mock.call_count == 0
        assert formal_file.is_file()
        assert not cand_file.exists()

        read_out = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "read", "offset": 0, "max_chars": 16000}, config=run_cfg)
        )
        assert read_out["ok"] is True
        assert "COMMITTED_CANDIDATE_MAIL_RECOVERED_AFTER_DISCONNECT" in read_out["text"]


@pytest.mark.asyncio
async def test_r2_revoked_without_reusable_mail_requires_fetch_and_resumes_after_reconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Grok line 23):
    When a Feishu batch failed with `digest.outcome == 'revoked'` BEFORE committing any digest:
    1. `reuse_only=True` MUST still return `mail_fetch_required` (not swallow as no-fetch-needed).
    2. After the owner reconnects, `prepare` calls `build_market_digest_mail_bundle`, passes fresh
       `mail_bundle` to `_resume`, and successfully completes the batch.
    """
    from datetime import timezone as _tz
    import time as _time

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "adm-secret-r2-revoked")

    mdi = _load_module("test_mdi_r2_revoked", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _mdi_routes_mod
    cli = _load_module("test_cli_r2_revoked", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    state_root = tmp_path / "input_state"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    prep_cfg.tmtb_output_dir.mkdir(parents=True, exist_ok=True)

    # Prior attempt was revoked mid-fetch with NO committed digest on disk
    attempt = mdi._new_attempt(prep_cfg, "AM", today_hkt, now_hkt)
    attempt["mail_production_source"] = "feishu_mail"
    mdi._mark_unresolved(attempt, "integration_epoch_revoked", outcome="revoked")
    mdi._mkdir(state_root)
    mdi._persist(state_root, attempt)
    mdi._bind_attempt(state_root, exec_id, "AM", attempt)

    # 1. reuse_only MUST return mail_fetch_required!
    reuse_res = mdi.prepare_execution_inputs(prep_cfg, "AM", exec_id, now=now_hkt, reuse_only=True)
    assert reuse_res["ok"] is False
    assert reuse_res["preparation_status"] == "mail_fetch_required"

    # 2. Owner reconnects -> fresh mail_bundle -> prepare resumes & completes!
    reconnected_batch_id = f"{today_hkt}_AM_reconnected"

    def _reconnected_runner(argv: list[str], **kwargs: Any) -> Any:
        _ = kwargs
        if "market_digest_cli.py" in " ".join(argv):
            vconn = cli.init_feishu_db()
            fmi.record_batch_commit(
                vconn,
                batch_id=reconnected_batch_id,
                ingest_backend="feishu_mail",
                date_str=today_hkt,
                period="AM",
                commit=True,
            )
            vconn.close()
            out_f = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
            out_f.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": today_hkt,
                        "period": "AM",
                        "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": reconnected_batch_id},
                        "emails": [
                            {
                                "id": "feishu:user:reconnected-1",
                                "from": "analyst@gs.com",
                                "subject": "Fetched After Reconnect",
                                "body": "FETCHED_AFTER_RECONNECT_OK",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "emails_fetched", "date": today_hkt, "period": "AM", "output_file": str(out_f)}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=46001,
                still_running=False,
            )
        tmtb_path = prep_cfg.tmtb_output_dir / f"tmtb_{today_hkt}_AM.json"
        tmtb_path.write_text(
            json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}),
            encoding="utf-8",
        )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(tmtb_path)}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=46002,
            still_running=False,
        )

    fresh_bundle = {
        "mode": "dual_feishu",
        "run_mode": "production",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "ingest_backend": "feishu_mail",
        "mail_exchange_handle": "fresh.handle",
        "user_mailbox": {
            "access_token": "tok-fresh",
            "expires_at": int(_time.time()) + 3600,
            "mailbox_id": "me",
            "auth_epoch": 2,
            "token_generation": 1,
            "provider_account_id": "ou_owner_2",
        },
        "public_mailbox": {
            "tenant_access_token": "t-fresh",
            "expires_at": int(_time.time()) + 3600,
            "mailbox_id": "pub@example.com",
        },
    }
    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)

    server_obj = _make_market_digest_routes(
        monkeypatch,
        state_root=state_root,
        prepare_config=tmp_path / "prep_rev.json",
        backend_internal_url="http://127.0.0.1:8000",
        admin_token="adm-secret-r2-revoked",
    )

    def _bridge_call(
        loaded_cfg: Any,
        per: str,
        eid: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
            host_env_file: Any = None,
    ) -> dict[str, Any]:
        with patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, b'{"uds_socket_path":"/tmp/x"}\n')),
        ):
            return mdi.prepare_execution_inputs(
                loaded_cfg,
                per,
                eid,
                now=now_hkt,
                runner=_reconnected_runner,
                mail_bundle=mail_bundle,
                backend_base_url=backend_base_url,
                admin_token=admin_token,
                reuse_only=reuse_only,
            )

    async def _post_via_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
        _ = timeout
        with (
            patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
            patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call)),
        ):
            if path == "/internal/market-digest/prepare":
                return await server_obj.handle_prepare(dict(body))
            return await server_obj.handle_read(dict(body))

    from plugins.dalton_data.backend.tools import market_digest_tools as md_tools

    tool_obj = md_tools.create_market_digest_tools()[0]
    reconnected_bundle_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        return_value=fresh_bundle,
    )
    run_cfg = {
        "configurable": {
            "user_id": owner_id,
            "workspace_id": str(uuid.uuid4()),
            "thread_id": str(uuid.uuid4()),
            "run_id": str(uuid.uuid4()),
            "turn_origin_automation_id": str(uuid.uuid4()),
            "automation_execution_id": exec_id,
            "trigger_source": "automation",
        }
    }
    with (
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
        patch.object(md_tools, "build_market_digest_mail_bundle", reconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_via_bridge)),
    ):
        prep_out = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config=run_cfg)
        )
        assert prep_out["ok"] is True, json.dumps(prep_out)
        assert prep_out["usable"] is True
        assert prep_out["emails_count"] == 1
        assert reconnected_bundle_mock.call_count == 1






# ---------------------------------------------------------------------------
# 10. Pre-Cutover Fixes Round 3 Regression & Main-Branch Parity Tests
# ---------------------------------------------------------------------------












































def test_parse_feishu_message_structured_fields_and_single_place_attachments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Structured Feishu parser consumes Feishu fields via shared codec, normalizes Message-ID
    to ``<id>``, formats non-ASCII display names directly, and places each attachment in ONE place.
    """
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(RUNTIME_SCRIPTS_DIR))
    fmi = _load_module("test_fmi_struct_parse", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    import research_image_ingest

    png = _make_png_bytes(240, 180)
    unpadded_png = _make_b64url(png).rstrip("=")
    ts_ms = int(datetime(2026, 12, 16, 8, 30, 0, tzinfo=UTC).timestamp() * 1000)

    detail = {
        "message_id": "fm-struct-1",
        "internal_date": str(ts_ms),
        "head_from": {"mail_address": "analyst@gs.com", "name": "分析师A"},
        "to": [{"mail_address": "desk@example.com", "name": "Research Desk"}],
        "reply_to": [{"mail_address": "reply@gs.com", "name": "Analyst A"}],
        "subject": "  Semi Update  ",
        "smtp_message_id": "bare-id-123@gs.com",
        "body_plain_text": _make_b64url(b"Plain line 1\nPlain line 2").rstrip("="),
        "body_html": _make_b64url(
            b'<html><body><img src="cid:inline1" alt="Margin Chart" width="400" height="300"/>'
            b'<img src="cid:extcid2" alt="Capex Chart" width="400" height="300"/>'
            b'<img src="cid:px1" width="16" height="16"/></body></html>'
        ).rstrip("="),
        "attachments": [
            {
                "id": "att-inline-1",
                "filename": "inline1.png",
                "cid": "inline1",
                "is_inline": True,
                "body": unpadded_png,
            },
            {
                "id": "att-ext-2",
                "filename": "capex.jpg",
                "cid": "<extcid2>",
                "is_inline": True,
            },
            {
                "id": "att-px-1",
                "filename": "pixel.gif",
                "cid": "px1",
                "is_inline": True,
                "body": unpadded_png,
            },
            {
                "id": "att-pdf-1",
                "filename": "model.pdf",
                "cid": "pdf-cid-1",
                "mime_type": "application/pdf",
                "is_inline": False,
            },
        ],
    }

    parsed = fmi.parse_feishu_message(
        detail,
        mailbox_key="user",
        feishu_message_id="fm-struct-1",
    )
    assert parsed["id"] == "feishu:user:fm-struct-1"
    assert parsed["from"] == "分析师A <analyst@gs.com>"
    assert parsed["subject"] == "Semi Update"
    assert parsed["date"] == "Wed, 16 Dec 2026 08:30:00 +0000"
    assert parsed["body"] == "Plain line 1\nPlain line 2"
    assert parsed["rfc_message_id"] == "bare-id-123@gs.com"
    assert parsed["dedupe_key"] == "rfc:bare-id-123@gs.com"
    assert parsed["_x_original_from"] == ""
    assert parsed["_reply_to"] == "Analyst A <reply@gs.com>"

    headers = {
        h["name"]: h["value"]
        for h in parsed["_mime_payload"]["payload"]["headers"]
    }
    assert headers["Message-ID"] == "<bare-id-123@gs.com>"
    assert headers["From"] == "分析师A <analyst@gs.com>"
    assert headers["To"] == "Research Desk <desk@example.com>"
    assert headers["Reply-To"] == "Analyst A <reply@gs.com>"

    # Attachments placed in ONE place only: 3 image parts in _mime_payload, only PDF in _feishu_attachments
    parts = parsed["_mime_payload"]["payload"]["parts"]
    img_parts = [p for p in parts if p["mimeType"].startswith("image/")]
    assert len(img_parts) == 3
    by_name = {p["filename"]: p for p in img_parts}
    assert set(by_name["inline1.png"]["body"].keys()) == {"data"}
    assert base64.urlsafe_b64decode(by_name["inline1.png"]["body"]["data"]) == png
    assert set(by_name["capex.jpg"]["body"].keys()) == {"attachmentId"}
    assert by_name["capex.jpg"]["body"]["attachmentId"] == "att-ext-2"
    assert by_name["capex.jpg"]["mimeType"] == "image/jpeg"
    assert by_name["capex.jpg"]["headers"] == [{"name": "Content-ID", "value": "<extcid2>"}]
    assert [a["filename"] for a in parsed["_feishu_attachments"]] == ["model.pdf"]

    # Downstream feishu_items() yields zero duplicates and binds HTML width/height/alt
    items = research_image_ingest.feishu_items(
        {
            "mime_payload": parsed["_mime_payload"],
            "mailbox_key": "user",
            "feishu_message_id": "fm-struct-1",
            "attachments": parsed["_feishu_attachments"],
        }
    )
    assert len(items) == 3
    kept = [i for i in items if not research_image_ingest.decoration(i)]
    assert len(kept) == 2
    by_cid = {i["cid"]: i for i in kept}
    assert by_cid["inline1"]["inline_data"] == by_name["inline1.png"]["body"]["data"]
    assert "Margin Chart" in by_cid["inline1"]["name"]
    assert by_cid["extcid2"]["attachment_id"] == "att-ext-2"
    assert by_cid["extcid2"]["width"] == "400"

    # HTML-only fallback when body_plain_text is empty
    html_only = fmi.parse_feishu_message(
        {
            "message_id": "fm-html-only",
            "internal_date": str(ts_ms),
            "head_from": {"mail_address": "analyst@gs.com", "name": "Analyst A"},
            "subject": "HTML Only",
            "body_html": _make_b64url(b"<div><p>Hello <b>World</b></p></div>").rstrip("="),
        },
        mailbox_key="user",
        feishu_message_id="fm-html-only",
    )
    assert html_only["body"] == "Hello World"

    # Validation errors: missing_internal_date and empty_body
    with pytest.raises(fmi.RetryableMessageError) as ei_date:
        fmi.parse_feishu_message(
            {"message_id": "m-nodate", "body_plain_text": _make_b64url(b"hello")},
            mailbox_key="user",
            feishu_message_id="m-nodate",
        )
    assert ei_date.value.reason_code == "missing_internal_date"

    with pytest.raises(fmi.RetryableMessageError) as ei_body:
        fmi.parse_feishu_message(
            {"message_id": "m-empty", "internal_date": str(ts_ms)},
            mailbox_key="user",
            feishu_message_id="m-empty",
        )
    assert ei_body.value.reason_code == "empty_body"


def test_legacy_in_progress_staged_payload_recovers_and_archives_funda_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy ``in_progress`` staged payload containing leftover ``_raw_eml_b64`` recovers cleanly:
    ``load_staged_payload`` ignores the legacy key, production recovery commits the message,
    and FUNDA archive writes a structured ``.json`` original with ``feishu:`` receipt.
    """
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_legacy_staged_rec", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    now_ms = int(datetime(2026, 12, 16, 9, 0, tzinfo=UTC).timestamp() * 1000)
    funda_mail = fmi.parse_feishu_message(
        _make_feishu_detail(
            message_id="p-legacy-1",
            internal_date_ms=now_ms,
            sender="fundaai@substack.com",
            subject="FUNDA Legacy Recovery Note",
            body_text="Detailed macro analysis https://fundaai.substack.com/p/legacy-recovery",
            smtp_message_id="legacy-funda-1@substack.com",
        ),
        mailbox_key="public",
        feishu_message_id="p-legacy-1",
    )
    # Write a legacy staged JSON carrying the old base64 EML field on disk.
    staged_path = fmi.write_staged_payload(tmp_path, "public", "p-legacy-1", funda_mail)
    legacy_doc = json.loads(Path(staged_path).read_text(encoding="utf-8"))
    legacy_doc["_raw_eml_b64"] = base64.b64encode(b"From: fundaai@substack.com\r\n\r\nold").decode("ascii")
    Path(staged_path).write_text(json.dumps(legacy_doc, ensure_ascii=False), encoding="utf-8")

    loaded = fmi.load_staged_payload(staged_path)
    assert loaded is not None
    assert not any(k.startswith("_raw_eml_") for k in loaded)

    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    ledger.upsert_message(
        mailbox_key="public",
        feishu_message_id="p-legacy-1",
        source_type="funda-ai",
        dedupe_key=funda_mail["dedupe_key"],
        rfc_message_id=funda_mail["rfc_message_id"],
        internal_date_ms=funda_mail["internal_date_ms"],
        body_sha256=funda_mail["body_sha256"],
        stage_mask=0,
        staged_payload_path=staged_path,
        status="in_progress",
        batch_id="legacy-batch-1",
    )

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = str(uuid.uuid4())
    proxy.ingest_backend = "feishu_mail"
    proxy.mode = "dual_feishu"
    proxy.run_mode = "production"
    proxy.has_user_mailbox = False
    proxy.has_public_mailbox = True
    proxy.check_epoch.return_value = None
    proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}

    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-16_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    with patch.object(
        cli,
        "embed_texts",
        create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts]),
    ):
        res = cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["public"],
            config=cfg,
            date_str="2026-12-16",
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )

    assert [e["id"] for e in res["emails"]] == ["feishu:public:p-legacy-1"]
    assert res["emails"][0]["original_path"].endswith(".json")
    assert ledger.get_message("public", "p-legacy-1")["status"] == "committed"
    assert not Path(staged_path).exists()

    store = funda_ai.Store(tmp_path)
    with store.connect(False) as fconn:
        receipt = fconn.execute("SELECT receipt_key, original_path FROM receipts").fetchone()
        alias_keys = {r[0] for r in fconn.execute("SELECT key FROM aliases").fetchall()}
    assert receipt["receipt_key"] == "feishu:public:p-legacy-1"
    assert receipt["original_path"].endswith(".json")
    assert "message:<legacy-funda-1@substack.com>" in alias_keys
    vec_conn.close()


def test_empty_body_ignored_immediately_and_not_retried_next_shift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty-body messages commit as ignored on first sight and never enter retryable_error;
    non-empty_body retryable errors (e.g. http_502) remain retryable.
    """
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_empty_body_ignore", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-21_AM.json"
    ts_ms = int(datetime(2026, 12, 21, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)

    # Seed one retryable_error and one in_progress (no staged payload) that both return empty_body
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="m-retry-empty",
        source_type="",
        dedupe_key="",
        rfc_message_id="",
        internal_date_ms=0,
        stage_mask=0,
        status="retryable_error",
        batch_id="prev-batch",
    )
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="m-inprog-empty",
        source_type="sales-notes",
        dedupe_key="",
        rfc_message_id="",
        internal_date_ms=0,
        stage_mask=0,
        staged_payload_path=None,
        status="in_progress",
        batch_id="prev-batch",
    )

    fetched_ids: list[str] = []

    def _list_messages(mailbox_key: str, folder_id: str, **_kw: Any) -> dict[str, Any]:
        _ = mailbox_key, folder_id
        return {
            "items": [
                {"message_id": "m-new-empty"},
                {"message_id": "m-new-502"},
            ],
            "has_more": False,
        }

    def _get_message(mailbox_key: str, msg_id: str) -> dict[str, Any]:
        _ = mailbox_key
        fetched_ids.append(msg_id)
        if msg_id == "m-new-502":
            raise fmi.RetryableMessageError("get_message failed (http_502)", reason_code="http_502")
        return {"message_id": msg_id, "internal_date": str(ts_ms)}

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.ingest_backend = "feishu_mail"
    proxy.mode = "dual_feishu"
    proxy.run_mode = "production"
    proxy.production_source = "feishu_mail"
    proxy.shadow_source = None
    proxy.list_messages.side_effect = _list_messages
    proxy.get_message.side_effect = _get_message
    proxy.check_epoch.return_value = None

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    res1 = cli._run_feishu_production_mailboxes(
        proxy=proxy,
        mailboxes=["user"],
        config=cfg,
        date_str="2026-12-21",
        period="AM",
        out_file=out_file,
        prior_emails=[],
        prior_chunks=0,
        vec_conn=vec_conn,
    )
    # Only m-new-502 counts as a failed read; all 3 empty_body messages commit as ignored
    assert res1["coverage"]["failed_reads"] == 1
    for mid in ("m-new-empty", "m-retry-empty", "m-inprog-empty"):
        rec = ledger.get_message("user", mid)
        assert rec is not None
        assert rec["source_type"] == "ignored"
        assert rec["status"] == "committed"
        assert rec["stage_mask"] == fmi.STAGE_ALL
        assert rec["staged_payload_path"] is None

    rec_502 = ledger.get_message("user", "m-new-502")
    assert rec_502 is not None
    assert rec_502["status"] == "retryable_error"

    pending_ids = {r["feishu_message_id"] for r in ledger.list_incomplete_messages("user")}
    assert pending_ids == {"m-new-502"}

    # Second shift: none of the 3 empty_body messages are fetched again; only m-new-502 is retried from ledger
    fetched_ids.clear()
    proxy.list_messages.side_effect = lambda *_a, **_kw: {"items": [], "has_more": False}
    res2 = cli._run_feishu_production_mailboxes(
        proxy=proxy,
        mailboxes=["user"],
        config=cfg,
        date_str="2026-12-21",
        period="PM",
        out_file=out_file,
        prior_emails=[],
        prior_chunks=0,
        vec_conn=vec_conn,
    )
    assert fetched_ids == ["m-new-502"]
    assert res2["coverage"]["failed_reads"] == 1
    vec_conn.close()
