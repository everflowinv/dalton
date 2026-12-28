"""Everflow host-side shared runtime hooks (excluded from Standalone Core release).

Discovered automatically by ``dalton-research-host`` beside ``DALTON_EXTRA_PLUGINS_DIR``.
Individual commercial research connectors register through their own ``extra_plugins/<bundle>/connector.py``.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import os
from pathlib import Path
from typing import Any

from src.dalton.capabilities import CapabilityId, effective_capabilities
from src.dalton.config_env import parse_and_resolve_dotenv
from src.dalton.research_host.connector_registry import ConnectorRegistry

from .ai_finance_internal import AiFinanceInternalRoutes
from .company_signals import CompanySignalsConnector
from .market_digest_internal import MarketDigestInternalRoutes
from .wiki_images import make_wiki_image_post_ingest_hook

# Credential/runtime keys that ``research-host.env`` is allowed to populate when this
# Everflow host runtime module is configured.
EXTRA_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "FIRECRAWL_API_KEY",
        "SERPER_API_KEY",
        "DALTON_BRIDGE_USAGE_FILE",
        "DALTON_BRIDGE_CACHE_DIR",
        "DALTON_ALPHAENGINE_CACHE_DB",
        "DALTON_ALPHAENGINE_USAGE_FILE",
        "DALTON_ALPHAENGINE_QUERY_LOG_DIR",
        "DALTON_ALPHAENGINE_MCP_URL",
        "GUIDEPOINT_CLIENT_ID",
        "GUIDEPOINT_CLIENT_SECRET",
        "GUIDEPOINT_TOKENS_FILE",
        "DALTON_GUIDEPOINT_TOKENS_FILE",
        "DALTON_TMEET_BIN",
        "DALTON_BACKEND_INTERNAL_URL",
        "DALTON_XREACH_BIN",
        "DALTON_XUEQIU_SCRIPT",
        "DALTON_EMPLOYEE_PYTHON",
        "DALTON_EMPLOYEE_CLI_SCRIPT",
        "DALTON_LAST30DAYS_ENGINE_DIR",
        "DALTON_LAST30DAYS_PYTHON",
        "DALTON_LAST30DAYS_CLI_SCRIPT",
        "DALTON_SENTIMENT_SIGNALS_JSON",
        "DALTON_INDEX_CROWDING_JSON",
        "DALTON_CN_LEVERAGE_STATUS_JSON",
        "DALTON_CN_LEVERAGE_UNWIND_CSV",
        "DALTON_BBG_CSV_PATH",
        "DALTON_MARKET_DIGEST_STATE_ROOT",
        "DALTON_MARKET_DIGEST_PREPARE_CONFIG",
        "DALTON_MARKET_DIGEST_OUTPUT_CONFIG",
        "DALTON_AI_FINANCE_CONFIG",
        "DALTON_AI_FINANCE_OWNER_USER_ID",
        "DALTON_AI_FINANCE_FIRST_REPORT_DATE",
        "DALTON_BRIDGE_SUBPROCESS_PROXY",
    }
)

AUTOMATION_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_MARKET_DIGEST_STATE_ROOT",
        "DALTON_MARKET_DIGEST_PREPARE_CONFIG",
        "DALTON_MARKET_DIGEST_OUTPUT_CONFIG",
        "DALTON_AI_FINANCE_CONFIG",
        "DALTON_AI_FINANCE_OWNER_USER_ID",
        "DALTON_AI_FINANCE_FIRST_REPORT_DATE",
        "DALTON_BRIDGE_SUBPROCESS_PROXY",
        "DALTON_BACKEND_INTERNAL_URL",
    }
)

_HOST_ENV_DIR_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_RESEARCH_HOME",
        "DALTON_RESEARCH_CODE",
    }
)


def apply_host_env_overrides(
    target_env: MutableMapping[str, str],
    host_env_file: Path | str,
) -> None:
    """Write automation runtime keys from ``research-host.env`` into ``target_env`` (process env)."""
    host_path = Path(host_env_file).expanduser()
    if not host_path.is_file():
        return
    parsed = parse_and_resolve_dotenv(
        host_path.resolve(),
        base_env=target_env,
        override=True,
    )
    for key in AUTOMATION_HOST_ENV_KEYS:
        if key in parsed:
            target_env[key] = parsed[key]
    for dir_key in _HOST_ENV_DIR_KEYS:
        if dir_key in parsed:
            raw_dir = str(parsed[dir_key] or "").strip()
            if raw_dir:
                target_env[dir_key] = str(Path(raw_dir).expanduser().resolve())


def resolve_default_data_root(_environ: Mapping[str, str] | None = None) -> str:
    """Default Everflow research data root when DALTON_RESEARCH_HOME is not explicitly set."""
    return str(Path.home() / "Library" / "Application Support" / "Everflow" / "research")


def resolve_bridge_usage_file(cfg_env: Mapping[str, str], config: Any) -> Path | None:
    """Resolve ``bridge-usage.json`` (5-field daily usage JSON) for commercial connectors."""
    raw_bridge_usage = str(cfg_env.get("DALTON_BRIDGE_USAGE_FILE") or "").strip()
    if raw_bridge_usage:
        return Path(raw_bridge_usage).expanduser().resolve()
    raw_ae_usage = str(cfg_env.get("DALTON_ALPHAENGINE_USAGE_FILE") or "").strip()
    if raw_ae_usage and raw_ae_usage.lower().endswith(".json"):
        return Path(raw_ae_usage).expanduser().resolve()
    cfg_usage = getattr(config, "usage_file", None)
    if cfg_usage is not None:
        return Path(cfg_usage).expanduser().resolve()
    return None


def register(
    registry: ConnectorRegistry,
    config: Any,
    *,
    active_caps: frozenset[CapabilityId] | None = None,
) -> None:
    """Register non-connector Everflow host runtime routes and wiki post-ingest hook."""
    data_root = Path(config.data_root)
    code_root = getattr(config, "code_root", None)
    cfg_env = getattr(config, "environ", None) or os.environ
    cfg_profile = getattr(config, "profile", None)
    caps = (
        effective_capabilities(
            profile=cfg_profile,
            environ=cfg_env,
            research_host_configured=True,
        )
        if active_caps is None
        else frozenset(active_caps)
    )

    host_env_file = getattr(config, "host_env_file", None)
    MarketDigestInternalRoutes(
        host_env_file=host_env_file,
    ).register_internal_routes(registry)
    AiFinanceInternalRoutes(
        registry=registry,
        admin_token=str(getattr(config, "admin_token", "") or ""),
        host_env_file=host_env_file,
    ).register_internal_routes(registry)

    if CapabilityId.COMPANY_WIKI in caps:
        registry.register_wiki_post_ingest(
            make_wiki_image_post_ingest_hook(
                data_root=data_root,
                code_root=code_root,
                host_env_file=host_env_file,
            )
        )

    if CapabilityId.DATA_JOBS in caps:
        registry.register_connector(CompanySignalsConnector(environ=cfg_env))
