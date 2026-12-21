"""Unit tests for Step 2 (lane 284): fund-automation tools & mail-token cutover to research host (:8951)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec, patch
import uuid

from fastapi import FastAPI
import httpx
import pytest

from scripts.dalton.feishu_mail_uds_proxy import FeishuMailReadOnlyUdsProxy
from scripts.dalton.research_runtime.host_connectors.market_digest_internal import (
    MarketDigestInternalRoutes,
)
from plugins.dalton_data.backend.app import (
    market_digest_mail_router as md_mail_router,
)
from plugins.dalton_data.backend.integrations import market_digest_mail as md_mail
from plugins.dalton_data.backend.tools import (
    ai_finance_inputs_tools,
    ai_finance_report_tools,
    ai_finance_signals_tools,
    market_digest_output_tools,
    market_digest_tools,
)
from src.dalton import settings as dalton_settings
from src.dalton.capabilities import (
    INTERNAL_RESEARCH_CAPABILITIES,
    has_any_research_connector_capability,
)

_REAL_ASYNC_CLIENT = httpx.AsyncClient

_RESEARCH_CAP_ENV_KEYS = tuple(
    dict.fromkeys(
        [
            *(f"DALTON_CAP_{cap.value.upper()}" for cap in INTERNAL_RESEARCH_CAPABILITIES),
            "DALTON_CAP_RESEARCH_HOST",
            "DALTON_CAP_BLOOMBERG",
            "DALTON_CAP_BBG",
            "DALTON_CAP_IBKR",
            "DALTON_CAP_YUNYUE",
            "DALTON_CAP_ESTIMATES",
            "DALTON_CAP_CN_HK",
            "DALTON_CAP_FUTU",
            "DALTON_CAP_LOCAL_RESEARCH_FILES",
            "DALTON_CAP_WIND",
            "DALTON_CAP_TRACKER_CALENDAR",
            "DALTON_CAP_TRANSCRIPTION",
            "DALTON_CAP_TUSHARE",
        ]
    )
)


def _clear_target_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DALTON_PROFILE",
        "APP_ENV",
        "DALTON_EXTRA_PLUGINS_DIR",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_BRIDGE_URL",
        "DALTON_RESEARCHDATA_URL",
        "DALTON_BRIDGE_PORT",
        "DALTON_CAP_FUND_AUTOMATIONS",
        "DALTON_CAP_ALLOWLIST",
        "DALTON_CAP_DENYLIST",
        *_RESEARCH_CAP_ENV_KEYS,
    ):
        monkeypatch.delenv(key, raising=False)


def _install_mock_http(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    captured: list[httpx.Request],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "code": "ok"})

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(_handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", _factory)


async def _invoke_all_five_tools() -> list[tuple[str, Any]]:
    return [
        (
            "market_digest_tools",
            await market_digest_tools._post_json(
                "/internal/market-digest/read",
                {"period": "AM"},
                5.0,
            ),
        ),
        (
            "market_digest_output_tools",
            await market_digest_output_tools._post(
                "get",
                {"period": "AM"},
                timeout_s=5.0,
                max_response_bytes=65536,
            ),
        ),
        (
            "ai_finance_inputs_tools",
            await ai_finance_inputs_tools._post_json(
                "/internal/ai-finance/read",
                {"batch_id": "2026-11-10"},
                5.0,
            ),
        ),
        (
            "ai_finance_signals_tools",
            await ai_finance_signals_tools._post_json(
                "/internal/ai-finance/signals",
                {"action": "stats"},
                5.0,
            ),
        ),
        (
            "ai_finance_report_tools",
            await ai_finance_report_tools._post_json(
                {"action": "status"},
                5.0,
            ),
        ),
    ]


# ---------------------------------------------------------------------------
# 1. Settings target resolution & get_dalton_research_host_base_url()
# ---------------------------------------------------------------------------


def test_research_host_url_resolves_when_only_fund_automations_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    for key in _RESEARCH_CAP_ENV_KEYS:
        monkeypatch.setenv(key, "false")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://research-host.test:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "rh-admin-only")

    assert has_any_research_connector_capability() is False
    assert dalton_settings.get_dalton_research_host_base_url() == "http://research-host.test:8951"
    base_url, token, header = dalton_settings.resolve_fund_automation_internal_target()
    assert base_url == "http://research-host.test:8951"
    assert token == "rh-admin-only"
    assert header == "X-Dalton-Research-Admin-Token"


def test_core_profile_with_fund_automations_targets_research_host_never_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "core-rh-tok")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")

    assert dalton_settings.get_dalton_research_host_base_url() == "http://research-host:8951"
    base_url, token, header = dalton_settings.resolve_fund_automation_internal_target()
    assert base_url == "http://research-host:8951"
    assert token == "core-rh-tok"
    assert header == "X-Dalton-Research-Admin-Token"


# ---------------------------------------------------------------------------
# 2. Five tool modules: research host target, bridge fallback, capability gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_five_tools_route_to_research_host_with_both_admin_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://research-host.test:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "rh-admin-tok-8951")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")

    captured: list[httpx.Request] = []
    for mod in (
        market_digest_tools,
        market_digest_output_tools,
        ai_finance_inputs_tools,
        ai_finance_signals_tools,
        ai_finance_report_tools,
    ):
        _install_mock_http(monkeypatch, mod, captured)

    results = await _invoke_all_five_tools()
    assert len(captured) == 5

    expected_urls = [
        "http://research-host.test:8951/internal/market-digest/read",
        "http://research-host.test:8951/internal/market-digest/output/get",
        "http://research-host.test:8951/internal/ai-finance/read",
        "http://research-host.test:8951/internal/ai-finance/signals",
        "http://research-host.test:8951/internal/ai-finance/report",
    ]
    assert [str(req.url) for req in captured] == expected_urls
    for req in captured:
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        assert hdrs["authorization"] == "Bearer rh-admin-tok-8951"
        assert hdrs["x-dalton-research-admin-token"] == "rh-admin-tok-8951"
        assert "x-dalton-bridge-token" not in hdrs

    assert results[0][1] == (200, {"ok": True, "code": "ok"})
    assert results[1][1].kind == "ok"
    assert results[2][1] == (200, {"ok": True, "code": "ok"})
    assert results[3][1] == (200, {"ok": True, "code": "ok"})
    assert results[4][1] == (200, {"ok": True, "code": "ok"})


@pytest.mark.asyncio
async def test_five_tools_route_to_research_host_in_everflow_when_bridge_still_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://research-host.test:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "prod-rh-tok-8951")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")

    captured: list[httpx.Request] = []
    for mod in (
        market_digest_tools,
        market_digest_output_tools,
        ai_finance_inputs_tools,
        ai_finance_signals_tools,
        ai_finance_report_tools,
    ):
        _install_mock_http(monkeypatch, mod, captured)

    await _invoke_all_five_tools()
    assert len(captured) == 5
    expected_urls = [
        "http://research-host.test:8951/internal/market-digest/read",
        "http://research-host.test:8951/internal/market-digest/output/get",
        "http://research-host.test:8951/internal/ai-finance/read",
        "http://research-host.test:8951/internal/ai-finance/signals",
        "http://research-host.test:8951/internal/ai-finance/report",
    ]
    assert [str(req.url) for req in captured] == expected_urls
    for req in captured:
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        assert hdrs["authorization"] == "Bearer prod-rh-tok-8951"
        assert hdrs["x-dalton-research-admin-token"] == "prod-rh-tok-8951"
        assert "x-dalton-bridge-token" not in hdrs


@pytest.mark.asyncio
async def test_five_tools_fail_closed_with_config_error_when_only_legacy_bridge_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
    monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "http://127.0.0.1:8960/mcp")

    base_url, token, header = dalton_settings.resolve_fund_automation_internal_target()
    assert base_url == ""
    assert token == ""
    assert header == "X-Dalton-Research-Admin-Token"

    captured: list[httpx.Request] = []
    for mod in (
        market_digest_tools,
        market_digest_output_tools,
        ai_finance_inputs_tools,
        ai_finance_signals_tools,
        ai_finance_report_tools,
    ):
        _install_mock_http(monkeypatch, mod, captured)

    results = await _invoke_all_five_tools()
    assert captured == []
    assert results[0][1] == (0, {"ok": False, "code": "bridge_not_configured"})
    assert results[1][1].kind == "error"
    assert results[1][1].code == "bridge_not_configured"
    assert results[2][1] == (0, {"ok": False, "code": "bridge_not_configured"})
    assert results[3][1] == (0, {"ok": False, "code": "bridge_not_configured"})
    assert results[4][1] == (0, {"ok": False, "code": "bridge_not_configured"})

    # Even when DALTON_RESEARCH_HOST_URL is set, missing DALTON_RESEARCH_ADMIN_TOKEN never falls back to bridge token
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://research-host.test:8951")
    results_no_tok = await _invoke_all_five_tools()
    assert captured == []
    assert results_no_tok[0][1] == (0, {"ok": False, "code": "bridge_not_configured"})
    assert results_no_tok[1][1].kind == "error"
    assert results_no_tok[1][1].code == "bridge_not_configured"
    assert results_no_tok[2][1] == (0, {"ok": False, "code": "bridge_not_configured"})
    assert results_no_tok[3][1] == (0, {"ok": False, "code": "bridge_not_configured"})
    assert results_no_tok[4][1] == (0, {"ok": False, "code": "bridge_not_configured"})


@pytest.mark.asyncio
async def test_five_tools_send_no_request_when_fund_automations_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://research-host.test:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "rh-admin-tok-8951")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")

    captured: list[httpx.Request] = []
    for mod in (
        market_digest_tools,
        market_digest_output_tools,
        ai_finance_inputs_tools,
        ai_finance_signals_tools,
        ai_finance_report_tools,
    ):
        _install_mock_http(monkeypatch, mod, captured)

    results = await _invoke_all_five_tools()
    assert captured == []
    assert results[0][1] == (0, {"ok": False, "code": "capability_disabled"})
    assert results[1][1].kind == "error"
    assert results[1][1].code == "capability_disabled"
    assert results[2][1] == (0, {"ok": False, "code": "capability_disabled"})
    assert results[3][1] == (0, {"ok": False, "code": "capability_disabled"})
    assert results[4][1] == (0, {"ok": False, "code": "capability_disabled"})


# ---------------------------------------------------------------------------
# 3. Feishu mail handle signing, /mail-token auth, and host callback headers
# ---------------------------------------------------------------------------


def _sample_handle_claims() -> dict[str, Any]:
    now_ts = int(datetime.now(UTC).timestamp())
    return {
        "mode": "dual_feishu",
        "run_mode": "production",
        "ingest_backend": "feishu_mail",
        "user_id": str(uuid.uuid4()),
        "workspace_id": str(uuid.uuid4()),
        "thread_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "automation_id": str(uuid.uuid4()),
        "execution_id": str(uuid.uuid4()),
        "period": "AM",
        "bound_provider_account_id": "ou_owner_test",
        "bound_auth_epoch": 1,
        "iat": now_ts,
        "exp": now_ts + 3600,
    }


def test_mail_exchange_handle_uses_research_admin_token_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "rh-handle-secret")

    claims = _sample_handle_claims()
    handle = md_mail.sign_mail_exchange_handle(claims)

    # Signed with research admin token; default verify passes
    verified = md_mail.verify_mail_exchange_handle(handle)
    assert verified["execution_id"] == claims["execution_id"]
    verified_explicit = md_mail.verify_mail_exchange_handle(handle, admin_token="rh-handle-secret")
    assert verified_explicit["execution_id"] == claims["execution_id"]
    with pytest.raises(md_mail.MailExchangeError) as exc_wrong:
        md_mail.verify_mail_exchange_handle(handle, admin_token="other-secret")
    assert exc_wrong.value.status_code == 401

    # Handle signed with an unknown secret fails with 401
    unknown_handle = md_mail.sign_mail_exchange_handle(claims, admin_token="unrelated-secret")
    with pytest.raises(md_mail.MailExchangeError) as exc_unknown:
        md_mail.verify_mail_exchange_handle(unknown_handle)
    assert exc_unknown.value.status_code == 401

    # Unset research admin token -> 503 bridge_not_configured for both sign and verify
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    with pytest.raises(md_mail.MailExchangeError) as exc_unconf:
        md_mail.sign_mail_exchange_handle(claims)
    assert exc_unconf.value.status_code == 503
    assert exc_unconf.value.code == "bridge_not_configured"
    with pytest.raises(md_mail.MailExchangeError) as exc_verify_unconf:
        md_mail.verify_mail_exchange_handle(handle)
    assert exc_verify_unconf.value.status_code == 503
    assert exc_verify_unconf.value.code == "bridge_not_configured"


@pytest.mark.asyncio
async def test_mail_token_router_accepts_research_token_and_rejects_invalid_or_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "rh-mail-tok")

    app = FastAPI()
    app.include_router(md_mail_router.router)
    transport = httpx.ASGITransport(app=app)

    fake_exchange = create_autospec(
        md_mail_router.exchange_market_digest_mail_token,
        return_value={"ok": True, "epoch_valid": True, "mode": "public_only", "bound_auth_epoch": 0},
    )
    body = {"mail_exchange_handle": "dummy.handle", "check_only": True}

    with patch.object(md_mail_router, "exchange_market_digest_mail_token", fake_exchange):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Research admin header -> 200
            r_rh_hdr = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Research-Admin-Token": "rh-mail-tok"},
                json=body,
            )
            assert r_rh_hdr.status_code == 200

            # 2. Research admin Bearer -> 200
            r_rh_bearer = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"Authorization": "Bearer rh-mail-tok"},
                json=body,
            )
            assert r_rh_bearer.status_code == 200

            # 3. Wrong token, legacy bridge header, & non-ASCII header values -> 401 (never 500)
            for bad_headers in (
                {},
                {"X-Dalton-Research-Admin-Token": "wrong-tok"},
                {"X-Dalton-Bridge-Token": "wrong-tok"},
                {"Authorization": "Bearer wrong-tok"},
                {"X-Dalton-Bridge-Token": "rh-mail-tok"},
                httpx.Headers([(b"x-dalton-research-admin-token", "caf\xe9".encode("latin-1"))]),
                httpx.Headers([(b"x-dalton-bridge-token", "caf\xe9".encode("latin-1"))]),
                httpx.Headers([(b"authorization", "Bearer caf\xe9".encode("latin-1"))]),
            ):
                r_bad = await client.post(
                    "/api/v1/dalton/internal/market-digest/mail-token",
                    headers=bad_headers,
                    json=body,
                )
                assert r_bad.status_code == 401

            # 4. Unconfigured research admin token -> 503
            monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
            r_unconf = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Research-Admin-Token": "rh-mail-tok"},
                json=body,
            )
            assert r_unconf.status_code == 503


def test_host_mail_callback_token_priority_and_uds_proxy_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_target_env(monkeypatch)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "rh-cb-tok")

    assert MarketDigestInternalRoutes._mail_callback_admin_token() == "rh-cb-tok"

    seen_headers: list[dict[str, str]] = []

    def _fake_http_json(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, dict[str, Any]]:
        _ = (method, url, body, timeout)
        seen_headers.append(dict(headers))
        return 200, {"ok": True}

    bundle = {
        "mode": "dual_feishu",
        "run_mode": "production",
        "ingest_backend": "feishu_mail",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "mail_exchange_handle": "h.sig",
        "user_mailbox": {
            "access_token": "user-tok",
            "expires_at": 100.0,
            "mailbox_id": "me",
        },
        "public_mailbox": {
            "tenant_access_token": "tenant-tok",
            "expires_at": 100.0,
            "mailbox_id": "pub@example.com",
        },
    }

    # Research host token -> sends X-Dalton-Research-Admin-Token + Bearer
    proxy_rh = FeishuMailReadOnlyUdsProxy(
        bundle,
        backend_base_url="http://127.0.0.1:8000",
        admin_token=MarketDigestInternalRoutes._mail_callback_admin_token(),
        http_json_fn=_fake_http_json,
    )
    status, _ = proxy_rh._call_backend_mail_token(refresh_tenant=True)
    assert status == 200
    assert seen_headers[-1]["X-Dalton-Research-Admin-Token"] == "rh-cb-tok"
    assert seen_headers[-1]["Authorization"] == "Bearer rh-cb-tok"
    assert "X-Dalton-Bridge-Token" not in seen_headers[-1]

    # When DALTON_RESEARCH_ADMIN_TOKEN is unset -> returns empty string (no fallback)
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    assert MarketDigestInternalRoutes._mail_callback_admin_token() == ""
