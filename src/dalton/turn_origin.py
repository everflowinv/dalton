"""Reading where a turn came from out of its run config, with no other imports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def is_unattended_automation_turn(config: Mapping[str, Any] | None) -> bool:
    """True when the turn is an unattended automation run (no one can answer a card)."""
    if not isinstance(config, Mapping):
        return False
    cfg = config.get("configurable")
    if not isinstance(cfg, Mapping):
        return False
    if str(cfg.get("automation_execution_id") or "").strip():
        return True
    if str(cfg.get("platform") or "").strip().lower() == "automation":
        return True
    surface = cfg.get("surface")
    return (
        isinstance(surface, Mapping)
        and str(surface.get("platform") or "").strip().lower() == "automation"
    )


#: Configurable / run metadata key naming the kind of token that sent a turn
#: (a principal that is not ``unlimited``); absent for a web session or the server.
TURN_SENDER_TOKEN_KEY = "turn_sender_token"

#: Configurable-only key marking a turn initiated directly from a verified web login
#: session (never persisted into ``run_meta`` so background/service continuations
#: cannot inherit it).
WEB_SESSION_TURN_KEY = "dalton_web_session_turn"


def _non_empty_token(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def token_origin_of(principal: Any) -> str | None:
    """Token kind for a non-unlimited principal (e.g. ``pat``, ``oauth``, ``computer``), else None."""
    if principal is not None and not getattr(principal, "unlimited", True):
        return _non_empty_token(getattr(principal, "auth", None))
    return None


def stamp_turn_sender_token(principal: Any, body: Any) -> Any:
    """Stamp server-only ``ChatRequest.turn_sender_token`` when a non-web token sent it.

    Records the token kind (``pat``, ``oauth``, ``computer``) on the request so
    steers carry it across promotion; a service request (such as a promoted
    steer) has ``principal.unlimited`` and keeps whatever value it already carried.
    """
    token = token_origin_of(principal)
    if token is not None:
        return body.model_copy(update={TURN_SENDER_TOKEN_KEY: token})
    return body


def resolve_turn_sender_token(principal: Any, request: Any = None) -> str | None:
    """Token kind that sent this turn, or None for a web session or the server.

    Prefers a live non-unlimited ``principal.auth`` and falls back to the
    server-stamped ``request.turn_sender_token`` carried across steer promotion.
    """
    token = token_origin_of(principal)
    if token is not None:
        return token
    if request is None:
        return None
    return _non_empty_token(getattr(request, TURN_SENDER_TOKEN_KEY, None))


def apply_turn_sender_token(
    run_meta: dict[str, Any],
    extra_cfg: dict[str, Any] | None,
    principal: Any,
    request: Any = None,
) -> dict[str, Any] | None:
    """Record ``turn_sender_token`` on run metadata and configurable if present.

    Keeping it on the run row ensures later resumes and retries of a token turn
    (including one promoted from a steer) still do not read as user-started.
    """
    token = resolve_turn_sender_token(principal, request)
    if token is None:
        return extra_cfg
    run_meta[TURN_SENDER_TOKEN_KEY] = token
    return {**(extra_cfg or {}), TURN_SENDER_TOKEN_KEY: token}


def apply_web_session_turn(
    extra_cfg: dict[str, Any] | None,
    principal: Any,
    raw_request: Any,
) -> dict[str, Any] | None:
    """Stamp ``dalton_web_session_turn=True`` on ``extra_cfg`` iff the request is a verifiable web login session."""
    if principal is None or raw_request is None:
        return extra_cfg
    from src.dalton.services.report_delivery import check_verifiable_web_login_session

    ok, _reason = check_verifiable_web_login_session(principal, raw_request)
    if not ok:
        if extra_cfg and WEB_SESSION_TURN_KEY in extra_cfg:
            cleaned = dict(extra_cfg)
            cleaned.pop(WEB_SESSION_TURN_KEY, None)
            return cleaned or None
        return extra_cfg
    return {**(extra_cfg or {}), WEB_SESSION_TURN_KEY: True}


def apply_turn_origin_tags(
    run_meta: dict[str, Any],
    extra_cfg: dict[str, Any] | None,
    principal: Any,
    request: Any = None,
    raw_request: Any = None,
) -> dict[str, Any] | None:
    """Apply both non-web token provenance and verified web-session turn tags."""
    updated = apply_turn_sender_token(run_meta, extra_cfg, principal, request)
    if resolve_turn_sender_token(principal, request) is not None:
        return updated
    return apply_web_session_turn(updated, principal, raw_request)


def carry_turn_sender_token(target: dict[str, Any], source: Any) -> None:
    """Copy ``turn_sender_token`` into ``target`` from a string, mapping, or object."""
    if isinstance(source, Mapping):
        raw = source.get(TURN_SENDER_TOKEN_KEY)
    elif isinstance(source, str):
        raw = source
    else:
        raw = getattr(source, TURN_SENDER_TOKEN_KEY, None)
    token = _non_empty_token(raw)
    if token is not None:
        target[TURN_SENDER_TOKEN_KEY] = token


#: ``report_source.kind`` values that stay strictly in-app (never inherit an
#: external channel reply surface or channel surface rules).
IN_APP_ONLY_REPORT_KINDS: frozenset[str] = frozenset(
    {"agent_message", "automation_stopped"}
)


def report_source_kind(request: Any) -> str | None:
    """Return normalized ``request.report_source.kind``, or None."""
    source = getattr(request, "report_source", None)
    if source is None:
        return None
    raw = (
        source.get("kind")
        if isinstance(source, Mapping)
        else getattr(source, "kind", None)
    )
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned:
            return cleaned
    return None


def is_in_app_only_notification(request: Any) -> bool:
    """Return True for ``agent_message`` and ``automation_stopped`` notifications."""
    return report_source_kind(request) in IN_APP_ONLY_REPORT_KINDS


def is_user_started_turn(config: Mapping[str, Any] | None) -> bool:
    """True only when the person started this turn themselves in the app.

    Every tool that shows a confirmation card only on the user's own turn asks
    this. A subagent, an automation run (its answer to ``ask_user_question``
    included, which carries the automation's origin as ``retried_origin``), a
    wakeup, a report-back, a delegated turn and a turn a token sent (the
    ``la`` CLI, a PAT or OAuth client) are not, even after a steering message.
    """
    if not isinstance(config, Mapping):
        return False
    cfg = config.get("configurable")
    cfg = cfg if isinstance(cfg, Mapping) else {}
    if str(cfg.get("checkpoint_ns") or "").split("|", 1)[0].startswith("task:"):
        return False
    if cfg.get(TURN_SENDER_TOKEN_KEY):
        return False
    retried_origin = cfg.get("retried_origin")
    if retried_origin is not None and retried_origin not in ("user", "turn"):
        return False
    if is_unattended_automation_turn(config):
        return False
    meta = config.get("metadata")
    return isinstance(meta, Mapping) and meta.get("origin") == "user"


def is_web_session_turn(config: Mapping[str, Any] | None) -> bool:
    """True only when this turn is user-started AND verified as a real web login session."""
    if not is_user_started_turn(config):
        return False
    cfg = config.get("configurable") if isinstance(config, Mapping) else None
    return isinstance(cfg, Mapping) and cfg.get(WEB_SESSION_TURN_KEY) is True
