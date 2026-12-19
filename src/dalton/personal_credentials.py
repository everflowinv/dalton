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
import json
import logging
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.company_identity import is_company_system_user
from src.dalton.settings import is_dalton_auth_enabled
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
_route_owner_var: ContextVar[str | None] = ContextVar(
    "dalton_route_credential_owner",
    default=None,
)
_route_scope_var: ContextVar[CredentialScope | None] = ContextVar(
    "dalton_route_credential_scope",
    default=None,
)
_oauth_owner_var: ContextVar[str | None] = ContextVar(
    "dalton_oauth_credential_owner",
    default=None,
)
_oauth_refusal_owners_var: ContextVar[
    tuple[dict[str, str], dict[str, str], dict[str, str]] | None
] = ContextVar(
    "dalton_oauth_refusal_owners",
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


@contextmanager
def credential_route_context(
    *,
    owner_user_id: str,
    scope: CredentialScope,
) -> Iterator[None]:
    """Bind ``(owner_user_id, scope)`` and egress scope for an upstream credential route handler."""
    norm_scope = validate_credential_scope(scope)
    tok_owner = _route_owner_var.set(owner_user_id)
    tok_scope = _route_scope_var.set(norm_scope)
    with egress_scope_context(norm_scope):
        try:
            yield
        finally:
            _route_scope_var.reset(tok_scope)
            _route_owner_var.reset(tok_owner)


def current_route_credential_owner(actor_user_id: str) -> str:
    """Return the active route's target credential owner, defaulting to ``actor_user_id``."""
    return _route_owner_var.get() or actor_user_id


def current_route_credential_scope() -> CredentialScope:
    """Return the active route's credential scope, defaulting to ``'personal'``."""
    return _route_scope_var.get() or CREDENTIAL_SCOPE_PERSONAL


def resolve_route_credential_target(actor_user_id: str) -> tuple[str, CredentialScope]:
    """Return ``(owner_user_id, scope)`` for the current credential route handler."""
    return current_route_credential_owner(actor_user_id), current_route_credential_scope()


@contextmanager
def oauth_owner_context(owner_user_id: str | None) -> Iterator[str | None]:
    """Bind an explicit OAuth credential owner for the current async task.

    Allows upstream ``valid_token(user_id, provider)`` and ``await_refreshed_tokens``
    to keep their exact upstream signatures while reading/refreshing/locking the
    resolved owner's OAuth row without folding personal calls into the team row.
    """
    cleaned = str(owner_user_id or "").strip() or None
    token = _oauth_owner_var.set(cleaned)
    try:
        yield cleaned
    finally:
        _oauth_owner_var.reset(token)


def active_oauth_owner_override() -> str | None:
    """Return the bound explicit OAuth owner override if set, else None."""
    return _oauth_owner_var.get()


def resolve_active_oauth_owner(
    user_id: str,
    owner_user_id: str | None = None,
) -> str:
    """Resolve the OAuth DB/cache/lock owner key.

    Precedence: explicit ``owner_user_id`` → active ``oauth_owner_context`` →
    legacy ``credential_user_id(user_id)`` folding.
    """
    if owner_user_id is not None:
        return owner_user_id
    bound = _oauth_owner_var.get()
    if bound is not None:
        return bound
    from src.dalton.credentials import credential_user_id

    return credential_user_id(user_id)


def oauth_refresh_lock_key(user_id: str, provider: str) -> str:
    """Return the Redis refresh lock key isolated by actual OAuth credential owner."""
    return f"oauth:refresh:{resolve_active_oauth_owner(user_id)}:{provider}"


@contextmanager
def oauth_refusal_owners_context(agent_config: Any) -> Iterator[None]:
    """Bind per-model / per-provider ``credential_owner_id`` and model->provider from built clients.

    Used by ``LocalRunExecutor._note_credential_refusal`` so a 401 refusal expires
    the failing call's actual OAuth owner (personal vs team) and resolves unlisted
    custom-named fallback OAuth models' providers from their built client metadata.
    """
    from src.dalton.llm.oauth_refresh import oauth_rebuild_spec

    by_model: dict[str, str] = {}
    by_provider: dict[str, str] = {}
    by_model_provider: dict[str, str] = {}
    if agent_config is not None:
        clients: list[Any] = []
        primary = getattr(agent_config, "llm_client", None)
        if primary is not None:
            clients.append(primary)
        fallbacks = getattr(agent_config, "fallback_llm_clients", None)
        if isinstance(fallbacks, (list, tuple)):
            clients.extend(c for c in fallbacks if c is not None)
        subs = getattr(agent_config, "subsidiary_llm_clients", None)
        if isinstance(subs, Mapping):
            clients.extend(c for c in subs.values() if c is not None)
        for client in clients:
            spec = oauth_rebuild_spec(client)
            meta = getattr(client, "metadata", None)
            meta_dict = meta if isinstance(meta, Mapping) else {}
            model_keys = (
                spec.model_name if spec is not None else None,
                meta_dict.get("manifest_model"),
                meta_dict.get("pricing_model_id"),
            )
            client_provider = (
                (spec.provider if spec is not None and spec.provider else None)
                or (
                    str(meta_dict.get("pricing_provider")).strip()
                    if isinstance(meta_dict.get("pricing_provider"), str)
                    and str(meta_dict.get("pricing_provider")).strip()
                    else None
                )
            )
            if client_provider:
                for model_key in model_keys:
                    if isinstance(model_key, str) and model_key and model_key not in by_model_provider:
                        by_model_provider[model_key] = client_provider
            spec_owner = getattr(spec, "credential_owner_id", None) if spec is not None else None
            owner_uid = (
                (str(spec_owner).strip() if spec_owner else None)
                or (
                    str(meta_dict.get("credential_owner_id")).strip()
                    if isinstance(meta_dict.get("credential_owner_id"), str)
                    and str(meta_dict.get("credential_owner_id")).strip()
                    else None
                )
            )
            if not owner_uid:
                continue
            for model_key in model_keys:
                if isinstance(model_key, str) and model_key and model_key not in by_model:
                    by_model[model_key] = owner_uid
            for prov_key in (
                spec.provider if spec is not None else None,
                meta_dict.get("pricing_provider"),
            ):
                if isinstance(prov_key, str) and prov_key and prov_key not in by_provider:
                    by_provider[prov_key] = owner_uid

    token = _oauth_refusal_owners_var.set((by_model, by_provider, by_model_provider))
    try:
        yield
    finally:
        _oauth_refusal_owners_var.reset(token)


def resolve_refusal_provider(model: Any) -> str | None:
    """Return the bound provider for an unlisted custom-named refused OAuth model, if known."""
    bound = _oauth_refusal_owners_var.get()
    if bound is None or not isinstance(model, str) or not model:
        return None
    return bound[2].get(model)


def resolve_refusal_owner(model: Any, provider: str | None) -> str | None:
    """Return the bound ``credential_owner_id`` for a refused OAuth call, if known."""
    bound = _oauth_refusal_owners_var.get()
    if bound is None:
        return None
    by_model, by_provider, _by_model_provider = bound
    if isinstance(model, str) and model and model in by_model:
        return by_model[model]
    if isinstance(provider, str) and provider and provider in by_provider:
        return by_provider[provider]
    return None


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

    async def _load_owner(owner: str) -> dict[str, Any]:
        return await get_byok_configs_for_providers(
            owner, slugs, owner_user_id=owner, conn=conn
        )

    if conn is None and len(owners) > 1:
        results = await asyncio.gather(*(_load_owner(owner) for owner in owners))
        fetched_by_owner = dict(zip(owners, results))
    else:
        fetched_by_owner = {}
        for owner in owners:
            fetched_by_owner[owner] = await _load_owner(owner)

    for owner in owners:
        owner_rows = fetched_by_owner.get(owner, {})
        owner_cache = cache.for_owner(owner)
        for slug in slugs:
            owner_cache[slug] = owner_rows.get(slug)
    return cache


class ScopedByokPrefetchDict(dict[str, dict[str, Any] | None]):
    """Upstream-compatible ``dict[str, dict | None]`` backed by ``DualKeyByokCache``.

    Maintains personal-first / team-fallback single-key entries on direct dict
    access while keeping per-owner buckets strictly isolated in ``.dual``.
    """

    def __init__(
        self,
        dual: DualKeyByokCache,
        *,
        actor_user_id: str,
        team_owner_id: str | None,
        slugs: Iterable[str],
    ) -> None:
        owners = credential_check_user_ids(actor_user_id, team_owner_id=team_owner_id)
        merged: dict[str, dict[str, Any] | None] = {}
        for slug in dict.fromkeys(str(s or "").strip() for s in slugs):
            if not slug:
                continue
            chosen: dict[str, Any] | None = None
            for owner in owners:
                hit, value = dual.get_for_owner(owner, slug)
                if hit and value is not None:
                    chosen = value
                    break
            merged[slug] = chosen
        super().__init__(merged)
        self.dual = dual
        self.actor_user_id = actor_user_id
        self.team_owner_id = team_owner_id


async def prefetch_scoped_byok_cache(
    actor_user_id: str,
    providers: Iterable[str],
    *,
    team_owner_id: str | None = _UNSET,
    conn: Any = None,
) -> ScopedByokPrefetchDict:
    """Prefetch per-owner BYOK tables and return an upstream-compatible ``dict`` view."""
    resolved_team = (
        get_team_credential_owner_id() if team_owner_id is _UNSET else team_owner_id
    )
    slugs = [s for s in dict.fromkeys(str(p or "").strip() for p in providers) if s]
    dual = await prefetch_dual_key_byok_cache(
        actor_user_id,
        slugs,
        team_owner_id=resolved_team,
        conn=conn,
    )
    return ScopedByokPrefetchDict(
        dual,
        actor_user_id=actor_user_id,
        team_owner_id=resolved_team,
        slugs=slugs,
    )


def extract_dual_byok_cache(
    byok_cache: Mapping[str, Any] | DualKeyByokCache | None,
) -> DualKeyByokCache | None:
    """Extract a ``DualKeyByokCache`` from an explicit dual cache or ``ScopedByokPrefetchDict``.

    Plain dicts carry no owner provenance and are never guessed — returns ``None``
    so callers perform explicit per-owner lookups instead of misattributing keys.
    """
    if isinstance(byok_cache, DualKeyByokCache):
        return byok_cache
    if isinstance(byok_cache, ScopedByokPrefetchDict):
        return byok_cache.dual
    return None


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


_DALTON_PAYER_CANDIDATES_KEY = "_dalton_candidates"

OAuthOwnerCandidate = tuple[CredentialScope, str, dict[str, Any] | None, bool]


def _oauth_owners_for_actor(
    actor_user_id: str,
    effective_team: str | None,
) -> list[tuple[CredentialScope, str]]:
    """Ordered ``(scope, owner_user_id)`` candidates for OAuth ownership resolution."""
    actor = str(actor_user_id or "").strip()
    is_company_caller = (
        not actor
        or is_company_system_user(actor)
        or (effective_team is not None and actor == effective_team)
    )
    multi_user_human = effective_team is not None and not is_company_caller
    fallback_owner = effective_team or actor or TEAM_CREDENTIAL_OWNER_ID
    owners: list[tuple[CredentialScope, str]] = []
    if multi_user_human and has_capability(CapabilityId.NATIVE_OAUTH_SYNC):
        owners.append((CREDENTIAL_SCOPE_PERSONAL, actor))
    owners.append((CREDENTIAL_SCOPE_TEAM, fallback_owner))
    return owners


async def _probe_owner_oauth_row(
    owner_user_id: str,
    provider: str,
    *,
    conn: Any = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Read one owner's non-token OAuth connection projection and usability (shared by live calls & payers)."""
    from src.dalton.llm.subscriptions import dalton_owner_subscription_validator
    from src.server.database.oauth_tokens import OAUTH_CONNECTION_FIELDS

    owner_validator = dalton_owner_subscription_validator(provider)
    if owner_validator is not None:
        valid_row = await owner_validator(owner_user_id, conn=conn)
        if not valid_row:
            return None, False
        return {k: v for k, v in valid_row.items() if k in OAUTH_CONNECTION_FIELDS}, True
    row = await get_oauth_connection(
        owner_user_id, provider, owner_user_id=owner_user_id, conn=conn
    )
    if row is None:
        return None, False
    return dict(row), connection_state(row) == "connected"


def select_oauth_owner_for_model(
    candidates: Sequence[OAuthOwnerCandidate],
    model_entry: Mapping[str, Any] | None,
) -> tuple[CredentialScope | None, str | None, dict[str, Any] | None, bool]:
    """Select ``(scope, owner_user_id, row, usable_for_model)`` from ordered owner candidates.

    Single per-model OAuth ownership selection rule shared by live client resolution
    (``resolve_credential_owner`` / ``_is_owner_oauth_usable``) and ``payers.model_payers``:
    1. First usable candidate whose plan includes ``model_entry`` -> ``usable_for_model=True``.
    2. Else first usable candidate (connected but plan does not cover ``model_entry``) -> ``usable_for_model=False``.
    3. Else first non-None row (e.g. ``needs_reauth_at``) -> ``usable_for_model=False``.
    4. Else ``(None, None, None, False)``.
    """
    entry_dict = dict(model_entry) if isinstance(model_entry, Mapping) else {}
    for scope, owner_uid, row, usable in candidates:
        if usable and row is not None and plan_includes(entry_dict, row.get("plan_type")):
            return scope, owner_uid, row, True
    for scope, owner_uid, row, usable in candidates:
        if usable and row is not None:
            return scope, owner_uid, row, False
    for scope, owner_uid, row, _usable in candidates:
        if row is not None:
            return scope, owner_uid, row, False
    return None, None, None, False


async def _is_owner_oauth_usable(
    owner_user_id: str,
    provider: str,
    model_entry: Mapping[str, Any] | None,
    *,
    conn: Any = None,
) -> bool:
    """Check whether ``owner_user_id`` holds a usable OAuth subscription for ``provider``."""
    row, usable = await _probe_owner_oauth_row(owner_user_id, provider, conn=conn)
    _, _, _, usable_for_model = select_oauth_owner_for_model(
        ((CREDENTIAL_SCOPE_TEAM, owner_user_id, row, usable),),
        model_entry,
    )
    return usable_for_model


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

    # 2. Claude Code setup token stays personal and is excluded from team fallback.
    if prov == CLAUDE_CODE_PROVIDER:
        return CredentialOwner(
            owner_kind=(
                CREDENTIAL_SCOPE_PERSONAL if multi_user_human else CREDENTIAL_SCOPE_TEAM
            ),
            owner_user_id=actor or fallback_owner,
            billing_type="oauth",
            holding_provider=CLAUDE_CODE_PROVIDER,
        )

    # 3. OAuth subscriptions: personal first (when NATIVE_OAUTH_SYNC is enabled), then team.
    #    Uses the shared ``_probe_owner_oauth_row`` + ``select_oauth_owner_for_model`` rule
    #    with short-circuiting on the first usable owner so live calls avoid extra reads.
    if prov in SUBSCRIPTIONS:
        for scope, owner_uid in _oauth_owners_for_actor(actor, effective_team):
            row, usable = await _probe_owner_oauth_row(owner_uid, prov, conn=conn)
            sel_scope, sel_uid, _, usable_for_model = select_oauth_owner_for_model(
                ((scope, owner_uid, row, usable),), model_entry
            )
            if usable_for_model and sel_scope is not None and sel_uid is not None:
                return CredentialOwner(
                    owner_kind=sel_scope,
                    owner_user_id=sel_uid,
                    billing_type="oauth",
                    holding_provider=prov,
                )
        return CredentialOwner(
            owner_kind=CREDENTIAL_SCOPE_TEAM,
            owner_user_id=fallback_owner,
            billing_type="oauth",
            holding_provider=None,
        )

    # 4. Actor's personal custom provider: strictly personal, never falls back to team.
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


OAUTH_SCOPE_MISMATCH_CODE = "oauth_scope_mismatch"


async def any_owner_active(
    check_fn: Any,
    user_id: str,
    owners: Sequence[str],
) -> bool:
    """Return True if ``check_fn(user_id, owner_user_id=owner)`` is True for any owner."""
    for owner in owners:
        if await check_fn(user_id, owner_user_id=owner):
            return True
    return False


def oauth_pending_scope_suffix(scope: str, owner_user_id: str) -> str:
    """Build a scope- and owner-isolated suffix for pending OAuth Redis keys.

    Personal flows keep the upstream ``{owner_user_id}`` suffix; team flows use
    ``team:{owner_user_id}`` so personal and team pending flows never collide.
    """
    normalized_scope = validate_credential_scope(scope)
    if normalized_scope == CREDENTIAL_SCOPE_PERSONAL:
        return owner_user_id
    return f"{normalized_scope}:{owner_user_id}"


def oauth_state_binding_key(provider_key: str, state: str) -> str:
    """Redis key mapping an OAuth ``state`` token to its ``{actor, owner, scope}`` tuple."""
    return f"oauth:state_binding:{provider_key}:{state}"


def bind_oauth_flow_state(
    payload: Mapping[str, Any],
    *,
    actor_user_id: str,
    owner_user_id: str,
    scope: str,
) -> dict[str, Any]:
    """Attach the 3-tuple ``{actor_user_id, owner_user_id, credential_scope}`` to an OAuth pending payload."""
    normalized_scope = validate_credential_scope(scope)
    return {
        **dict(payload),
        "actor_user_id": actor_user_id,
        "owner_user_id": owner_user_id,
        "credential_scope": normalized_scope,
    }


def verify_oauth_flow_state(
    payload: Mapping[str, Any],
    *,
    actor_user_id: str,
    owner_user_id: str,
    scope: str,
) -> None:
    """Verify the 3-tuple ``{actor_user_id, owner_user_id, credential_scope}`` on an OAuth pending payload.

    Raises HTTP 403 on any mismatch (cross-scope, cross-actor, or cross-owner replay).
    In multi-user mode (or whenever any binding field is present), all three fields
    must be present and match exactly.
    """
    expected_scope = validate_credential_scope(scope)
    actual_actor = payload.get("actor_user_id")
    actual_owner = payload.get("owner_user_id")
    actual_scope = payload.get("credential_scope")
    has_any_binding = any(
        k in payload for k in ("actor_user_id", "owner_user_id", "credential_scope")
    )
    if (
        not has_any_binding
        and not is_dalton_auth_enabled()
        and expected_scope == CREDENTIAL_SCOPE_PERSONAL
        and actor_user_id == owner_user_id
    ):
        return
    if (
        actual_actor != actor_user_id
        or actual_owner != owner_user_id
        or actual_scope != expected_scope
    ):
        raise HTTPException(
            status_code=403,
            detail={
                "code": OAUTH_SCOPE_MISMATCH_CODE,
                "message": "OAuth flow actor, owner, or credential scope does not match.",
            },
        )


def extract_callback_state(callback_input: str) -> str | None:
    """Extract OAuth ``state`` via upstream ``claude_oauth.parse_callback_input`` (supports URL query, fragment, ``code#state``, and ``code=X&state=Y``)."""
    from src.server.services.claude_oauth import parse_callback_input

    try:
        _code, state = parse_callback_input(str(callback_input or ""))
    except ValueError:
        return None
    cleaned = str(state or "").strip()
    return cleaned or None


def extract_authorize_url_state(authorize_url: str) -> str | None:
    """Extract ``state`` query parameter from an OAuth ``authorize_url`` at initiate time."""
    raw = str(authorize_url or "").strip()
    if not raw:
        return None
    qs = parse_qs(urlsplit(raw).query)
    values = qs.get("state")
    if values and values[0].strip():
        return values[0].strip()
    return None


async def record_oauth_state_binding(
    cache: Any,
    *,
    provider_key: str,
    state: str,
    actor_user_id: str,
    owner_user_id: str,
    scope: str,
    ttl: int = 900,
) -> None:
    """Record ``{actor, owner, scope}`` indexed by OAuth ``state`` so cross-scope callbacks return 403."""
    if not state or not getattr(cache, "enabled", False) or not getattr(cache, "client", None):
        return
    bound = bind_oauth_flow_state(
        {},
        actor_user_id=actor_user_id,
        owner_user_id=owner_user_id,
        scope=scope,
    )
    await cache.client.set(
        oauth_state_binding_key(provider_key, state),
        json.dumps(bound),
        ex=max(60, int(ttl)),
    )


async def verify_oauth_state_binding(
    cache: Any,
    *,
    provider_key: str,
    state: str | None,
    actor_user_id: str,
    owner_user_id: str,
    scope: str,
) -> None:
    """Enforce that ``state`` has a matching ``{actor, owner, scope}`` binding in Redis (403 on mismatch or missing binding).

    In multi-user mode (or team scope), a missing/expired/unparseable binding record
    is refused with HTTP 403 instead of falling back to a shared pending flow.
    Single-user OSS personal flows without a binding key are permitted for backward compatibility.
    """
    expected_scope = validate_credential_scope(scope)
    strict = is_dalton_auth_enabled() or expected_scope == CREDENTIAL_SCOPE_TEAM
    if not getattr(cache, "enabled", False) or not getattr(cache, "client", None):
        if strict:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": OAUTH_SCOPE_MISMATCH_CODE,
                    "message": "OAuth flow binding could not be verified.",
                },
            )
        return
    if not state:
        if strict:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": OAUTH_SCOPE_MISMATCH_CODE,
                    "message": "OAuth callback state is missing or invalid.",
                },
            )
        return
    raw = await cache.client.get(oauth_state_binding_key(provider_key, state))
    if not raw:
        if strict:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": OAUTH_SCOPE_MISMATCH_CODE,
                    "message": "OAuth flow binding is missing or expired; restart sign-in.",
                },
            )
        return
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "ignore")
    try:
        bound = json.loads(raw)
    except Exception:
        if strict:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": OAUTH_SCOPE_MISMATCH_CODE,
                    "message": "OAuth flow binding is invalid; restart sign-in.",
                },
            )
        return
    if isinstance(bound, Mapping):
        verify_oauth_flow_state(
            bound,
            actor_user_id=actor_user_id,
            owner_user_id=owner_user_id,
            scope=expected_scope,
        )
    elif strict:
        raise HTTPException(
            status_code=403,
            detail={
                "code": OAUTH_SCOPE_MISMATCH_CODE,
                "message": "OAuth flow binding is invalid; restart sign-in.",
            },
        )


async def clear_oauth_state_binding(
    cache: Any,
    *,
    provider_key: str,
    state: str | None,
) -> None:
    """Remove the ``state`` binding record after completion or disconnect."""
    if not state or not getattr(cache, "enabled", False) or not getattr(cache, "client", None):
        return
    try:
        await cache.client.delete(oauth_state_binding_key(provider_key, state))
    except Exception:
        pass


async def store_oauth_tokens_for_owner(
    actor_user_id: str,
    owner_user_id: str,
    provider: str,
    tokens: Any,
    *,
    conn: Any = None,
) -> None:
    """Store a ``TokenSet`` directly under ``owner_user_id`` via upstream ``upsert_oauth_tokens``.

    Re-checks live admin role transactionally (``FOR SHARE`` on ``dalton_user_roles``)
    when writing team credentials so an admin demoted while the upstream exchange was
    in flight cannot land a save.
    """
    target_owner: str | None = owner_user_id
    if owner_user_id == TEAM_CREDENTIAL_OWNER_ID and is_dalton_auth_enabled():
        if conn is not None:
            from src.dalton.credentials import resolve_credential_write_holder

            await resolve_credential_write_holder(actor_user_id, conn=conn)
        else:
            from src.dalton.credentials import require_credential_write_admin

            require_credential_write_admin(actor_user_id)
            target_owner = None
    await upsert_oauth_tokens(
        user_id=actor_user_id,
        provider=provider,
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        account_id=tokens.account_id,
        email=tokens.email,
        plan_type=tokens.plan_type,
        expires_at=tokens.expires_at,
        conn=conn,
        owner_user_id=target_owner,
    )


def route_oauth_pending_suffix(actor_user_id: str) -> str:
    """Return the pending-flow Redis key suffix for the active route's ``(scope, owner)``."""
    owner, scope = resolve_route_credential_target(actor_user_id)
    return oauth_pending_scope_suffix(scope, owner)


def bind_route_oauth_state(payload: Mapping[str, Any], actor_user_id: str) -> dict[str, Any]:
    """Attach the active route's ``{actor, owner, scope}`` 3-tuple to a pending OAuth state dict."""
    owner, scope = resolve_route_credential_target(actor_user_id)
    return bind_oauth_flow_state(
        payload, actor_user_id=actor_user_id, owner_user_id=owner, scope=scope
    )


def verify_route_oauth_state(payload: Mapping[str, Any], actor_user_id: str) -> None:
    """Verify the active route's ``{actor, owner, scope}`` 3-tuple against a pending OAuth state dict."""
    owner, scope = resolve_route_credential_target(actor_user_id)
    verify_oauth_flow_state(
        payload, actor_user_id=actor_user_id, owner_user_id=owner, scope=scope
    )


async def record_route_claude_state(
    cache: Any,
    actor_user_id: str,
    started: Mapping[str, Any],
) -> None:
    """Record Claude PKCE ``state`` -> ``{actor, owner, scope}`` binding for the active route."""
    owner, scope = resolve_route_credential_target(actor_user_id)
    state = extract_authorize_url_state(str(started.get("authorize_url") or "")) or ""
    await record_oauth_state_binding(
        cache,
        provider_key="claude",
        state=state,
        actor_user_id=actor_user_id,
        owner_user_id=owner,
        scope=scope,
    )


async def verify_route_claude_callback(
    cache: Any,
    actor_user_id: str,
    callback_input: str,
) -> None:
    """Verify a Claude callback's ``state`` binding against the active route's ``{actor, owner, scope}``."""
    owner, scope = resolve_route_credential_target(actor_user_id)
    await verify_oauth_state_binding(
        cache,
        provider_key="claude",
        state=extract_callback_state(callback_input),
        actor_user_id=actor_user_id,
        owner_user_id=owner,
        scope=scope,
    )


async def clear_route_claude_state(cache: Any, state: str | None) -> None:
    """Clear the Claude PKCE ``state`` binding after completion."""
    await clear_oauth_state_binding(cache, provider_key="claude", state=state)


_TEAM_OAUTH_DETAIL_FIELDS: tuple[str, ...] = (
    "email",
    "account_id",
    "plan_type",
    "expires_at",
)
_TEAM_OAUTH_EXTRA_DETAIL_FIELDS: tuple[str, ...] = (
    "seconds_left",
    "last_refresh",
    "quota",
    "subs_tier_name",
    "base_url",
)


def redact_team_oauth_connection(
    row: Mapping[str, Any] | None,
    *,
    is_admin: bool,
) -> dict[str, Any] | None:
    """Redact identifying team OAuth details for non-administrators.

    Shared by general OAuth status reads (``/api/v1/oauth/{key}/status``) and
    ``GET /api/v1/dalton/providers/status``. Keeps availability/health fields
    (such as ``connected``, ``state``, ``needs_reauth_at``, ``last_error_code``)
    while clearing ``email``, ``account_id``, ``plan_type``, ``expires_at``, and
    any present extra detail fields when ``is_admin`` is False.
    """
    if row is None:
        return None
    out = dict(row)
    if is_admin:
        return out
    for field in _TEAM_OAUTH_DETAIL_FIELDS:
        if field in out:
            out[field] = None
    for field in _TEAM_OAUTH_EXTRA_DETAIL_FIELDS:
        if field in out:
            out[field] = None
    return out


async def is_caller_admin_for_credential_details(user_id: str) -> bool:
    """Return True if ``user_id`` may view team credential metadata (fail-closed False)."""
    if not is_dalton_auth_enabled():
        return True
    from src.dalton.credentials import is_catalog_admin_async

    try:
        return bool(await is_catalog_admin_async(user_id))
    except Exception:
        return False


async def read_route_oauth_connection(
    user_id: str,
    provider: str,
    *,
    fetch: Any = get_oauth_connection,
) -> dict[str, Any] | None:
    """Read OAuth connection status for the active route.

    - Team route or single-user mode: reads strictly the active target owner.
    - Multi-user personal/general read: merges personal row + team availability;
      when falling back to the team row, strips details via
      ``redact_team_oauth_connection`` for non-administrators.
    """
    owner, scope = resolve_route_credential_target(user_id)
    if scope == CREDENTIAL_SCOPE_TEAM or not is_dalton_auth_enabled():
        return await fetch(user_id, provider, owner_user_id=owner)

    personal = await fetch(user_id, provider, owner_user_id=user_id)
    if personal is not None and personal.get("needs_reauth_at") is None:
        return personal

    team = await fetch(user_id, provider, owner_user_id=TEAM_CREDENTIAL_OWNER_ID)
    if personal is not None:
        if team is not None and team.get("needs_reauth_at") is None:
            merged = redact_team_oauth_connection(
                team,
                is_admin=await is_caller_admin_for_credential_details(user_id),
            )
            return (
                {**merged, "source": CREDENTIAL_SCOPE_TEAM, "personal_needs_reauth": True}
                if merged is not None
                else None
            )
        return personal

    if team is None:
        return None
    merged = redact_team_oauth_connection(
        team,
        is_admin=await is_caller_admin_for_credential_details(user_id),
    )
    return {**merged, "source": CREDENTIAL_SCOPE_TEAM} if merged is not None else None


async def merge_route_api_keys_view(
    user_id: str,
    view: dict[str, Any],
    *,
    fetch_keys: Any,
    mask_key: Any,
) -> dict[str, Any]:
    """Merge team BYOK availability into the personal ``/api/v1/users/me/api-keys`` view.

    - Team route or single-user mode: returns ``view`` unchanged.
    - Multi-user personal/general read: keeps personal keys and personal custom
      providers intact, and overlays team built-in provider availability. Masked
      keys and endpoints for team-backed providers are returned only to admins.
    """
    _owner, scope = resolve_route_credential_target(user_id)
    if scope == CREDENTIAL_SCOPE_TEAM or not is_dalton_auth_enabled():
        return view

    team_data = await fetch_keys(user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID)
    if not isinstance(team_data, Mapping):
        return view
    team_keys = team_data.get("keys") or {}
    team_base_urls = team_data.get("base_urls") or {}
    team_byok = bool(team_data.get("byok_enabled"))
    if not team_keys and not team_base_urls and not team_byok:
        return view

    is_admin = await is_caller_admin_for_credential_details(user_id)
    view["byok_enabled"] = bool(view.get("byok_enabled")) or team_byok
    for row in view.get("providers") or []:
        if not isinstance(row, dict) or row.get("is_custom") or row.get("has_key"):
            continue
        prov = str(row.get("provider") or "")
        raw_key = team_keys.get(prov)
        team_url = team_base_urls.get(prov)
        has_team = bool(raw_key) or (row.get("access_type") == "local" and bool(team_url))
        if not has_team:
            continue
        row["has_key"] = True
        row["source"] = CREDENTIAL_SCOPE_TEAM
        if is_admin:
            row["masked_key"] = mask_key(raw_key) if raw_key else None
            row["base_url"] = team_url
        else:
            row["masked_key"] = None
            row["base_url"] = None
    return view


async def attach_route_tool_probe_results(
    user_id: str,
    view: dict[str, Any],
) -> dict[str, Any]:
    """Attach Core tool-calling probe verdicts for the active credential route."""
    from src.dalton.llm.tool_probe import attach_tool_probe_results

    owner, scope = resolve_route_credential_target(user_id)
    if scope == CREDENTIAL_SCOPE_TEAM or not is_dalton_auth_enabled():
        return await attach_tool_probe_results(owner, view)
    merged = await attach_tool_probe_results(TEAM_CREDENTIAL_OWNER_ID, view)
    return await attach_tool_probe_results(user_id, merged)


async def persist_route_team_base_url_classes(
    resolved_url_classes: Mapping[str, str] | None,
    *,
    conn: Any,
) -> None:
    """Persist saved team base URL address classes only when writing in team scope."""
    if not resolved_url_classes or current_route_credential_scope() != CREDENTIAL_SCOPE_TEAM:
        return
    from src.dalton.llm.egress_policy import record_saved_team_base_url_classes

    await record_saved_team_base_url_classes(dict(resolved_url_classes), conn=conn)


async def run_route_key_test(
    user_id: str,
    body: Any,
    provider_info: Mapping[str, Any],
    custom: Mapping[str, Any] | None,
    *,
    transport_fn: Any,
    check_key_fn: Any,
) -> dict[str, Any]:
    """Run an API key test under the active route's egress scope and Core tool-probe lifecycle."""
    from src.dalton.llm.tool_probe import (
        core_key_probe_options,
        core_key_test_transport_scope,
        probe_tool_calling_for_key_test,
    )

    owner, scope = resolve_route_credential_target(user_id)
    with egress_scope_context(scope):
        transport = await transport_fn(
            body.base_url or provider_info.get("base_url"),
            user_id=user_id,
        )
        async with core_key_test_transport_scope(transport) as scoped_transport:
            core_probe_opts = core_key_probe_options(
                body.model, body.models, dict(provider_info), dict(custom) if custom else None
            )
            result = await check_key_fn(
                body.provider,
                provider_info,
                body.api_key,
                body.base_url,
                transport=scoped_transport,
                **core_probe_opts,
            )
            final_result = await probe_tool_calling_for_key_test(
                user_id=owner,
                provider=body.provider,
                provider_info=dict(provider_info),
                api_key=body.api_key,
                base_url=body.base_url,
                check_result=result,
                model=body.model,
                models=body.models,
                custom_provider_entry=dict(custom) if custom else None,
                transport=scoped_transport,
            )
            if isinstance(final_result, Mapping) and final_result.get("success"):
                await clear_cooldowns_on_probe_success(
                    owner_user_id=owner,
                    provider=body.provider,
                )
            return final_result


async def run_personal_endpoint_discovery(
    user_id: str,
    body: Any,
    *,
    transport_fn: Any,
    discover_fn: Any,
) -> Any:
    """Run custom endpoint model discovery strictly under personal egress enforcement."""
    with egress_scope_context(CREDENTIAL_SCOPE_PERSONAL):
        transport = await transport_fn(body.base_url, user_id=user_id)
        return await discover_fn(
            body.api_format, body.base_url, body.api_key, transport=transport
        )


async def start_route_claude_flow(
    flow: Any,
    actor_user_id: str,
    generate_fn: Any,
) -> dict[str, Any]:
    """Start a Claude PKCE sign-in and record its ``state`` -> ``{actor, owner, scope}`` binding."""
    started = await flow.start(generate_fn)
    await record_route_claude_state(flow.cache, actor_user_id, started)
    return started


async def disconnect_route_oauth(
    actor_user_id: str,
    provider: str,
    cache: Any,
    *,
    flow_key: str | None,
    lock_fn: Any,
    delete_fn: Any,
) -> str:
    """Disconnect an OAuth provider under its scoped lock, verifying team admin BEFORE clearing Redis."""
    owner, scope = resolve_route_credential_target(actor_user_id)
    async with lock_fn(actor_user_id, provider, owner_user_id=owner) as conn:
        if scope == CREDENTIAL_SCOPE_TEAM and is_dalton_auth_enabled():
            from src.dalton.credentials import resolve_credential_write_holder

            await resolve_credential_write_holder(
                actor_user_id, conn=conn, owner_user_id=owner, for_disconnect=True
            )
        if flow_key and getattr(cache, "enabled", False) and getattr(cache, "client", None):
            try:
                raw_pending = await cache.client.get(flow_key)
                if isinstance(raw_pending, bytes):
                    raw_pending = raw_pending.decode("utf-8", "ignore")
                if isinstance(raw_pending, str) and raw_pending:
                    parsed = json.loads(raw_pending)
                    if isinstance(parsed, Mapping) and parsed.get("state"):
                        await clear_route_claude_state(cache, str(parsed["state"]))
            except Exception:
                pass
            await cache.client.delete(flow_key)
        await delete_fn(actor_user_id, provider, conn=conn, owner_user_id=owner)
    return owner


async def store_route_oauth_tokens(
    actor_user_id: str,
    provider: str,
    tokens: Any,
    *,
    conn: Any = None,
    fallback: Any = None,
) -> None:
    """Store OAuth tokens for the active route's target owner (or delegate to ``fallback`` in single-user mode)."""
    owner = current_route_credential_owner(actor_user_id)
    if is_dalton_auth_enabled():
        await store_oauth_tokens_for_owner(actor_user_id, owner, provider, tokens, conn=conn)
    elif fallback is not None:
        await fallback(actor_user_id, provider, tokens, conn=conn)
    else:
        await store_oauth_tokens_for_owner(actor_user_id, owner, provider, tokens, conn=conn)


# ==================== Step 2b: Per-Call Ownership, Egress & Payers ====================


@dataclass(frozen=True)
class ByokClientPolicyContext:
    """Resolved BYOK credential scope, owner, and client kwargs for ``clients.resolve_byok_llm_client``."""

    scope: CredentialScope
    owner_user_id: str
    client_kwargs: dict[str, Any]


async def build_catalog_variant_client_for_dalton(
    *,
    user_id: str,
    model_name: str,
    sys_provider: str,
    reasoning_effort: str | None = None,
    cache_key: str | None = None,
    service_tier: str | None = None,
) -> Any:
    """Resolve a team catalog-defined provider variant binding, build its client, and stamp team ownership."""
    from src.dalton.llm.client_identity import stamp_client_credential_metadata
    from src.dalton.services.team_model_catalog.transport import (
        resolve_catalog_variant_binding_async,
    )
    from src.llms.llm import create_llm
    from src.server.services.llm.clients import _tier_kwargs

    binding = await resolve_catalog_variant_binding_async(
        sys_provider, model_key=model_name
    )
    client = create_llm(
        model_name,
        api_key=binding["api_key"],
        base_url=binding["bound_base_url"],
        reasoning_effort=reasoning_effort,
        cache_key=cache_key,
        egress_transport=binding["egress_transport"],
        follow_redirects=False,
        _catalog_credential_source=binding["credential_source"],
        **_tier_kwargs(service_tier, sys_provider),
    )
    return stamp_client_credential_metadata(
        client,
        owner_kind=CREDENTIAL_SCOPE_TEAM,
        owner_user_id=get_team_credential_owner_id() or user_id,
    )


async def build_byok_client_for_dalton(
    *,
    user_id: str,
    model_name: str,
    source: Any,
    config_entry: dict[str, Any] | None,
    route: Any,
    mc: Any,
    reasoning_effort: str | None = None,
    cache_key: str | None = None,
    service_tier: str | None = None,
    _pref_cache: dict[str, Any] | None = None,
    _byok_cache: Mapping[str, Any] | DualKeyByokCache | None = None,
) -> Any:
    """Enforce BYOK policy, bind egress scope, build LLM client, and stamp ownership metadata."""
    from src.dalton.llm.client_identity import stamp_client_credential_metadata
    from src.llms.llm import create_llm, create_llm_from_custom
    from src.server.services.llm.clients import _egress_kwargs, _tier_kwargs
    from src.server.services.llm.user_models import ModelSource

    policy_ctx = await prepare_byok_client_policy(
        user_id=user_id,
        model_name=model_name,
        source=source,
        config_entry=config_entry,
        route=route,
        mc=mc,
        _pref_cache=_pref_cache,
        _byok_cache=_byok_cache,
    )
    if route is None or policy_ctx is None:
        if source == ModelSource.CUSTOM and isinstance(config_entry, dict):
            logger.debug(
                "[CHAT] No BYOK key found for custom model=%s provider=%s.",
                model_name,
                config_entry.get("provider"),
            )
        return None

    if route.custom_config is not None:
        if source == ModelSource.CUSTOM:
            logger.info(
                "[CHAT] Using BYOK key for custom model=%s provider=%s base_url=%s",
                model_name,
                route.provider,
                route.base_url or "SDK default",
            )
        with egress_scope_context(policy_ctx.scope):
            egress_kw = await _egress_kwargs(
                model_name, route.base_url, route.custom_config.get("parameters")
            )
        client = create_llm_from_custom(
            route.custom_config,
            api_key=route.key["api_key"],
            base_url=route.base_url,
            cache_key=cache_key,
            reasoning_effort=reasoning_effort,
            **_tier_kwargs(service_tier, route.provider),
            **egress_kw,
            **policy_ctx.client_kwargs,
        )
        return stamp_client_credential_metadata(
            client, owner_kind=policy_ctx.scope, owner_user_id=policy_ctx.owner_user_id
        )

    logger.debug(
        "[CHAT] Resolved BYOK client for system model=%s provider=%s key_held_by=%s base_url=%s",
        model_name,
        route.provider,
        route.holding,
        route.base_url or "SDK default",
    )
    with egress_scope_context(policy_ctx.scope):
        egress_kw = await _egress_kwargs(model_name, route.base_url)
    client = create_llm(
        model_name,
        api_key=route.key["api_key"],
        base_url=route.base_url,
        reasoning_effort=reasoning_effort,
        cache_key=cache_key,
        **_tier_kwargs(service_tier, route.provider),
        **egress_kw,
        **policy_ctx.client_kwargs,
    )
    return stamp_client_credential_metadata(
        client, owner_kind=policy_ctx.scope, owner_user_id=policy_ctx.owner_user_id
    )


async def prepare_byok_client_policy(
    *,
    user_id: str,
    model_name: str,
    source: Any,
    config_entry: dict[str, Any] | None,
    route: Any,
    mc: Any,
    _pref_cache: dict[str, Any] | None = None,
    _byok_cache: Mapping[str, Any] | DualKeyByokCache | None = None,
) -> ByokClientPolicyContext | None:
    """Enforce BYOK team/personal endpoint & catalog-variant rules and return scope/kwargs.

    Single Dalton orchestration entry point called by ``clients.resolve_byok_llm_client``.
    """
    from src.dalton.credentials import (
        credential_user_id,
        enforce_shared_byok_endpoint_policy,
        uses_shared_team_credential,
    )
    from src.dalton.services.team_model_catalog.transport import (
        check_custom_model_against_catalog_variants,
    )
    from src.server.services.llm import egress as _egress_mod
    from src.server.services.llm import user_models
    from src.server.services.llm.byok import call_endpoint
    from src.server.services.llm.user_models import ModelSource

    is_shared_team_cred = uses_shared_team_credential(user_id)
    if route is None:
        if is_shared_team_cred:
            # Guard against a member targeting an orphan non-manifest key row
            # (stored under the team owner with no catalog variant) via a
            # member-defined custom provider of the same name.
            candidate_slugs: list[str] = []
            if source == ModelSource.UNKNOWN:
                candidate_slugs.append(model_name)
            elif source == ModelSource.CUSTOM and isinstance(config_entry, dict):
                candidate_slugs.append(model_name)
                prov = config_entry.get("provider")
                if isinstance(prov, str) and prov and prov not in candidate_slugs:
                    candidate_slugs.append(prov)
            team_uid = credential_user_id(user_id)
            dual_cache = extract_dual_byok_cache(_byok_cache)
            team_cache = dual_cache.for_owner(team_uid) if dual_cache is not None else None
            for slug in candidate_slugs:
                if mc.get_provider_info(slug):
                    continue
                member_cp = await user_models.get_custom_provider_config(
                    user_id, slug, _pref_cache=_pref_cache
                )
                if member_cp is None:
                    continue
                orphan_key = await stored_key(
                    team_uid, slug, _byok_cache=team_cache, owner_user_id=team_uid
                )
                if orphan_key is not None:
                    enforce_shared_byok_endpoint_policy(
                        user_id=user_id,
                        model_name=model_name,
                        byok_config=orphan_key,
                        base_url=orphan_key.get("base_url"),
                        manifest_base_url=None,
                        custom_config=config_entry if source == ModelSource.CUSTOM else None,
                        custom_provider_config=member_cp,
                        holder_custom_provider_config=None,
                        require_holder_custom_provider=True,
                        holding_provider=slug,
                    )
        return None

    # Reject personal custom models whose resolved provider OR resolved base_url
    # (including saved base_url or parameter URLs) overlaps a catalog-defined variant.
    if route.custom_config is not None:
        check_custom_model_against_catalog_variants(
            resolved_provider=route.provider,
            resolved_base_url=route.base_url,
            parameter_urls=_egress_mod.parameter_urls(route.custom_config.get("parameters")),
            mc=mc,
            model_name=model_name,
        )

    resolved_scope: CredentialScope = route.credential_scope or CREDENTIAL_SCOPE_TEAM
    resolved_owner_id = route.owner_user_id or (
        credential_user_id(user_id) if is_shared_team_cred else user_id
    )
    enforce_team_policy = (
        is_shared_team_cred and resolved_scope != CREDENTIAL_SCOPE_PERSONAL
    )
    if enforce_team_policy:
        holding_info = mc.get_provider_info(route.holding) if route.holding else {}
        is_manifest_holding = bool(
            route.holding
            and holding_info
            and holding_info.get("catalog_defined") is not True
        )
        member_cp_config = (
            await user_models.get_custom_provider_config(
                user_id, route.holding, _pref_cache=_pref_cache
            )
            if route.custom_config is not None and route.holding
            else None
        )
        if is_manifest_holding:
            endpoint = call_endpoint(
                route.provider,
                route.holding,
                mc,
                custom=(route.custom_config is not None),
            )
            manifest_base_url = mc.get_provider_info(endpoint).get("base_url")
        else:
            manifest_base_url = None
        enforce_shared_byok_endpoint_policy(
            user_id=user_id,
            model_name=model_name,
            byok_config=route.key,
            base_url=route.base_url,
            manifest_base_url=manifest_base_url,
            custom_config=route.custom_config,
            custom_provider_config=member_cp_config,
            holder_custom_provider_config=None,
            require_holder_custom_provider=(
                route.custom_config is not None and not is_manifest_holding
            ),
            holding_provider=route.holding,
            credential_scope=resolved_scope,
        )

    client_kwargs = (
        {"follow_redirects": False}
        if (enforce_team_policy or resolved_scope == CREDENTIAL_SCOPE_PERSONAL)
        else {}
    )
    return ByokClientPolicyContext(
        scope=resolved_scope,
        owner_user_id=resolved_owner_id,
        client_kwargs=client_kwargs,
    )


def collect_prefetch_slugs_with_personal_providers(
    all_slugs: set[str],
    model_pref: Mapping[str, Any] | None,
) -> list[str]:
    """Include the actor's personal ``custom_providers`` names alongside manifest candidate slugs."""
    slugs = set(all_slugs)
    if isinstance(model_pref, Mapping):
        custom_provs = model_pref.get("custom_providers")
        if isinstance(custom_provs, list):
            for cp in custom_provs:
                if isinstance(cp, Mapping) and isinstance(cp.get("name"), str) and cp["name"].strip():
                    slugs.add(cp["name"].strip())
    return sorted(slugs)


async def resolve_byok_route_for_client(
    user_id: str,
    model_name: str,
    source: Any,
    entry: dict[str, Any] | None,
    mc: Any,
    *,
    _pref_cache: dict[str, Any] | None = None,
    _byok_cache: Mapping[str, Any] | DualKeyByokCache | None = None,
    ignore_custom_models: bool = False,
) -> Any:
    """Resolve an ``OwnKeyRoute`` with explicit ``(credential_scope, owner_user_id)``.

    Single ownership resolution path for ``clients.byok_key`` and ``credential_route``
    in multi-user mode:
    - Personal custom providers resolve strictly from the actor's own ``custom_providers``
      and personal ``user_api_keys`` row (never falling back to team keys; team custom
      endpoints live exclusively in team catalog variants after d089).
    - Built-in providers / coding plans delegate directly to ``resolve_credential_owner``
      (personal-first, team-fallback via upstream ``walk_byok_candidates``) using isolated
      per-owner caches from ``DualKeyByokCache``.
    """
    from src.server.services.llm import user_models
    from src.server.services.llm.byok import call_endpoint
    from src.server.services.llm.clients import OwnKeyRoute
    from src.server.services.llm.user_models import ModelSource

    resolved_team = get_team_credential_owner_id()
    is_company_caller = (
        not user_id
        or is_company_system_user(user_id)
        or (resolved_team is not None and user_id == resolved_team)
    )
    multi_user_human = resolved_team is not None and not is_company_caller
    dual = extract_dual_byok_cache(_byok_cache)

    def _effective_base_url(key_row: Mapping[str, Any], fallback_provider: str) -> str | None:
        raw = key_row.get("base_url")
        saved = raw.strip() if isinstance(raw, str) and raw.strip() else None
        return saved or mc.get_provider_info(fallback_provider).get("base_url")

    def _owner_cache(owner_uid: str) -> dict[str, Any] | None:
        return dual.for_owner(owner_uid) if dual is not None else None

    async def _lookup_custom_provider(
        slug: str,
        *,
        owner_uid: str,
        pref_cache: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        return await user_models.get_custom_provider_config(
            owner_uid, slug, _pref_cache=pref_cache
        )

    async def _lookup_stored(owner_uid: str, slug: str) -> dict[str, Any] | None:
        return await stored_key(
            owner_uid, slug, _byok_cache=_owner_cache(owner_uid), owner_user_id=owner_uid
        )

    if source == ModelSource.UNKNOWN:
        if ignore_custom_models or not multi_user_human:
            return None
        cp_cfg = await _lookup_custom_provider(
            model_name, owner_uid=user_id, pref_cache=_pref_cache
        )
        if not cp_cfg:
            return None
        byok_cfg = await _lookup_stored(user_id, model_name)
        if not byok_cfg:
            return None
        synth_entry = {
            "name": model_name,
            "model_id": model_name,
            "provider": cp_cfg["parent_provider"],
        }
        routed = user_models.route_custom_entry(synth_entry, cp_cfg, mc)
        base_url = _effective_base_url(byok_cfg, cp_cfg["parent_provider"])
        return OwnKeyRoute(
            byok_cfg,
            base_url,
            routed["provider"],
            routed,
            holding=model_name,
            credential_scope=CREDENTIAL_SCOPE_PERSONAL,
            owner_user_id=user_id,
        )

    if source == ModelSource.CUSTOM and isinstance(entry, dict):
        provider = entry["provider"]
        # 1 & 2. Check actor's personal custom sub-provider definitions across
        # (model_name, provider). Personal custom providers never fall back to team.
        candidate_slugs = [s for s in dict.fromkeys((model_name, provider)) if s]
        personal_non_manifest_cp_matched = False
        if multi_user_human and not ignore_custom_models:
            for slug in candidate_slugs:
                personal_cp = await _lookup_custom_provider(
                    slug, owner_uid=user_id, pref_cache=_pref_cache
                )
                if personal_cp is None:
                    continue
                byok_cfg = await _lookup_stored(user_id, slug)
                if byok_cfg:
                    routed = user_models.route_custom_entry(entry, personal_cp, mc)
                    base_url = _effective_base_url(byok_cfg, personal_cp["parent_provider"])
                    return OwnKeyRoute(
                        byok_cfg,
                        base_url,
                        routed["provider"],
                        routed,
                        holding=slug,
                        credential_scope=CREDENTIAL_SCOPE_PERSONAL,
                        owner_user_id=user_id,
                    )
                if not mc.get_provider_info(slug):
                    personal_non_manifest_cp_matched = True
        if personal_non_manifest_cp_matched:
            return None

        # 3. Custom model on a built-in provider -> resolve_credential_owner (personal first, team fallback)
        owner = await resolve_credential_owner(
            user_id,
            provider,
            model_entry=entry,
            model_config=mc,
            team_owner_id=resolved_team,
            actor_custom_providers=(),
            byok_cache=dual,
            any_credential=True,
            ignore_custom_models=True,
        )
        if not owner.byok_config or not owner.holding_provider:
            return None
        endpoint = call_endpoint(provider, owner.holding_provider, mc, custom=True)
        base_url = _effective_base_url(owner.byok_config, endpoint)
        routed_entry = (
            {**entry, "provider": endpoint} if endpoint != provider else entry
        )
        return OwnKeyRoute(
            owner.byok_config,
            base_url,
            routed_entry["provider"],
            routed_entry,
            holding=owner.holding_provider,
            credential_scope=owner.owner_kind,
            owner_user_id=owner.owner_user_id,
        )

    # Built-in SYSTEM model -> resolve_credential_owner (personal first, team fallback).
    provider = entry["provider"] if isinstance(entry, dict) else ""
    if not provider:
        return None
    owner = await resolve_credential_owner(
        user_id,
        provider,
        model_entry=entry,
        model_config=mc,
        team_owner_id=resolved_team,
        actor_custom_providers=(),
        byok_cache=dual,
        any_credential=False,
        ignore_custom_models=True,
    )
    if not owner.byok_config or not owner.holding_provider:
        return None
    endpoint = call_endpoint(provider, owner.holding_provider, mc, custom=False)
    base_url = owner.byok_config.get("base_url") or mc.get_provider_info(endpoint).get("base_url")
    return OwnKeyRoute(
        owner.byok_config,
        base_url,
        provider,
        holding=owner.holding_provider,
        credential_scope=owner.owner_kind,
        owner_user_id=owner.owner_user_id,
    )


async def resolve_oauth_token_for_client(
    actor_user_id: str,
    provider: str,
    model_info: Mapping[str, Any],
    mc: Any,
    *,
    lasts: Any = None,
) -> tuple[Any, CredentialOwner]:
    """Resolve OAuth credential ownership and fetch a valid token under ``oauth_owner_context``.

    - When ``oauth_owner_context`` already pins an explicit owner (e.g. 401 rebuild),
      strictly fetches/refreshes for that pinned owner without re-selecting or falling back.
    - In single-user mode (``get_team_credential_owner_id() is None``), delegates
      directly to ``valid_token(actor_user_id, provider)`` without an extra DB lookup.
    - In multi-user mode, resolves personal-first / team-fallback via
      ``resolve_credential_owner``, and if a personal subscription's live refresh
      fails permanently (``OAuthReauthRequired``), falls back once to team if usable.
    """
    from src.server.services.oauth_health import OAuthReauthRequired, valid_token

    resolved_team = get_team_credential_owner_id()

    pinned_owner = active_oauth_owner_override()
    if pinned_owner is not None:
        pinned_kind: CredentialScope = (
            CREDENTIAL_SCOPE_TEAM
            if (
                resolved_team is None
                or pinned_owner == resolved_team
                or is_company_system_user(pinned_owner)
            )
            else CREDENTIAL_SCOPE_PERSONAL
        )
        token = await valid_token(pinned_owner, provider, lasts=lasts)
        return token, CredentialOwner(
            owner_kind=pinned_kind,
            owner_user_id=pinned_owner,
            billing_type="oauth",
            holding_provider=provider if token is not None else None,
        )

    if (
        resolved_team is None
        or is_company_system_user(actor_user_id)
        or actor_user_id == resolved_team
    ):
        target = resolved_team or actor_user_id
        if resolved_team is None:
            token = await valid_token(target, provider, lasts=lasts)
        else:
            with oauth_owner_context(target):
                token = await valid_token(target, provider, lasts=lasts)
        return token, CredentialOwner(
            owner_kind=CREDENTIAL_SCOPE_TEAM,
            owner_user_id=target,
            billing_type="oauth",
            holding_provider=provider if token is not None else None,
        )

    owner = await resolve_credential_owner(
        actor_user_id,
        provider,
        model_entry=model_info,
        model_config=mc,
        team_owner_id=resolved_team,
    )

    try:
        with oauth_owner_context(owner.owner_user_id):
            token = await valid_token(owner.owner_user_id, provider, lasts=lasts)
        return token, owner
    except OAuthReauthRequired:
        if (
            owner.owner_kind == CREDENTIAL_SCOPE_PERSONAL
            and resolved_team
            and resolved_team != owner.owner_user_id
            and await _is_owner_oauth_usable(resolved_team, provider, model_info)
        ):
            team_owner = CredentialOwner(
                owner_kind=CREDENTIAL_SCOPE_TEAM,
                owner_user_id=resolved_team,
                billing_type="oauth",
                holding_provider=provider,
            )
            with oauth_owner_context(resolved_team):
                token = await valid_token(resolved_team, provider, lasts=lasts)
            return token, team_owner
        raise


async def enforce_custom_model_endpoints_for_dalton(
    custom_models: list[Any],
    stored: list[Any] | None,
    *,
    changed: Sequence[tuple[int, dict[str, Any]]] | None = None,
    custom_providers: Sequence[Any] | None = None,
    user_id: str | None,
    mc: Any,
) -> set[int]:
    """Enforce per-owner custom model endpoint policy & catalog variant isolation.

    - Uses the caller's merged ``custom_providers`` catalog (never re-reading pre-commit DB).
    - Validates personal endpoint URLs only for entries in ``changed`` (display-only edits
      perform zero DNS) and returns their indices so ``custom_catalog`` skips duplicate checks.
    - Checks team catalog variant ``bound_base_url`` strictly against the active owner's
      credential for each model (never merging two owners' saved ``base_urls`` by slug).
    """
    from src.dalton.credentials import (
        find_disallowed_routing_header_keys,
        find_disallowed_routing_param_keys,
        uses_shared_team_credential,
    )
    from src.dalton.llm.egress_policy import check_core_endpoint_refusal
    from src.dalton.services.team_model_catalog.transport import (
        check_custom_model_against_catalog_variants,
        get_catalog_variant_bound_urls,
    )
    from src.server.services.llm import egress
    from src.server.services.llm.byok import byok_candidates

    actor_custom_provs: set[str] = {
        str(cp.get("name") or "").strip()
        for cp in (custom_providers or ())
        if isinstance(cp, Mapping) and str(cp.get("name") or "").strip()
    }
    personal_checked_indices: set[int] = set()

    if user_id and uses_shared_team_credential(user_id):
        saved_by_name = {
            cm.get("name"): cm for cm in stored or [] if isinstance(cm, dict)
        }
        changed_map: dict[int, dict[str, Any]] = (
            {idx: cm for idx, cm in changed if isinstance(cm, dict)}
            if changed is not None
            else {
                idx: cm
                for idx, cm in enumerate(custom_models)
                if isinstance(cm, dict)
            }
        )
        for idx, cm in enumerate(custom_models):
            if not isinstance(cm, dict):
                continue
            in_changed = idx in changed_map
            prev = saved_by_name.get(cm.get("name"))
            if prev is not None and prev == cm:
                continue
            params = cm.get("parameters")
            bad_keys = sorted(
                {
                    *find_disallowed_routing_param_keys(params),
                    *find_disallowed_routing_header_keys(params),
                }
            )
            if not bad_keys:
                continue
            prov = str(cm.get("provider") or "").strip()
            # Only models targeting the actor's own personal custom_providers are
            # strictly personal (never falling back to team keys). Built-in providers
            # stay under #485 team endpoint protection so a member cannot redirect a
            # shared team key via custom_models parameters.
            if prov not in actor_custom_provs:
                keys_str = ", ".join(f"parameters.{k}" for k in bad_keys)
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"custom_models[{idx}]: {keys_str} cannot be set while "
                        "team credential sharing is enabled."
                    ),
                )
            # Personal-scoped custom model: forbid connection/vertex params and
            # enforce personal public-only egress once (only when routing changed —
            # display-only edits perform zero DNS).
            if not in_changed:
                continue
            for key in (*egress.connection_params(params), *egress.vertex_params(params)):
                raise HTTPException(
                    status_code=400,
                    detail=f"custom_models[{idx}]: parameters.{key} cannot be set. Remove it.",
                )
            for url in egress.parameter_urls(params):
                reason, _ = await check_core_endpoint_refusal(
                    url,
                    require_resolution=True,
                    saved_team_endpoints=None,
                    credential_scope=CREDENTIAL_SCOPE_PERSONAL,
                )
                if reason:
                    raise HTTPException(
                        status_code=400,
                        detail=f"custom_models[{idx}]: the base URL in parameters cannot be used: {reason}",
                    )
            personal_checked_indices.add(idx)

    if get_catalog_variant_bound_urls(mc):
        from src.server.services.llm.clients import byok_key
        from src.server.services.llm.user_models import ModelSource

        merged_pref: dict[str, Any] = {
            "custom_providers": list(custom_providers or ()),
            "custom_models": [cm for cm in custom_models if isinstance(cm, dict)],
        }
        route_cache: Any = None
        if user_id:
            prefetch_slugs: set[str] = set(actor_custom_provs)
            for cm in custom_models:
                if not isinstance(cm, dict):
                    continue
                prov = str(cm.get("provider") or "").strip()
                if prov:
                    prefetch_slugs.update(byok_candidates(prov, mc))
                cm_name = str(cm.get("name") or "").strip()
                if cm_name:
                    prefetch_slugs.add(cm_name)
            if prefetch_slugs:
                route_cache = await prefetch_scoped_byok_cache(user_id, sorted(prefetch_slugs))

        for _idx, cm in enumerate(custom_models):
            if not isinstance(cm, dict):
                continue
            prov = str(cm.get("provider") or "").strip()
            cm_name = str(cm.get("name") or "")
            resolved_provider = prov
            resolved_base_url: str | None = None
            if user_id and prov:
                route = await byok_key(
                    user_id,
                    cm_name,
                    ModelSource.CUSTOM,
                    cm,
                    mc,
                    _pref_cache=merged_pref,
                    _byok_cache=route_cache,
                )
                if route is not None:
                    resolved_provider = route.provider
                    resolved_base_url = route.base_url
            check_custom_model_against_catalog_variants(
                resolved_provider=resolved_provider,
                resolved_base_url=resolved_base_url,
                parameter_urls=egress.parameter_urls(cm.get("parameters")),
                mc=mc,
                model_name=cm_name,
            )

    return personal_checked_indices


async def load_payer_sign_ins(
    user_id: str,
    providers: Sequence[str],
) -> dict[str, dict[str, Any] | None]:
    """Read OAuth connections per provider for ``payers.model_payers`` (upstream ``dict[str, dict | None]``).

    Reuses ``_oauth_owners_for_actor`` + ``_probe_owner_oauth_row`` +
    ``select_oauth_owner_for_model`` (same rule as live ``resolve_credential_owner``),
    keeping per-owner candidates under ``_DALTON_PAYER_CANDIDATES_KEY`` on the returned
    dict so per-model ``plan_includes`` resolution matches live calls while preserving
    upstream's exact ``dict[str, dict | None]`` return shape.
    """
    resolved_team = get_team_credential_owner_id()
    if resolved_team is None:
        rows = await asyncio.gather(*(get_oauth_connection(user_id, p) for p in providers))
        return dict(zip(providers, rows))

    owners = _oauth_owners_for_actor(user_id, resolved_team)

    async def _one(prov: str) -> dict[str, Any] | None:
        probed = await asyncio.gather(
            *(_probe_owner_oauth_row(owner_uid, prov) for _, owner_uid in owners)
        )
        candidates: tuple[OAuthOwnerCandidate, ...] = tuple(
            (
                scope,
                owner_uid,
                ({**row, "source": scope} if row is not None else None),
                usable,
            )
            for (scope, owner_uid), (row, usable) in zip(owners, probed)
        )
        _, _, default_row, _ = select_oauth_owner_for_model(candidates, None)
        if default_row is None:
            return None
        return {**default_row, _DALTON_PAYER_CANDIDATES_KEY: candidates}

    results = await asyncio.gather(*(_one(p) for p in providers))
    return dict(zip(providers, results))


def resolve_payer_subscription_connection(
    sign_ins: Mapping[str, dict[str, Any] | None],
    model_info: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Select the effective OAuth connection for a specific model using ``select_oauth_owner_for_model``."""
    provider = str(model_info.get("provider") or "")
    entry = sign_ins.get(provider)
    if not isinstance(entry, dict):
        return None
    candidates = entry.get(_DALTON_PAYER_CANDIDATES_KEY)
    if not isinstance(candidates, tuple):
        return entry
    _, _, selected, _ = select_oauth_owner_for_model(candidates, model_info)
    return selected


def payer_credential_scope(
    route: Any,
    *,
    sign_ins: Mapping[str, Any],
) -> CredentialScope | None:
    """Return ``'personal' | 'team'`` for a ``ModelPayer`` row in multi-user mode, else None."""
    if get_team_credential_owner_id() is None:
        return None
    from src.server.services.llm.clients import (
        ClaudeCodeRoute,
        DeploymentRoute,
        OwnKeyRoute,
        SubscriptionRoute,
    )

    if isinstance(route, ClaudeCodeRoute):
        return CREDENTIAL_SCOPE_PERSONAL
    if isinstance(route, SubscriptionRoute):
        conn = resolve_payer_subscription_connection(sign_ins, route.model_info)
        src = conn.get("source") if isinstance(conn, Mapping) else None
        return validate_credential_scope(src) if src in VALID_CREDENTIAL_SCOPES else CREDENTIAL_SCOPE_TEAM
    if isinstance(route, OwnKeyRoute):
        return route.credential_scope or CREDENTIAL_SCOPE_TEAM
    if isinstance(route, DeploymentRoute):
        return CREDENTIAL_SCOPE_TEAM
    return None


async def resolve_provider_models_transport(
    owner_kind: str,
    cred_base_url: str | None,
    req_url: str,
) -> Any:
    """Resolve egress transport for ``provider_models.available_models``.

    Under personal scope, checks the actual outgoing ``req_url`` (even when no
    saved ``base_url`` override exists) and surfaces ``EndpointRefused`` as HTTP 400
    instead of wrapping it into a 200 fallback.
    """
    from src.server.services.llm import egress
    from src.server.services.llm.provider_models.wire import ENDPOINT_REFUSED

    target_url = req_url if owner_kind == CREDENTIAL_SCOPE_PERSONAL else cred_base_url
    with egress_scope_context(owner_kind):
        try:
            return await egress.user_endpoint_transport(target_url)
        except egress.EndpointRefused as exc:
            if owner_kind == CREDENTIAL_SCOPE_PERSONAL:
                raise HTTPException(
                    status_code=400,
                    detail={"code": ENDPOINT_REFUSED, "message": str(exc)},
                ) from exc
            raise


def raise_if_personal_endpoint_refused(owner_kind: str, exc: Any) -> None:
    """Raise HTTP 400 when a personal-scope model list fetch was refused by egress policy."""
    from src.server.services.llm.provider_models.wire import ENDPOINT_REFUSED

    if owner_kind == CREDENTIAL_SCOPE_PERSONAL and getattr(exc, "reason", None) == ENDPOINT_REFUSED:
        cause = getattr(exc, "__cause__", None)
        raise HTTPException(
            status_code=400,
            detail={
                "code": ENDPOINT_REFUSED,
                "message": str(cause) if cause else "Base URL cannot be used.",
            },
        ) from exc


async def resolve_provider_models_credential(
    user_id: str,
    provider: str,
    mc: Any,
    *,
    subscription: Any = None,
) -> Any:
    """Resolve the credential and its ``(owner_kind, owner_user_id)`` for ``provider_models``."""
    from src.server.services.llm.config import deployment_key
    from src.server.services.llm.provider_models.service import (
        NEEDS_REAUTH,
        NO_API_ACCESS,
        REFRESH_UNAVAILABLE,
        Credential,
        NotConnected,
        _OAuthUnavailable,
    )

    if subscription is not None:
        from src.server.services.oauth_health import (
            OAuthPlanNoApiAccess,
            OAuthReauthRequired,
            OAuthRefreshUnavailable,
        )

        try:
            token, owner = await resolve_oauth_token_for_client(
                user_id,
                provider,
                {"provider": provider},
                mc,
            )
        except OAuthReauthRequired as e:
            raise _OAuthUnavailable(NEEDS_REAUTH) from e
        except OAuthRefreshUnavailable as e:
            raise _OAuthUnavailable(REFRESH_UNAVAILABLE) from e
        except OAuthPlanNoApiAccess as e:
            raise _OAuthUnavailable(NO_API_ACCESS) from e
        if not token or not token.access_token:
            raise NotConnected(provider)
        return Credential(
            api_key=token.access_token,
            holder=provider,
            account_id=token.account_id or None,
            plan_type=token.plan_type or None,
            token_headers=subscription.request_headers(token),
            owner_user_id=owner.owner_user_id,
            owner_kind=owner.owner_kind,
        )

    owner = await resolve_credential_owner(
        user_id,
        provider,
        model_config=mc,
        ignore_custom_models=True,
    )
    if owner.byok_config and owner.byok_config.get("api_key"):
        return Credential(
            api_key=owner.byok_config["api_key"],
            holder=owner.holding_provider or provider,
            base_url=owner.byok_config.get("base_url") or None,
            owner_user_id=owner.owner_user_id,
            owner_kind=owner.owner_kind,
        )
    server_key = deployment_key(provider)
    if server_key:
        return Credential(
            api_key=server_key,
            holder=provider,
            owner_user_id=owner.owner_user_id,
            owner_kind=CREDENTIAL_SCOPE_TEAM,
        )
    raise NotConnected(provider)


# ==================== Step 2c: Cooldown Clearing & Read-Only Paths ====================


async def clear_cooldowns_on_probe_success(
    *,
    owner_user_id: str,
    provider: str,
) -> int:
    """Clear all active quota/capacity cooldown Redis keys for ``(owner_user_id, provider)``.

    Strictly scoped to ``owner_user_id``'s prefix via the shared cooldown key builder
    in ``model_resilience_dalton`` so clearing one owner's pools never touches another owner.
    Best-effort: never raises on Redis failure.
    """
    owner = str(owner_user_id or "").strip()
    prov = str(provider or "").strip()
    if not owner or not prov:
        return 0
    try:
        from src.dalton.llm.model_resilience_dalton import (
            provider_cooldown_key_patterns,
        )
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
        if not getattr(cache, "enabled", False):
            return 0
        del_pat = getattr(cache, "delete_pattern", None)
        if not callable(del_pat):
            return 0

        cleared = 0
        for pat in provider_cooldown_key_patterns(owner_user_id=owner, provider=prov):
            cleared += int(await del_pat(pat) or 0)
        return cleared
    except Exception as exc:
        logger.debug(
            "[personal_credentials] clear_cooldowns_on_probe_success skipped for owner=%s provider=%s: %s",
            owner,
            prov,
            type(exc).__name__,
        )
        return 0


async def resolve_personal_local_provider_discovery(
    user_id: str,
    provider: str,
    provider_info: Mapping[str, Any],
    *,
    host_ip: str,
    transport_fn: Any,
    get_key_and_url_fn: Any,
    get_url_fn: Any,
) -> tuple[str, str | None, Any]:
    """Resolve ``(base_url, api_key, transport)`` for ``GET /api/v1/providers/{provider}/models``.

    In multi-user mode reads strictly the caller's personal endpoint row, fails closed
    with HTTP 503 on DB read errors (never falling back to manifest defaults), and
    enforces personal egress scope.
    """
    base_url = (provider_info.get("base_url") or "").replace("{HOST_IP}", host_ip)
    multi_user = is_dalton_auth_enabled()
    is_personal_caller = multi_user and not is_company_system_user(user_id)
    stored: dict[str, Any] | None = None
    try:
        if multi_user:
            stored = await get_key_and_url_fn(user_id, provider, owner_user_id=user_id)
        else:
            stored = await get_key_and_url_fn(user_id, provider)
    except HTTPException:
        raise
    except Exception as exc:
        if is_personal_caller:
            logger.error(
                "list_provider_models failed to read personal credentials for %s: %s",
                provider,
                exc,
                exc_info=True,
            )
            raise HTTPException(
                status_code=503,
                detail="Failed to read provider credentials from database",
            ) from exc
        try:
            override_only = (
                await get_url_fn(user_id, provider, owner_user_id=user_id)
                if multi_user
                else await get_url_fn(user_id, provider)
            )
            if override_only:
                stored = {"base_url": override_only, "api_key": None}
        except Exception:
            pass

    override = (stored or {}).get("base_url")
    if override:
        base_url = override.replace("{HOST_IP}", host_ip)
    api_key = (stored or {}).get("api_key") or None
    if not base_url:
        raise HTTPException(status_code=400, detail="No base URL configured for provider")

    if is_personal_caller:
        with egress_scope_context(CREDENTIAL_SCOPE_PERSONAL):
            transport = await transport_fn(base_url, user_id=user_id)
    else:
        transport = await transport_fn(base_url, user_id=user_id)
    return base_url, api_key, transport


async def load_subagent_oauth_accounts(
    user_id: str,
    providers: Sequence[str],
) -> dict[str, str] | None:
    """Return ``{provider: plan_type_lower}`` across personal + team in multi-user mode, else None."""
    if get_team_credential_owner_id() is None:
        return None
    sign_ins = await load_payer_sign_ins(user_id, providers)
    out: dict[str, str] = {}
    for prov, row in sign_ins.items():
        if isinstance(row, Mapping) and not row.get("needs_reauth_at"):
            out[prov] = str(row.get("plan_type") or "").lower()
    return out


async def subagent_has_scoped_byok_key(
    user_id: str,
    name: str,
    source: Any,
    entry: dict[str, Any] | None,
    mc: Any,
    model_pref: dict[str, Any] | None,
    byok_cache: Any,
) -> bool | None:
    """Resolve BYOK key availability across personal-first / team-fallback in multi-user mode."""
    if get_team_credential_owner_id() is None:
        return None
    from src.server.services.llm.clients import byok_key

    route = await byok_key(
        user_id, name, source, entry, mc, _pref_cache=model_pref, _byok_cache=byok_cache
    )
    return route is not None


async def subagent_has_scoped_oauth(
    user_id: str,
    provider: str,
    entry: dict[str, Any] | None,
    mc: Any,
) -> bool | None:
    """Resolve OAuth plan & account availability via ``resolve_credential_owner`` in multi-user mode."""
    if get_team_credential_owner_id() is None:
        return None
    owner = await resolve_credential_owner(
        user_id, provider, model_entry=entry, model_config=mc
    )
    return owner.billing_type == "oauth" and owner.holding_provider == provider


async def fallback_flagged_oauth_connection(
    personal_row: dict[str, Any] | None,
    user_id: str,
    fetch_fn: Any,
) -> dict[str, Any] | None:
    """Return ``personal_row`` when present; otherwise check the next credential owner (the team owner)."""
    if personal_row is not None:
        return personal_row
    queried = str(user_id or "").strip()
    for owner in credential_check_user_ids(user_id):
        if owner != queried:
            return await fetch_fn(owner)
    return None


__all__ = [
    "ByokClientPolicyContext",
    "CREDENTIAL_SCOPE_PERSONAL",
    "CREDENTIAL_SCOPE_TEAM",
    "CredentialOwner",
    "CredentialScope",
    "DualKeyByokCache",
    "OAUTH_SCOPE_MISMATCH_CODE",
    "OAuthOwnerCandidate",
    "ScopedByokPrefetchDict",
    "VALID_CREDENTIAL_SCOPES",
    "active_oauth_owner_override",
    "any_owner_active",
    "attach_route_tool_probe_results",
    "bind_oauth_flow_state",
    "bind_route_oauth_state",
    "build_byok_client_for_dalton",
    "build_catalog_variant_client_for_dalton",
    "clear_cooldowns_on_probe_success",
    "clear_oauth_state_binding",
    "clear_route_claude_state",
    "collect_prefetch_slugs_with_personal_providers",
    "credential_route_context",
    "current_route_credential_owner",
    "current_route_credential_scope",
    "delete_personal_api_key",
    "delete_personal_oauth_tokens",
    "disconnect_route_oauth",
    "egress_scope_context",
    "enforce_custom_model_endpoints_for_dalton",
    "extract_authorize_url_state",
    "extract_callback_state",
    "extract_dual_byok_cache",
    "fallback_flagged_oauth_connection",
    "is_caller_admin_for_credential_details",
    "is_user_custom_provider",
    "load_payer_sign_ins",
    "load_subagent_oauth_accounts",
    "merge_route_api_keys_view",
    "oauth_owner_context",
    "oauth_pending_scope_suffix",
    "oauth_refresh_lock_key",
    "oauth_refusal_owners_context",
    "oauth_state_binding_key",
    "payer_credential_scope",
    "persist_route_team_base_url_classes",
    "personal_oauth_connection_change",
    "prefetch_dual_key_byok_cache",
    "prefetch_scoped_byok_cache",
    "prepare_byok_client_policy",
    "raise_if_personal_endpoint_refused",
    "read_route_oauth_connection",
    "record_oauth_state_binding",
    "record_route_claude_state",
    "redact_team_oauth_connection",
    "resolve_active_oauth_owner",
    "resolve_byok_route_for_client",
    "resolve_credential_owner",
    "resolve_egress_scope",
    "resolve_oauth_token_for_client",
    "resolve_payer_subscription_connection",
    "resolve_personal_local_provider_discovery",
    "resolve_provider_models_credential",
    "resolve_provider_models_transport",
    "resolve_refusal_owner",
    "resolve_refusal_provider",
    "resolve_route_credential_target",
    "route_oauth_pending_suffix",
    "run_personal_endpoint_discovery",
    "run_route_key_test",
    "select_oauth_owner_for_model",
    "start_route_claude_flow",
    "store_oauth_tokens_for_owner",
    "store_route_oauth_tokens",
    "subagent_has_scoped_byok_key",
    "subagent_has_scoped_oauth",
    "update_personal_base_url",
    "upsert_personal_api_key",
    "upsert_personal_oauth_tokens",
    "validate_credential_scope",
    "verify_oauth_flow_state",
    "verify_oauth_state_binding",
    "verify_route_claude_callback",
    "verify_route_oauth_state",
]
