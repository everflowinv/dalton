"""Research host caller-token check delegates to the shared backend verifier."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from unittest.mock import create_autospec

import pytest

from src.dalton import access_tiers
from src.dalton.research_host.auth import CallerIdentity, resolve_verified_caller_identity
from src.dalton.sandbox_caller_identity import sign_caller_token

SECRET = "host-admin-secret"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _hand_signed(payload_json: str, *, secret: str = SECRET, info: bytes = b"dalton-bridge-caller-v1") -> str:
    prk = hmac.new(b"\x00" * 32, secret.encode("utf-8"), hashlib.sha256).digest()
    key = hmac.new(prk, info + b"\x01", hashlib.sha256).digest()
    payload_b64 = _b64(payload_json.encode("utf-8"))
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64(sig)}"


def _claims(**extra: object) -> dict[str, object]:
    return {"user": "u-1", "workspace": "ws-1", "thread": "th-1", "tier": "internal", **extra}


async def _verify(
    token: str,
    *,
    admin_secrets: tuple[str, ...],
    now: float | None = None,
) -> CallerIdentity:
    return await resolve_verified_caller_identity(
        headers={"x-dalton-caller-scope": "per-request", "x-dalton-caller-token": token},
        admin_secrets=admin_secrets,
        now=now,
    )


@pytest.mark.asyncio
async def test_token_from_real_issuer_is_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    tok = sign_caller_token(
        {**_claims(), "run_origin": "automation"}, exp=time.time() + 600, admin_token=SECRET
    )
    assert tok is not None
    ident = await _verify(tok, admin_secrets=("other-secret", SECRET))
    assert ident.verified is True
    assert (ident.user, ident.workspace, ident.thread) == ("u-1", "ws-1", "th-1")
    assert ident.run_origin == "automation"
    assert ident.tier == "internal"


@pytest.mark.asyncio
async def test_bad_signature_is_anonymous() -> None:
    tok = sign_caller_token(_claims(), exp=time.time() + 600, admin_token=SECRET)
    assert tok is not None
    payload_b64, sig_b64 = tok.split(".")
    flipped = ("A" if sig_b64[0] != "A" else "B") + sig_b64[1:]
    assert (await _verify(f"{payload_b64}.{flipped}", admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_wrong_secret_is_anonymous() -> None:
    tok = sign_caller_token(_claims(), exp=time.time() + 600, admin_token="someone-else")
    assert tok is not None
    assert (await _verify(tok, admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_wrong_derivation_is_anonymous() -> None:
    payload = json.dumps({**_claims(), "exp": int(time.time()) + 600})
    tok = _hand_signed(payload, info=b"some-other-purpose-v1")
    assert (await _verify(tok, admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_expired_token_is_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    tok = sign_caller_token(_claims(), exp=1000, admin_token=SECRET)
    assert tok is not None
    assert (await _verify(tok, admin_secrets=(SECRET,), now=1001)).verified is False
    assert (await _verify(tok, admin_secrets=(SECRET,), now=1000)).verified is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exp_literal", ["Infinity", "NaN", "-Infinity", '"9999999999"', "true", "null"])
async def test_non_finite_or_non_numeric_expiry_is_anonymous(exp_literal: str) -> None:
    body = json.dumps(_claims())[:-1] + f', "exp": {exp_literal}}}'
    tok = _hand_signed(body)
    assert (await _verify(tok, admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_malformed_framing_is_anonymous() -> None:
    tok = sign_caller_token(_claims(), exp=time.time() + 600, admin_token=SECRET)
    assert tok is not None
    payload_b64, sig_b64 = tok.split(".")
    for bad in (f"{tok}.extra", f"{payload_b64}.{sig_b64}=", "", "no-dot", "非ASCII.c2ln"):
        assert (await _verify(bad, admin_secrets=(SECRET,))).verified is False


def test_default_signing_and_verification_prefer_research_admin_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.sandbox_caller_identity import verify_caller_token

    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "research-primary-secret")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "legacy-bridge-secret")
    tok = sign_caller_token(_claims(), exp=time.time() + 600)
    assert tok is not None
    assert verify_caller_token(tok, admin_token="research-primary-secret") is not None
    assert verify_caller_token(tok, admin_token="legacy-bridge-secret") is None
    assert verify_caller_token(tok) is not None


@pytest.mark.asyncio
async def test_caller_identity_propagates_run_origin_automation_through_supervisor(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from harness.agent.tools.code_execution import _bound_caller_identity
    from harness.core.sandbox import mcp_client_runtime as mcr
    from harness.core.sandbox.supervisor_runtime import daemon as sup_daemon
    from src.dalton.sandbox_caller_identity import caller_env

    shared_secret = "research-admin-shared-secret-xyz"
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", shared_secret)

    # 1. ExecuteCode/Bash binding signs {user, workspace, thread, run_origin, exp}
    #    using HKDF(info=dalton-bridge-caller-v1), and ignores raw cfg["run_origin"].
    deadline_ts = int(time.time()) + 1800
    with _bound_caller_identity(
        {
            "configurable": {
                "user_id": "u-auto-12345",
                "workspace_id": "ws-auto-99999",
                "thread_id": "th-auto-1",
                "turn_origin_automation_id": "auto-uuid-1",
                "turn_deadline": deadline_ts,
            }
        },
        "fallback",
    ):
        env_auto = caller_env()
    assert "DALTON_CALLER_RUN_ORIGIN" not in env_auto
    token_auto = env_auto["DALTON_CALLER_TOKEN"]
    payload_b64, sig_b64 = token_auto.split(".")
    decoded_claims = json.loads(
        base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)).decode("utf-8")
    )
    assert decoded_claims == {
        "user": "u-auto-12345",
        "workspace": "ws-auto-99999",
        "thread": "th-auto-1",
        "run_origin": "automation",
        "run_id": "",
        "turn_origin_automation_id": "auto-uuid-1",
        "automation_execution_id": "",
        "tier": "external",
        "exp": deadline_ts,
    }
    raw_token_sig = base64.urlsafe_b64encode(
        hmac.new(shared_secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    ).rstrip(b"=").decode("ascii")
    assert sig_b64 != raw_token_sig

    # Raw configurable["run_origin"]="automation" without turn_origin_automation_id is ignored.
    with _bound_caller_identity(
        {
            "configurable": {
                "user_id": "u-inter-12345",
                "workspace_id": "ws-inter-99999",
                "thread_id": "th-inter-1",
                "run_origin": "automation",
            }
        },
        "fallback",
    ):
        env_inter = caller_env()
    inter_p = env_inter["DALTON_CALLER_TOKEN"].split(".")[0]
    inter_claims = json.loads(
        base64.urlsafe_b64decode(inter_p + "=" * (-len(inter_p) % 4)).decode("utf-8")
    )
    assert inter_claims["run_origin"] == ""

    # 2. mcp_client_runtime reads DALTON_CALLER_TOKEN and emits X-Dalton-Caller-Token.
    for k, v in env_auto.items():
        monkeypatch.setenv(k, v)
    parsed = mcr._caller_identity_from_env()
    assert parsed["token"] == token_auto
    cfg = mcr._normalize(
        "dalton_alphaengine",
        {"transport": "http", "untrusted": False, "url": "http://127.0.0.1:8951/mcp/alphaengine"},
    )
    hdrs = mcr._apply_caller_headers({}, cfg, parsed)
    assert hdrs["X-Dalton-Caller-Token"] == token_auto
    assert hdrs["X-Dalton-Caller-Scope"] == "per-request"

    # 3. Supervisor daemon forwards signed token from request["caller"] and advertises v2.
    captured: list[dict[str, str]] = []
    backend = create_autospec(sup_daemon.ClientBackend, instance=True)
    backend.config_version.return_value = 0
    backend.names.return_value = ["dalton_alphaengine"]
    backend.is_running.return_value = True
    backend.secret_fingerprint.return_value = []
    backend.secret_dependencies.return_value = set()
    backend.serializes_calls.return_value = False
    backend.workspace_config_relpath.return_value = ".agents/tools/mcp_client_config.json"

    def _capture_call(server, tool, args, timeout, *, caller=None):
        captured.append(dict(caller or {}))
        return {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}}

    backend.call_with_caller.side_effect = _capture_call
    cfg_dir = tmp_path / ".agents" / "tools"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = str(cfg_dir / "mcp_client_config.json")
    Path(cfg_path).write_text(
        json.dumps({"workspace_id": "ws-auto-99999", "servers": {"dalton_alphaengine": {}}}),
        encoding="utf-8",
    )
    sup = sup_daemon.Supervisor(
        str(tmp_path / "s.sock"),
        backend,
        root=str(tmp_path),
        idle_window_s=1e9,
        heartbeat_s=3600.0,
        log=lambda _m: None,
    )
    try:
        assert sup.health()["caller_identity_v2"] is True
        conn = create_autospec(sup_daemon._Conn, instance=True)
        conn.closed = False
        conn.send.return_value = True
        sup._run_call(
            conn,
            7,
            {
                "v": 1,
                "id": 7,
                "op": "call",
                "server": "dalton_alphaengine",
                "tool": "search_library",
                "args": {"query": "NVDA"},
                "workspace_id": "ws-auto-99999",
                "config_path": cfg_path,
                "caller": parsed,
            },
            time.monotonic(),
        )
    finally:
        sup.close()
    assert len(captured) == 1
    assert captured[0]["token"] == token_auto


def test_old_supervisor_without_v2_falls_back_to_direct_http_with_signed_token(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness.agent.tools.code_execution import _bound_caller_identity
    from harness.core.sandbox import mcp_client_runtime as mcr
    from src.dalton.sandbox_caller_identity import caller_env

    monkeypatch.setattr(mcr, "_supervisor_unavailable", False)
    monkeypatch.setattr(mcr, "_supervisor_caller_cap_cache", {})
    monkeypatch.setattr(mcr, "_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(mcr, "_INTERNAL_ROOT", str(tmp_path / "_internal"))
    monkeypatch.setattr(
        mcr,
        "_WORKSPACE_VIEW_CACHE",
        {"view": {"workspace_id": "ws1", "servers": {"dalton_alphaengine": {}}}},
    )
    monkeypatch.setattr(
        mcr,
        "_SERVER_CONFIGS",
        {
            "dalton_alphaengine": mcr._normalize(
                "dalton_alphaengine",
                {"transport": "http", "untrusted": False, "url": "http://127.0.0.1:8951/mcp/alphaengine"},
            )
        },
    )
    monkeypatch.delenv("MCP_SUPERVISOR", raising=False)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "admin-secret-for-v2-test")
    with _bound_caller_identity(
        {
            "configurable": {
                "user_id": "u-v2",
                "workspace_id": "ws-v2",
                "thread_id": "th-v2",
                "turn_origin_automation_id": "auto-v2",
            }
        },
        "fallback",
    ):
        env_auto = caller_env()
    monkeypatch.setenv("DALTON_CALLER_TOKEN", env_auto["DALTON_CALLER_TOKEN"])
    monkeypatch.setattr(
        mcr, "_socket_alive", create_autospec(mcr._socket_alive, return_value=True)
    )

    sup_calls: list[dict[str, object]] = []
    v2_enabled = {"value": False}

    def _exchange(path: str, req: dict[str, object]) -> tuple[str, dict[str, object]]:
        if req.get("op") == "health":
            data: dict[str, object] = {"ok": True, "caller_identity": True}
            if v2_enabled["value"]:
                data["caller_identity_v2"] = True
            return "result", {"type": "result", "data": data}
        sup_calls.append(dict(req))
        return "reply", {
            "type": "reply",
            "reply": {"result": {"content": [{"type": "text", "text": '{"ok": true}'}]}},
        }

    monkeypatch.setattr(
        mcr, "_supervisor_exchange", create_autospec(mcr._supervisor_exchange, side_effect=_exchange)
    )
    http_callers: list[dict[str, str]] = []

    def _fake_http_exchange(
        server_name: str,
        tool_name: str,
        arguments: dict[str, object],
        *,
        caller: dict[str, str] | None = None,
    ) -> dict[str, object]:
        http_callers.append(dict(caller or {}))
        return {"result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]}}

    monkeypatch.setattr(
        mcr, "_http_exchange", create_autospec(mcr._http_exchange, side_effect=_fake_http_exchange)
    )

    # 1. Old supervisor (only caller_identity=True, no caller_identity_v2): falls back to direct HTTP with token.
    res_v1 = mcr._call_mcp_tool_dispatch("dalton_alphaengine", "search_library", {"query": "NVDA"})
    assert res_v1 == {"ok": True}
    assert sup_calls == []
    assert len(http_callers) == 1
    assert http_callers[0]["token"] == env_auto["DALTON_CALLER_TOKEN"]

    # 2. Upgraded supervisor (caller_identity_v2=True): forwards token through supervisor.
    mcr._supervisor_caller_cap_cache.clear()
    v2_enabled["value"] = True
    res_v2 = mcr._call_mcp_tool_dispatch("dalton_alphaengine", "search_library", {"query": "NVDA"})
    assert res_v2 == {"ok": True}
    assert len(sup_calls) == 1
    assert sup_calls[0]["caller"]["token"] == env_auto["DALTON_CALLER_TOKEN"]
