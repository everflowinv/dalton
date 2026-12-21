"""Deployment-scoped capability registry and gating helpers (Standalone Core §3.1).

Single source of truth for which optional Everflow / host-coupled capabilities
are active in the current deployment:

- ``DeploymentProfile.EVERFLOW``: all capabilities default on, except
  ``transcription`` (requires ``DALTON_CAP_TRANSCRIPTION`` plus configured
  ``DALTON_ASR_STORAGE_*``) and
  ``upstream_research_skills`` (hidden by default in Everflow production;
  Dalton's own research skills replace ``langalpha-research`` and upstream
  ``onboarding``).
- ``DeploymentProfile.CORE``: optional proprietary capabilities default off;
  ``company_wiki`` and ``upstream_research_skills`` default on.

Evaluation is a pure function with **no mutable module-level cache**, so
multi-worker processes (``--workers N``) and unit tests that mutate env vars
always observe a consistent, deterministic view. Capabilities are static for
a deployment; changing them requires restarting backend processes.
"""

from __future__ import annotations

from src.dalton.capability_parts.eval import (
    active_feature_skill,
    apply_service_dotenv_entries,
    effective_capabilities,
    get_connector_providers_summary,
    has_capability,
    is_batch3_connectors_enabled,
    is_connector_service_ready,
    is_langsmith_tracing_active,
    is_ops_jobs_enabled,
    load_deployment_capability_env,
    runtime_switch_enabled,
    substitute_feature_skill,
)
from src.dalton.capability_parts.guards import (
    channel_target_capability,
    check_drive_startup_guard,
    disabled_channel_names,
    drive_disabled_reasons,
    is_channel_target_enabled,
    is_drive_blocked_by_dalton,
    is_messaging_gateway_allowed,
    platform_to_channel_capability,
    require_capability,
    require_capability_dep,
    require_channel_platform_capability,
    require_personal_integration_capability,
    require_subscription_oauth_enabled,
)
from src.dalton.capability_parts.payload import (
    _serialize_plugin_declarations_for_fingerprint,
    capabilities_fingerprint,
    get_capabilities_payload,
)
from src.dalton.capability_parts.plugins import (
    clear_extra_plugin_registration_conflicts,
    enabled_extra_plugin_dalton_specs,
    enabled_image_source_ids,
    enabled_trusted_provenance_servers,
    extra_data_map_specs,
    extra_internal_library_servers,
    extra_research_connector_specs,
    filter_bundled_blueprint_entries,
    filter_mcp_server_dicts_by_capability,
    filter_mcp_servers_by_capability,
    filter_reconnect_targets,
    filter_reconnectable_builtin_mcp,
    has_any_research_connector_capability,
    is_bundle_enabled,
    is_bundled_plugin_enabled_by_capability,
    is_discord_history_connector_url_valid,
    is_extra_plugin_registration_conflicted,
    is_mcp_server_enabled_by_capability,
    is_research_source_enabled,
    is_upstream_research_bundle_name,
    is_upstream_research_skills_enabled,
    mark_extra_plugin_registration_conflict,
    start_mcp_builtin_reconnect_task,
)
from src.dalton.capability_parts.registries import (
    BACKGROUND_LOOP_REGISTRY,
    DALTON_ROUTE_CAPABILITY_REGISTRY,
)
from src.dalton.capability_parts.specs import (
    CAPABILITY_CONTROL_ENV_KEYS,
    CAPABILITY_SPECS,
    CORE_CAPABILITY,
    HOST_PLATFORM_LINUX,
    HOST_PLATFORM_MACOS,
    HOST_PLATFORM_UNKNOWN,
    INTERNAL_RESEARCH_CAPABILITIES,
    PERSONAL_INTEGRATION_CAPABILITIES,
    UPSTREAM_RESEARCH_BUNDLE_NAME,
    VALID_HOST_PLATFORMS,
    CapabilityId,
    CapabilityRequirement,
    CapabilitySpec,
    _is_concrete_url_env,
    _parse_explicit_cap_env,
    is_capability_control_env_key,
    is_capability_requirement_satisfied,
    personal_integration_capability,
    resolve_host_platform,
)

__all__ = [
    "BACKGROUND_LOOP_REGISTRY",
    "CAPABILITY_CONTROL_ENV_KEYS",
    "CAPABILITY_SPECS",
    "CORE_CAPABILITY",
    "DALTON_ROUTE_CAPABILITY_REGISTRY",
    "HOST_PLATFORM_LINUX",
    "HOST_PLATFORM_MACOS",
    "HOST_PLATFORM_UNKNOWN",
    "INTERNAL_RESEARCH_CAPABILITIES",
    "PERSONAL_INTEGRATION_CAPABILITIES",
    "UPSTREAM_RESEARCH_BUNDLE_NAME",
    "VALID_HOST_PLATFORMS",
    "CapabilityId",
    "CapabilityRequirement",
    "CapabilitySpec",
    "_is_concrete_url_env",
    "_parse_explicit_cap_env",
    "_serialize_plugin_declarations_for_fingerprint",
    "active_feature_skill",
    "apply_service_dotenv_entries",
    "capabilities_fingerprint",
    "channel_target_capability",
    "check_drive_startup_guard",
    "clear_extra_plugin_registration_conflicts",
    "disabled_channel_names",
    "drive_disabled_reasons",
    "effective_capabilities",
    "enabled_extra_plugin_dalton_specs",
    "enabled_image_source_ids",
    "enabled_trusted_provenance_servers",
    "extra_data_map_specs",
    "extra_internal_library_servers",
    "extra_research_connector_specs",
    "filter_bundled_blueprint_entries",
    "filter_mcp_server_dicts_by_capability",
    "filter_mcp_servers_by_capability",
    "filter_reconnect_targets",
    "filter_reconnectable_builtin_mcp",
    "get_capabilities_payload",
    "get_connector_providers_summary",
    "has_any_research_connector_capability",
    "has_capability",
    "is_batch3_connectors_enabled",
    "is_bundle_enabled",
    "is_bundled_plugin_enabled_by_capability",
    "is_capability_control_env_key",
    "is_capability_requirement_satisfied",
    "is_channel_target_enabled",
    "is_connector_service_ready",
    "is_discord_history_connector_url_valid",
    "is_drive_blocked_by_dalton",
    "is_extra_plugin_registration_conflicted",
    "is_langsmith_tracing_active",
    "is_mcp_server_enabled_by_capability",
    "is_messaging_gateway_allowed",
    "is_ops_jobs_enabled",
    "is_research_source_enabled",
    "is_upstream_research_bundle_name",
    "is_upstream_research_skills_enabled",
    "load_deployment_capability_env",
    "mark_extra_plugin_registration_conflict",
    "personal_integration_capability",
    "platform_to_channel_capability",
    "require_capability",
    "require_capability_dep",
    "require_channel_platform_capability",
    "require_personal_integration_capability",
    "require_subscription_oauth_enabled",
    "resolve_host_platform",
    "runtime_switch_enabled",
    "start_mcp_builtin_reconnect_task",
    "substitute_feature_skill",
]
