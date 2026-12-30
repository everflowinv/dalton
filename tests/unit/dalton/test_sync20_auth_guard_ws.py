"""Regression tests for sync20 Stage 2 Round 2: auth, Host/Origin guard, CORS,
market-data WebSocket session expiry/revocation, sandbox host owner rejection,
and server-only request field filtering."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import create_autospec

import jwt
import pytest
from fastapi import Depends, FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

from src.config import env
from src.config import settings as app_settings
from src.dalton import auth as dalton_auth
from src.dalton.auth import dispatch as dispatch_mod
from src.dalton.auth import local_router
from src.dalton.auth import tokens as tokens_mod
from src.dalton.services import member_removal_state
from src.server.app import market_data_ws as ws_mod
from src.server.app import middleware
from src.server.app.threads import messaging as msg_mod
from src.server.auth import jwt_bearer, owner_requests, ws_auth
from src.server.models.chat import ChatRequest
from src.server.services import account as account_svc
from src.server.services.market_data_feed import MarketDataFeed
from src.server.utils import api as api_utils
from src.utils.cache.redis_cache import RedisCacheClient

TEST_JWT_SECRET = "sync20-round2-local-jwt-secret-32-chars-minimum!!"
VALID_SERVICE_TOKEN = "sync20-round2-service-token-at-least-32-chars!!"


def _build_guarded_app(monkeypatch: pytest.MonkeyPatch, *, auth_mode: str) -> FastAPI:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setattr(env, "SERVER_BASE_URL", "http://localhost:8000")
    monkeypatch.setattr(env, "PUBLIC_APP_URL", "http://localhost:5173")
    monkeypatch.setattr(env, "SERVER_SANDBOX_URL", "")
    monkeypatch.setattr(env, "SERVER_LOOPBACK_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(env, "SERVER_ALLOWED_HOSTS", ())
    monkeypatch.delenv("DALTON_FRONTEND_URL", raising=False)
    monkeypatch.delenv("DALTON_TRUSTED_APP_ORIGINS", raising=False)

    app = FastAPI()

    @app.post("/api/v1/write-check")
    async def write_check() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(local_router.local_auth_router)
    app.add_middleware(
        middleware._CORSMiddleware,
        allow_methods=["*"],
        **middleware.cors_options([]),
    )
    middleware._install_loopback_guard(app)
    return app


# ---------------------------------------------------------------------------
# 1. Host/Origin guard: skipped when Dalton auth is enabled, kept in no-login OSS,
#    and local refresh/logout still enforces CSRF origin checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
def test_dalton_auth_skips_loopback_guard_for_public_host_and_origin_post(
    monkeypatch: pytest.MonkeyPatch, auth_mode: str
) -> None:
    app = _build_guarded_app(monkeypatch, auth_mode=auth_mode)
    assert app.state.loopback_guard is None

    client = TestClient(app, base_url="http://localhost:8000")
    resp = client.post(
        "/api/v1/write-check",
        headers={
            "Host": "dalton.public.example",
            "Origin": "https://dalton.public.example",
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_no_login_oss_keeps_loopback_guard_and_rejects_public_host_and_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _build_guarded_app(monkeypatch, auth_mode="oss")
    assert app.state.loopback_guard is not None

    client = TestClient(app, base_url="http://localhost:8000")
    resp = client.post(
        "/api/v1/write-check",
        headers={
            "Host": "dalton.public.example",
            "Origin": "https://dalton.public.example",
        },
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "host_not_allowed"


@pytest.mark.parametrize(
    "endpoint",
    ["/api/v1/dalton/auth/local/refresh", "/api/v1/dalton/auth/local/logout"],
)
def test_local_auth_refresh_and_logout_still_enforce_csrf_when_loopback_guard_skipped(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    app = _build_guarded_app(monkeypatch, auth_mode="local")
    assert app.state.loopback_guard is None
    monkeypatch.setenv("DALTON_FRONTEND_URL", "https://dalton.public.example")

    client = TestClient(app, base_url="https://dalton.public.example")
    resp = client.post(
        endpoint,
        headers={
            "Host": "dalton.public.example",
            "Origin": "https://evil.example",
        },
    )
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# 2. CORS origins include DALTON_FRONTEND_URL and DALTON_TRUSTED_APP_ORIGINS
# ---------------------------------------------------------------------------


def test_cors_options_includes_dalton_frontend_url_and_trusted_app_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(env, "SERVER_BASE_URL", "https://api.example.com")
    monkeypatch.setattr(env, "PUBLIC_APP_URL", "https://api.example.com")
    monkeypatch.setenv("DALTON_FRONTEND_URL", "https://app.dalton.example/dashboard")
    monkeypatch.setenv(
        "DALTON_TRUSTED_APP_ORIGINS",
        "https://alt1.dalton.example, https://alt2.dalton.example:8443/path",
    )

    opts = middleware.cors_options([])
    assert opts["allow_credentials"] is True
    assert opts["allow_origins"] == [
        "https://api.example.com",
        "https://app.dalton.example",
        "https://alt1.dalton.example",
        "https://alt2.dalton.example:8443",
    ]

    # When DALTON_TRUSTED_APP_ORIGINS is unset (prod preflight 10.2), DALTON_FRONTEND_URL still applies.
    monkeypatch.delenv("DALTON_TRUSTED_APP_ORIGINS", raising=False)
    opts_fe_only = middleware.cors_options([])
    assert opts_fe_only["allow_origins"] == [
        "https://api.example.com",
        "https://app.dalton.example",
    ]

    # Live middleware echoes the Dalton trusted origin with credentials allowed.
    monkeypatch.setenv("DALTON_TRUSTED_APP_ORIGINS", "https://alt1.dalton.example")
    app = FastAPI()

    @app.get("/api/v1/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(
        middleware._CORSMiddleware,
        allow_methods=["*"],
        **middleware.cors_options([]),
    )
    client = TestClient(app, base_url="https://api.example.com")
    resp = client.get("/api/v1/ping", headers={"Origin": "https://alt1.dalton.example"})
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "https://alt1.dalton.example"
    assert resp.headers["access-control-allow-credentials"] == "true"


# ---------------------------------------------------------------------------
# 3 & 4. Market-data WebSocket: Supabase AuthInfo expiry + core ticket subscribe/revocation
# ---------------------------------------------------------------------------


class _FakeFeedHandle:
    def __init__(self, on_message: Any) -> None:
        self.on_message = on_message
        self.subscribed_symbols: set[str] = set()
        self.closed = False

    async def subscribe(self, symbols: list[str]) -> None:
        self.subscribed_symbols.update(symbols)

    async def unsubscribe(self, symbols: list[str]) -> None:
        self.subscribed_symbols.difference_update(symbols)

    async def close(self) -> None:
        self.closed = True


class _FakeMarketFeed:
    def __init__(self) -> None:
        self.handle: _FakeFeedHandle | None = None

    async def start(self) -> None:
        return None

    def register_consumer(self, _consumer_id: str, on_message: Any) -> _FakeFeedHandle:
        self.handle = _FakeFeedHandle(on_message)
        return self.handle


def _disabled_cache() -> RedisCacheClient:
    cache = create_autospec(RedisCacheClient, instance=True)
    cache.enabled = False
    cache.client = None
    return cache


def test_supabase_ws_handshake_preserves_token_expiry_and_closes_when_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setattr(ws_auth, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setattr(app_settings, "SUPABASE_URL", "https://example.supabase.co")

    exp_ts = time.time() + 0.15
    raw_token = jwt.encode(
        {
            "sub": "sb-user-1",
            "email": "analyst@dalton.org",
            "aud": "authenticated",
            "exp": int(exp_ts) + 60,
        },
        "test-only-hs256-for-claims-parse",
        algorithm="HS256",
    )

    monkeypatch.setattr(
        dalton_auth,
        "_ensure_dalton_auth_ready",
        create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
    )
    monkeypatch.setattr(
        jwt_bearer,
        "_decode_token",
        create_autospec(
            jwt_bearer._decode_token,
            return_value=jwt_bearer.AuthInfo(
                user_id="sb-user-1",
                auth_provider="email",
                email="analyst@dalton.org",
                expires_at=exp_ts,
            ),
        ),
    )
    monkeypatch.setattr(
        dalton_auth,
        "is_team_member",
        create_autospec(dalton_auth.is_team_member, return_value=True),
    )
    monkeypatch.setattr(
        member_removal_state,
        "require_member_access_not_revoked",
        create_autospec(
            member_removal_state.require_member_access_not_revoked, return_value=None
        ),
    )
    monkeypatch.setattr(
        dispatch_mod,
        "is_user_access_revoked",
        create_autospec(dispatch_mod.is_user_access_revoked, return_value=False),
    )

    # Direct handshake assertion: AuthInfo carries the signed token's expires_at
    ws_probe = create_autospec(WebSocket, instance=True)
    ws_probe.headers = {"authorization": f"Bearer {raw_token}"}
    ws_probe.query_params = {}
    ws_probe.state = type("State", (), {})()
    auth_info = asyncio.run(ws_auth.authenticate_websocket(ws_probe))
    assert isinstance(auth_info, jwt_bearer.AuthInfo)
    assert auth_info.user_id == "sb-user-1"
    assert auth_info.expires_at == exp_ts

    # End-to-end WS route: connection closes with 4001 once expires_at passes
    feed = _FakeMarketFeed()
    monkeypatch.setattr(ws_mod, "get_cache_client", lambda: _disabled_cache())
    monkeypatch.setattr(
        ws_mod.MarketDataFeed,
        "get_instance",
        create_autospec(MarketDataFeed.get_instance, return_value=feed),
    )
    monkeypatch.setattr(ws_mod, "_WATCH_S", 0.05)
    monkeypatch.setattr(
        ws_mod, "admit", create_autospec(account_svc.admit, return_value=None)
    )

    app = FastAPI()
    app.include_router(ws_mod.router)
    client = TestClient(app)
    with client.websocket_connect(
        f"/ws/v1/market-data/aggregates/stock?interval=second&token={raw_token}"
    ) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert exc.value.code == ws_mod._CLOSE_SESSION_EXPIRED


def test_core_ticket_ws_subscribes_receives_quotes_and_closes_on_session_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setattr(ws_auth, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("JWT_SIGNING_SECRET", TEST_JWT_SECRET)
    monkeypatch.setenv("DALTON_WS_SESSION_RECHECK_SECONDS", "0.05")

    ticket, _ = tokens_mod.issue_local_ws_ticket(user_id="core-u1", session_id="core-sid1")

    revoked = {"value": False}

    async def _check_session(*, user_id: str, session_id: str) -> bool:
        assert user_id == "core-u1" and session_id == "core-sid1"
        if revoked["value"]:
            raise HTTPException(status_code=401, detail="Session has been revoked")
        return True

    monkeypatch.setattr(
        dispatch_mod,
        "verify_local_session_active",
        create_autospec(dispatch_mod.verify_local_session_active, side_effect=_check_session),
    )
    monkeypatch.setattr(
        dispatch_mod,
        "_consume_ws_ticket_jti",
        create_autospec(dispatch_mod._consume_ws_ticket_jti, return_value=None),
    )

    feed = _FakeMarketFeed()
    monkeypatch.setattr(ws_mod, "get_cache_client", lambda: _disabled_cache())
    monkeypatch.setattr(
        ws_mod.MarketDataFeed,
        "get_instance",
        create_autospec(MarketDataFeed.get_instance, return_value=feed),
    )

    # Confirm authenticate_websocket returns AuthInfo(user_id=..., expires_at=None)
    ws_probe = create_autospec(WebSocket, instance=True)
    ws_probe.headers = {}
    ws_probe.query_params = {"ticket": ticket}
    ws_probe.state = type("State", (), {})()
    auth_info = asyncio.run(ws_auth.authenticate_websocket(ws_probe))
    assert isinstance(auth_info, jwt_bearer.AuthInfo)
    assert auth_info.user_id == "core-u1"
    assert auth_info.expires_at is None

    # Now exercise the real WS endpoint: subscribe, receive a quote, then revoke session
    async def _run_proxy() -> None:
        fresh_ticket, _ = tokens_mod.issue_local_ws_ticket(
            user_id="core-u1", session_id="core-sid1"
        )
        sent_frames: list[str] = []
        closed: list[tuple[int, str]] = []
        sub_delivered = asyncio.Event()
        incoming: asyncio.Queue[str] = asyncio.Queue()
        await incoming.put('{"action":"subscribe","symbols":["AAPL"]}')

        class _LiveSocket:
            def __init__(self) -> None:
                self.headers: dict[str, str] = {}
                self.query_params: dict[str, str] = {"ticket": fresh_ticket}
                self.state = type("State", (), {})()
                self.scope = {"type": "websocket", "headers": []}

            async def accept(self) -> None:
                return None

            async def receive_text(self) -> str:
                msg = await incoming.get()
                sub_delivered.set()
                return msg

            async def send_text(self, text: str) -> None:
                sent_frames.append(text)

            async def close(self, code: int = 1000, reason: str = "") -> None:
                closed.append((code, reason))

        sock = _LiveSocket()
        proxy_task = asyncio.create_task(
            ws_mod.ws_market_data_proxy(sock, "stock", "second", "realtime", "raw")
        )
        try:
            await asyncio.wait_for(sub_delivered.wait(), timeout=2.0)
            # Wait briefly for subscribe control frame to register symbol
            for _ in range(40):
                if feed.handle and "AAPL" in feed.handle.subscribed_symbols:
                    break
                await asyncio.sleep(0.01)
            assert feed.handle is not None
            assert "AAPL" in feed.handle.subscribed_symbols

            # Push a quote frame through the feed consumer and verify delivery
            quote_frame = '{"ev":"A","sym":"AAPL","c":225.5}'
            await feed.handle.on_message(quote_frame, None)
            assert quote_frame in sent_frames

            # Revoke session -> revocation watcher closes socket with 1008 and proxy exits
            revoked["value"] = True
            await asyncio.wait_for(proxy_task, timeout=2.0)
            assert any(code == 1008 for code, _ in closed)
        finally:
            if not proxy_task.done():
                proxy_task.cancel()
                await asyncio.gather(proxy_task, return_exceptions=True)

    asyncio.run(_run_proxy())


# ---------------------------------------------------------------------------
# 5. Sandbox host refuses unauthenticated requests; service-token self-calls pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("auth_mode", ["oss", "supabase", "local"])
def test_sandbox_host_rejects_unauthenticated_requests_but_allows_service_token_self_call(
    monkeypatch: pytest.MonkeyPatch, auth_mode: str
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setattr(api_utils, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setattr(env, "SERVER_BASE_URL", "http://localhost:8000")
    monkeypatch.setattr(env, "PUBLIC_APP_URL", "http://localhost:8000")
    monkeypatch.setattr(env, "SERVER_SANDBOX_URL", "https://sandbox.example.com")
    monkeypatch.setitem(
        env.URL_SOURCES,
        "SERVER_SANDBOX_URL",
        env.UrlSource("set", "https://sandbox.example.com"),
    )
    monkeypatch.delenv(owner_requests.OWNER_SECRET_ENV, raising=False)
    monkeypatch.delenv("LANGALPHA_DESKTOP_APP", raising=False)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", VALID_SERVICE_TOKEN)
    monkeypatch.setattr(api_utils, "_SERVICE_TOKEN", VALID_SERVICE_TOKEN)
    monkeypatch.setattr(
        api_utils, "admit_caller", create_autospec(api_utils.admit_caller, return_value=None)
    )
    monkeypatch.setattr(
        member_removal_state,
        "admit_member_not_removed",
        create_autospec(member_removal_state.admit_member_not_removed, return_value=None),
    )
    if auth_mode == "supabase":
        monkeypatch.setattr(
            dalton_auth,
            "_ensure_dalton_auth_ready",
            create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
        )

    app = FastAPI()

    @app.post("/api/v1/callback")
    async def callback(
        request: Request,
        user_id: str = Depends(api_utils.get_current_user_id),
    ) -> dict[str, Any]:
        return {"user_id": user_id, "is_server": api_utils.is_server_request(request)}

    client = TestClient(app)

    # Unauthenticated request naming the sandbox host is refused (401)
    unauth = client.post("/api/v1/callback", headers={"Host": "sandbox.example.com"})
    assert unauth.status_code == 401

    # Even with no INTERNAL_SERVICE_TOKEN in OSS mode, is_server_request refuses sandbox host
    if auth_mode == "oss":
        monkeypatch.delenv("INTERNAL_SERVICE_TOKEN", raising=False)
        sandbox_req = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/callback",
                "headers": [(b"host", b"sandbox.example.com")],
                "client": ("127.0.0.1", 50000),
                "query_string": b"",
            }
        )
        assert api_utils.is_server_request(sandbox_req) is False
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", VALID_SERVICE_TOKEN)

    # Self-call carrying the valid service token passes normally on the sandbox host
    svc_resp = client.post(
        "/api/v1/callback",
        headers={
            "Host": "sandbox.example.com",
            "X-Service-Token": VALID_SERVICE_TOKEN,
            "X-User-Id": "u-self-call",
        },
    )
    assert svc_resp.status_code == 200
    assert svc_resp.json() == {"user_id": "u-self-call", "is_server": True}


# ---------------------------------------------------------------------------
# 6. Real internal dispatch vs ordinary browser submit: internal notification
#    fields are preserved ONLY on the internal dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
def test_internal_notification_fields_accepted_only_on_real_internal_dispatch(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, auth_mode: str
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", VALID_SERVICE_TOKEN)
    monkeypatch.setattr("src.utils.refusals._seen", {})

    delivery_stamp = {"automation_id": "auto-1", "execution_id": "exec-1"}
    payload = ChatRequest(
        workspace_id="ws-1",
        messages=[{"role": "user", "content": "notification"}],
        query_type="system",
        automation_delivery=delivery_stamp,
        llm_model_system_only=True,
        steer_job_id="steer-job-1",
        turn_sender_token="pat",
        resume_of_run_id="run-old-1",
        without_computer=True,
        resumes_run_id="waiting-run-1",
        waited_s=12.5,
    )

    internal_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/threads/t1/messages",
            "headers": [
                (b"host", b"127.0.0.1:8000"),
                (b"x-service-token", VALID_SERVICE_TOKEN.encode()),
                (b"x-dispatch", b"background"),
            ],
            "client": ("127.0.0.1", 51000),
            "query_string": b"",
        }
    )
    browser_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/threads/t1/messages",
            "headers": [
                (b"host", b"app.dalton.example"),
                (b"origin", b"https://app.dalton.example"),
            ],
            "client": ("203.0.113.5", 51001),
            "query_string": b"",
        }
    )

    kept = msg_mod._client_body(payload, internal_req, user_id="u1")
    assert kept.query_type == "system"
    assert kept.automation_delivery == delivery_stamp
    assert kept.llm_model_system_only is True
    assert kept.steer_job_id == "steer-job-1"
    assert kept.turn_sender_token == "pat"
    assert kept.resume_of_run_id == "run-old-1"
    assert kept.without_computer is True
    assert kept.resumes_run_id == "waiting-run-1"
    assert kept.waited_s == 12.5

    stripped = msg_mod._client_body(payload, browser_req, user_id="u1")
    assert stripped.query_type is None
    assert stripped.automation_delivery is None
    assert stripped.llm_model_system_only is False
    assert stripped.steer_job_id is None
    assert stripped.turn_sender_token is None
    assert stripped.resume_of_run_id is None
    assert stripped.without_computer is None
    assert stripped.resumes_run_id is None
    assert stripped.waited_s is None
    assert any(
        r.getMessage().startswith("[guard:chat.server_only_fields]")
        for r in caplog.records
    )
