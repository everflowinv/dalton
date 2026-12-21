"""Capability evaluation, connector readiness summaries, and deployment env loading."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Collection, Mapping, MutableMapping
from pathlib import Path
from typing import Any

from src.dalton.capability_parts.specs import (
    CAPABILITY_SPECS,
    HOST_PLATFORM_MACOS,
    CapabilityId,
    _is_concrete_url_env,
    _parse_explicit_cap_env,
    is_capability_control_env_key,
    resolve_host_platform,
)
from src.dalton.profile import (
    DeploymentProfile,
    parse_env_bool,
    resolve_profile,
)

logger = logging.getLogger("src.dalton.capabilities")

def _resolve_transcription_storage_configured() -> bool:
    """Check transcription dedicated storage, honoring test patches on ``services.transcriptions``."""
    svc_mod = sys.modules.get("src.dalton.services.transcriptions")
    if svc_mod is not None:
        fn = getattr(svc_mod, "is_transcription_storage_configured", None)
        if callable(fn):
            return bool(fn())
    from src.dalton.transcription_storage import is_transcription_storage_configured

    return bool(is_transcription_storage_configured())


def _legacy_env_override(
    cap: CapabilityId,
    env: Mapping[str, str],
) -> bool | None:
    """Evaluate backward-compatible dedicated env switches (priority 2)."""
    if cap is CapabilityId.CHANNEL_GATEWAY:
        if _is_concrete_url_env(env.get("CHANNEL_GATEWAY_URL")):
            return True
        return None

    return None


def effective_capabilities(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    yaml_capabilities: Mapping[str, bool] | None = None,
    transcription_storage_configured: bool | None = None,
    host_platform: str | None = None,
    research_host_configured: bool | None = None,
) -> frozenset[CapabilityId]:
    """Compute the active capability set as a pure function (no module-level mutable cache).

    Precedence (highest to lowest):
    1. Explicit ``DALTON_CAP_<CAPABILITY_ID>=true|false``
    2. Legacy dedicated env var (``CHANNEL_GATEWAY_URL``)
    3. Profile-merged YAML config (``dalton.yaml`` / ``dalton.core.yaml``)
    4. Profile defaults (Everflow: on except ``transcription``; Core: all off)

    Dependency rules are applied after raw evaluation: any capability whose
    parent capability or runtime prerequisite (such as dedicated ASR storage
    for ``transcription``) is unsatisfied is forced off.
    """
    env = os.environ if environ is None else environ

    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )

    if yaml_capabilities is None:
        try:
            from src.dalton.settings import get_yaml_capabilities

            yaml_caps_map = get_yaml_capabilities(active_profile)
        except ImportError as exc:
            logger.debug(
                "Skipping YAML capabilities overlay because src.dalton.settings could not be imported: %s",
                exc,
            )
            yaml_caps_map = {}
    else:
        yaml_caps_map = yaml_capabilities

    raw_state: dict[CapabilityId, bool] = {}
    for cap, spec in CAPABILITY_SPECS.items():
        # Priority 1: explicit DALTON_CAP_<NAME>
        explicit = _parse_explicit_cap_env(spec.env_var, env.get(spec.env_var))
        if explicit is not None:
            raw_state[cap] = explicit
            continue

        # Priority 2: legacy dedicated env switches
        legacy = _legacy_env_override(cap, env)
        if legacy is not None:
            raw_state[cap] = legacy
            continue

        # Priority 3: profile-merged YAML config
        if cap.value in yaml_caps_map:
            raw_state[cap] = bool(yaml_caps_map[cap.value])
            continue

        # Priority 4: profile default
        raw_state[cap] = (
            spec.core_default
            if active_profile is DeploymentProfile.CORE
            else spec.everflow_default
        )

    # Dependency closure: disable any capability whose prerequisites are unsatisfied.
    changed = True
    while changed:
        changed = False
        for cap, spec in CAPABILITY_SPECS.items():
            if not raw_state[cap]:
                continue
            if any(not raw_state[dep] for dep in spec.depends_on):
                raw_state[cap] = False
                changed = True

    if raw_state[CapabilityId.ALPHAENGINE]:
        resolved_host_platform = (
            resolve_host_platform(profile=active_profile, environ=env)
            if host_platform is None
            else resolve_host_platform(
                profile=active_profile,
                environ={"DALTON_HOST_PLATFORM": host_platform},
            )
        )
        if resolved_host_platform != HOST_PLATFORM_MACOS:
            raw_state[CapabilityId.ALPHAENGINE] = False

    if raw_state[CapabilityId.TRANSCRIPTION]:
        storage_ok = (
            _resolve_transcription_storage_configured()
            if transcription_storage_configured is None
            else bool(transcription_storage_configured)
        )
        if not storage_ok:
            raw_state[CapabilityId.TRANSCRIPTION] = False

    if raw_state[CapabilityId.BBG]:
        research_host_ok = (
            is_batch3_connectors_enabled(profile=active_profile, environ=env)
            if research_host_configured is None
            else bool(research_host_configured)
        )
        if not research_host_ok:
            raw_state[CapabilityId.BBG] = False

    return frozenset(cap for cap, enabled in raw_state.items() if enabled)


def has_capability(
    cap: CapabilityId | str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True iff ``cap`` is enabled in the active deployment."""
    cap_id = cap if isinstance(cap, CapabilityId) else CapabilityId(str(cap).strip())
    active = effective_capabilities() if capabilities is None else capabilities
    return cap_id in active


def is_ops_jobs_enabled(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True when read-only ops jobs (status and prompt hints) are enabled.

    Follows ``CapabilityId.DATA_JOBS`` (Everflow defaults on, Core defaults off).
    """
    return has_capability(CapabilityId.DATA_JOBS, capabilities=capabilities)


def is_langsmith_tracing_active(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when LangSmith tracing is enabled via env vars, runtime context, or config."""
    env = os.environ if environ is None else environ
    for key in (
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_TRACING",
    ):
        raw = env.get(key)
        if parse_env_bool(raw):
            return True
    if environ is None:
        try:
            from langchain_core.tracers.context import (
                _tracing_v2_is_enabled,
                tracing_v2_callback_var,
            )

            if _tracing_v2_is_enabled() or tracing_v2_callback_var.get() is not None:
                return True
        except Exception:
            pass
        try:
            from src.config.settings import is_langsmith_tracing_enabled

            if is_langsmith_tracing_enabled():
                return True
        except Exception:
            pass
    return False


def is_connector_service_ready(
    provider_summary: Mapping[str, Any] | None,
    service: str,
) -> bool:
    """Return whether ``service`` (``calendar`` or ``mail``) is ready on ``provider_summary``.

    LangSmith tracing mutual exclusion applies only to ``calendar``; ``mail``
    readiness depends strictly on provider OAuth/origin/encryption setup.
    """
    if not isinstance(provider_summary, Mapping):
        return False
    norm_service = str(service or "").strip().lower()
    services_map = provider_summary.get("services")
    if isinstance(services_map, Mapping):
        svc_info = services_map.get(norm_service)
        if isinstance(svc_info, Mapping) and "ready" in svc_info:
            return bool(svc_info["ready"])
    if not bool(provider_summary.get("ready")):
        return False
    if norm_service == "calendar" and bool(
        provider_summary.get("langsmith_tracing_enabled")
    ):
        return False
    return True


def get_connector_providers_summary() -> dict[str, dict[str, Any]]:
    """Return a redacted readiness summary for personal integration providers (§6).

    Reads deployment credentials exclusively via ``get_credential_group(...)`` and
    never includes secret values or client secrets.
    """
    from src.dalton.deployment_credentials.redirect_uri import (
        google_redirect_uri_eligible,
    )
    from src.dalton.deployment_credentials.snapshot import get_credential_group
    from src.dalton.settings import get_dalton_public_app_url
    from src.config.encryption import encryption_configured

    public_url = get_dalton_public_app_url().strip()
    enc_ok = bool(encryption_configured())
    langsmith_tracing_on = is_langsmith_tracing_active()
    g_group = get_credential_group("google_oauth")
    g_uri_ok, g_uri_reason = google_redirect_uri_eligible(public_url)
    f_group = get_credential_group("feishu_app")
    f_event = get_credential_group("feishu_event")
    f_event_dual_ready = bool(
        f_event.ready
        and str(f_event.values.get("DALTON_FEISHU_ENCRYPT_KEY") or "").strip()
        and str(f_event.values.get("DALTON_FEISHU_VERIFICATION_TOKEN") or "").strip()
    )
    g_base_ready = bool(g_group.ready and g_uri_ok and enc_ok)
    f_base_ready = bool(f_group.ready and bool(public_url) and enc_ok)

    return {
        "google": {
            "credentials_ready": bool(g_group.ready),
            "source": g_group.source,
            "redirect_uri_eligible": bool(g_uri_ok),
            "redirect_uri_reason": g_uri_reason,
            "encryption_configured": enc_ok,
            "langsmith_tracing_enabled": langsmith_tracing_on,
            "ready": g_base_ready,
            "services": {
                "calendar": {
                    "ready": bool(g_base_ready and not langsmith_tracing_on),
                    "langsmith_tracing_enabled": langsmith_tracing_on,
                },
                "mail": {
                    "ready": g_base_ready,
                    "langsmith_tracing_enabled": False,
                },
            },
        },
        "feishu": {
            "credentials_ready": bool(f_group.ready),
            "source": f_group.source,
            "event_credentials_ready": f_event_dual_ready,
            "public_url_configured": bool(public_url),
            "encryption_configured": enc_ok,
            "langsmith_tracing_enabled": langsmith_tracing_on,
            "ready": f_base_ready,
            "services": {
                "calendar": {
                    "ready": bool(f_base_ready and not langsmith_tracing_on),
                    "langsmith_tracing_enabled": langsmith_tracing_on,
                },
                "mail": {
                    "ready": f_base_ready,
                    "langsmith_tracing_enabled": False,
                },
            },
        },
    }


def active_feature_skill(feature: str, allowed: set[str] | None = None) -> str | None:
    """The built-in skill offered for *feature* (a skill's declared ``feature``), or
    None. A deployment switch (``system_gate``) decides which skills are on; with
    *allowed* (the turn's skill names, after the user's own disables and opt-ins)
    only those count. An upstream skill that is on wins over a Dalton skill
    declaring the same feature."""
    from harness.agent.middleware.skills.dalton_registry import DALTON_SKILL_DEFINITIONS
    from harness.agent.middleware.skills.registry import builtin_skills

    candidates = [
        name
        for name, skill in builtin_skills().items()
        if skill.feature == feature
        and (skill.system_gate is None or skill.system_gate())
        and (allowed is None or name in allowed)
    ]
    candidates.sort(key=lambda name: name in DALTON_SKILL_DEFINITIONS)
    return candidates[0] if candidates else None


def substitute_feature_skill(name: str, allowed: set[str] | None = None) -> str:
    """For a built-in skill that declares a ``feature``, the skill this turn uses for
    that feature (``active_feature_skill``), whichever of them the client named: a
    client that sends the generic or a stale name still gets the right one. *name*
    is kept when nothing is usable, and the turn's registry then drops it."""
    from harness.agent.middleware.skills.registry import builtin_skills

    skill = builtin_skills().get(name)
    if skill is None or not skill.feature:
        return name
    return active_feature_skill(skill.feature, allowed) or name


def runtime_switch_enabled(name: str) -> bool:
    """Evaluate a named deployment runtime switch declared in ``skill_overrides.yaml``."""
    if name == "computer_cli_tokens":
        from src.dalton.settings import is_computer_cli_tokens_enabled

        return is_computer_cli_tokens_enabled()
    raise ValueError(f"Unknown runtime switch in skill_overrides.yaml: {name!r}")


def apply_service_dotenv_entries(
    merged: MutableMapping[str, str],
    parsed_svc: Mapping[str, str],
    *,
    resolved_path: Path,
    allowed_service_keys: Collection[str] | None = None,
) -> None:
    """Apply allowlisted non-control keys from a service dotenv mapping into ``merged``."""
    allowed_set = (
        frozenset(str(k).strip() for k in allowed_service_keys if str(k).strip())
        if allowed_service_keys is not None
        else None
    )
    for raw_k, val in parsed_svc.items():
        key = str(raw_k or "").strip()
        if not key:
            continue
        if is_capability_control_env_key(key):
            logger.warning(
                "Ignoring capability/profile control key %r in service env file %s "
                "(control keys must be defined only in shared repository .env)",
                key,
                resolved_path,
            )
            continue
        if allowed_set is not None and key not in allowed_set:
            logger.warning(
                "Ignoring non-allowlisted key %r in service env file %s",
                key,
                resolved_path,
            )
            continue
        merged.setdefault(key, val)


def load_deployment_capability_env(
    *,
    repo_env_file: Path | str | None = None,
    service_env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    allowed_service_keys: Collection[str] | None = None,
    loaded_files: list[Path] | None = None,
) -> dict[str, str]:
    """Merge deployment capability and host service environment in one canonical order.

    Precedence (highest to lowest, §6.4b (1) #1):
      1. Explicit process environment variables (``environ`` or ``os.environ``).
      2. Shared repository root ``.env`` via ``src.dalton.config_env.load_shared_dotenv``
         (supports ``DALTON_REPO_ENV_FILE`` / ``DALTON_DOTENV_PATH`` and ``PYTHON_DOTENV_DISABLED``).
      3. Optional host-side private service credential file (e.g.
         ``~/.config/dalton/research-host.env``).
         Profile and capability control keys (``is_capability_control_env_key``)
         are ALWAYS ignored from ``service_env_file`` with a warning so services can never
         diverge from the shared repository ``.env``.
    """
    from src.dalton.config_env import load_shared_dotenv, parse_and_resolve_dotenv

    merged: dict[str, str] = dict(os.environ if environ is None else environ)
    shared_loaded = load_shared_dotenv(repo_env_file, environ=merged)
    if shared_loaded is not None and loaded_files is not None:
        loaded_files.append(shared_loaded)

    svc_raw = str(service_env_file).strip() if service_env_file is not None else ""
    if svc_raw:
        svc_path = Path(svc_raw).expanduser()
        if svc_path.is_file():
            resolved_svc = svc_path.resolve()
            parsed_svc = parse_and_resolve_dotenv(
                resolved_svc,
                base_env=merged,
                override=False,
            )
            apply_service_dotenv_entries(
                merged,
                parsed_svc,
                resolved_path=resolved_svc,
                allowed_service_keys=allowed_service_keys,
            )
            if loaded_files is not None:
                loaded_files.append(resolved_svc)

    return merged


def is_batch3_connectors_enabled(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when Batch 3 split MCP connectors should be mounted.

    - ``DeploymentProfile.CORE``: always True (Core ships and uses the split
      public connectors by default, subject to each connector's capability).
    - ``DeploymentProfile.EVERFLOW``: False by default so pre-cutover Everflow
      keeps legacy ``researchdata`` as the sole authoritative handler; becomes
      True once ``DALTON_RESEARCH_HOST_URL`` (or ``DALTON_RESEARCH_HOST_BASE_URL``)
      is explicitly set in ``.env`` by ``switch_research_host.sh --switch``.
    """
    env = os.environ if environ is None else environ
    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    if active_profile is DeploymentProfile.CORE:
        return True
    try:
        from src.dalton.settings import has_explicit_research_host_url

        return has_explicit_research_host_url(env)
    except ImportError:
        return bool(
            str(env.get("DALTON_RESEARCH_HOST_URL") or env.get("DALTON_RESEARCH_HOST_BASE_URL") or "").strip()
        )

