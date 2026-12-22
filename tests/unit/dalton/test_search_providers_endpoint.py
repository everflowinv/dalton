"""Tests for filtering GET /api/v1/models ``search_providers`` to runnable providers."""

from __future__ import annotations

from types import MappingProxyType
from unittest.mock import create_autospec, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from harness.config.agent import AgentConfig, LLMConfig
from harness.config.core import (
    DaytonaConfig,
    FilesystemConfig,
    LoggingConfig,
    MCPConfig,
    SandboxConfig,
    SecurityConfig,
)
from src.config.core import clear_config_cache
from src.dalton.settings import get_dalton_config
from src.dalton.web_search_spec import (
    filter_available_search_providers,
    is_search_provider_available,
    resolve_available_search_provider,
    search_provider_display_names,
)
from src.llms import llm as llm_mod
from src.llms.llm import LLM
from src.tools.web import manifest as web_manifest
from src.tools.web import search as web_search
from src.tools.web.manifest import (
    CAPABILITY_SEARCH,
    CapabilitySpec,
    LevelSpec,
    WebProviderSpec,
    get_web_providers,
    providers_with_capability,
)
from tests.conftest import create_test_app


def _clear_search_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "core") -> None:
    """Clear every search provider's env key (derived from the manifest) and reset caches."""
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    clear_config_cache()
    get_web_providers.cache_clear()
    for spec in providers_with_capability(CAPABILITY_SEARCH).values():
        if spec.env_key:
            monkeypatch.delenv(spec.env_key, raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    clear_config_cache()
    get_web_providers.cache_clear()


@pytest.fixture(autouse=True)
def _reset_caches_after_test():
    yield
    clear_config_cache()
    get_dalton_config.cache_clear()
    get_web_providers.cache_clear()


@pytest_asyncio.fixture
async def models_client():
    import src.server.app.api_keys as api_keys_mod
    from src.server.app.api_keys import router

    api_keys_mod._BYOK_PROVIDERS_CACHE = None
    real_mc = LLM.get_model_config()
    agent_cfg = AgentConfig(
        llm=LLMConfig(name="test-model"),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(),
    )
    stub_get_models = create_autospec(
        llm_mod.get_configured_llm_models,
        return_value={},
    )
    app = create_test_app(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with (
            patch("src.server.app.api_keys._get_supported_providers", autospec=True, return_value=[]),
            patch("src.server.app.api_keys._get_provider_info_map", autospec=True, return_value={}),
            patch("src.server.app.api_keys.provider_catalog", autospec=True, return_value=[]),
            patch("src.llms.llm.get_configured_llm_models", stub_get_models),
            patch.object(LLM, "get_model_config", autospec=True, return_value=real_mc),
            patch("src.server.runtime.agent_config", agent_cfg),
        ):
            yield client
    api_keys_mod._BYOK_PROVIDERS_CACHE = None


def test_is_search_provider_available_matches_credentials_and_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_search_env(monkeypatch, app_env="core")

    assert is_search_provider_available("serper") is False
    assert is_search_provider_available("tavily") is False
    assert filter_available_search_providers({"tavily": {}, "serper": {}}) == {}

    monkeypatch.setenv("SERPER_API_KEY", "   ")
    assert is_search_provider_available("serper") is False

    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    assert is_search_provider_available("serper") is True
    assert is_search_provider_available(" serper ") is True
    assert is_search_provider_available("tavily") is False
    assert resolve_available_search_provider("tavily", fallback_any=True) == "serper"
    assert filter_available_search_providers({"tavily": {"x": 1}, "serper": {"x": 2}}) == {
        "serper": {"x": 2},
    }

    real_adapter = web_search._adapter
    stub_adapter = create_autospec(
        real_adapter,
        side_effect=lambda name: None if name == "serper" else real_adapter(name),
    )
    with patch.object(web_search, "_adapter", stub_adapter):
        assert is_search_provider_available("serper") is False
        assert resolve_available_search_provider("serper", fallback_any=False) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("app_env", ["dalton", "core"])
async def test_models_endpoint_filters_unconfigured_search_providers(
    models_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    app_env: str,
) -> None:
    _clear_search_env(monkeypatch, app_env=app_env)
    monkeypatch.setenv("SERPER_API_KEY", "serper-test-key")
    get_web_providers.cache_clear()

    resp = await models_client.get("/api/v1/models")
    assert resp.status_code == 200
    search_providers = resp.json()["search_providers"]

    assert list(search_providers) == ["serper"]
    assert "tavily" not in search_providers
    assert "bocha" not in search_providers
    assert search_providers["serper"]["display_name"] == "Serper"
    assert search_providers["serper"]["default_depth"] == "standard"
    assert len(search_providers["serper"]["depths"]) >= 1
    provider_names = resp.json()["search_provider_names"]
    assert provider_names["serper"] == "Serper"
    assert provider_names["tavily"] == "Tavily"
    assert provider_names["bocha"] == "Bocha"
    assert provider_names["gemini_grounding"] == "Gemini Grounding"


@pytest.mark.parametrize("default_engine", ["", "tavily", "serper", "gemini_grounding", "unknown"])
@pytest.mark.parametrize("app_env", ["dalton", "core"])
def test_search_provider_display_names_independent_of_keys_and_default_engine(
    monkeypatch: pytest.MonkeyPatch,
    default_engine: str,
    app_env: str,
) -> None:
    _clear_search_env(monkeypatch, app_env=app_env)
    with patch("src.config.tool_settings.get_search_api", autospec=True, return_value=default_engine):
        names = search_provider_display_names()

    assert names["tavily"] == "Tavily"
    assert names["serper"] == "Serper"
    assert names["bocha"] == "Bocha"
    assert names["gemini_grounding"] == "Gemini Grounding"
    # Fetch-only providers without search capability are excluded.
    assert "firecrawl" not in names
    assert "inhouse" not in names
    # Result is identical regardless of default engine when no keys are set.
    with patch("src.config.tool_settings.get_search_api", autospec=True, return_value="bocha"):
        assert names == search_provider_display_names()


@pytest.mark.asyncio
async def test_models_endpoint_returns_empty_search_providers_when_none_configured(
    models_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_search_env(monkeypatch, app_env="core")

    resp = await models_client.get("/api/v1/models")
    assert resp.status_code == 200
    assert resp.json()["search_providers"] == {}


@pytest.mark.asyncio
async def test_models_endpoint_excludes_provider_without_runtime_adapter(
    models_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_search_env(monkeypatch, app_env="core")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    monkeypatch.setenv("SERPER_API_KEY", "serper-test-key")

    real_adapter = web_search._adapter
    stub_adapter = create_autospec(
        real_adapter,
        side_effect=lambda name: None if name == "tavily" else real_adapter(name),
    )
    with patch.object(web_search, "_adapter", stub_adapter):
        resp = await models_client.get("/api/v1/models")

    assert resp.status_code == 200
    search_providers = resp.json()["search_providers"]
    assert "serper" in search_providers
    assert "tavily" not in search_providers


@pytest.mark.asyncio
async def test_models_endpoint_keeps_keyless_search_provider_with_adapter(
    models_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_search_env(monkeypatch, app_env="core")

    keyless_spec = WebProviderSpec(
        name="local_search",
        display_name="Local Search",
        env_key=None,
        capabilities=MappingProxyType(
            {
                CAPABILITY_SEARCH: CapabilitySpec(
                    verb=CAPABILITY_SEARCH,
                    tracking_name="LocalSearchTool",
                    min_tier=0,
                    default_level="standard",
                    levels=(
                        LevelSpec(
                            name="standard",
                            display_name="Standard",
                            native_params={},
                            min_tier=0,
                            credits=0.0,
                        ),
                    ),
                )
            }
        ),
    )
    extended_providers = MappingProxyType({**get_web_providers(), "local_search": keyless_spec})
    stub_get_web_providers = create_autospec(
        web_manifest.get_web_providers,
        return_value=extended_providers,
    )
    real_adapter = web_search._adapter
    fake_adapter = create_autospec(web_search.SearchAdapter, instance=True)
    stub_adapter = create_autospec(
        real_adapter,
        side_effect=lambda name: fake_adapter if name == "local_search" else real_adapter(name),
    )

    with (
        patch.object(web_manifest, "get_web_providers", stub_get_web_providers),
        patch.object(web_search, "_adapter", stub_adapter),
    ):
        resp = await models_client.get("/api/v1/models")

    assert resp.status_code == 200
    search_providers = resp.json()["search_providers"]
    assert list(search_providers) == ["local_search"]
    assert search_providers["local_search"]["display_name"] == "Local Search"


def test_resolve_deployment_search_routing_reads_runtime_agent_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_runtime_search_api`` reads ``src.server.runtime.agent_config.search_api``."""
    from src.dalton.profile import DeploymentProfile
    from src.dalton.web_search_spec import resolve_deployment_search_routing

    _clear_search_env(monkeypatch, app_env="core")
    monkeypatch.setenv("SERPER_API_KEY", "serper-test-key")
    agent_cfg = AgentConfig(
        llm=LLMConfig(name="test-model"),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(),
        search_api="serper",
    )
    with (
        patch("src.server.runtime.agent_config", agent_cfg),
        patch("src.config.tool_settings.get_search_api", autospec=True, return_value="tavily"),
    ):
        routing = resolve_deployment_search_routing(profile=DeploymentProfile.CORE)

    assert routing["primary_provider"] == "serper"
