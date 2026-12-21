"""FastAPI capability guards, channel target gating, and Drive startup guard."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from types import MappingProxyType

from src.dalton.capability_parts.eval import (
    effective_capabilities,
    get_connector_providers_summary,
    has_capability,
    is_connector_service_ready,
)
from src.dalton.capability_parts.specs import (
    PERSONAL_INTEGRATION_CAPABILITIES,
    CapabilityId,
    personal_integration_capability,
)

def require_personal_integration_capability(
    provider: str | None,
    service: str | None,
    *,
    mode: str = "connect",
    has_existing_records: bool = False,
    allow_feishu_event_configured: bool = False,
) -> CapabilityId | None:
    """Enforce per-service personal integration capability & runtime readiness (§6 item 1).

    - ``mode == "connect"``: requires the exact single ``CapabilityId`` for
      ``(provider, service)`` to be enabled (404 if disabled) AND runtime
      credentials / public origin / encryption to be ready (503
      ``personal_integrations_not_ready`` with explicit admin-configuration
      guidance when not ready).
    - ``mode == "manage"``: allows access when any personal integration
      capability is enabled, when ``has_existing_records`` is True (so users
      can disconnect/retry revokes even after an admin disables a capability),
      or when ``allow_feishu_event_configured`` is True and ``feishu_event``
      credentials are ready.
    """
    from fastapi import HTTPException

    active = effective_capabilities()
    if mode == "manage":
        if any(cap in active for cap in PERSONAL_INTEGRATION_CAPABILITIES):
            return (
                personal_integration_capability(provider, service)
                if provider and service
                else None
            )
        if has_existing_records:
            return (
                personal_integration_capability(provider, service)
                if provider and service
                else None
            )
        if allow_feishu_event_configured:
            providers = get_connector_providers_summary()
            if providers["feishu"]["event_credentials_ready"]:
                return None
        raise HTTPException(
            status_code=404,
            detail="Personal integration capabilities are not enabled",
        )

    if mode != "connect":
        raise ValueError(f"Unsupported mode for require_personal_integration_capability: {mode!r}")

    if not provider or not service:
        raise HTTPException(status_code=400, detail="Provider and service are required")

    cap = personal_integration_capability(provider, service)
    if cap is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unsupported personal integration '{provider}/{service}'",
        )
    if cap not in active:
        raise HTTPException(
            status_code=404,
            detail=f"Capability '{cap.value}' is not enabled",
        )

    norm_provider = str(provider).strip().lower()
    norm_service = str(service).strip().lower()
    summary = get_connector_providers_summary().get(norm_provider)
    if not is_connector_service_ready(summary, norm_service):
        if (
            norm_service == "calendar"
            and summary
            and summary.get("langsmith_tracing_enabled")
        ):
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "personal_integrations_not_ready",
                    "reason": "langsmith_tracing_enabled",
                    "message": "当前部署开启了调用追踪，个人日历不可用。",
                    "provider": norm_provider,
                    "service": norm_service,
                    "missing": ["langsmith_tracing_disabled"],
                },
            )
        missing: list[str] = []
        if not summary or not summary.get("credentials_ready"):
            missing.append("oauth_credentials")
        if norm_provider == "google" and (not summary or not summary.get("redirect_uri_eligible")):
            missing.append(
                f"redirect_uri:{(summary or {}).get('redirect_uri_reason') or 'https_required'}"
            )
        if norm_provider == "feishu" and (not summary or not summary.get("public_url_configured")):
            missing.append("public_app_url")
        if not summary or not summary.get("encryption_configured"):
            missing.append("encryption_key")
        from src.dalton.integrations.constants import INTEGRATION_CREDENTIALS_NAV_LABEL

        raise HTTPException(
            status_code=503,
            detail={
                "code": "personal_integrations_not_ready",
                "message": (
                    f"管理员尚未完成该个人集成的 OAuth 凭据或加密环境配置，"
                    f"请先在「{INTEGRATION_CREDENTIALS_NAV_LABEL}」配置后再连接。"
                ),
                "provider": norm_provider,
                "service": norm_service,
                "missing": missing,
            },
        )
    return cap


def require_capability(*caps: CapabilityId) -> None:
    """Raise HTTP 404 when any required capability is disabled."""
    from fastapi import HTTPException

    active = effective_capabilities()
    for cap in caps:
        if cap not in active:
            raise HTTPException(
                status_code=404,
                detail=f"Capability '{cap.value}' is not enabled",
            )


def require_subscription_oauth_enabled() -> None:
    """Raise HTTP 404 when ``native_oauth_sync`` is disabled.

    Gates upstream subscription OAuth endpoints (``/api/v1/oauth/{codex,claude,grok}/*``)
    in Core deployments where subscription sign-ins are disabled and all ``*-oauth``
    models are pruned from the catalog.
    """
    from fastapi import HTTPException

    if not has_capability(CapabilityId.NATIVE_OAUTH_SYNC):
        raise HTTPException(
            status_code=404,
            detail="Subscription OAuth sign-in is disabled in this deployment",
        )


def require_capability_dep(*caps: CapabilityId) -> Callable[[], None]:
    """Return a FastAPI ``Depends(...)`` guard enforcing ``require_capability(*caps)``."""

    def _guard() -> None:
        require_capability(*caps)

    _guard.__name__ = "require_" + "_and_".join(c.value for c in caps)
    return _guard


def platform_to_channel_capability(platform: str | None) -> CapabilityId | None:
    """Map a channel platform identifier (``feishu`` / ``discord`` / ``weixin``) to its sub-capability."""
    cleaned = str(platform or "").strip().lower()
    if cleaned == "feishu":
        return CapabilityId.CHANNEL_FEISHU
    if cleaned == "discord":
        return CapabilityId.CHANNEL_DISCORD
    if cleaned in ("weixin", "wechat"):
        return CapabilityId.CHANNEL_WEIXIN
    return None


def require_channel_platform_capability(platform: str | None) -> None:
    """Enforce ``channel_gateway`` plus the platform's channel capability (raises HTTP 404 when off)."""
    cap = platform_to_channel_capability(platform)
    if cap is not None:
        require_capability(CapabilityId.CHANNEL_GATEWAY, cap)
    else:
        require_capability(CapabilityId.CHANNEL_GATEWAY)


def channel_target_capability(
    target: str,
    *,
    channel: str | None = None,
) -> CapabilityId | None:
    """Map a notification target prefix or channel name to its sub-capability."""
    lowered = str(target or "").strip().lower()
    if lowered.startswith("feishu:"):
        return CapabilityId.CHANNEL_FEISHU
    if lowered.startswith("discord:"):
        return CapabilityId.CHANNEL_DISCORD
    if lowered.startswith(("weixin:", "wechat:")):
        return CapabilityId.CHANNEL_WEIXIN
    return platform_to_channel_capability(channel)


_CHANNEL_CAPABILITY_BY_NAME: Mapping[str, CapabilityId] = MappingProxyType(
    {
        "feishu": CapabilityId.CHANNEL_FEISHU,
        "discord": CapabilityId.CHANNEL_DISCORD,
        "weixin": CapabilityId.CHANNEL_WEIXIN,
        "wechat": CapabilityId.CHANNEL_WEIXIN,
    }
)


def disabled_channel_names() -> list[str]:
    """Return sorted lowercase channel names whose capability is currently disabled."""
    caps = effective_capabilities()
    gateway_on = CapabilityId.CHANNEL_GATEWAY in caps
    return sorted(
        ch
        for ch, cap in _CHANNEL_CAPABILITY_BY_NAME.items()
        if not gateway_on or cap not in caps
    )


def is_channel_target_enabled(
    target: str,
    *,
    channel: str | None = None,
) -> bool:
    """Return True when channel gateway and (if applicable) the target's channel capability are enabled."""
    caps = effective_capabilities()
    if CapabilityId.CHANNEL_GATEWAY not in caps:
        return False
    sub = channel_target_capability(target, channel=channel)
    if sub is not None and sub not in caps:
        return False
    return True


def is_messaging_gateway_allowed() -> bool:
    """Return True when ``channel_gateway`` allows generic messaging tools and ``gateway_request()``."""
    return has_capability(CapabilityId.CHANNEL_GATEWAY)


def drive_disabled_reasons() -> tuple[str, ...]:
    """Return active Dalton switches that forbid enabling upstream Drive.

    Drive remains forced off in Dalton whenever either colleague workspace
    access (``is_dalton_sharing_auth_enabled`` / ``is_colleague_dispatch_enabled``)
    or per-computer CLI tokens (``computer_cli_tokens``) is enabled, until
    cross-user mount unmount-before-handoff, caller-propagated ``converge_soon``,
    and caller-bound CLI token Drive permissions land in a dedicated batch.
    """
    from src.dalton.settings import (
        is_colleague_dispatch_enabled,
        is_computer_cli_tokens_enabled,
        is_dalton_sharing_auth_enabled,
    )

    reasons: list[str] = []
    if is_dalton_sharing_auth_enabled() or is_colleague_dispatch_enabled():
        reasons.append("colleague_sharing")
    if is_computer_cli_tokens_enabled():
        reasons.append("computer_cli_tokens")
    return tuple(reasons)


def is_drive_blocked_by_dalton(*, explicit_enable: bool = True) -> bool:
    """Return True when Dalton requires Drive to stay off.

    When ``explicit_enable`` is False (no explicit ``features.drive.enabled: true``
    override in infrastructure config), Drive stays off by default in both Everflow
    and Core profiles. When ``explicit_enable`` is True, Drive is still forced off
    if any blocking Dalton switch is active.
    """
    if not explicit_enable:
        return True
    return bool(drive_disabled_reasons())


def check_drive_startup_guard(log: logging.Logger) -> bool:
    """Log an error at startup if ``features.drive.enabled`` is refused by Dalton.

    Returns ``True`` when Drive was explicitly configured enabled and forced off
    by active colleague access or ``computer_cli_tokens``; returns ``False``
    otherwise.
    """
    from src.config import features as feature_catalog

    spec = feature_catalog.feature_catalog().get("drive")
    if spec is None:
        return False
    override = feature_catalog.get_infrastructure_config().features.get("drive")
    configured_enabled = override is not None and override.enabled is True
    if not configured_enabled:
        return False
    reasons = drive_disabled_reasons()
    if not reasons:
        return False
    log.error(
        "Refusing to enable Drive (features.drive.enabled=true) while Dalton %s "
        "is enabled; forcing Drive off across all routes, mounts, and background "
        "tasks until cross-user unmount-before-handoff, caller-propagated "
        "converge_soon, and caller-bound CLI token Drive permissions are completed.",
        ", ".join(reasons),
    )
    return True

