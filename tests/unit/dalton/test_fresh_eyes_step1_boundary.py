"""Step 1 boundary tests for fresh-eyes external raw-only research isolation."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import numpy as np
import pytest

from src.dalton import access_tiers
from src.dalton.capabilities import CapabilityId
from src.dalton.mcp_gateway import research_client as rc_mod
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.app import (
    ResearchHostConfig,
    ResearchHostRuntime,
    create_app,
)
from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity
from src.dalton.research_host.connector_registry import ConnectorRegistry
from src.dalton.research_host.federated import FederatedResearchConnector
from src.dalton.research_host.wiki_store import OpenWikiStore
from src.dalton.sandbox_caller_identity import (
    sign_caller_token,
    verify_caller_token,
    verify_caller_token_live,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_ROOT = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
SCRIPTS_DIR = RUNTIME_ROOT / "scripts"
EXTRA_PLUGINS_DIR = RUNTIME_ROOT / "extra_plugins"

if str(RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNTIME_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import host_connectors.library_connectors as lib_mod  # noqa: E402
import research_library as rl_mod  # noqa: E402

HOST_MCP_TOKEN = "test-mcp-token-fresh-eyes"
HOST_ADMIN_TOKEN = "test-admin-token-fresh-eyes"
ACTIVE_CAPS = frozenset(
    {
        CapabilityId.COMPANY_WIKI,
        CapabilityId.SALES_NOTES,
        CapabilityId.TMTB,
    }
)


def _auth_headers(
    *,
    user: str,
    tier: str,
    quota_user: str | None = None,
    quota_tier: str | None = None,
) -> dict[str, str]:
    claims: dict[str, Any] = {"user": user, "tier": tier}
    if quota_user is not None:
        claims["quota_user"] = quota_user
    if quota_tier is not None:
        claims["quota_tier"] = quota_tier
    tok = sign_caller_token(claims, admin_token=HOST_ADMIN_TOKEN)
    assert tok is not None
    return {
        "Authorization": f"Bearer {HOST_MCP_TOKEN}",
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": tok,
    }


def _patch_tier_lookup(
    monkeypatch: pytest.MonkeyPatch,
    tiers: dict[str, str],
) -> Any:
    access_tiers.reset_access_tier_caches_for_test()

    async def _lookup(user_id: str | None, *, conn: Any = None) -> str:
        _ = conn
        return tiers.get(str(user_id or ""), "external")

    spy = create_autospec(access_tiers.get_user_tier, side_effect=_lookup)
    monkeypatch.setattr(access_tiers, "get_user_tier", spy)
    return spy


def _seed_sales_notes_db(data_root: Path) -> dict[str, Any]:
    """Seed one raw email, one digest chunk, one manual forward, one alphaengine/tmtb row, and one screenshot."""
    store = lib_mod.MarketDigestPartitionStore(data_root, code_root=RUNTIME_ROOT)
    store.ensure_schema()
    vec = np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32).tobytes()
    (data_root / "config").mkdir(parents=True, exist_ok=True)
    (data_root / "config" / "config.json").write_text(
        json.dumps({"email_sources": {"domains": ["broker.example"]}}), encoding="utf-8"
    )
    with sqlite3.connect(store.mail_db) as conn:
        cur_raw = conn.execute(
            "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content, embedding, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "2026-12-20",
                "raw-email-1",
                "<raw-email-1@desk.example>",
                "GS Desk <desk@mail.broker.example>",
                "NVDA Raw Desk Mail",
                0,
                "RAW_ONLY_MARKER NVDA channel checks strong.",
                vec,
                "2026-12-20T08:00:00Z",
            ),
        )
        raw_mail_id = f"mail:{cur_raw.lastrowid}"

        # A colleague's reply an MBOX import picked up: no "manual:" key, our own sender,
        # whose display name quotes the broker's address.
        cur_reply = conn.execute(
            "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content, embedding, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "2026-12-21",
                "own-reply",
                "<own-reply@fund.example>",
                '"PM re desk@mail.broker.example" <pm@fund.example>',
                "Re: NVDA Raw Desk Mail",
                0,
                "MANUAL_ONLY_MARKER NVDA our view on size.",
                vec,
                "2026-12-21T08:30:00Z",
            ),
        )
        reply_mail_id = f"mail:{cur_reply.lastrowid}"
        cur_manual = conn.execute(
            "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content, embedding, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "2026-12-21",
                "manual:abc123",
                "manual:abc123",
                "Internal PM",
                "Manual Forwarded Note",
                0,
                "MANUAL_ONLY_MARKER NVDA private thesis.",
                vec,
                "2026-12-21T08:00:00Z",
            ),
        )
        manual_mail_id = f"mail:{cur_manual.lastrowid}"

        cur_ae = conn.execute(
            "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content, embedding, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "2026-12-21",
                "alphaengine:tmtb99",
                "alphaengine:tmtb99",
                "TMTB",
                "TMTB Wrap",
                0,
                "TMTB_ONLY_MARKER NVDA wrap.",
                vec,
                "2026-12-21T09:00:00Z",
            ),
        )
        ae_mail_id = f"mail:{cur_ae.lastrowid}"

        cur_digest = conn.execute(
            "INSERT INTO chunks (date, period, section_id, section_label, content, source_emails, embedding, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "2026-12-21",
                "morning",
                "ai",
                "Morning Brief",
                "DIGEST_ONLY_MARKER NVDA morning summary.",
                "[]",
                vec,
                "2026-12-21T07:00:00Z",
            ),
        )
        digest_id = f"digest:{cur_digest.lastrowid}"
        conn.commit()

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00" + b"manual-shot"
    wiki_store = OpenWikiStore(data_root, code_root=RUNTIME_ROOT)
    sales_img_id = wiki_store.register_image_asset(
        image_bytes=png_bytes,
        suffix=".png",
        source="sales-notes",
        doc_key="manual:abc123",
        title="Manual Screenshot NVDA",
        doc_date="2026-12-21",
        metadata={"parent_document_id": manual_mail_id, "caption": "MANUAL_IMG_MARKER"},
        created_at="2026-12-21T08:05:00Z",
    )
    tmtb_img_id = wiki_store.register_image_asset(
        image_bytes=png_bytes + b"-tmtb",
        suffix=".png",
        source="tmtb",
        doc_key="alphaengine:tmtb99",
        title="TMTB Chart NVDA",
        doc_date="2026-12-21",
        metadata={"caption": "TMTB_IMG_MARKER"},
        created_at="2026-12-21T09:05:00Z",
    )
    return {
        "store": store,
        "wiki_store": wiki_store,
        "raw_mail_id": raw_mail_id,
        "manual_mail_id": manual_mail_id,
        "reply_mail_id": reply_mail_id,
        "ae_mail_id": ae_mail_id,
        "digest_id": digest_id,
        "sales_img_id": sales_img_id,
        "tmtb_img_id": tmtb_img_id,
    }


def _patch_fake_embed(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    def _fake_embed(_lib: Any, _source: str, _query: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]

    monkeypatch.setattr(
        store,
        "_embed_query",
        create_autospec(store._embed_query, side_effect=_fake_embed),
    )


async def _mcp_call(
    client: httpx.AsyncClient,
    path: str,
    *,
    headers: dict[str, str],
    method: str = "tools/call",
    tool_name: str | None = None,
    arguments: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": "1", "method": method}
    if tool_name is not None:
        body["params"] = {"name": tool_name, "arguments": arguments or {}}
    resp = await client.post(path, headers=headers, json=body)
    rpc = resp.json()
    payload: dict[str, Any] = {}
    if isinstance(rpc.get("result"), dict):
        if isinstance(rpc["result"].get("structuredContent"), dict):
            payload = rpc["result"]["structuredContent"]
        elif isinstance(rpc["result"].get("content"), list):
            for block in rpc["result"]["content"]:
                if isinstance(block, dict) and block.get("type") == "text":
                    payload = json.loads(block["text"])
                    break
        else:
            payload = rpc["result"]
    return resp.status_code, rpc, payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user", "live_tier", "req_tier", "req_quota_tier", "exp_tier", "exp_quota_tier"),
    [
        ("u-internal", "internal", "internal", "internal", "internal", "internal"),
        ("u-admin", "admin", "admin", "admin", "admin", "admin"),
        ("u-external", "external", "external", "external", "external", "external"),
        ("u-internal", "internal", "external", "internal", "external", "internal"),
        ("u-admin", "admin", "external", "admin", "external", "admin"),
        ("u-demoted", "external", "external", "internal", "external", "external"),
        ("u-external", "external", "internal", "admin", "external", "external"),
    ],
)
async def test_verify_caller_token_live_quota_tier_independent_of_downgrade(
    monkeypatch: pytest.MonkeyPatch,
    user: str,
    live_tier: str,
    req_tier: str,
    req_quota_tier: str,
    exp_tier: str,
    exp_quota_tier: str,
) -> None:
    _patch_tier_lookup(monkeypatch, {user: live_tier})
    token = sign_caller_token(
        {
            "user": user,
            "tier": req_tier,
            "quota_user": user,
            "quota_tier": req_quota_tier,
        },
        admin_token=HOST_ADMIN_TOKEN,
    )
    assert token is not None
    verified = await verify_caller_token_live(token, admin_token=HOST_ADMIN_TOKEN)
    assert verified is not None
    assert verified["tier"] == exp_tier
    assert verified["quota_user"] == user
    assert verified["quota_tier"] == exp_quota_tier


@pytest.mark.asyncio
async def test_research_client_optional_tier_and_quota_only_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", HOST_ADMIN_TOKEN)
    _patch_tier_lookup(
        monkeypatch,
        {
            "u-int": "internal",
            "u-adm": "admin",
            "u-ext": "external",
        },
    )

    seen_tokens: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        tok = request.headers["X-Dalton-Caller-Token"]
        claims = verify_caller_token(tok, admin_token=HOST_ADMIN_TOKEN)
        assert claims is not None
        seen_tokens.append(claims)
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": "1", "result": {"structuredContent": {"ok": True}}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        client = rc_mod.ResearchHostClient(
            base_url="http://research.local",
            mcp_token=HOST_MCP_TOKEN,
            http_client=http_client,
        )

        # Default (no new args): unchanged behavior
        await client.call_tool("sales-notes", "list", {}, user_id="u-int")
        # Downgraded internal -> external tier, internal quota_tier
        await client.call_tool(
            "sales-notes",
            "list",
            {},
            user_id="u-int",
            tier="external",
            quota_user="u-int",
            quota_tier="internal",
        )
        # Attempted elevation on external user -> clamped to external
        await client.call_tool(
            "sales-notes",
            "list",
            {},
            user_id="u-ext",
            tier="admin",
            quota_user="u-ext",
            quota_tier="admin",
        )
        # Attempted elevation on internal user -> clamped to internal
        await client.call_tool(
            "sales-notes",
            "list",
            {},
            user_id="u-int",
            tier="admin",
            quota_user="u-int",
            quota_tier="admin",
        )
        # Different quota_user who is external -> quota_tier clamped to external
        await client.call_tool(
            "sales-notes",
            "list",
            {},
            user_id="u-int",
            tier="external",
            quota_user="u-ext",
            quota_tier="internal",
        )

    assert (seen_tokens[0]["tier"], seen_tokens[0]["quota_user"], seen_tokens[0]["quota_tier"]) == (
        "internal",
        "u-int",
        "internal",
    )
    assert (seen_tokens[1]["tier"], seen_tokens[1]["quota_user"], seen_tokens[1]["quota_tier"]) == (
        "external",
        "u-int",
        "internal",
    )
    assert (seen_tokens[2]["tier"], seen_tokens[2]["quota_user"], seen_tokens[2]["quota_tier"]) == (
        "external",
        "u-ext",
        "external",
    )
    assert (seen_tokens[3]["tier"], seen_tokens[3]["quota_user"], seen_tokens[3]["quota_tier"]) == (
        "internal",
        "u-int",
        "internal",
    )
    assert (seen_tokens[4]["tier"], seen_tokens[4]["quota_user"], seen_tokens[4]["quota_tier"]) == (
        "external",
        "u-ext",
        "external",
    )

    # Direct build_research_host_headers defaults remain unchanged
    default_hdrs = rc_mod.build_research_host_headers(user_id="u-int", tier="internal")
    default_claims = verify_caller_token(
        default_hdrs["X-Dalton-Caller-Token"], admin_token=HOST_ADMIN_TOKEN
    )
    assert default_claims is not None
    assert (default_claims["tier"], default_claims["quota_user"], default_claims["quota_tier"]) == (
        "internal",
        "u-int",
        "internal",
    )

    down_hdrs = rc_mod.build_research_host_headers(
        user_id="u-int",
        tier="external",
        quota_user="u-int",
        quota_tier="internal",
    )
    down_claims = verify_caller_token(
        down_hdrs["X-Dalton-Caller-Token"], admin_token=HOST_ADMIN_TOKEN
    )
    assert down_claims is not None
    assert (down_claims["tier"], down_claims["quota_user"], down_claims["quota_tier"]) == (
        "external",
        "u-int",
        "internal",
    )


@pytest.mark.asyncio
async def test_sales_notes_raw_only_across_search_list_read_and_federated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded = _seed_sales_notes_db(tmp_path)
    store = seeded["store"]
    _patch_fake_embed(monkeypatch, store)
    raw_id = seeded["raw_mail_id"]
    manual_id = seeded["manual_mail_id"]
    reply_id = seeded["reply_mail_id"]
    ae_id = seeded["ae_mail_id"]
    digest_id = seeded["digest_id"]
    sales_img_id = seeded["sales_img_id"]
    tmtb_img_id = seeded["tmtb_img_id"]

    _patch_tier_lookup(
        monkeypatch,
        {
            "u-int": "internal",
            "u-adm": "admin",
            "u-ext": "external",
        },
    )

    cfg = ResearchHostConfig(
        data_root=tmp_path,
        code_root=RUNTIME_ROOT,
        mcp_token=HOST_MCP_TOKEN,
        admin_token=HOST_ADMIN_TOKEN,
        profile=DeploymentProfile.EVERFLOW,
        environ={
            "APP_ENV": "dalton",
            "DALTON_PROFILE": "everflow",
            "DALTON_EXTRA_PLUGINS_DIR": str(EXTRA_PLUGINS_DIR),
        },
    )
    overrides_state: dict[str, bool] = {"sales-notes": False}

    async def _overrides_loader() -> dict[str, bool]:
        return dict(overrides_state)

    rt = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: ACTIVE_CAPS,
        external_access_loader=_overrides_loader,
    )
    await rt.external_access.get_overrides_or_none(force_refresh=True)
    app = create_app(cfg, runtime=rt)

    internal_hdrs = _auth_headers(user="u-int", tier="internal")
    downgraded_hdrs = _auth_headers(
        user="u-int", tier="external", quota_user="u-int", quota_tier="internal"
    )
    real_ext_hdrs = _auth_headers(
        user="u-ext", tier="external", quota_user="u-ext", quota_tier="external"
    )

    # Also test direct Library.run("all", ...) and WikiStore image gates
    int_ident = CallerIdentity(verified=True, user="u-int", tier="internal", quota_tier="internal")
    down_ident = CallerIdentity(
        verified=True, user="u-int", tier="external", quota_user="u-int", quota_tier="internal"
    )
    ext_ident = CallerIdentity(
        verified=True, user="u-ext", tier="external", quota_user="u-ext", quota_tier="external"
    )

    def _lib_for_test() -> rl_mod.Library:
        lib = rl_mod.Library(data_root=tmp_path, code_root=RUNTIME_ROOT)
        lib.embed = lambda _s, _q: [1.0, 0.0, 0.0, 0.0]  # type: ignore[method-assign]
        return lib

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test.local",
    ) as client:
        # 1) Admin override closes sales-notes for external:
        #    - real external member is blocked on /mcp/sales-notes and /mcp/federated
        #    - downgraded internal member is still allowed (connector default=True)
        code, _, tl_ext = await _mcp_call(
            client, "/mcp/sales-notes", headers=real_ext_hdrs, method="tools/list"
        )
        assert code == 200 and tl_ext["tools"] == []

        code, _, ext_search = await _mcp_call(
            client,
            "/mcp/sales-notes",
            headers=real_ext_hdrs,
            tool_name="search",
            arguments={"query": "NVDA", "params": {"layer": "all", "search_mode": "keyword"}},
        )
        assert code == 200 and ext_search["results"] == []

        code, _, tl_down = await _mcp_call(
            client, "/mcp/sales-notes", headers=downgraded_hdrs, method="tools/list"
        )
        assert code == 200 and len(tl_down["tools"]) >= 3

        code, _, fed_tl_down = await _mcp_call(
            client, "/mcp/federated", headers=downgraded_hdrs, method="tools/list"
        )
        assert code == 200 and "sales-notes" in json.dumps(fed_tl_down)

        code, _, fed_tl_ext = await _mcp_call(
            client, "/mcp/federated", headers=real_ext_hdrs, method="tools/list"
        )
        assert code == 200 and "sales-notes" not in json.dumps(fed_tl_ext)

        # 2) Internal caller sees raw + manual + digest (unchanged behavior)
        code, _, int_search = await _mcp_call(
            client,
            "/mcp/sales-notes",
            headers=internal_hdrs,
            tool_name="search",
            arguments={"query": "NVDA", "params": {"layer": "all", "search_mode": "keyword"}, "limit": 10},
        )
        assert code == 200
        int_ids = {r["document_id"] for r in int_search["results"]}
        assert {raw_id, manual_id, digest_id}.issubset(int_ids)
        assert ae_id not in int_ids

        # 3) Downgraded internal caller: ONLY raw email across search modes, list, read, federated
        for search_mode in ("hybrid", "keyword"):
            for layer in ("raw", "all"):
                code, _, res = await _mcp_call(
                    client,
                    "/mcp/sales-notes",
                    headers=downgraded_hdrs,
                    tool_name="search",
                    arguments={
                        "query": "NVDA",
                        "params": {"layer": layer, "search_mode": search_mode},
                        "limit": 10,
                    },
                )
                assert code == 200
                got_ids = {r["document_id"] for r in res["results"]}
                assert got_ids == {raw_id}, f"mode={search_mode} layer={layer} got={got_ids}"

        code, _, digest_search = await _mcp_call(
            client,
            "/mcp/sales-notes",
            headers=downgraded_hdrs,
            tool_name="search",
            arguments={"query": "NVDA", "params": {"layer": "digest", "search_mode": "keyword"}},
        )
        assert code == 200 and digest_search["results"] == []

        code, _, down_list = await _mcp_call(
            client,
            "/mcp/sales-notes",
            headers=downgraded_hdrs,
            tool_name="list",
            arguments={"params": {"layer": "all"}, "limit": 10},
        )
        assert code == 200 and {r["document_id"] for r in down_list["results"]} == {raw_id}

        code, _, digest_list = await _mcp_call(
            client,
            "/mcp/sales-notes",
            headers=downgraded_hdrs,
            tool_name="list",
            arguments={"params": {"layer": "digest"}, "limit": 10},
        )
        assert code == 200 and digest_list["results"] == []

        # Direct reads on /mcp/sales-notes
        for blocked_id in (digest_id, manual_id, ae_id, reply_id):
            code, _, rd = await _mcp_call(
                client,
                "/mcp/sales-notes",
                headers=downgraded_hdrs,
                tool_name="read",
                arguments={"document": blocked_id},
            )
            assert code == 200 and rd["ok"] is False

        code, _, rd_raw = await _mcp_call(
            client,
            "/mcp/sales-notes",
            headers=downgraded_hdrs,
            tool_name="read",
            arguments={"document": raw_id},
        )
        assert code == 200 and rd_raw["ok"] is True
        assert "RAW_ONLY_MARKER" in rd_raw["document"]["content"]

        # Cross-library /mcp/federated: search, list, read, image read
        code, _, fed_search = await _mcp_call(
            client,
            "/mcp/federated",
            headers=downgraded_hdrs,
            tool_name="search",
            arguments={"query": "NVDA", "params": {"sources": ["sales-notes"], "layer": "all"}},
        )
        assert code == 200 and {r["document_id"] for r in fed_search["results"]} == {raw_id}

        for blocked_id in (digest_id, manual_id, ae_id, reply_id):
            code, _, fed_rd = await _mcp_call(
                client,
                "/mcp/federated",
                headers=downgraded_hdrs,
                tool_name="read",
                arguments={"document": blocked_id},
            )
            assert code == 200 and fed_rd["ok"] is False

        # Manual forward screenshot rejected as not_found for downgraded internal & real external
        for hdrs in (downgraded_hdrs, real_ext_hdrs):
            code, _, img_rd = await _mcp_call(
                client,
                "/mcp/federated",
                headers=hdrs,
                tool_name="read",
                arguments={"document": sales_img_id},
            )
            assert code == 200 and img_rd["ok"] is False and img_rd["status"] == "not_found"

            code, _, img_rd_src = await _mcp_call(
                client,
                "/mcp/federated",
                headers=hdrs,
                tool_name="read",
                arguments={"document": sales_img_id, "params": {"sources": ["sales-notes"]}},
            )
            assert code == 200 and img_rd_src["ok"] is False and img_rd_src["status"] == "not_found"

        # Internal caller can still read the sales-notes screenshot
        code, _, img_rd_int = await _mcp_call(
            client,
            "/mcp/federated",
            headers=internal_hdrs,
            tool_name="read",
            arguments={"document": sales_img_id},
        )
        assert code == 200 and img_rd_int["ok"] is True

        # tmtb image (default external_images_readable=True) stays readable for downgraded internal
        code, _, tmtb_img_down = await _mcp_call(
            client,
            "/mcp/federated",
            headers=downgraded_hdrs,
            tool_name="read",
            arguments={"document": tmtb_img_id},
        )
        assert code == 200 and tmtb_img_down["ok"] is True

        # 4) Once admin override opens sales-notes for external, real external still gets raw only
        overrides_state["sales-notes"] = True
        rt.external_access.invalidate()
        await rt.external_access.get_overrides_or_none(force_refresh=True)

        code, _, ext_open_search = await _mcp_call(
            client,
            "/mcp/sales-notes",
            headers=real_ext_hdrs,
            tool_name="search",
            arguments={"query": "NVDA", "params": {"layer": "all", "search_mode": "keyword"}, "limit": 10},
        )
        assert code == 200 and {r["document_id"] for r in ext_open_search["results"]} == {raw_id}

        code, _, ext_img = await _mcp_call(
            client,
            "/mcp/federated",
            headers=real_ext_hdrs,
            tool_name="read",
            arguments={"document": sales_img_id},
        )
        assert code == 200 and ext_img["ok"] is False and ext_img["status"] == "not_found"

    # 5) Direct Library.run("all", ...) and WikiStore image gates
    lib = _lib_for_test()
    tok = CURRENT_CALLER_IDENTITY.set(down_ident)
    try:
        res_all = lib.run(
            "all",
            "search",
            query="NVDA",
            limit=10,
            params={"sources": ["sales-notes"], "layer": "all", "media": "all", "search_mode": "keyword"},
            allowed_sources=["sales-notes"],
        )
        assert {r["document_id"] for r in res_all["results"]} == {raw_id}

        with pytest.raises(ValueError):
            lib.run(
                "all",
                "read",
                document=sales_img_id,
                params={"sources": ["sales-notes"]},
                allowed_sources=["sales-notes"],
            )

        assert (
            rt.wiki_store.search_images(
                source="sales-notes", query="NVDA", start=None, end=None, limit=10, params={}
            )["results"]
            == []
        )
        st_sales_direct, _ = rt.wiki_store.read_image(
            sales_img_id, active_caps=ACTIVE_CAPS, environ=cfg.environ
        )
        assert st_sales_direct == 404
        assert (
            len(
                rt.wiki_store.search_images(
                    source="tmtb", query="NVDA", start=None, end=None, limit=10, params={}
                )["results"]
            )
            == 1
        )
    finally:
        CURRENT_CALLER_IDENTITY.reset(tok)

    tok = CURRENT_CALLER_IDENTITY.set(int_ident)
    try:
        assert (
            len(
                rt.wiki_store.search_images(
                    source="sales-notes", query="NVDA", start=None, end=None, limit=10, params={}
                )["results"]
            )
            == 1
        )
        st_sales_int, _ = rt.wiki_store.read_image(
            sales_img_id, active_caps=ACTIVE_CAPS, environ=cfg.environ
        )
        assert st_sales_int == 200
    finally:
        CURRENT_CALLER_IDENTITY.reset(tok)

    # 6) Shared readability function: downgraded internal ignores override even when overrides=None,
    #    and respects company-wiki default=False even if override=True
    overrides_state["company-wiki"] = True
    overrides_state["sales-notes"] = False
    rt.external_access.invalidate()
    await rt.external_access.get_overrides_or_none(force_refresh=True)

    assert await rt.is_source_external_readable("sales-notes", caller=down_ident) is True
    assert await rt.is_source_external_readable("sales-notes", caller=ext_ident) is False
    # A real external runner billed to an internal member is not a downgraded member.
    billed_ident = CallerIdentity(
        verified=True, user="u-ext", tier="external", quota_user="u-int", quota_tier="internal"
    )
    assert await rt.is_source_external_readable("sales-notes", caller=billed_ident) is False
    assert await rt.is_source_external_readable("company-wiki", caller=down_ident) is False
    assert await rt.is_source_external_readable("company-wiki", caller=ext_ident) is True

    # Federated helper matches runtime helper
    reg = ConnectorRegistry()
    fed = FederatedResearchConnector(reg, rt.wiki_store)

    class _NoImgConn:
        route_id = "custom-mixed"
        server_name = "custom_mixed"
        required_capabilities = ()
        require_all_capabilities = True
        external_readable = True
        external_images_readable = False

    reg.register_connector(_NoImgConn())
    assert fed._is_source_external_readable("custom-mixed", overrides={"custom-mixed": False}, caller=down_ident) is True
    assert fed._is_source_external_readable("custom-mixed", overrides={"custom-mixed": False}, caller=ext_ident) is False
    assert fed._is_source_external_images_readable("custom-mixed", overrides={}, caller=down_ident) is False
