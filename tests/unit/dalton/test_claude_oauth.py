"""Unit tests for Dalton's ``claude-oauth`` subscription line.

Covers:
- ``ChatAnthropicOAuth`` and ``with_ttl`` (moved from ``tests/unit/llms/test_claude_oauth_cache_ttl.py``)
- FastAPI route matching: ``POST /api/v1/oauth/claude/{initiate,callback}`` hit Dalton's handlers
  and are never shadowed by ``/{key}/...`` wildcards
- ``ClaudePendingSignIn.start()`` takes no arguments and uses the subscription authorize URL
- Subscription registry order and attributes
- All 4 ``claude-*-oauth`` models and ``claude-oauth`` provider variant resolve from
  ``native_overlay.json`` alone (when stripped from upstream manifests)
- Upstream hook behavior: PDF page cap, token counting refusal, plan-limit headers,
  explicit cache mix, and model-list Bearer/beta headers
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import create_autospec, patch

import pytest
import redis.asyncio as aioredis
from langchain_core.messages import HumanMessage

from src.dalton.llm.overlay import NATIVE_OVERLAY_PATH, apply_model_overlay, load_overlay_data
from src.dalton.llm.providers.claude_oauth import (
    CLAUDE_PROVIDER,
    ChatAnthropicOAuth,
    with_ttl,
)
from src.dalton.llm.providers.claude_oauth.oauth import (
    CLAUDE_AUTHORIZE_URL,
    CLAUDE_SCOPES,
    ClaudePendingSignIn,
)
from src.utils.cache.redis_cache import RedisCacheClient

REPO_ROOT = Path(__file__).resolve().parents[3]
CLAUDE_OAUTH_MODELS = (
    "claude-fable-5-2-oauth",
    "claude-opus-5-6-oauth",
    "claude-sonnet-5-6-oauth",
    "claude-haiku-5-5-oauth",
)

_FIVE = {"type": "ephemeral"}
_HOUR = {"type": "ephemeral", "ttl": "1h"}


def _payload(marker: dict) -> dict:
    return {
        "cache_control": marker,
        "system": [{"type": "text", "text": "prompt", "cache_control": marker}],
        "tools": [
            {
                "name": "probe",
                "input_schema": {"properties": {"cache_control": {"type": "object"}}},
                "input_examples": [{"cache_control": dict(marker)}],
                "cache_control": marker,
            },
            {
                "type": "mcp_toolset",
                "mcp_server_name": "probe",
                "configs": {"cache_control": {"enabled": True}},
                "cache_control": marker,
            },
        ],
        "output_config": {
            "format": {
                "type": "json_schema",
                "schema": {"properties": {"cache_control": {"type": "object"}}},
            }
        },
        "messages": [
            {"role": "user", "content": "plain"},
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "content",
                            "content": [{"type": "text", "text": "page", "cache_control": marker}],
                        },
                    }
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "probe",
                        "input": {"cache_control": dict(marker)},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": "ok",
                        "cache_control": marker,
                    }
                ],
            },
        ],
    }


def test_every_marker_asks_for_an_hour_wherever_it_sits():
    sent = with_ttl(_payload(_FIVE), ChatAnthropicOAuth.cache_ttl)

    assert sent["cache_control"] == _HOUR
    assert sent["system"][0]["cache_control"] == _HOUR
    assert sent["tools"][0]["cache_control"] == _HOUR
    assert sent["tools"][1]["cache_control"] == _HOUR
    assert sent["messages"][1]["content"][0]["source"]["content"][0]["cache_control"] == _HOUR
    assert sent["messages"][3]["content"][0]["cache_control"] == _HOUR


def test_a_tool_schema_and_the_models_own_arguments_are_left_as_they_are():
    sent = with_ttl(_payload(_FIVE), ChatAnthropicOAuth.cache_ttl)

    assert sent["tools"][0]["input_schema"] == {"properties": {"cache_control": {"type": "object"}}}
    assert sent["tools"][0]["input_examples"] == [{"cache_control": _FIVE}]
    assert sent["tools"][1]["configs"] == {"cache_control": {"enabled": True}}
    assert sent["output_config"]["format"]["schema"] == {
        "properties": {"cache_control": {"type": "object"}}
    }
    assert sent["messages"][2]["content"][0]["input"] == {"cache_control": _FIVE}


def test_the_request_it_was_built_from_is_not_changed():
    marker = dict(_FIVE)
    payload = _payload(marker)

    sent = with_ttl(payload, ChatAnthropicOAuth.cache_ttl)

    assert sent["system"][0]["cache_control"] == _HOUR
    assert marker == _FIVE
    assert payload["system"][0]["cache_control"] is marker


def test_claude_oauth_subscription_registry_order_and_entry():
    from src.server.services.oauth_providers import SUBSCRIPTIONS

    assert list(SUBSCRIPTIONS.keys()) == [
        "codex-oauth",
        "claude-oauth",
        "grok-oauth",
        "antigravity-oauth",
        "muse-oauth",
        "xai-oauth",
    ]
    entry = SUBSCRIPTIONS[CLAUDE_PROVIDER]
    assert entry.account_name == "Claude"
    assert not hasattr(entry, "sign_in_feature")
    assert not hasattr(entry, "ends_on")


def test_claude_oauth_routes_registered_ahead_of_wildcards():
    from starlette.routing import Match

    from src.dalton.app import oauth_native
    from src.server.app.setup import app

    for path, expected_endpoint in (
        ("/api/v1/oauth/claude/initiate", oauth_native.claude_initiate),
        ("/api/v1/oauth/claude/callback", oauth_native.claude_callback),
    ):
        scope = {"type": "http", "method": "POST", "path": path, "headers": []}
        matched = [route for route in app.routes if route.matches(scope)[0] == Match.FULL]
        assert matched, f"No route matched POST {path}"
        assert matched[0].endpoint is expected_endpoint


@pytest.mark.asyncio
async def test_claude_pending_sign_in_start_uses_subscription_url_without_args():
    from urllib.parse import parse_qs, urlsplit

    fake_redis = create_autospec(aioredis.Redis, instance=True)

    async def _set(*_args, **_kwargs):
        return True

    fake_redis.set.side_effect = _set
    fake_cache = create_autospec(RedisCacheClient, instance=True)
    fake_cache.enabled = True
    fake_cache.client = fake_redis

    with patch("src.server.services.oauth_signin.require_cache", return_value=fake_cache):
        flow = ClaudePendingSignIn("oauth:claude:u1")
        started = await flow.start()

    assert started["authorize_url"].startswith(f"{CLAUDE_AUTHORIZE_URL}?")
    qs = parse_qs(urlsplit(started["authorize_url"]).query)
    assert qs["scope"] == [CLAUDE_SCOPES]
    assert qs["state"]
    assert started["expires_at"]
    fake_redis.set.assert_called_once()
    set_args, set_kwargs = fake_redis.set.call_args
    assert set_args[0] == "oauth:claude:u1"
    saved = json.loads(set_args[1])
    assert saved["state"] == qs["state"][0]
    assert saved["verifier"]
    assert set_kwargs["ex"] == 600


def test_claude_oauth_models_and_provider_resolve_from_overlay_alone(monkeypatch, tmp_path):
    from src.llms.llm import ModelConfig

    upstream_models = json.loads((REPO_ROOT / "src/llms/manifest/models.json").read_text(encoding="utf-8"))
    upstream_providers = json.loads(
        (REPO_ROOT / "src/llms/manifest/providers.json").read_text(encoding="utf-8")
    )

    # Strip the 4 models and claude-oauth variant as upstream #1167 does.
    stripped_models = {k: v for k, v in upstream_models.items() if k not in CLAUDE_OAUTH_MODELS}
    stripped_providers = copy.deepcopy(upstream_providers)
    stripped_providers["provider_config"]["anthropic"]["variants"].pop("claude-oauth", None)

    overlay = load_overlay_data(NATIVE_OVERLAY_PATH)
    assert overlay is not None
    assert "claude-oauth" in (
        overlay.get("providers", {}).get("provider_variants", {}).get("anthropic", {})
    )
    assert "claude-fable-5-2-oauth" not in (overlay.get("model_overrides") or {})
    assert "claude-opus-5-6-oauth" not in (overlay.get("model_overrides") or {})

    llm_cfg = copy.deepcopy(stripped_models)
    manifest = copy.deepcopy(stripped_providers)
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")
    apply_model_overlay(llm_cfg, manifest)

    for key in CLAUDE_OAUTH_MODELS:
        assert key in llm_cfg, f"{key} missing after overlay merge on stripped manifest"
        assert llm_cfg[key]["provider"] == "claude-oauth"
    assert llm_cfg["claude-fable-5-2-oauth"]["reasoning"]["default"] == "high"
    assert llm_cfg["claude-opus-5-6-oauth"]["plain_language"] == 4
    variant = manifest["provider_config"]["anthropic"]["variants"]["claude-oauth"]
    assert variant["access_type"] == "oauth"
    assert variant["base_url"] == "https://api.anthropic.com"

    # Also verify ModelConfig itself resolves all 4 models from stripped manifests + overlay.
    import src.llms.llm as llm_mod

    orig_json_load = llm_mod.json.load

    def _stripped_json_load(fh):
        name = str(getattr(fh, "name", ""))
        if name.endswith("models.json"):
            return copy.deepcopy(stripped_models)
        if name.endswith("providers.json"):
            return copy.deepcopy(stripped_providers)
        return orig_json_load(fh)

    monkeypatch.setattr(llm_mod.json, "load", _stripped_json_load)
    mc = ModelConfig()
    for key in CLAUDE_OAUTH_MODELS:
        entry = mc.get_model_config(key)
        assert entry is not None, f"{key} missing from ModelConfig"
        assert entry["provider"] == "claude-oauth"
    assert mc.get_model_config("claude-fable-5-2-oauth")["reasoning"]["default"] == "high"
    assert mc.get_model_config("claude-opus-5-6-oauth")["plain_language"] == 4
    assert mc.get_provider_info("claude-oauth")["access_type"] == "oauth"


def test_claude_oauth_upstream_hooks_behavior():
    from src.llms.llm import get_max_pdf_pages
    from src.llms.provider_compaction import token_counting_client
    from src.llms.provider_errors import read_refusal
    from src.server.services.llm.provider_models.wire import build_list_request

    # PDF page cap
    assert get_max_pdf_pages("claude-opus-5-6-oauth") == 600

    # Token counting client refuses ChatAnthropicOAuth
    oauth_client = ChatAnthropicOAuth(model="claude-opus-5-6", api_key="sk-ant-oat-test")
    assert token_counting_client(oauth_client, timeout=1.0) is None
    assert oauth_client._get_request_payload([HumanMessage(content="hi")])["system"][0]["text"].startswith(
        "You are Claude Code"
    )

    # Plan-limit refusal from Anthropic unified ratelimit headers
    class _FakeResp:
        headers = {
            "anthropic-ratelimit-unified-status": "rejected",
            "anthropic-ratelimit-unified-overage-status": "rejected",
            "anthropic-ratelimit-unified-representative-claim": "five_hour",
            "anthropic-ratelimit-unified-reset": "1800000000",
        }

    class _FakeErr(Exception):
        response = _FakeResp()

    refusal = read_refusal(_FakeErr("rate limited"))
    assert refusal is not None
    assert refusal.reason == "plan_limit"
    assert refusal.window == "five_hour"

    # Model listing request carries Bearer token and oauth beta header
    req = build_list_request(
        {
            "sdk": "anthropic",
            "access_type": "oauth",
            "base_url": "https://api.anthropic.com",
            "default_headers": {"anthropic-beta": "interleaved-thinking-2025-05-14"},
        },
        api_key="tok-123",
    )
    assert req.headers["Authorization"] == "Bearer tok-123"
    assert "oauth-2025-04-20" in req.headers["anthropic-beta"]
    assert "interleaved-thinking-2025-05-14" in req.headers["anthropic-beta"]
