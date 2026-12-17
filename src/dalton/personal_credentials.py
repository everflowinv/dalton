"""Personal model credential ownership resolution, egress scope, and scoped CRUD.

Single entry point for resolving whether a model call uses a member's personal
credential or the team's shared credential (``docs/dalton/design/personal-model-credentials.md``
§3 & §5):

- ``resolve_credential_owner``: canonical ``(owner_kind, owner_user_id)`` resolver
  delegating directly to upstream ``walk_byok_candidates`` / ``stored_key`` and
  the existing subscription validity / ``plan_includes`` checks.
- ``DualKeyByokCache`` / ``prefetch_dual_key_byok_cache``: per-owner tri-state
  BYOK prefetch tables (``for_owner(owner_user_id)``) passed directly to
  ``walk_byok_candidates`` so personal and team caches never mix.
- ``egress_scope_context`` / ``resolve_egress_scope``: ``ContextVar`` carrying
  ``"personal" | "team"`` egress scope without altering upstream function signatures.
- Thin personal API key & OAuth wrappers delegating storage, locking
  (``key_writes`` / ``connection_change``), and cache invalidation to the
  existing ``src/server/database/{api_keys,oauth_tokens,user}.py`` functions.

Step 1 implements and tests this module without wiring production callers yet.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.company_identity import is_company_system_user
from src.dalton.credentials import (
    CREDENTIAL_SCOPE_PERSONAL,
    CREDENTIAL_SCOPE_TEAM,
    TEAM_CREDENTIAL_OWNER_ID,
    VALID_CREDENTIAL_SCOPES,
    CredentialScope,
    credential_check_user_ids,
    get_team_credential_owner_id,
    validate_credential_scope,
)
from src.server.database.api_keys import (
    delete_api_key,
    get_byok_configs_for_providers,
    invalidate_byok_cache,
    key_writes,
    set_byok_enabled,
    update_base_url,
    upsert_api_key,
)
from src.server.database.oauth_tokens import (
    CLAUDE_CODE_PROVIDER,
    connection_change,
    delete_oauth_tokens,
    get_oauth_connection,
    upsert_oauth_tokens,
)
from src.server.database.user import get_user_preferences
from src.server.services.llm.byok import stored_key, walk_byok_candidates
from src.server.services.llm.clients import plan_includes
from src.server.services.llm.user_models import custom_provider, model_preference_of
from src.server.services.oauth_health import connection_state
from src.server.services.oauth_providers import SUBSCRIPTIONS

logger = logging.getLogger(__name__)

_UNSET: Any = object()

_egress_scope_var: ContextVar[CredentialScope | None] = ContextVar(
    "dalton_credential_egress_scope",
    default=None,
)


@dataclass(frozen=True)
class CredentialOwner:
    """Resolved credential owner (and matched BYOK credential, when applicable)."""

    owner_kind: CredentialScope
    owner_user_id: str
    billing_type: str | None = None
    holding_provider: str | None = None
    is_custom_provider: bool = False
    byok_config: dict[str, Any] | None = field(default=None, repr=False)


@contextmanager
def egress_scope_context(scope: CredentialScope | None) -> Iterator[CredentialScope | None]:
    """Bind the active egress scope (``'personal'`` or ``'team'``) for the current async task."""
    normalized: CredentialScope | None = (
        validate_credential_scope(scope) if scope is not None else None
    )
    token = _egress_scope_var.set(normalized)
    try:
        yield normalized
    finally:
        _egress_scope_var.reset(token)


def resolve_egress_scope(*, default: CredentialScope = CREDENTIAL_SCOPE_TEAM) -> CredentialScope:
    """Return the active egress scope from context, falling back to ``default``."""
    active = _egress_scope_var.get()
    return active if active is not None else default


def _require_personal_user_id(user_id: str) -> str:
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("Personal credential operations require a non-empty user_id")
    if is_company_system_user(uid):
        raise ValueError(
            "Personal credential operations cannot target the company system identity"
        )
    return uid


def _require_provider(provider: str) -> str:
    prov = str(provider or "").strip()
    if not prov:
        raise ValueError("Credential operations require a non-empty provider")
    return prov


# ==================== Per-Owner BYOK Prefetch Cache ====================


class DualKeyByokCache:
    """Per-owner tri-state BYOK prefetch tables keyed by ``(owner_user_id, provider)``.

    Each owner gets an independent ``dict[str, dict[str, Any] | None]`` via
    :meth:`for_owner` that matches upstream ``walk_byok_candidates`` /
    ``stored_key`` tri-state semantics without ever mixing personal and team keys:
    - slug absent: not prefetched yet (triggers a direct fetch for that owner)
    - slug -> ``None``: confirmed absent in DB for that owner
    - slug -> ``dict``: confirmed active key ``{"api_key", "base_url"}``
    """

    def __init__(
        self,
        initial: Mapping[tuple[str, str], dict[str, Any] | None] | None = None,
    ) -> None:
        self._by_owner: dict[str, dict[str, dict[str, Any] | None]] = {}
        if initial:
            for (owner_user_id, provider), value in initial.items():
                self.set_for_owner(owner_user_id, provider, value)

    def for_owner(self, owner_user_id: str) -> dict[str, dict[str, Any] | None]:
        """Return (creating if needed) the mutable per-owner tri-state cache dict."""
        return self._by_owner.setdefault(owner_user_id, {})

    def has_entry(self, owner_user_id: str, provider: str) -> bool:
        bucket = self._by_owner.get(owner_user_id)
        return bucket is not None and provider in bucket

    def get_for_owner(
        self, owner_user_id: str, provider: str
    ) -> tuple[bool, dict[str, Any] | None]:
        bucket = self._by_owner.get(owner_user_id)
        if bucket is None or provider not in bucket:
            return False, None
        return True, bucket[provider]

    def set_for_owner(
        self,
        owner_user_id: str,
        provider: str,
        value: dict[str, Any] | None,
    ) -> None:
        self.for_owner(owner_user_id)[provider] = value

    def missing_for_owner(
        self, owner_user_id: str, providers: Iterable[str]
    ) -> list[str]:
        bucket = self._by_owner.get(owner_user_id)
        if bucket is None:
            return list(dict.fromkeys(providers))
        return [p for p in dict.fromkeys(providers) if p not in bucket]


async def prefetch_dual_key_byok_cache(
    actor_user_id: str,
    providers: Iterable[str],
    *,
    team_owner_id: str | None = _UNSET,
    conn: Any = None,
) -> DualKeyByokCache:
    """Prefetch active BYOK keys for ``[actor, team_owner]`` via ``get_byok_configs_for_providers``."""
    slugs = [s for s in dict.fromkeys(str(p or "").strip() for p in providers) if s]
    resolved_team = (
        get_team_credential_owner_id() if team_owner_id is _UNSET else team_owner_id
    )
    owners = credential_check_user_ids(actor_user_id, team_owner_id=resolved_team)
    cache = DualKeyByokCache()
    if not slugs or not owners:
        return cache

    if conn is None and len(owners) > 1:
        results = await asyncio.gather(
            *(
                get_byok_configs_for_providers(owner, slugs, owner_user_id=owner)
                for owner in owners
            )
        )
        fetched_by_owner = dict(zip(owners, results))
    else:
        fetched_by_owner = {}
        for owner in owners:
            fetched_by_owner[owner] = await get_byok_configs_for_providers(
                owner, slugs, owner_user_id=owner, conn=conn
            )

    for owner in owners:
        owner_rows = fetched_by_owner.get(owner, {})
        owner_cache = cache.for_owner(owner)
        for slug in slugs:
            owner_cache[slug] = owner_rows.get(slug)
    return cache


# ==================== Personal API Key Write Helpers ====================


async def upsert_personal_api_key(
    user_id: str,
    provider: str,
    api_key: str,
    base_url: str | None = None,
    *,
    enable_byok: bool = True,
    conn: Any = None,
) -> None:
    """Save a personal API key strictly under ``user_id`` reusing existing storage & locks."""
    uid = _require_personal_user_id(user_id)
    prov = _require_provider(provider)
    if conn is not None:
        await upsert_api_key(
            uid, prov, api_key, base_url=base_url, conn=conn, owner_user_id=uid
        )
        if enable_byok:
            await set_byok_enabled(uid, True, conn=conn, owner_user_id=uid)
        return
    async with key_writes(uid, owner_user_id=uid) as db_conn:
        await upsert_api_key(
            uid, prov, api_key, base_url=base_url, conn=db_conn, owner_user_id=uid
        )
        if enable_byok:
            await set_byok_enabled(uid, True, conn=db_conn, owner_user_id=uid)
    await invalidate_byok_cache(uid, owner_user_id=uid)


async def update_personal_base_url(
    user_id: str,
    provider: str,
    base_url: str | None,
    *,
    conn: Any = None,
) -> bool:
    """Update ``base_url`` on an existing personal API key row reusing existing storage & locks."""
    uid = _require_personal_user_id(user_id)
    prov = _require_provider(provider)
    if conn is not None:
        return await update_base_url(uid, prov, base_url, conn=conn, owner_user_id=uid)
    async with key_writes(uid, owner_user_id=uid) as db_conn:
        return await update_base_url(uid, prov, base_url, conn=db_conn, owner_user_id=uid)


async def delete_personal_api_key(
    user_id: str,
    provider: str,
    *,
    conn: Any = None,
) -> None:
    """Delete a personal API key strictly for ``(user_id, provider)`` reusing existing storage."""
    uid = _require_personal_user_id(user_id)
    prov = _require_provider(provider)
    if conn is not None:
        await delete_api_key(uid, prov, conn=conn, owner_user_id=uid)
        return
    async with key_writes(uid, owner_user_id=uid) as db_conn:
        await delete_api_key(uid, prov, conn=db_conn, owner_user_id=uid)
    await invalidate_byok_cache(uid, owner_user_id=uid)


# ==================== Personal OAuth Write Helpers ====================


@asynccontextmanager
async def personal_oauth_connection_change(
    user_id: str,
    provider: str,
) -> AsyncIterator[Any]:
    """Acquire upstream ``connection_change`` advisory transaction lock strictly for ``user_id``."""
    uid = _require_personal_user_id(user_id)
    prov = _require_provider(provider)
    async with connection_change(uid, prov, owner_user_id=uid) as db_conn:
        yield db_conn


async def upsert_personal_oauth_tokens(
    user_id: str,
    provider: str,
    access_token: str,
    refresh_token: str,
    account_id: str,
    *,
    email: str | None = None,
    plan_type: str | None = None,
    expires_at: datetime | None = None,
    conn: Any = None,
) -> None:
    """Save personal OAuth tokens strictly under ``user_id`` under ``connection_change``."""
    uid = _require_personal_user_id(user_id)
    prov = _require_provider(provider)
    if conn is not None:
        await upsert_oauth_tokens(
            uid,
            prov,
            access_token,
            refresh_token,
            account_id,
            email=email,
            plan_type=plan_type,
            expires_at=expires_at,
            conn=conn,
            owner_user_id=uid,
        )
        return
    async with connection_change(uid, prov, owner_user_id=uid) as db_conn:
        await upsert_oauth_tokens(
            uid,
            prov,
            access_token,
            refresh_token,
            account_id,
            email=email,
            plan_type=plan_type,
            expires_at=expires_at,
            conn=db_conn,
            owner_user_id=uid,
        )


async def delete_personal_oauth_tokens(
    user_id: str,
    provider: str,
    *,
    conn: Any = None,
) -> None:
    """Delete personal OAuth tokens strictly for ``(user_id, provider)`` under ``connection_change``."""
    uid = _require_personal_user_id(user_id)
    prov = _require_provider(provider)
    if conn is not None:
        await delete_oauth_tokens(uid, prov, conn=conn, owner_user_id=uid)
        return
    async with connection_change(uid, prov, owner_user_id=uid) as db_conn:
        await delete_oauth_tokens(uid, prov, conn=db_conn, owner_user_id=uid)


async def is_user_custom_provider(
    user_id: str,
    provider: str,
    *,
    conn: Any = None,
) -> bool:
    """Return True when ``provider`` is defined in ``user_id``'s preferences via upstream ``custom_provider``."""
    uid = str(user_id or "").strip()
    prov = str(provider or "").strip()
    if not uid or not prov or is_company_system_user(uid):
        return False
    prefs = await get_user_preferences(uid, cached=False, conn=conn)
    if not prefs:
        return False
    return custom_provider(model_preference_of(prefs), prov) is not None


# ==================== Single Entry Point: resolve_credential_owner ====================


async def _is_owner_oauth_usable(
    owner_user_id: str,
    provider: str,
    model_entry: Mapping[str, Any] | None,
    *,
    conn: Any = None,
) -> bool:
    """Check whether ``owner_user_id`` holds a usable OAuth subscription for ``provider``.

    Calls the Dalton explicit-owner validator for non-refreshable lines (e.g. Muse's
    shared ``is_valid_muse_token_row`` via ``get_valid_token_for_owner``), or upstream
    ``get_oauth_connection`` + ``oauth_health.connection_state`` for refreshable OAuth
    lines, followed by ``plan_includes``.
    """
    from src.dalton.llm.subscriptions import dalton_owner_subscription_validator

    entry_dict = dict(model_entry) if isinstance(model_entry, Mapping) else {}
    owner_validator = dalton_owner_subscription_validator(provider)
    if owner_validator is not None:
        token_row = await owner_validator(owner_user_id, conn=conn)
        if not token_row:
            return False
        return plan_includes(entry_dict, token_row.get("plan_type"))

    row = await get_oauth_connection(
        owner_user_id, provider, owner_user_id=owner_user_id, conn=conn
    )
    if connection_state(row) != "connected":
        return False
    return plan_includes(entry_dict, row.get("plan_type") if row else None)


async def resolve_credential_owner(
    actor_user_id: str | None,
    provider: str | None,
    *,
    model_entry: Mapping[str, Any] | None = None,
    model_config: Any = None,
    team_owner_id: str | None = _UNSET,
    actor_custom_providers: Collection[str] | None = None,
    byok_cache: DualKeyByokCache | None = None,
    any_credential: bool = False,
    ignore_custom_models: bool = False,
    conn: Any = None,
) -> CredentialOwner:
    """Single entry point resolving ``(owner_kind, owner_user_id)`` for any model call.

    Candidate resolution rules (§3.2):
    - Company / system callers (``COMPANY_SYSTEM_USER_ID`` or empty actor): always
      ``owner_kind="team"`` with ``TEAM_CREDENTIAL_OWNER_ID``; never reads any
      member's personal credentials.
    - Single-user mode (``team_owner_id is None``): always ``owner_kind="team"``
      under ``actor_user_id`` (preserves single-user budget & egress behavior).
    - Multi-user human member:
      1. ``catalog_defined == True`` → team catalog variant credential (``team``).
      2. Actor's personal ``custom_providers`` → strictly ``(actor_user_id, provider)``
         via upstream ``stored_key`` (``personal``; never falls back to team).
      3. OAuth subscription (``provider in SUBSCRIPTIONS`` and not the local CLI
         setup-token line): when ``CapabilityId.NATIVE_OAUTH_SYNC`` is enabled,
         check actor's usable subscription via the provider's existing validity
         check first; otherwise check ``team_owner_id``. (The local CLI setup
         token stays personal-only.)
      4. Built-in API key / coding plan: call upstream ``walk_byok_candidates``
         with actor's own cache first (``personal``), then with ``team_owner_id``'s
         own cache (``team``), returning the matched ``(byok_config, holding_provider)``
         directly; finally fall back to deployment environment credentials
         (``team``, ``billing_type="platform"``).
    """
    actor = str(actor_user_id or "").strip()
    prov = str(provider or "").strip()
    resolved_team = (
        get_team_credential_owner_id() if team_owner_id is _UNSET else team_owner_id
    )
    effective_team = str(resolved_team or "").strip() or None

    is_company_caller = (
        not actor
        or is_company_system_user(actor)
        or (effective_team is not None and actor == effective_team)
    )
    multi_user_human = effective_team is not None and not is_company_caller
    fallback_owner = effective_team or actor or TEAM_CREDENTIAL_OWNER_ID

    if not prov:
        return CredentialOwner(
            owner_kind=CREDENTIAL_SCOPE_TEAM,
            owner_user_id=fallback_owner,
            billing_type="platform",
        )

    if model_config is None:
        from src.llms.llm import LLM as LLMFactory

        mc = LLMFactory.get_model_config()
    else:
        mc = model_config

    prov_info = mc.get_provider_info(prov) or {}

    # 1. Team catalog-defined provider variants always resolve to team credentials.
    if prov_info.get("catalog_defined") is True or (
        isinstance(model_entry, Mapping) and model_entry.get("catalog_defined") is True
    ):
        return CredentialOwner(
            owner_kind=CREDENTIAL_SCOPE_TEAM,
            owner_user_id=fallback_owner,
            billing_type="byok",
            holding_provider=prov,
        )

    # 2. Actor's personal custom provider: strictly personal, never falls back to team.
    if multi_user_human and not ignore_custom_models:
        is_personal_custom = (
            prov in actor_custom_providers
            if actor_custom_providers is not None
            else await is_user_custom_provider(actor, prov, conn=conn)
        )
        if is_personal_custom:
            personal_cache = byok_cache.for_owner(actor) if byok_cache is not None else None
            personal_cfg = await stored_key(
                actor,
                prov,
                _byok_cache=personal_cache,
                owner_user_id=actor,
                conn=conn,
            )
            return CredentialOwner(
                owner_kind=CREDENTIAL_SCOPE_PERSONAL,
                owner_user_id=actor,
                billing_type="byok",
                holding_provider=prov if personal_cfg else None,
                is_custom_provider=True,
                byok_config=personal_cfg,
            )

    # 3. Claude Code setup token stays personal and is excluded from team fallback.
    if prov == CLAUDE_CODE_PROVIDER:
        return CredentialOwner(
            owner_kind=(
                CREDENTIAL_SCOPE_PERSONAL if multi_user_human else CREDENTIAL_SCOPE_TEAM
            ),
            owner_user_id=actor or fallback_owner,
            billing_type="oauth",
            holding_provider=CLAUDE_CODE_PROVIDER,
        )

    # 4. OAuth subscriptions: personal first (when NATIVE_OAUTH_SYNC is enabled), then team.
    if prov in SUBSCRIPTIONS:
        if multi_user_human and has_capability(CapabilityId.NATIVE_OAUTH_SYNC):
            if await _is_owner_oauth_usable(actor, prov, model_entry, conn=conn):
                return CredentialOwner(
                    owner_kind=CREDENTIAL_SCOPE_PERSONAL,
                    owner_user_id=actor,
                    billing_type="oauth",
                    holding_provider=prov,
                )
        if await _is_owner_oauth_usable(fallback_owner, prov, model_entry, conn=conn):
            return CredentialOwner(
                owner_kind=CREDENTIAL_SCOPE_TEAM,
                owner_user_id=fallback_owner,
                billing_type="oauth",
                holding_provider=prov,
            )
        return CredentialOwner(
            owner_kind=CREDENTIAL_SCOPE_TEAM,
            owner_user_id=fallback_owner,
            billing_type="oauth",
            holding_provider=None,
        )

    # 5. Built-in API key / coding plan: single walk via upstream walk_byok_candidates
    #    with per-owner caches (personal first, then team).
    if multi_user_human:
        personal_cache = byok_cache.for_owner(actor) if byok_cache is not None else None
        personal_cfg, personal_holding = await walk_byok_candidates(
            actor,
            prov,
            mc,
            _byok_cache=personal_cache,
            any_credential=any_credential,
            owner_user_id=actor,
            conn=conn,
        )
        if personal_cfg is not None and personal_holding is not None:
            return CredentialOwner(
                owner_kind=CREDENTIAL_SCOPE_PERSONAL,
                owner_user_id=actor,
                billing_type="byok",
                holding_provider=personal_holding,
                byok_config=personal_cfg,
            )

    team_cache = byok_cache.for_owner(fallback_owner) if byok_cache is not None else None
    team_cfg, team_holding = await walk_byok_candidates(
        fallback_owner,
        prov,
        mc,
        _byok_cache=team_cache,
        any_credential=any_credential,
        owner_user_id=fallback_owner,
        conn=conn,
    )
    if team_cfg is not None and team_holding is not None:
        return CredentialOwner(
            owner_kind=CREDENTIAL_SCOPE_TEAM,
            owner_user_id=fallback_owner,
            billing_type="byok",
            holding_provider=team_holding,
            byok_config=team_cfg,
        )

    # 6. Fallback to deployment environment credentials.
    return CredentialOwner(
        owner_kind=CREDENTIAL_SCOPE_TEAM,
        owner_user_id=fallback_owner,
        billing_type="platform",
        holding_provider=None,
    )


__all__ = [
    "CREDENTIAL_SCOPE_PERSONAL",
    "CREDENTIAL_SCOPE_TEAM",
    "CredentialOwner",
    "CredentialScope",
    "DualKeyByokCache",
    "VALID_CREDENTIAL_SCOPES",
    "delete_personal_api_key",
    "delete_personal_oauth_tokens",
    "egress_scope_context",
    "is_user_custom_provider",
    "personal_oauth_connection_change",
    "prefetch_dual_key_byok_cache",
    "resolve_credential_owner",
    "resolve_egress_scope",
    "update_personal_base_url",
    "upsert_personal_api_key",
    "upsert_personal_oauth_tokens",
    "validate_credential_scope",
]
