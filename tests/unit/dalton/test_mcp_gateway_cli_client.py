"""Unit tests for built-in CLI OAuth client (`dalton-cli`), /api token verification,
`/api/v1/auth/cli` discovery, and company script write rejection."""

from __future__ import annotations

import secrets
import time
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import jwt
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.dalton.mcp_gateway import cli_client
from src.dalton.mcp_gateway import oauth as mcp_oauth
from src.dalton.services import company_automations, company_script_writes as script_writes
from src.server.app import users as users_mod
from src.server.auth import oauth_resource
from src.server.dependencies.principal import Principal, _principal
from src.server.models.automation import CompanyScriptUpdate
from src.server.services import cli_tokens
from tests.unit.dalton.test_mcp_gateway_oauth import (
    MCP_RESOURCE_URL,
    PUBLIC_ORIGIN,
    _register_dcr_client,
    _wire_gateway_test_env,
)

API_AUDIENCE = f"{PUBLIC_ORIGIN}/api"
CLI_REDIRECT = "http://127.0.0.1:43210/callback"

_REAL_CHECK_MEMBER_STATUS_LIVE = mcp_oauth.check_team_member_status_live
_REAL_DB_GET_GRANT = mcp_oauth._db_get_grant
_REAL_SIGNING_REFRESH = oauth_resource._signing_keys.refresh
_REAL_REQUIRE_COMPANY_READ = company_automations.require_company_scope_read_access


def _run_cli_pkce_flow(
    client: TestClient,
    *,
    redirect_uri: str = CLI_REDIRECT,
    scope: str = "openid profile email offline_access agent:read agent:run workspace:write",
    resource: str | None = None,
) -> dict[str, Any]:
    verifier = secrets.token_urlsafe(48)
    challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": cli_client.CLI_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": "cli-state-1",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if resource is not None:
        params["resource"] = resource
    auth_resp = client.get(
        "/api/v1/oauth/mcp/authorize", params=params, follow_redirects=False
    )
    assert auth_resp.status_code == 302, auth_resp.text
    req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]

    consent_get = client.get(f"/api/v1/oauth/mcp/consent/{req_id}")
    assert consent_get.status_code == 200, consent_get.text
    consent_data = consent_get.json()

    consent_post = client.post(
        f"/api/v1/oauth/mcp/consent/{req_id}",
        json={"decision": "approve"},
    )
    assert consent_post.status_code == 200, consent_post.text
    redirect_url = consent_post.json()["redirect_url"]
    code = parse_qs(urlsplit(redirect_url).query)["code"][0]

    token_resp = client.post(
        "/api/v1/oauth/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": cli_client.CLI_CLIENT_ID,
            "code_verifier": verifier,
        },
    )
    assert token_resp.status_code == 200, token_resp.text
    return {
        "req_id": req_id,
        "consent_data": consent_data,
        "token_data": token_resp.json(),
        "code": code,
        "redirect_uri": redirect_uri,
        "verifier": verifier,
    }


def _mint_raw_cli_token(
    *,
    user_id: str = "ext-user-001",
    grant_id: str = "grant-1",
    client_id: str = cli_client.CLI_CLIENT_ID,
    aud: str | list[str] = API_AUDIENCE,
    iss: str = PUBLIC_ORIGIN,
    scopes: list[str] | None = None,
    authorization_id: str | None = None,
) -> str:
    priv_key, kid, _ = mcp_oauth.load_signing_key()
    now = int(time.time())
    payload: dict[str, Any] = {
        "iss": iss,
        "aud": aud,
        "sub": user_id,
        "client_id": client_id,
        "scope": " ".join(scopes if scopes is not None else ["agent:read", "agent:run"]),
        "sid": grant_id,
        "jti": str(uuid4()),
        "iat": now,
        "exp": now + 3600,
    }
    if authorization_id:
        payload["aid"] = authorization_id
    return jwt.encode(
        payload, priv_key, algorithm="RS256", headers={"typ": "at+jwt", "kid": kid}
    )


class TestCliIssuance:
    def test_cli_authorize_exchange_refresh_binds_api_audience_end_to_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, db, _, _, _ = _wire_gateway_test_env(monkeypatch, with_rest_routes=True)
        flow = _run_cli_pkce_flow(client, redirect_uri="http://127.0.0.1:51999/callback")

        # Built-in client is never inserted into DB.
        assert cli_client.CLI_CLIENT_ID not in db.clients

        # Consent payload exposes builtin source and does not mark name self-asserted.
        consent = flow["consent_data"]
        assert consent["registration_source"] == "builtin"
        assert consent["client_name_self_asserted"] is False
        assert consent["resource"] == API_AUDIENCE
        assert [s["scope"] for s in consent["scopes"]] == [
            "offline_access",
            "agent:read",
            "agent:run",
            "workspace:write",
        ]

        # Access token has /api audience and no OIDC scopes.
        token_data = flow["token_data"]
        claims = jwt.decode(token_data["access_token"], options={"verify_signature": False})
        assert claims["iss"] == PUBLIC_ORIGIN
        assert claims["aud"] == API_AUDIENCE
        assert claims["client_id"] == cli_client.CLI_CLIENT_ID
        assert set(claims["scope"].split()) == {"agent:read", "agent:run", "workspace:write"}

        # Stored grant and refresh token also bind to /api.
        grant = db.grants[claims["sid"]]
        assert grant["resource"] == API_AUDIENCE
        assert len(db.refresh_tokens) == 1
        rt_row = next(iter(db.refresh_tokens.values()))
        assert rt_row["resource"] == API_AUDIENCE

        # Refresh keeps /api audience and rotates cleanly.
        refresh_resp = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": token_data["refresh_token"],
                "client_id": cli_client.CLI_CLIENT_ID,
            },
        )
        assert refresh_resp.status_code == 200, refresh_resp.text
        refreshed = refresh_resp.json()
        refreshed_claims = jwt.decode(
            refreshed["access_token"], options={"verify_signature": False}
        )
        assert refreshed_claims["aud"] == API_AUDIENCE
        assert refreshed_claims["client_id"] == cli_client.CLI_CLIENT_ID

        # Refresh with wrong resource (/mcp) is rejected.
        bad_refresh = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refreshed["refresh_token"],
                "client_id": cli_client.CLI_CLIENT_ID,
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert bad_refresh.status_code == 400
        assert bad_refresh.json()["error"] == "invalid_target"

    def test_cli_scopes_follow_upstream_order_and_strip_oidc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        expected = [
            s
            for s in cli_tokens.SCOPES
            if s in {"agent:read", "agent:run", "workspace:write", "data:read"}
        ]
        assert expected == ["agent:read", "agent:run", "workspace:write", "data:read"]
        assert cli_client.cli_scopes() == expected

        # OIDC-only scope falls back to default four resource scopes (keeping offline_access).
        flow = _run_cli_pkce_flow(client, scope="openid profile email offline_access")
        token_scopes = flow["token_data"]["scope"].split()
        assert token_scopes == [*expected, "offline_access"]

        # Disallowed scopes are rejected (data:read is now allowed).
        for bad_scope in (
            "computer:write",
            "drive:read",
            "openid computer:write",
            "unknown:x",
        ):
            resp = client.get(
                "/api/v1/oauth/mcp/authorize",
                params={
                    "response_type": "code",
                    "client_id": cli_client.CLI_CLIENT_ID,
                    "redirect_uri": CLI_REDIRECT,
                    "scope": bad_scope,
                    "code_challenge": mcp_oauth.compute_pkce_s256_challenge(secrets.token_urlsafe(48)),
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            assert resp.status_code == 400, (bad_scope, resp.text)
            assert resp.json()["error"] == "invalid_scope"

    def test_cli_resource_param_must_match_api_audience(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        ok_flow = _run_cli_pkce_flow(client, resource=API_AUDIENCE)
        assert ok_flow["token_data"]["access_token"]

        bad = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": cli_client.CLI_CLIENT_ID,
                "redirect_uri": CLI_REDIRECT,
                "scope": "agent:read",
                "resource": MCP_RESOURCE_URL,
                "code_challenge": mcp_oauth.compute_pkce_s256_challenge(secrets.token_urlsafe(48)),
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid_target"

    def test_cli_loopback_redirect_rules_and_allowlist_independence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        # Deployment sets a strict allowlist for third-party clients.
        monkeypatch.setenv("DALTON_MCP_ALLOWED_REDIRECT_URIS", "https://thirdparty.example/cb")

        # Built-in CLI still works on any 127.0.0.1:<port>/callback.
        flow = _run_cli_pkce_flow(client, redirect_uri="http://127.0.0.1:45678/callback")
        assert flow["token_data"]["access_token"]

        # Reject missing port, trailing dot, localhost, non-/callback, query, fragment, userinfo, bad ports, https loopback.
        for bad_uri in (
            "http://127.0.0.1/callback",
            "http://127.0.0.1.:45678/callback",
            "http://localhost:45678/callback",
            "http://127.0.0.1:45678/other",
            "http://127.0.0.1:45678/callback?x=1",
            "http://127.0.0.1:45678/callback?",
            "http://127.0.0.1:45678/callback#frag",
            "http://user@127.0.0.1:45678/callback",
            "http://127.0.0.1:0/callback",
            "http://127.0.0.1:04567/callback",
            "https://127.0.0.1:45678/callback",
        ):
            assert not cli_client.is_valid_cli_redirect_uri(bad_uri), bad_uri
            resp = client.get(
                "/api/v1/oauth/mcp/authorize",
                params={
                    "response_type": "code",
                    "client_id": cli_client.CLI_CLIENT_ID,
                    "redirect_uri": bad_uri,
                    "scope": "agent:read",
                    "code_challenge": mcp_oauth.compute_pkce_s256_challenge(secrets.token_urlsafe(48)),
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            assert resp.status_code == 400, (bad_uri, resp.text)
            assert resp.json()["error"] == "invalid_redirect_uri"

    def test_cli_authorize_refused_when_signing_key_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        monkeypatch.delenv("DALTON_MCP_OAUTH_PRIVATE_KEY_PEM", raising=False)
        assert not cli_client.cli_login_ready()
        resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": cli_client.CLI_CLIENT_ID,
                "redirect_uri": CLI_REDIRECT,
                "scope": "agent:read",
                "code_challenge": mcp_oauth.compute_pkce_s256_challenge(secrets.token_urlsafe(48)),
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_client"


class TestCliVerification:
    @pytest.mark.asyncio
    async def test_valid_cli_token_yields_oauth_principal_and_hooks_work(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch, with_rest_routes=True)
        flow = _run_cli_pkce_flow(client, scope="openid profile email agent:read workspace:write")
        token = flow["token_data"]["access_token"]

        assert oauth_resource.oauth_resource_enabled() is True
        assert oauth_resource.from_resource_issuer(token) is True

        refresh_mock = create_autospec(_REAL_SIGNING_REFRESH)
        monkeypatch.setattr(oauth_resource._signing_keys, "refresh", refresh_mock)
        await oauth_resource.warm_oauth_resource_keys()
        refresh_mock.assert_not_called()

        verified = await oauth_resource.verify_access_token(token)
        assert verified.user_id == "ext-user-001"
        assert verified.client_id == cli_client.CLI_CLIENT_ID
        assert verified.audience == API_AUDIENCE
        assert set(verified.scopes) == {"agent:read", "workspace:write"}

        from fastapi.security import HTTPAuthorizationCredentials
        from starlette.requests import Request

        req = Request({"type": "http", "headers": [], "method": "GET", "path": "/api/v1/workspaces"})
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        principal = await _principal(req, creds)
        assert principal == Principal(
            user_id="ext-user-001",
            auth="oauth",
            client_id=cli_client.CLI_CLIENT_ID,
            scopes=("agent:read", "workspace:write"),
        )

    @pytest.mark.asyncio
    async def test_revoked_aid_sid_member_return_401_and_lookup_error_returns_503(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_cli_pkce_flow(client)
        token = flow["token_data"]["access_token"]
        claims = jwt.decode(token, options={"verify_signature": False})
        grant_id = claims["sid"]
        aid = claims["aid"]

        # 1) aid revoked -> 401
        await mcp_oauth.revoke_mcp_authorization(grant_id, aid)
        with pytest.raises(HTTPException) as exc_aid:
            await oauth_resource.verify_access_token(token)
        assert exc_aid.value.status_code == 401

        # Clear aid marker for next checks.
        store.data.pop(mcp_oauth._authz_revoked_cache_key(aid), None)

        # 2) member removed -> 401 (drop grant cache so member status is checked)
        store.data.pop(mcp_oauth._grant_cache_key(grant_id), None)
        monkeypatch.setattr(
            mcp_oauth,
            "check_team_member_status_live",
            create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="removed"),
        )
        with pytest.raises(HTTPException) as exc_member:
            await oauth_resource.verify_access_token(token)
        assert exc_member.value.status_code == 401

        # 3) DB outage on grant lookup -> 503
        monkeypatch.setattr(
            mcp_oauth,
            "check_team_member_status_live",
            create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="active"),
        )
        monkeypatch.setattr(
            mcp_oauth,
            "_db_get_grant",
            create_autospec(_REAL_DB_GET_GRANT, side_effect=RuntimeError("db down")),
        )
        with pytest.raises(HTTPException) as exc_503:
            await oauth_resource.verify_access_token(token)
        assert exc_503.value.status_code == 503

        # 4) sid revoked -> 401
        monkeypatch.setattr(
            mcp_oauth,
            "_db_get_grant",
            create_autospec(_REAL_DB_GET_GRANT, side_effect=db.get_grant),
        )
        await mcp_oauth.revoke_mcp_grant(grant_id, reason="user_revoked")
        with pytest.raises(HTTPException) as exc_sid:
            await oauth_resource.verify_access_token(token)
        assert exc_sid.value.status_code == 401

    @pytest.mark.asyncio
    async def test_cli_aid_redis_error_returns_503_while_mcp_stays_fail_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _, store, _, _ = _wire_gateway_test_env(monkeypatch)
        cli_flow = _run_cli_pkce_flow(client, scope="openid agent:read")
        cli_token = cli_flow["token_data"]["access_token"]
        cli_sid = jwt.decode(cli_token, options={"verify_signature": False})["sid"]
        mcp_token = mcp_oauth.mint_access_token(
            user_id="ext-user-001",
            client_id="mcp-client-1",
            grant_id=cli_sid,
            scopes=["agent:read"],
            resource=MCP_RESOURCE_URL,
            authorization_id=str(uuid4()),
        )

        def _boom_redis():
            raise RuntimeError("redis unavailable")

        monkeypatch.setattr(
            mcp_oauth,
            "_require_redis_client",
            create_autospec(mcp_oauth._require_redis_client, side_effect=_boom_redis),
        )
        # CLI token fails closed with 503 when aid revocation state cannot be read.
        with pytest.raises(HTTPException) as exc_cli:
            await oauth_resource.verify_access_token(cli_token)
        assert exc_cli.value.status_code == 503

        # /mcp path retains existing fail-through behavior for aid Redis read errors.
        store.data.pop(mcp_oauth._grant_cache_key(cli_sid), None)
        mcp_principal = await mcp_oauth.verify_mcp_access_token(mcp_token)
        assert mcp_principal.user_id == "ext-user-001"
        assert mcp_principal.scopes == ("agent:read",)

    @pytest.mark.asyncio
    async def test_audience_isolation_and_old_narrow_token_not_widened(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, db, _, _, _ = _wire_gateway_test_env(monkeypatch)
        # Issue narrow CLI token with agent:read only.
        narrow_flow = _run_cli_pkce_flow(client, scope="openid agent:read")
        narrow_token = narrow_flow["token_data"]["access_token"]
        narrow_sid = jwt.decode(narrow_token, options={"verify_signature": False})["sid"]

        # Re-authorize with wider scopes.
        wide_flow = _run_cli_pkce_flow(client, scope="openid agent:read agent:run workspace:write")
        assert jwt.decode(wide_flow["token_data"]["access_token"], options={"verify_signature": False})["sid"] == narrow_sid

        # Old narrow token must NOT gain newly granted scopes.
        verified_narrow = await oauth_resource.verify_access_token(narrow_token)
        assert verified_narrow.scopes == ("agent:read",)

        # /api token must be rejected on /mcp verifier.
        with pytest.raises(HTTPException) as exc_api_on_mcp:
            await mcp_oauth.verify_mcp_access_token(narrow_token)
        assert exc_api_on_mcp.value.status_code == 401

        # /mcp token must be rejected on REST verifier.
        dcr = _register_dcr_client(client)
        mcp_token = mcp_oauth.mint_access_token(
            user_id="ext-user-001",
            client_id=dcr["client_id"],
            grant_id=narrow_sid,
            scopes=["agent:read"],
            resource=MCP_RESOURCE_URL,
        )
        with pytest.raises(HTTPException) as exc_mcp_on_rest:
            await oauth_resource.verify_access_token(mcp_token)
        assert exc_mcp_on_rest.value.status_code == 401

        # Forged /api token with wrong client_id or extra data:read scope.
        bad_client = _mint_raw_cli_token(
            grant_id=narrow_sid, client_id=dcr["client_id"], scopes=["agent:read"]
        )
        with pytest.raises(HTTPException) as exc_cid:
            await oauth_resource.verify_access_token(bad_client)
        assert exc_cid.value.status_code == 401

        extra_scope_grant_id = str(uuid4())
        db.grants[extra_scope_grant_id] = {
            "id": extra_scope_grant_id,
            "user_id": "ext-user-001",
            "client_id": cli_client.CLI_CLIENT_ID,
            "client_name": "Dalton CLI",
            "scopes": ["agent:read", "data:read", "computer:write"],
            "resource": API_AUDIENCE,
            "version": 1,
            "revoked_at": None,
        }
        # Forged /api token carrying data:read (allowed) and computer:write (disallowed).
        filtered_tok = _mint_raw_cli_token(
            grant_id=extra_scope_grant_id, scopes=["agent:read", "data:read", "computer:write"]
        )
        # verify_mcp_grant_active filters grant scopes against _RESOURCE_SCOPE_SET, so
        # exercise cli_scopes() filtering directly with a drive:read-free / data:read-kept token.
        monkeypatch.setattr(
            mcp_oauth,
            "_RESOURCE_SCOPE_SET",
            mcp_oauth._RESOURCE_SCOPE_SET | {"drive:read"},
        )
        drive_grant_id = str(uuid4())
        db.grants[drive_grant_id] = {
            "id": drive_grant_id,
            "user_id": "ext-user-001",
            "client_id": cli_client.CLI_CLIENT_ID,
            "client_name": "Dalton CLI",
            "scopes": ["agent:read", "data:read", "drive:read"],
            "resource": API_AUDIENCE,
            "version": 1,
            "revoked_at": None,
        }
        drive_tok = _mint_raw_cli_token(
            grant_id=drive_grant_id, scopes=["agent:read", "data:read", "drive:read"]
        )
        verified_filtered = await oauth_resource.verify_access_token(drive_tok)
        assert verified_filtered.scopes == ("agent:read", "data:read")
        with pytest.raises(HTTPException) as exc_comp:
            await oauth_resource.verify_access_token(filtered_tok)
        assert exc_comp.value.status_code == 401

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "var_name,var_value",
        [
            ("OAUTH_CLI_CLIENT_ID", "ext-cli"),
            ("PLATFORM_SERVICE_URL", "https://platform.example"),
            ("OAUTH_RESOURCE_ISSUER", "https://ext.example"),
        ],
    )
    async def test_upstream_vars_disable_dalton_cli_hooks(
        self,
        monkeypatch: pytest.MonkeyPatch,
        var_name: str,
        var_value: str,
    ) -> None:
        from src.config import env, settings

        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        monkeypatch.setattr(env, "OAUTH_RESOURCE_ISSUER", "")
        monkeypatch.setattr(env, "OAUTH_RESOURCE_JWKS_URL", "")
        monkeypatch.setattr(env, "OAUTH_RESOURCE_AUDIENCES", ())
        monkeypatch.setattr(env, "OAUTH_CLI_CLIENT_ID", "")
        monkeypatch.setattr(env, "PLATFORM_SERVICE_URL", "")
        monkeypatch.setattr(settings, "HOST_MODE", "oss")

        tok = _mint_raw_cli_token()
        assert cli_client.cli_login_ready() is True
        assert oauth_resource.oauth_resource_enabled() is True
        assert cli_client.is_dalton_cli_token(tok) is True
        assert cli_client.dalton_cli_auth_discovery() is not None

        monkeypatch.setattr(env, var_name, var_value)
        if var_name == "OAUTH_RESOURCE_ISSUER":
            monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_ISSUER", var_value)

        assert cli_client.upstream_cli_auth_configured() is True
        assert cli_client.cli_login_ready() is False
        assert cli_client.cli_login_ready() is False
        assert cli_client.is_dalton_cli_token(tok) is False
        assert oauth_resource.from_resource_issuer(tok) is False
        assert cli_client.dalton_cli_auth_discovery() is None

        # /auth/cli matches upstream response (no Dalton issuer/client_id).
        discovery = await users_mod.get_cli_auth()
        assert discovery.issuer is None
        assert discovery.client_id is None
        assert discovery.personal_access_tokens is (var_name == "PLATFORM_SERVICE_URL")
        assert discovery.scopes == ([] if var_name == "PLATFORM_SERVICE_URL" else list(cli_tokens.SCOPES))

        # dalton-cli authorize is rejected when upstream vars are configured.
        resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": cli_client.CLI_CLIENT_ID,
                "redirect_uri": CLI_REDIRECT,
                "scope": "agent:read",
                "code_challenge": mcp_oauth.compute_pkce_s256_challenge(secrets.token_urlsafe(48)),
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_client"


class TestCliDiscoveryAndCompanyWriteGate:
    @pytest.mark.asyncio
    async def test_auth_cli_discovery_ready_and_not_ready(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.config import env, settings

        _wire_gateway_test_env(monkeypatch)
        monkeypatch.setattr(env, "OAUTH_RESOURCE_ISSUER", "")
        monkeypatch.setattr(env, "OAUTH_CLI_CLIENT_ID", "")
        monkeypatch.setattr(env, "PLATFORM_SERVICE_URL", "")
        monkeypatch.setattr(settings, "HOST_MODE", "oss")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setenv("JWT_SIGNING_SECRET", "test-secret-" * 4)

        ready = await users_mod.get_cli_auth()
        assert ready.auth_required is True
        assert ready.issuer == PUBLIC_ORIGIN
        assert ready.client_id == cli_client.CLI_CLIENT_ID
        assert ready.scopes == ["agent:read", "agent:run", "workspace:write", "data:read"]
        assert ready.personal_access_tokens is False

        # Not ready when signing key is removed -> falls through to upstream body.
        monkeypatch.delenv("DALTON_MCP_OAUTH_PRIVATE_KEY_PEM", raising=False)
        assert oauth_resource.oauth_resource_enabled() is False
        assert cli_client.dalton_cli_auth_discovery() is None
        not_ready = await users_mod.get_cli_auth()
        assert not_ready.auth_required is True
        assert not_ready.issuer is None
        assert not_ready.client_id is None
        assert not_ready.scopes == list(cli_tokens.SCOPES)
        assert not_ready.personal_access_tokens is False

        # Supabase auth also reports auth_required=True even under HOST_MODE=oss.
        from src.dalton.auth import dispatch as dispatch_mod

        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://sb.example")
        assert dispatch_mod.is_cli_auth_required(host_mode="oss") is True

    @pytest.mark.asyncio
    async def test_company_script_writes_reject_oauth_principal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.services import company_automations

        read_gate = create_autospec(_REAL_REQUIRE_COMPANY_READ, return_value=None)
        monkeypatch.setattr(company_automations, "require_company_scope_read_access", read_gate)

        oauth_principal = Principal(
            user_id="internal-user-1",
            auth="oauth",
            client_id=cli_client.CLI_CLIENT_ID,
            scopes=("agent:read", "agent:run", "workspace:write"),
        )
        with pytest.raises(HTTPException) as exc_upd:
            await script_writes.update_company_script(
                oauth_principal,
                "some_job",
                CompanyScriptUpdate(expected_config_version=1, cron_expression="0 9 * * *"),
            )
        assert exc_upd.value.status_code == 403

        with pytest.raises(HTTPException) as exc_pause:
            await script_writes.pause_company_script(
                oauth_principal, "some_job", expected_config_version=1
            )
        assert exc_pause.value.status_code == 403

        with pytest.raises(HTTPException) as exc_resume:
            await script_writes.resume_company_script(
                oauth_principal, "some_job", expected_config_version=1
            )
        assert exc_resume.value.status_code == 403
        read_gate.assert_not_called()

    @pytest.mark.asyncio
    async def test_all_company_agent_and_notify_write_entries_reject_oauth_and_allow_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
        from src.dalton.database import company_data_tasks as company_data_db
        from src.dalton.services import (
            automation_recycle,
            company_agent_writes,
            company_automations,
        )

        auto_id = str(uuid4())
        company_identity_row = {
            "id": auto_id,
            "user_id": COMPANY_SYSTEM_USER_ID,
            "scope": "company",
            "deleted_at": None,
        }
        monkeypatch.setattr(
            company_data_db,
            "get_automation_owner_identity",
            create_autospec(
                company_data_db.get_automation_owner_identity,
                return_value=company_identity_row,
            ),
        )
        monkeypatch.setattr(
            company_automations,
            "is_internal_or_admin",
            create_autospec(company_automations.is_internal_or_admin, return_value=True),
        )

        oauth_principal = Principal(
            user_id="internal-user-1",
            auth="oauth",
            client_id=cli_client.CLI_CLIENT_ID,
            scopes=("agent:read", "agent:run", "workspace:write", "data:read"),
        )
        session_principal = Principal(
            user_id="internal-user-1",
            auth="session",
        )

        # Shared helper allows internal web session, rejects oauth / computer / system user.
        assert await company_automations.require_company_write_access(session_principal) == "internal-user-1"
        for bad in (
            oauth_principal,
            Principal(user_id="internal-user-1", auth="computer", computer_id="c1"),
            Principal(user_id="internal-user-1", auth="pat", scopes=("workspace:write",)),
            Principal(user_id="internal-user-1", auth="service"),
            Principal(user_id=COMPANY_SYSTEM_USER_ID, auth="session"),
        ):
            with pytest.raises(HTTPException) as exc_bad:
                await company_automations.require_company_write_access(bad)
            assert exc_bad.value.status_code == 403

        # 1-3: company agent PATCH / pause / resume
        for coro in (
            company_agent_writes.update_company_agent(
                oauth_principal, auto_id, {"name": "x"}, expected_config_version=1
            ),
            company_agent_writes.pause_company_agent(
                oauth_principal, auto_id, expected_config_version=1
            ),
            company_agent_writes.resume_company_agent(
                oauth_principal, auto_id, expected_config_version=1
            ),
        ):
            with pytest.raises(HTTPException) as exc_agent:
                await coro
            assert exc_agent.value.status_code == 403

        assert await company_agent_writes._company_write_allowed(session_principal, auto_id) is True

        # 4-6: recycle bin DELETE / restore / rollback
        for coro in (
            automation_recycle.delete_task(oauth_principal, auto_id, 1),
            automation_recycle.restore_task(oauth_principal, auto_id, 1),
            automation_recycle.rollback_task(
                oauth_principal, auto_id, expected_config_version=1, target_version=1
            ),
        ):
            with pytest.raises(HTTPException) as exc_rec:
                await coro
            assert exc_rec.value.status_code == 403

        assert await automation_recycle._agent_mode(session_principal, auto_id) == "company"

        # 7: company automation notify update
        with pytest.raises(HTTPException) as exc_notify:
            await company_automations.update_company_automation_notify(
                oauth_principal, auto_id, notify_enabled=False
            )
        assert exc_notify.value.status_code == 403
