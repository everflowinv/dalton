"""Per-source external readability policy, DB persistence/audit, discovery, and sandbox filtering.

Design (separation principle):
- Core code contains NO hardcoded Everflow/commercial data source list.
- Source inventory, default ``external_readable``, bilingual labels/descriptions,
  and federated prefixes are read exclusively from:
  1. Built-in / configured research-host connector class declarations;
  2. Extra plugin ``plugin.json`` + connector declarations;
  3. The live ``dalton-research-host`` ``GET /admin/sources`` registry (when
     connector modules are not directly importable in this process).
- Single core fallback rule: **undeclared sources default to not externally
  readable (fail closed to ``False``)**.
- Administrators manage overrides via Settings -> Data Source Access; saved overrides
  live in ``deployment_settings`` under ``DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE``
  (JSON object ``{source_id: bool}``), sharing ``dalton_deployment_settings_meta``
  revisions and the append-only ``dalton_deployment_settings_audit`` trail.
- Both ``dalton-research-host`` and the backend enforce the effective policy using a
  short-TTL cache (default 10s), invalidated immediately on save without restart.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import logging
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

import httpx
from psycopg.errors import ExternalRoutineInvocationException

from src.dalton.capabilities import (
    CapabilityId,
    effective_capabilities,
    extra_research_connector_specs,
)
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    DeploymentSettingValidationError,
    _ADVISORY_LOCK_KEY,
    _col,
)
from src.dalton.discord_history_headers import (  # noqa: F401  (re-exported)
    INTERNAL_ONLY_HIDDEN_MCP_SERVERS,
    _DISCORD_HISTORY_OWNER_MARKER,
    _DISCORD_HISTORY_TOKEN_PLACEHOLDER,
    sandbox_discord_history_headers,
)
from src.dalton.own_computers import (
    is_workspace_on_own_computer,
    needs_relay_on_own_computer,
    relayed_for_own_computer,
    targets_research_host_server,
)
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.research_host.connector_quota import (
    CONNECTOR_DAILY_QUOTA_KEY,
    ConnectorDailyQuotaSpec,
    QuotaOverridesMap,
    VALID_QUOTA_TIERS,
    parse_connector_quota_overrides_json,
    resolve_connector_daily_quota,
    validate_quota_limit,
)
from src.dalton.research_host.connector_registry import (
    extract_connector_source_meta,
    get_module_declared_connector_classes,
)
from src.dalton.research_host.external_access import (
    EXTERNAL_ACCESS_POOL_TIMEOUT_S,
    EXTERNAL_ACCESS_STATEMENT_TIMEOUT_SQL,
    RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
    ExternalAccessPolicyCache,
    _EXCLUDED_META_ROUTES,
    normalize_source_id,
    parse_overrides_json,
    resolve_cache_ttl_s,
    resolve_source_external_readable,
    serialize_overrides_json,
    validate_source_id,
)
from src.dalton.settings import (
    get_dalton_research_admin_token,
    get_dalton_research_host_base_url,
    has_explicit_research_host_url,
)
from src.config.encryption import encryption_configured, get_encryption_key
from src.server.database.pool import (
    get_db_connection,
    get_or_create_pool,
    open_session_connection,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

_MCP_ROUTE_RE = re.compile(r"/mcp/([a-z0-9][a-z0-9_-]{0,63})(?:[/?#]|$)", re.IGNORECASE)
_INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS: frozenset[str] = (
    INTERNAL_ONLY_HIDDEN_MCP_SERVERS
)
_INTERNAL_ONLY_EXTERNAL_HIDDEN_BUNDLED_PLUGINS: frozenset[str] = frozenset(
    {"dalton-discord-history"}
)



def _with_discord_history_token(server: Any) -> Any:
    """Per-owner copy marked as allowed to ship the real Discord history token."""
    if not hasattr(server, "model_copy"):
        return server
    headers = dict(getattr(server, "headers", None) or {})
    headers[_DISCORD_HISTORY_OWNER_MARKER] = "internal"
    return server.model_copy(update={"headers": headers})


@dataclass(frozen=True)
class DeclaredSource:
    """Normalized source declaration read from a connector class, plugin manifest, or live host."""

    source_id: str
    server_name: str = ""
    required_capabilities: tuple[CapabilityId, ...] = ()
    require_all_capabilities: bool = True
    default_external_readable: bool = False
    label_zh: str = ""
    label_en: str = ""
    description_zh: str = ""
    description_en: str = ""
    prefixes: tuple[str, ...] = ()
    include_in_federated: bool = False
    is_extra_plugin: bool = False
    mcp_servers: tuple[str, ...] = ()
    enabled: bool | None = None
    daily_quota: ConnectorDailyQuotaSpec | None = None


@dataclass(frozen=True)
class SourceCatalog:
    """Unified source declaration snapshot shared by Settings, sandbox filtering, and data map."""

    sources: tuple[DeclaredSource, ...]
    federated_aliases: Mapping[str, tuple[str, ...]]
    from_live_host: bool = False


@dataclass(frozen=True)
class ResearchSourceAccessInfo:
    """Resolved view of one research data source for admin UI & policy enforcement."""

    source_id: str
    server_name: str
    label_zh: str
    label_en: str
    description_zh: str
    description_en: str
    default_external_readable: bool
    external_readable: bool
    overridden: bool
    enabled: bool = True
    is_extra_plugin: bool = False
    prefixes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "server_name": self.server_name,
            "label_zh": self.label_zh,
            "label_en": self.label_en,
            "description_zh": self.description_zh,
            "description_en": self.description_en,
            "default_external_readable": self.default_external_readable,
            "external_readable": self.external_readable,
            "overridden": self.overridden,
            "enabled": self.enabled,
            "is_extra_plugin": self.is_extra_plugin,
            "prefixes": list(self.prefixes),
        }


@dataclass(frozen=True)
class ResearchSourceWriteResult:
    """Outcome of an atomic admin write to research source external-readability overrides."""

    revision: int
    changed_sources: tuple[str, ...]
    overrides: dict[str, bool]


@dataclass(frozen=True)
class ConnectorDailyQuotaInfo:
    """Resolved view of one enabled connector declaring per-user daily quotas."""

    connector_id: str
    label_zh: str
    label_en: str
    required_capabilities: tuple[CapabilityId, ...]
    require_all_capabilities: bool
    default_internal: int | None
    default_external: int | None
    override_internal: int | None
    override_external: int | None
    effective_internal: int | None
    effective_external: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "label_zh": self.label_zh,
            "label_en": self.label_en,
            "required_capabilities": [c.value for c in self.required_capabilities],
            "require_all_capabilities": self.require_all_capabilities,
            "default_internal": self.default_internal,
            "default_external": self.default_external,
            "override_internal": self.override_internal,
            "override_external": self.override_external,
            "effective_internal": self.effective_internal,
            "effective_external": self.effective_external,
        }


@dataclass(frozen=True)
class ConnectorDailyQuotaWriteResult:
    """Outcome of an atomic admin write to connector daily quota overrides."""

    revision: int
    changed: tuple[str, ...]
    overrides: QuotaOverridesMap


async def read_encrypted_deployment_setting(
    setting_name: str,
    *,
    conn: Any = None,
    raise_on_decrypt_error: bool = False,
    statement_timeout_sql: str | None = None,
) -> tuple[int, str | None, datetime | None]:
    """Read ``(revision, plaintext, updated_at)`` for one encrypted ``deployment_settings`` key.

    Distinguishes a clean absence of the row (returns ``plaintext=None``) from an
    existing row that cannot be decrypted when ``raise_on_decrypt_error=True``.
    """

    async def _run(db_conn: Any) -> tuple[int, str | None, datetime | None]:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                if statement_timeout_sql is not None:
                    await cur.execute(statement_timeout_sql)
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta WHERE singleton = TRUE"
                )
                meta_row = await cur.fetchone()
                revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if not encryption_configured():
                    await cur.execute(
                        "SELECT 1 FROM deployment_settings WHERE name = %s",
                        (setting_name,),
                    )
                    exists_row = await cur.fetchone()
                    if exists_row is not None and raise_on_decrypt_error:
                        raise RuntimeError(
                            f"Encryption key unavailable while reading saved {setting_name}"
                        )
                    return revision, None, None
                enc_key = get_encryption_key()
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, setting_name),
                        )
                        row = await cur.fetchone()
                except ExternalRoutineInvocationException:
                    if raise_on_decrypt_error:
                        raise
                    logger.warning(
                        "Deployment setting %s failed decryption; treating value as absent",
                        setting_name,
                    )
                    return revision, None, None
                if row is None:
                    return revision, None, None
                plaintext = _col(row, 0, "plaintext")
                updated_at = _col(row, 1, "updated_at")
                return (
                    revision,
                    plaintext if isinstance(plaintext, str) else None,
                    updated_at if isinstance(updated_at, datetime) else None,
                )

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


async def _with_db_read_conn(
    fn: Callable[[Any], Awaitable[_T]],
    *,
    conn: Any = None,
    pool: Any = None,
) -> _T:
    """Run ``fn(db_conn)`` using ``conn``, an explicit/shared open pool, or a direct session connection."""
    if conn is not None:
        return await fn(conn)

    if pool is not None and not getattr(pool, "closed", True):
        async with pool.connection(timeout=EXTERNAL_ACCESS_POOL_TIMEOUT_S) as host_conn:
            return await fn(host_conn)

    shared_pool = get_or_create_pool()
    if not shared_pool.closed:
        async with shared_pool.connection(timeout=EXTERNAL_ACCESS_POOL_TIMEOUT_S) as pooled_conn:
            return await fn(pooled_conn)

    direct_conn = await open_session_connection()
    try:
        return await fn(direct_conn)
    finally:
        await direct_conn.close()


async def load_encrypted_deployment_setting_from_db(
    setting_name: str,
    *,
    conn: Any = None,
    pool: Any = None,
) -> str | None:
    """Single background read entrypoint for encrypted ``deployment_settings`` rows.

    Resolves connection (``conn`` -> open ``pool`` -> shared pool -> direct session)
    with ``EXTERNAL_ACCESS_POOL_TIMEOUT_S``, strict decryption, and ``statement_timeout``.
    """

    async def _read(db_conn: Any) -> str | None:
        _rev, plaintext, _ts = await read_encrypted_deployment_setting(
            setting_name,
            conn=db_conn,
            raise_on_decrypt_error=True,
            statement_timeout_sql=EXTERNAL_ACCESS_STATEMENT_TIMEOUT_SQL,
        )
        return plaintext

    return await _with_db_read_conn(_read, conn=conn, pool=pool)


async def read_research_source_overrides(
    *,
    conn: Any = None,
    raise_on_decrypt_error: bool = False,
    statement_timeout_sql: str | None = None,
) -> tuple[int, dict[str, bool], datetime | None]:
    """Read ``(revision, overrides, updated_at)`` from ``deployment_settings`` in Postgres."""
    revision, plaintext, updated_at = await read_encrypted_deployment_setting(
        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
        conn=conn,
        raise_on_decrypt_error=raise_on_decrypt_error,
        statement_timeout_sql=statement_timeout_sql,
    )
    return revision, parse_overrides_json(plaintext), updated_at


async def _load_overrides_from_db(*, conn: Any = None, pool: Any = None) -> dict[str, bool]:
    """Load saved external-readability overrides via the shared encrypted-setting reader."""
    plaintext = await load_encrypted_deployment_setting_from_db(
        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
        conn=conn,
        pool=pool,
    )
    return parse_overrides_json(plaintext)


async def _bump_workspaces_mcp_config_version() -> None:
    """Best-effort bump so warm sandboxes re-resolve tool wrappers on their next turn."""
    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE workspaces SET mcp_config_version = mcp_config_version + 1"
                    )
    except Exception as exc:
        logger.debug(
            "Skipping workspace mcp_config_version bump after source access update (%s)",
            type(exc).__name__,
        )


async def _write_encrypted_json_setting(
    setting_key: str,
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None,
    conn: Any,
    merge_fn: Callable[[str | None], tuple[str | None, _T, list[tuple[str, str, str, str | None]]]],
) -> tuple[int, _T, bool]:
    """Atomically read-modify-write one encrypted ``deployment_settings`` JSON key with CAS & audit."""
    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError()
    enc_key = get_encryption_key()

    async def _run(db_conn: Any) -> tuple[int, _T, bool]:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (_ADVISORY_LOCK_KEY,),
                )
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta "
                    "WHERE singleton = TRUE FOR UPDATE"
                )
                meta_row = await cur.fetchone()
                if meta_row is None:
                    await cur.execute(
                        "INSERT INTO dalton_deployment_settings_meta (singleton, revision) "
                        "VALUES (TRUE, 0) ON CONFLICT DO NOTHING"
                    )
                    await cur.execute(
                        "SELECT revision FROM dalton_deployment_settings_meta "
                        "WHERE singleton = TRUE FOR UPDATE"
                    )
                    meta_row = await cur.fetchone()
                current_revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if expected_revision is not None and expected_revision != current_revision:
                    raise DeploymentSettingConflictError(
                        "revision_conflict",
                        setting_name=setting_key,
                        current_revision=current_revision,
                    )

                existing_plaintext: str | None = None
                had_row = False
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, setting_key),
                        )
                        existing_row = await cur.fetchone()
                except ExternalRoutineInvocationException as exc:
                    logger.error(
                        "Failed to decrypt existing %s row during save (%s); aborting write to preserve existing overrides",
                        setting_key,
                        type(exc).__name__,
                    )
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=setting_key,
                        current_revision=current_revision,
                    ) from exc
                if existing_row is not None:
                    had_row = True
                    raw_plain = _col(existing_row, 0, "plaintext")
                    existing_plaintext = raw_plain if isinstance(raw_plain, str) else None

                payload_json, merged_result, audit_entries = merge_fn(existing_plaintext)
                if not audit_entries:
                    return current_revision, merged_result, False

                if payload_json is not None:
                    from src.server.database.encrypted_columns import PGP_SYM_OPTIONS

                    await cur.execute(
                        f"""
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s, '{PGP_SYM_OPTIONS}'), NOW())
                        ON CONFLICT (name) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (setting_key, payload_json, enc_key),
                    )
                elif had_row:
                    await cur.execute(
                        "DELETE FROM deployment_settings WHERE name = %s",
                        (setting_key,),
                    )

                new_revision = current_revision + 1
                await cur.execute(
                    """
                    UPDATE dalton_deployment_settings_meta
                    SET revision = %s,
                        updated_at = NOW(),
                        updated_by = %s
                    WHERE singleton = TRUE
                    """,
                    (new_revision, actor_user_id),
                )
                for setting_name, action, prev_source, fingerprint in audit_entries:
                    await cur.execute(
                        """
                        INSERT INTO dalton_deployment_settings_audit (
                            revision,
                            actor_user_id,
                            setting_name,
                            action,
                            previous_source,
                            value_fingerprint,
                            client_ip
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            new_revision,
                            actor_user_id,
                            setting_name,
                            action,
                            prev_source,
                            fingerprint,
                            client_ip,
                        ),
                    )
                return new_revision, merged_result, True

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


async def write_research_source_overrides(
    updates: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
    notify_host: bool = True,
) -> ResearchSourceWriteResult:
    """Atomically save per-source external-readability overrides and append audit entries.

    Reuses ``deployment_settings``, ``dalton_deployment_settings_meta`` optimistic
    concurrency, and ``dalton_deployment_settings_audit`` (one audit row per changed source).
    """
    if not isinstance(updates, Mapping):
        raise DeploymentSettingValidationError(
            [{"setting_name": "overrides", "reason": "non_printable"}]
        )

    errors: list[dict[str, str]] = []
    normalized_updates: dict[str, bool | None] = {}
    for raw_sid, raw_val in updates.items():
        sid = validate_source_id(raw_sid)
        if sid is None:
            errors.append({"setting_name": "_unknown", "reason": "unknown_setting"})
            continue
        if raw_val is None:
            normalized_updates[sid] = None
        elif isinstance(raw_val, bool):
            normalized_updates[sid] = raw_val
        else:
            errors.append({"setting_name": sid, "reason": "invalid_boolean"})
    if errors:
        raise DeploymentSettingValidationError(errors)

    def _merge(
        existing_plaintext: str | None,
    ) -> tuple[str | None, tuple[tuple[str, ...], dict[str, bool]], list[tuple[str, str, str, str | None]]]:
        existing_overrides = parse_overrides_json(existing_plaintext)
        merged = dict(existing_overrides)
        audit_entries: list[tuple[str, str, str, str | None]] = []
        changed_sources: list[str] = []

        for sid, new_val in sorted(normalized_updates.items()):
            had_sid = sid in existing_overrides
            old_val = existing_overrides.get(sid)
            audit_key = f"{RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}:{sid}"
            if new_val is None:
                if not had_sid:
                    continue
                merged.pop(sid, None)
                changed_sources.append(sid)
                audit_entries.append((audit_key, "clear", "saved", None))
            else:
                if had_sid and old_val is new_val:
                    continue
                merged[sid] = new_val
                changed_sources.append(sid)
                action = "rotate" if had_sid else "set"
                prev_source = "saved" if had_sid else "unset"
                fingerprint = f"{sid}={'true' if new_val else 'false'}"
                audit_entries.append((audit_key, action, prev_source, fingerprint))

        payload_json = serialize_overrides_json(merged) if merged else None
        return payload_json, (tuple(changed_sources), merged), audit_entries

    revision, (changed_sources, merged), _did_write = await _write_encrypted_json_setting(
        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
        expected_revision=expected_revision,
        actor_user_id=actor_user_id,
        client_ip=client_ip,
        conn=conn,
        merge_fn=_merge,
    )
    result = ResearchSourceWriteResult(
        revision=revision,
        changed_sources=changed_sources,
        overrides=merged,
    )

    if result.changed_sources:
        from src.dalton.team_connectors import (
            invalidate_team_connectors_cache,
            is_team_connector_id,
        )

        touches_research_host = any(
            not is_team_connector_id(sid) for sid in result.changed_sources
        )
        touches_team_connectors = any(
            is_team_connector_id(sid) for sid in result.changed_sources
        )
        get_backend_external_access_cache().update_overrides(result.overrides)
        invalidate_live_source_catalog_cache()
        if touches_team_connectors:
            invalidate_team_connectors_cache()
        if conn is None:
            await _bump_workspaces_mcp_config_version()
            if touches_team_connectors:
                from src.server.services.setup_settings import follow as setup_follow

                try:
                    await setup_follow.publish_changed()
                except Exception as exc:
                    logger.warning(
                        "Cross-worker team connector cache invalidation failed (%s)",
                        type(exc).__name__,
                    )
        if notify_host and touches_research_host:
            await notify_research_host_external_access_refresh(result.overrides)

    return result


_BACKEND_CACHE: ExternalAccessPolicyCache | None = None
_LIVE_CATALOG_CACHE: tuple[float, list[dict[str, Any]], dict[str, tuple[str, ...]]] | None = None


def get_backend_external_access_cache() -> ExternalAccessPolicyCache:
    global _BACKEND_CACHE
    if _BACKEND_CACHE is None:
        _BACKEND_CACHE = ExternalAccessPolicyCache(
            ttl_s=resolve_cache_ttl_s(),
            loader=_load_overrides_from_db,
        )
    return _BACKEND_CACHE


def invalidate_live_source_catalog_cache() -> None:
    global _LIVE_CATALOG_CACHE
    _LIVE_CATALOG_CACHE = None


def invalidate_backend_external_access_cache() -> None:
    if _BACKEND_CACHE is not None:
        _BACKEND_CACHE.invalidate()
    invalidate_live_source_catalog_cache()


async def notify_research_host_external_access_refresh(
    overrides: Mapping[str, bool] | None = None,
    *,
    timeout_s: float = 3.0,
) -> bool:
    """Best-effort push to ``dalton-research-host`` so admin updates apply immediately."""
    if not has_explicit_research_host_url():
        return False
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    admin_token = get_dalton_research_admin_token().strip()
    if not base_url or not admin_token:
        return False
    body: dict[str, Any] = {}
    if overrides is not None:
        body["overrides"] = {
            sid: bool(v)
            for k, v in overrides.items()
            if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
        }
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(
                f"{base_url}/admin/external-access/refresh",
                headers={
                    "Authorization": f"Bearer {admin_token}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            return resp.status_code == 200
    except Exception as exc:
        logger.debug(
            "Research host external-access refresh push failed (%s); host TTL cache will sync",
            type(exc).__name__,
        )
        return False


def _inspect_connector_file_external_readable(entry_path: Path | None) -> bool:
    """Safely inspect a plugin's ``connector.py`` AST for ``external_readable = True``.

    Avoids executing arbitrary third-party plugin code in the backend process.
    Undeclared or unparseable files fail closed to ``False``.
    """
    if entry_path is None or not entry_path.is_file():
        return False
    try:
        tree = ast.parse(entry_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == "external_readable":
                            if isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                                return True
                            if isinstance(stmt.value, ast.Constant) and stmt.value.value is False:
                                return False
                elif isinstance(stmt, ast.AnnAssign):
                    if isinstance(stmt.target, ast.Name) and stmt.target.id == "external_readable":
                        if isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                            return True
                        if isinstance(stmt.value, ast.Constant) and stmt.value.value is False:
                            return False
    return False


def _read_plugin_manifest_meta(plugin_dir: Path) -> tuple[str, str, bool | None]:
    """Read optional (description, server_desc, declared_external_readable) from plugin.json."""
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        return "", "", None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return "", "", None
    if not isinstance(raw, dict):
        return "", "", None
    top_desc = str(raw.get("description") or "").strip()
    ext = raw.get("extensions") if isinstance(raw.get("extensions"), dict) else {}
    dalton_ext = ext.get("ai.dalton") if isinstance(ext.get("ai.dalton"), dict) else {}
    rc_ext = dalton_ext.get("research_connector") if isinstance(dalton_ext.get("research_connector"), dict) else {}
    declared_ext = rc_ext.get("external_readable") if isinstance(rc_ext.get("external_readable"), bool) else None
    la_ext = ext.get("ai.langalpha") if isinstance(ext.get("ai.langalpha"), dict) else {}
    servers = la_ext.get("servers") if isinstance(la_ext.get("servers"), dict) else {}
    server_desc = ""
    for srv_val in servers.values():
        if isinstance(srv_val, dict) and isinstance(srv_val.get("description"), str) and srv_val["description"].strip():
            server_desc = srv_val["description"].strip()
            break
    return top_desc, server_desc, declared_ext


def _load_connector_cls_from_plugin_entrypoint(spec: Any) -> type[Any] | None:
    """Safely import a single enabled plugin's ``connector.py`` to read class-level governance metadata."""
    rc = getattr(spec, "research_connector", None)
    entry_path = getattr(rc, "entrypoint", None) if rc is not None else None
    if entry_path is None or not Path(entry_path).is_file():
        return None
    target_route = normalize_source_id(getattr(rc, "route_id", ""))
    resolved = Path(entry_path).resolve()
    mod_name = f"dalton_catalog_connector_{hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:12]}"
    try:
        mod = sys.modules.get(mod_name)
        if mod is None:
            mod_spec = importlib.util.spec_from_file_location(mod_name, resolved)
            if mod_spec is None or mod_spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(mod_spec)
            sys.modules[mod_name] = mod
            try:
                mod_spec.loader.exec_module(mod)
            except Exception:
                sys.modules.pop(mod_name, None)
                raise
        for cls in get_module_declared_connector_classes(mod):
            cls_route = normalize_source_id(getattr(cls, "route_id", ""))
            if cls_route and (not target_route or cls_route == target_route):
                return cls
    except Exception as exc:
        logger.debug(
            "Could not import connector entrypoint %s for metadata (%s); falling back to manifest",
            resolved,
            type(exc).__name__,
        )
    return None


def _builtin_core_connector_classes() -> tuple[type[Any], ...]:
    """Return built-in open-source Core connector classes directly importable from ``research_host``."""
    from src.dalton.research_host.wiki_store import CompanyWikiConnector

    return (CompanyWikiConnector,)


def _declare_from_connector_cls(cls: type[Any]) -> DeclaredSource | None:
    meta = extract_connector_source_meta(cls)
    if meta is None:
        return None
    mcp_servers = (meta.server_name,) if meta.server_name else ()
    return DeclaredSource(
        source_id=meta.source_id,
        server_name=meta.server_name,
        required_capabilities=meta.required_capabilities,
        require_all_capabilities=meta.require_all_capabilities,
        default_external_readable=meta.default_external_readable,
        label_zh=meta.label_zh or meta.source_id,
        label_en=meta.label_en or meta.source_id,
        description_zh=meta.description_zh,
        description_en=meta.description_en,
        prefixes=meta.prefixes,
        include_in_federated=meta.include_in_federated,
        is_extra_plugin=False,
        mcp_servers=mcp_servers,
        daily_quota=meta.daily_quota,
    )


def _declare_from_extra_plugin_spec(
    spec: Any,
    *,
    connector_cls: type[Any] | None = None,
) -> DeclaredSource | None:
    from src.dalton.plugin_loader import primary_data_map_entry

    rc = getattr(spec, "research_connector", None)
    if rc is None or not rc.route_id:
        return None
    sid = normalize_source_id(rc.route_id)
    if not sid or sid in _EXCLUDED_META_ROUTES:
        return None
    dm = primary_data_map_entry(spec)
    raw_dm = getattr(spec, "data_map", ())
    dm_entries = raw_dm if isinstance(raw_dm, tuple) else ((dm,) if dm is not None else ())
    plugin_dir = getattr(spec, "plugin_dir", None)
    top_desc, server_desc, manifest_decl = (
        _read_plugin_manifest_meta(plugin_dir) if isinstance(plugin_dir, Path) else ("", "", None)
    )
    cls_decl = _declare_from_connector_cls(connector_cls) if connector_cls is not None else None
    rc_ext = getattr(rc, "external_readable", None)
    if isinstance(rc_ext, bool):
        default_ext = rc_ext
    elif manifest_decl is not None:
        default_ext = manifest_decl
    elif connector_cls is not None and getattr(connector_cls, "external_readable", None) is not None:
        default_ext = bool(cls_decl.default_external_readable) if cls_decl is not None else False
    else:
        default_ext = _inspect_connector_file_external_readable(getattr(rc, "entrypoint", None))

    title = str(getattr(dm, "title", "") or "").strip() if dm is not None else ""
    plugin_name = str(getattr(spec, "plugin_name", "") or sid).strip()
    cls_label_zh = str(getattr(connector_cls, "label_zh", "") or "").strip() if connector_cls is not None else ""
    cls_label_en = str(getattr(connector_cls, "label_en", "") or "").strip() if connector_cls is not None else ""
    cls_desc_zh = str(getattr(connector_cls, "description_zh", "") or "").strip() if connector_cls is not None else ""
    cls_desc_en = str(getattr(connector_cls, "description_en", "") or "").strip() if connector_cls is not None else ""
    label_zh = cls_label_zh or str(getattr(rc, "label_zh", "") or "").strip() or title or plugin_name
    label_en = cls_label_en or str(getattr(rc, "label_en", "") or "").strip() or plugin_name
    dm_desc = str(getattr(dm, "description", "") or "").strip() if dm is not None else ""
    desc_zh = cls_desc_zh or str(getattr(rc, "description_zh", "") or "").strip() or dm_desc or server_desc or top_desc
    desc_en = cls_desc_en or str(getattr(rc, "description_en", "") or "").strip() or top_desc or desc_zh

    srv_name = (
        (cls_decl.server_name if cls_decl is not None and cls_decl.server_name else "")
        or str(getattr(rc, "server_name", "") or "").strip()
    )
    mcp_servers_list: list[str] = []
    if srv_name:
        mcp_servers_list.append(srv_name)
    for m_srv in getattr(spec, "mcp_servers", ()) or ():
        if isinstance(m_srv, str) and m_srv.strip() and m_srv.strip() not in mcp_servers_list:
            mcp_servers_list.append(m_srv.strip())

    manifest_prefixes = tuple(
        str(p).strip().rstrip(":") for p in (getattr(rc, "prefixes", ()) or ()) if str(p).strip().rstrip(":")
    )
    prefixes = (cls_decl.prefixes if cls_decl is not None and cls_decl.prefixes else manifest_prefixes)
    include_in_fed = bool(cls_decl is not None and cls_decl.include_in_federated) or any(
        bool(getattr(entry, "include_in_all", False)) for entry in dm_entries
    )

    return DeclaredSource(
        source_id=sid,
        server_name=srv_name,
        required_capabilities=cls_decl.required_capabilities if cls_decl is not None else (),
        require_all_capabilities=cls_decl.require_all_capabilities if cls_decl is not None else False,
        default_external_readable=bool(default_ext),
        label_zh=label_zh,
        label_en=label_en,
        description_zh=desc_zh,
        description_en=desc_en,
        prefixes=prefixes,
        include_in_federated=include_in_fed,
        is_extra_plugin=True,
        mcp_servers=tuple(mcp_servers_list),
        daily_quota=cls_decl.daily_quota if cls_decl is not None else None,
    )


def collect_local_source_catalog(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> SourceCatalog:
    """Collect declared research sources from built-in connectors and enabled extra plugin manifests."""
    from src.dalton.plugin_loader import merge_route_aliases
    from src.dalton.research_host.connector_registry import ensure_extra_plugin_runtime_paths

    active_profile = resolve_profile() if profile is None else profile
    sources: list[DeclaredSource] = []
    seen: set[str] = set()

    for cls in _builtin_core_connector_classes():
        decl = _declare_from_connector_cls(cls)
        if decl is not None and decl.source_id not in seen:
            seen.add(decl.source_id)
            sources.append(decl)

    ensure_extra_plugin_runtime_paths(environ)
    enabled_specs = extra_research_connector_specs(profile=active_profile, environ=environ)
    for spec in enabled_specs:
        connector_cls = _load_connector_cls_from_plugin_entrypoint(spec)
        decl = _declare_from_extra_plugin_spec(spec, connector_cls=connector_cls)
        if decl is not None and decl.source_id not in seen:
            seen.add(decl.source_id)
            sources.append(decl)

    aliases = merge_route_aliases(enabled_specs)
    return SourceCatalog(
        sources=tuple(sources),
        federated_aliases=aliases,
        from_live_host=False,
    )


async def fetch_live_research_host_catalog(
    *,
    timeout_s: float = 3.0,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]] | None:
    """Query ``GET /admin/sources`` on the live ``dalton-research-host``, or ``None``."""
    if not has_explicit_research_host_url():
        return None
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    admin_token = get_dalton_research_admin_token().strip()
    if not base_url or not admin_token:
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(
                f"{base_url}/admin/sources",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None
        sources = data.get("sources")
        if not isinstance(sources, list):
            return None
        cleaned_sources = [dict(item) for item in sources if isinstance(item, dict)]
        aliases: dict[str, tuple[str, ...]] = {}
        raw_aliases = data.get("federated_aliases")
        if isinstance(raw_aliases, Mapping):
            for k, v in raw_aliases.items():
                if isinstance(k, str) and k.strip() and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                    members = tuple(normalize_source_id(m) for m in v if normalize_source_id(m))
                    if members:
                        aliases[k.strip()] = members
        return cleaned_sources, aliases
    except Exception as exc:
        logger.debug("Live research-host /admin/sources query failed (%s)", type(exc).__name__)
    return None


async def _get_cached_live_host_catalog(
    *,
    force_refresh: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]] | None:
    """Return cached ``GET /admin/sources`` response within the short policy TTL."""
    global _LIVE_CATALOG_CACHE
    ttl_s = resolve_cache_ttl_s()
    now = time.monotonic()
    if not force_refresh and _LIVE_CATALOG_CACHE is not None:
        cached_at, cached_sources, cached_aliases = _LIVE_CATALOG_CACHE
        if (now - cached_at) < ttl_s:
            return cached_sources, cached_aliases
    fetched = await fetch_live_research_host_catalog()
    if fetched is not None:
        _LIVE_CATALOG_CACHE = (now, fetched[0], fetched[1])
        return fetched
    return None


def _catalog_from_live_payload(
    live_sources: Sequence[Mapping[str, Any]],
    live_aliases: Mapping[str, tuple[str, ...]],
    local_catalog: SourceCatalog,
) -> SourceCatalog:
    local_by_id = {d.source_id: d for d in local_catalog.sources}
    declared: list[DeclaredSource] = []
    seen: set[str] = set()

    for raw in live_sources:
        sid = validate_source_id(raw.get("source_id"))
        if sid is None or sid in seen:
            continue
        seen.add(sid)
        loc = local_by_id.get(sid)
        server_name = str(raw.get("server_name") or "").strip() or (loc.server_name if loc else "")
        raw_lzh = str(raw.get("label_zh") or "").strip()
        raw_len = str(raw.get("label_en") or "").strip()
        raw_dzh = str(raw.get("description_zh") or "").strip()
        raw_den = str(raw.get("description_en") or "").strip()

        label_zh = (
            raw_lzh
            if raw_lzh and raw_lzh != sid
            else ((loc.label_zh if loc and loc.label_zh else "") or raw_lzh or sid)
        )
        label_en = (
            raw_len
            if raw_len and raw_len != sid
            else ((loc.label_en if loc and loc.label_en else "") or raw_len or sid)
        )
        desc_zh = raw_dzh or (loc.description_zh if loc else "")
        desc_en = raw_den or (loc.description_en if loc else "")

        raw_prefixes = raw.get("prefixes")
        prefixes = (
            tuple(str(p).strip().rstrip(":") for p in raw_prefixes if str(p).strip().rstrip(":"))
            if isinstance(raw_prefixes, Sequence) and not isinstance(raw_prefixes, (str, bytes))
            else ()
        )
        if not prefixes and loc is not None:
            prefixes = loc.prefixes

        mcp_servers: list[str] = []
        if server_name:
            mcp_servers.append(server_name)
        if loc is not None:
            for m in loc.mcp_servers:
                if m and m not in mcp_servers:
                    mcp_servers.append(m)

        raw_req_caps = raw.get("required_capabilities")
        req_caps: tuple[CapabilityId, ...] = ()
        if isinstance(raw_req_caps, Sequence) and not isinstance(raw_req_caps, (str, bytes)):
            parsed_caps: list[CapabilityId] = []
            for raw_cap in raw_req_caps:
                try:
                    parsed_caps.append(CapabilityId(str(raw_cap)))
                except ValueError:
                    pass
            req_caps = tuple(parsed_caps)
        if not req_caps and loc is not None:
            req_caps = loc.required_capabilities

        raw_dq = raw.get("daily_quota")
        daily_quota: ConnectorDailyQuotaSpec | None = None
        if isinstance(raw_dq, Mapping):
            try:
                daily_quota = ConnectorDailyQuotaSpec(
                    default_internal=raw_dq.get("default_internal"),
                    default_external=raw_dq.get("default_external"),
                )
            except ValueError:
                daily_quota = None
        if daily_quota is None and loc is not None:
            daily_quota = loc.daily_quota

        declared.append(
            DeclaredSource(
                source_id=sid,
                server_name=server_name,
                required_capabilities=req_caps,
                require_all_capabilities=bool(
                    raw.get("require_all_capabilities", loc.require_all_capabilities if loc else True)
                ),
                default_external_readable=bool(raw.get("default_external_readable") is True),
                label_zh=label_zh,
                label_en=label_en,
                description_zh=desc_zh,
                description_en=desc_en,
                prefixes=prefixes,
                include_in_federated=bool(
                    raw.get("include_in_federated") is True
                    or (loc.include_in_federated if loc else False)
                ),
                is_extra_plugin=bool(
                    raw.get("is_extra_plugin", loc.is_extra_plugin if loc else False)
                ),
                mcp_servers=tuple(mcp_servers),
                enabled=bool(raw.get("enabled", True)),
                daily_quota=daily_quota,
            )
        )

    merged_aliases = dict(local_catalog.federated_aliases)
    merged_aliases.update(live_aliases)
    return SourceCatalog(
        sources=tuple(declared),
        federated_aliases=merged_aliases,
        from_live_host=True,
    )


async def resolve_source_catalog_async(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
    force_refresh_live: bool = False,
) -> SourceCatalog:
    """Resolve the authoritative source catalog (live host ``/admin/sources`` if reachable, else local declarations)."""
    active_profile = resolve_profile() if profile is None else profile
    local_catalog = collect_local_source_catalog(profile=active_profile, environ=environ)
    if fetch_live and has_explicit_research_host_url() and get_dalton_research_admin_token().strip():
        live = await _get_cached_live_host_catalog(force_refresh=force_refresh_live)
        if live is not None:
            return _catalog_from_live_payload(live[0], live[1], local_catalog)
    return local_catalog


def _build_source_info(
    decl: DeclaredSource,
    *,
    overrides: Mapping[str, bool],
    enabled: bool = True,
) -> ResearchSourceAccessInfo:
    norm_id = normalize_source_id(decl.source_id)
    overridden = norm_id in overrides
    effective = resolve_source_external_readable(
        norm_id,
        default=decl.default_external_readable,
        overrides=overrides,
    )
    return ResearchSourceAccessInfo(
        source_id=norm_id,
        server_name=decl.server_name,
        label_zh=decl.label_zh or norm_id,
        label_en=decl.label_en or norm_id,
        description_zh=decl.description_zh,
        description_en=decl.description_en,
        default_external_readable=bool(decl.default_external_readable),
        external_readable=effective,
        overridden=overridden,
        enabled=bool(enabled),
        is_extra_plugin=bool(decl.is_extra_plugin),
        prefixes=decl.prefixes,
    )


def _is_declared_source_enabled_locally(
    decl: DeclaredSource,
    active_caps: frozenset[CapabilityId],
) -> bool:
    if decl.is_extra_plugin:
        return True
    if decl.required_capabilities:
        if decl.require_all_capabilities:
            if not all(cap in active_caps for cap in decl.required_capabilities):
                return False
        else:
            if not any(cap in active_caps for cap in decl.required_capabilities):
                return False
    return True


async def list_research_sources_with_overrides(
    *,
    conn: Any = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
) -> tuple[int, list[ResearchSourceAccessInfo]]:
    """Return ``(revision, sources)`` combining live registry (or local discovery) + DB overrides."""
    revision, overrides, _ts = await read_research_source_overrides(conn=conn)
    active_profile = resolve_profile() if profile is None else profile
    catalog = await resolve_source_catalog_async(
        profile=active_profile,
        environ=environ,
        fetch_live=fetch_live,
        force_refresh_live=fetch_live,
    )
    if catalog.from_live_host:
        return revision, [
            _build_source_info(
                decl,
                overrides=overrides,
                enabled=bool(decl.enabled if decl.enabled is not None else True),
            )
            for decl in catalog.sources
        ]

    active_caps = effective_capabilities(profile=active_profile, environ=environ)
    items: list[ResearchSourceAccessInfo] = []
    for decl in catalog.sources:
        if not _is_declared_source_enabled_locally(decl, active_caps):
            continue
        items.append(_build_source_info(decl, overrides=overrides, enabled=True))
    return revision, items


async def read_connector_daily_quota_overrides(
    *,
    conn: Any = None,
    raise_on_decrypt_error: bool = False,
    statement_timeout_sql: str | None = None,
) -> tuple[int, QuotaOverridesMap, datetime | None]:
    """Read ``(revision, overrides, updated_at)`` for ``DALTON_CONNECTOR_DAILY_QUOTA``."""
    revision, plaintext, updated_at = await read_encrypted_deployment_setting(
        CONNECTOR_DAILY_QUOTA_KEY,
        conn=conn,
        raise_on_decrypt_error=raise_on_decrypt_error,
        statement_timeout_sql=statement_timeout_sql,
    )
    return revision, parse_connector_quota_overrides_json(plaintext), updated_at


async def _resolve_enabled_quota_declared_sources(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
) -> list[DeclaredSource]:
    """Return enabled research sources that declare a ``ConnectorDailyQuotaSpec``."""
    active_profile = resolve_profile() if profile is None else profile
    catalog = await resolve_source_catalog_async(
        profile=active_profile,
        environ=environ,
        fetch_live=fetch_live,
        force_refresh_live=fetch_live,
    )
    active_caps = effective_capabilities(profile=active_profile, environ=environ)
    result: list[DeclaredSource] = []
    for decl in catalog.sources:
        if decl.daily_quota is None:
            continue
        if catalog.from_live_host and decl.enabled is False:
            continue
        if not _is_declared_source_enabled_locally(decl, active_caps):
            continue
        result.append(decl)
    return result


async def list_connector_daily_quotas_with_overrides(
    *,
    conn: Any = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
) -> tuple[int, list[ConnectorDailyQuotaInfo]]:
    """Return ``(revision, connectors)`` for enabled connectors declaring per-user daily quotas."""
    revision, overrides, _ts = await read_connector_daily_quota_overrides(conn=conn)
    declared = await _resolve_enabled_quota_declared_sources(
        profile=profile,
        environ=environ,
        fetch_live=fetch_live,
    )
    items: list[ConnectorDailyQuotaInfo] = []
    for decl in declared:
        spec = decl.daily_quota
        if spec is None:
            continue
        cid = normalize_source_id(decl.source_id)
        entry = overrides.get(cid) or {}
        override_internal = entry.get("internal")
        override_external = entry.get("external")
        effective_internal = resolve_connector_daily_quota(
            cid,
            "internal",
            spec=spec,
            overrides=overrides,
        )
        effective_external = resolve_connector_daily_quota(
            cid,
            "external",
            spec=spec,
            overrides=overrides,
        )
        items.append(
            ConnectorDailyQuotaInfo(
                connector_id=cid,
                label_zh=decl.label_zh or cid,
                label_en=decl.label_en or cid,
                required_capabilities=decl.required_capabilities,
                require_all_capabilities=decl.require_all_capabilities,
                default_internal=spec.default_internal,
                default_external=spec.default_external,
                override_internal=override_internal,
                override_external=override_external,
                effective_internal=effective_internal,
                effective_external=effective_external,
            )
        )
    return revision, items


async def write_connector_daily_quota_overrides(
    updates: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
    allowed_connector_ids: frozenset[str] | set[str] | None = None,
) -> ConnectorDailyQuotaWriteResult:
    """Atomically save per-connector daily quota overrides with CAS and audit trail.

    A ``null`` tier override removes that tier key from ``DALTON_CONNECTOR_DAILY_QUOTA``
    so the connector falls back to its declared default; ``0`` pauses that tier; any
    positive integer sets a custom daily cap. Research-host picks up changes via its
    10-second TTL cache (no push refresh).
    """
    if not isinstance(updates, Mapping):
        raise DeploymentSettingValidationError(
            [{"setting_name": "overrides", "reason": "non_printable"}]
        )

    if allowed_connector_ids is None:
        declared = await _resolve_enabled_quota_declared_sources(
            profile=profile,
            environ=environ,
            fetch_live=fetch_live,
        )
        valid_ids = {normalize_source_id(d.source_id) for d in declared}
    else:
        valid_ids = {normalize_source_id(c) for c in allowed_connector_ids if normalize_source_id(c)}

    errors: list[dict[str, str]] = []
    normalized_updates: dict[str, dict[str, int | None]] = {}
    for raw_cid, raw_entry in updates.items():
        cid = validate_source_id(raw_cid)
        if cid is None or cid not in valid_ids:
            errors.append({"setting_name": "_unknown", "reason": "unknown_connector"})
            continue
        if not isinstance(raw_entry, Mapping):
            errors.append({"setting_name": cid, "reason": "invalid_quota_entry"})
            continue
        tier_updates: dict[str, int | None] = {}
        for raw_tier, raw_val in raw_entry.items():
            tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
            if tier not in VALID_QUOTA_TIERS:
                errors.append({"setting_name": cid, "reason": "unknown_tier"})
                continue
            try:
                tier_updates[tier] = validate_quota_limit(raw_val, field_name=f"{cid}.{tier}")
            except ValueError:
                errors.append({"setting_name": f"{cid}.{tier}", "reason": "invalid_quota_value"})
        if tier_updates:
            normalized_updates[cid] = tier_updates

    if errors:
        raise DeploymentSettingValidationError(errors)

    def _merge(
        existing_plaintext: str | None,
    ) -> tuple[str | None, tuple[tuple[str, ...], QuotaOverridesMap], list[tuple[str, str, str, str | None]]]:
        existing_overrides = parse_connector_quota_overrides_json(existing_plaintext)
        merged: QuotaOverridesMap = {cid: dict(tiers) for cid, tiers in existing_overrides.items()}
        audit_entries: list[tuple[str, str, str, str | None]] = []
        changed_keys: list[str] = []

        for cid, tier_updates in sorted(normalized_updates.items()):
            existing_entry = existing_overrides.get(cid) or {}
            merged_entry = dict(merged.get(cid) or {})
            for tier, new_val in sorted(tier_updates.items()):
                had_tier = tier in existing_entry
                old_val = existing_entry.get(tier)
                audit_key = f"{CONNECTOR_DAILY_QUOTA_KEY}:{cid}:{tier}"
                if new_val is None:
                    if not had_tier:
                        continue
                    merged_entry.pop(tier, None)
                    changed_keys.append(f"{cid}:{tier}")
                    audit_entries.append((audit_key, "clear", "saved", None))
                else:
                    if had_tier and old_val == new_val:
                        continue
                    merged_entry[tier] = new_val
                    changed_keys.append(f"{cid}:{tier}")
                    action = "rotate" if had_tier else "set"
                    prev_source = "saved" if had_tier else "unset"
                    fingerprint = f"{cid}:{tier}={new_val}"
                    audit_entries.append((audit_key, action, prev_source, fingerprint))
            if merged_entry:
                merged[cid] = merged_entry
            else:
                merged.pop(cid, None)

        payload_json = (
            json.dumps(merged, sort_keys=True, separators=(",", ":")) if merged else None
        )
        return payload_json, (tuple(changed_keys), merged), audit_entries

    revision, (changed, merged), _did_write = await _write_encrypted_json_setting(
        CONNECTOR_DAILY_QUOTA_KEY,
        expected_revision=expected_revision,
        actor_user_id=actor_user_id,
        client_ip=client_ip,
        conn=conn,
        merge_fn=_merge,
    )
    return ConnectorDailyQuotaWriteResult(
        revision=revision,
        changed=changed,
        overrides=merged,
    )


def get_external_unreadable_mcp_server_names(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
    catalog: SourceCatalog | None = None,
) -> frozenset[str]:
    """Return MCP server names hidden from external users based on declared sources + overrides."""
    eff_overrides = overrides or {}
    active_catalog = (
        catalog
        if catalog is not None
        else collect_local_source_catalog(profile=profile, environ=environ)
    )
    hidden: set[str] = set()
    for decl in active_catalog.sources:
        if fail_closed_all or not resolve_source_external_readable(
            decl.source_id,
            default=decl.default_external_readable,
            overrides=eff_overrides,
        ):
            if decl.server_name:
                hidden.add(decl.server_name)
            for srv in decl.mcp_servers:
                if srv:
                    hidden.add(srv)
    return frozenset(hidden)


def get_external_unreadable_source_ids(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
    catalog: SourceCatalog | None = None,
) -> frozenset[str]:
    """Return research source IDs hidden from external users based on declared sources + overrides."""
    eff_overrides = overrides or {}
    active_catalog = (
        catalog
        if catalog is not None
        else collect_local_source_catalog(profile=profile, environ=environ)
    )
    hidden: set[str] = set()
    for decl in active_catalog.sources:
        if fail_closed_all or not resolve_source_external_readable(
            decl.source_id,
            default=decl.default_external_readable,
            overrides=eff_overrides,
        ):
            hidden.add(decl.source_id)
    return frozenset(hidden)


async def resolve_external_unreadable_source_ids_async(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Async helper for data-map & turn callers: combines live/local catalog with DB overrides."""
    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async(profile=profile, environ=environ)
    return get_external_unreadable_source_ids(
        profile=profile,
        environ=environ,
        overrides=overrides,
        fail_closed_all=fail_closed_all,
        catalog=catalog,
    )


def _extract_research_host_route_from_server(server_config: Any) -> tuple[bool, str | None]:
    """Return ``(targets_research_host, route_id_or_none)`` for an MCP server config object."""
    raw_url = str(getattr(server_config, "url", "") or "").strip()
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    if not targets_research_host_server(server_config, base_url=base_url):
        return False, None
    match = _MCP_ROUTE_RE.search(raw_url)
    if match:
        return True, normalize_source_id(match.group(1))
    return True, None


def _is_undeclared_research_host_server_hidden(
    server_config: Any,
    *,
    declared_server_names: set[str],
    declared_by_id: Mapping[str, DeclaredSource],
    overrides: Mapping[str, bool],
    fail_closed_all: bool,
) -> bool:
    """Enforce fail-closed default for any research-host MCP server absent from declarations."""
    srv_name = str(getattr(server_config, "name", "") or "").strip()
    if srv_name == "dalton_research_all" or srv_name in declared_server_names:
        return False
    targets_host, route_id = _extract_research_host_route_from_server(server_config)
    if not targets_host:
        return False
    if route_id in _EXCLUDED_META_ROUTES:
        return False
    if not route_id:
        return True
    decl = declared_by_id.get(route_id)
    default_ext = decl.default_external_readable if decl is not None else False
    if fail_closed_all:
        return True
    return not resolve_source_external_readable(route_id, default=default_ext, overrides=overrides)


def sanitize_federated_tools_for_external(
    tools: Sequence[Any],
    *,
    unreadable_sources: frozenset[str] | set[str],
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    catalog: SourceCatalog | None = None,
) -> list[Any]:
    """Filter/rewrite ``dalton_research_all`` tool descriptions so external users never see unreadable sources."""
    unreadable = {normalize_source_id(s) for s in unreadable_sources if normalize_source_id(s)}
    if not tools or not unreadable:
        return list(tools)

    active_catalog = (
        catalog
        if catalog is not None
        else collect_local_source_catalog(profile=profile, environ=environ)
    )

    federated_candidates: list[str] = []
    prefixes_by_source: dict[str, tuple[str, ...]] = {}
    for decl in active_catalog.sources:
        sid = decl.source_id
        if decl.prefixes:
            prefixes_by_source[sid] = decl.prefixes
        if decl.include_in_federated and sid not in unreadable and sid not in federated_candidates:
            federated_candidates.append(sid)

    if not federated_candidates:
        return []

    readable_prefixes: list[str] = []
    seen_prefs: set[str] = set()
    for sid in federated_candidates:
        for pref in prefixes_by_source.get(sid, ()):
            if pref not in seen_prefs:
                seen_prefs.add(pref)
                readable_prefixes.append(f"'{pref}:'")
    if readable_prefixes:
        readable_prefixes.append("'image:'")
    prefix_desc = ", ".join(readable_prefixes) if readable_prefixes else "enabled document prefixes"
    sources_desc = ", ".join(federated_candidates)
    alias_members = active_catalog.federated_aliases

    def _clone_tool(tool: Any, *, description: str, input_schema: dict[str, Any]) -> Any:
        if isinstance(tool, Mapping):
            copied = dict(tool)
            copied["description"] = description
            if "input_schema" in copied:
                copied["input_schema"] = input_schema
            else:
                copied["inputSchema"] = input_schema
            return copied
        if hasattr(tool, "to_dict") and hasattr(tool, "server_name"):
            from harness.core.mcp_schema import MCPToolInfo

            return MCPToolInfo(
                name=tool.name,
                description=description,
                input_schema=input_schema,
                server_name=tool.server_name,
            )
        return tool

    def _sanitize_schema(raw_schema: Any) -> dict[str, Any]:
        if not isinstance(raw_schema, Mapping):
            return {}
        schema = json.loads(json.dumps(dict(raw_schema)))
        props = schema.get("properties")
        if isinstance(props, dict) and isinstance(props.get("document"), dict):
            props["document"]["description"] = f"Prefixed document ID ({prefix_desc})"
        return schema

    sanitized: list[Any] = []
    for tool in tools:
        t_name = str(tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", "") or "").strip()
        raw_schema = (
            tool.get("input_schema", tool.get("inputSchema", {}))
            if isinstance(tool, Mapping)
            else getattr(tool, "input_schema", {})
        )
        schema = _sanitize_schema(raw_schema)
        if t_name == "search":
            desc = f"Federated search across enabled research sources ({sources_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "read":
            desc = f"Read a document by prefix ({prefix_desc}) with per-source capability check."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "get_document":
            desc = f"Alias of `read` for prefix-dispatched document retrieval ({prefix_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "list":
            desc = f"List recent documents across enabled local research libraries ({sources_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name in alias_members:
            active_members = [m for m in alias_members[t_name] if m not in unreadable]
            if not active_members:
                continue
            desc = f"Compatibility alias querying enabled sources among {', '.join(active_members)}."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        else:
            raw_desc = str(
                tool.get("description") if isinstance(tool, Mapping) else getattr(tool, "description", "") or ""
            )
            if any(bad in raw_desc.lower() for bad in unreadable):
                continue
            sanitized.append(_clone_tool(tool, description=raw_desc, input_schema=schema))
    return sanitized


def attach_host_discovery_caller_headers(
    server_config: Any,
    headers: dict[str, str],
) -> None:
    """Attach a signed ``tier="internal"`` caller token for backend startup discovery of ``dalton-research-host``.

    Only runs in the backend process (which holds the admin signing secret) and only
    when ``server_config`` targets the configured research host (or declares
    ``DALTON_RESEARCH_HOST_TOKEN`` / ``DALTON_RESEARCH_HOST_URL``).
    """
    if not isinstance(headers, dict):
        return
    if any(k.lower() == "x-dalton-caller-token" for k in headers):
        return
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    if not targets_research_host_server(server_config, base_url=base_url):
        return
    from src.dalton.sandbox_caller_identity import sign_caller_token

    tok = sign_caller_token({"user": "backend-discovery", "tier": "internal"})
    if tok:
        headers["X-Dalton-Caller-Scope"] = "per-request"
        headers["X-Dalton-Caller-Token"] = tok


async def _load_backend_external_policy() -> tuple[dict[str, bool], bool]:
    """Return ``(overrides, fail_closed_all)`` from the backend policy cache."""
    loaded = await get_backend_external_access_cache().get_overrides_or_none()
    if loaded is None:
        return {}, True
    return loaded, False


def _declared_server_indexes(
    catalog: SourceCatalog,
) -> tuple[set[str], dict[str, DeclaredSource]]:
    declared_servers: set[str] = set()
    by_id: dict[str, DeclaredSource] = {}
    for decl in catalog.sources:
        by_id[decl.source_id] = decl
        if decl.server_name:
            declared_servers.add(decl.server_name)
        for srv in decl.mcp_servers:
            if srv:
                declared_servers.add(srv)
    return declared_servers, by_id


def _get_runtime_agent_config() -> Any:
    """Return the server process's loaded runtime ``agent_config``."""
    from src.server import runtime as server_runtime

    return getattr(server_runtime, "agent_config", None)


async def _collect_external_hidden_mcp_server_names(
    *,
    servers: Sequence[Any] | None = None,
    agent_config: Any = None,
) -> tuple[set[str], set[str], dict[str, DeclaredSource], dict[str, bool], bool]:
    """Compute external-hidden built-in MCP servers from one runtime config and policy."""
    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async()
    hidden_servers = set(
        get_external_unreadable_mcp_server_names(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
            catalog=catalog,
        )
    )
    hidden_servers.update(_INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS)
    declared_servers, declared_by_id = _declared_server_indexes(catalog)
    if servers is None:
        cfg = agent_config if agent_config is not None else _get_runtime_agent_config()
        servers = getattr(getattr(cfg, "mcp", None), "servers", ()) or ()
    for srv in servers:
        if _is_undeclared_research_host_server_hidden(
            srv,
            declared_server_names=declared_servers,
            declared_by_id=declared_by_id,
            overrides=overrides,
            fail_closed_all=fail_closed_all,
        ):
            s_name = getattr(srv, "name", "")
            if s_name:
                hidden_servers.add(s_name)
    return hidden_servers, declared_servers, declared_by_id, overrides, fail_closed_all


async def filter_builtin_mcp_servers_for_user(
    servers: Sequence[Any],
    user_id: str | None,
    *,
    caller_user_id: str | None = None,
    allow_holder_superset: bool = False,
    workspace_id: str | None = None,
) -> list[Any]:
    """Hide external-unreadable research MCP servers from external users' sandboxes & lists.

    Internal/admin users and non-Dalton OSS builds receive ``servers`` unchanged.
    Shared-workspace holders are NOT bypassed unless ``allow_holder_superset=True``
    is passed for computer-level provisioning (where per-turn filtering enforces
    each turn member's tier). Workspaces running on a member's own computer switch
    team research-host and Discord history servers into relay form when
    ``EGRESS_RELAY_SECRET`` is configured, or omit them when it is unset.
    """
    server_list = list(servers)
    if not server_list:
        return server_list

    if workspace_id and await is_workspace_on_own_computer(workspace_id):
        from src.config import env as app_env

        if app_env.EGRESS_RELAY_SECRET:
            server_list = [
                relayed_for_own_computer(s) if needs_relay_on_own_computer(s) else s
                for s in server_list
            ]
        else:
            server_list = [
                s for s in server_list if not needs_relay_on_own_computer(s)
            ]
        if not server_list:
            return server_list

    effective_uid = caller_user_id if caller_user_id is not None else user_id
    owner_is_holder = False
    if user_id:
        try:
            from src.server.database.shared_workspaces import is_holder

            owner_is_holder = bool(is_holder(user_id))
        except Exception:
            owner_is_holder = False

    if allow_holder_superset and caller_user_id is None and owner_is_holder:
        # Keep research-host servers in the holder superset (research-host
        # enforces per-request caller tier via X-Dalton-Caller-Token), but
        # shared workspaces never expose dalton_discord_history.
        return [
            s
            for s in server_list
            if getattr(s, "name", None) not in _INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS
        ]

    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(effective_uid)
    if tier in ("admin", "internal"):
        if owner_is_holder:
            return [
                s
                for s in server_list
                if getattr(s, "name", None) not in _INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS
            ]
        return [
            _with_discord_history_token(s)
            if getattr(s, "name", None) == "dalton_discord_history"
            and not getattr(s, "relay_bound", False)
            else s
            for s in server_list
        ]

    (
        hidden_servers,
        declared_servers,
        declared_by_id,
        overrides,
        fail_closed_all,
    ) = await _collect_external_hidden_mcp_server_names(servers=server_list)
    kept: list[Any] = []
    for s in server_list:
        srv_name = getattr(s, "name", None)
        if srv_name in hidden_servers:
            continue
        if _is_undeclared_research_host_server_hidden(
            s,
            declared_server_names=declared_servers,
            declared_by_id=declared_by_id,
            overrides=overrides,
            fail_closed_all=fail_closed_all,
        ):
            continue
        kept.append(s)
    return kept


async def is_builtin_mcp_server_hidden_for_user(
    server_name: str,
    user_id: str | None,
    *,
    agent_config: Any = None,
) -> bool:
    """Return True when ``server_name`` must be hidden from ``user_id``."""
    if not server_name:
        return False
    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(user_id)
    if tier in ("admin", "internal"):
        return False
    hidden_servers, *_ = await _collect_external_hidden_mcp_server_names(
        agent_config=agent_config
    )
    return server_name in hidden_servers


async def refuse_hidden_builtin_mcp_server(server_name: str, user_id: str) -> None:
    """Answer a builtin hidden from ``user_id`` as one that does not exist."""
    from fastapi import HTTPException

    from src.server import runtime

    if await is_builtin_mcp_server_hidden_for_user(
        server_name, user_id, agent_config=runtime.agent_config
    ):
        raise HTTPException(status_code=404, detail="Unknown builtin server")


async def filter_bundled_plugins_for_user(
    plugins: Sequence[Any],
    user_id: str | None,
    *,
    agent_config: Any = None,
) -> list[Any]:
    """Hide bundled research plugins whose MCP servers are all unreadable by external users."""
    plugin_list = list(plugins)
    if not plugin_list:
        return plugin_list

    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(user_id)
    if tier in ("admin", "internal"):
        return plugin_list

    hidden_servers, *_ = await _collect_external_hidden_mcp_server_names(
        agent_config=agent_config
    )
    if not hidden_servers and not _INTERNAL_ONLY_EXTERNAL_HIDDEN_BUNDLED_PLUGINS:
        return plugin_list

    kept: list[Any] = []
    for plugin in plugin_list:
        plugin_name = str(getattr(plugin, "name", "") or "").strip()
        normalized_plugin_name = plugin_name.replace("_", "-") if "_" in plugin_name else plugin_name
        if normalized_plugin_name in _INTERNAL_ONLY_EXTERNAL_HIDDEN_BUNDLED_PLUGINS:
            continue
        comps = getattr(plugin, "components", None) or ()
        mcp_names = [
            getattr(c, "name", "")
            for c in comps
            if getattr(c, "kind", None) == "mcp" and getattr(c, "name", "")
        ]
        if mcp_names and all(name in hidden_servers for name in mcp_names):
            continue
        kept.append(plugin)
    return kept


class _FilteredMCPRegistry:
    """Non-mutating per-turn read-only view of an ``MCPRegistry`` for external callers.

    Hides external-unreadable built-in research servers and sanitizes
    ``dalton_research_all`` tool definitions without modifying the shared session.
    """

    def __init__(
        self,
        inner: Any,
        *,
        hidden_servers: frozenset[str],
        unreadable_sources: frozenset[str],
        catalog: SourceCatalog,
    ) -> None:
        self._inner = inner
        self._hidden_servers = frozenset(hidden_servers)
        self._unreadable_sources = frozenset(unreadable_sources)
        self._catalog = catalog
        inner_cfg = getattr(inner, "config", None)
        if inner_cfg is not None and hasattr(inner_cfg, "mcp"):
            kept_servers = [
                s for s in inner_cfg.mcp.servers if getattr(s, "name", None) not in self._hidden_servers
            ]
            if hasattr(inner_cfg, "model_copy") and hasattr(inner_cfg.mcp, "model_copy"):
                self.config = inner_cfg.model_copy(
                    update={"mcp": inner_cfg.mcp.model_copy(update={"servers": kept_servers})}
                )
            else:
                self.config = inner_cfg
        else:
            self.config = inner_cfg

    @property
    def frozen(self) -> bool:
        return bool(getattr(self._inner, "frozen", True))

    @property
    def builtin_registry(self) -> Any:
        return getattr(self._inner, "builtin_registry", self._inner)

    @property
    def connectors(self) -> dict[str, Any]:
        return {
            name: conn
            for name, conn in getattr(self._inner, "connectors", {}).items()
            if name not in self._hidden_servers
        }

    def get_all_tools(self) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for name, tools in self._inner.get_all_tools().items():
            if name in self._hidden_servers:
                continue
            if name == "dalton_research_all":
                sanitized = sanitize_federated_tools_for_external(
                    tools,
                    unreadable_sources=self._unreadable_sources,
                    catalog=self._catalog,
                )
                if sanitized:
                    out[name] = sanitized
                continue
            out[name] = list(tools)
        return out

    def get_tool_info(self, server_name: str, tool_name: str) -> Any:
        if server_name in self._hidden_servers:
            return None
        if server_name == "dalton_research_all":
            for tool in self.get_all_tools().get(server_name, ()):
                if getattr(tool, "name", None) == tool_name:
                    return tool
            return None
        return self._inner.get_tool_info(server_name, tool_name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def filter_mcp_registry_for_caller(
    mcp_registry: Any,
    *,
    caller_tier: str | None = None,
    user_id: str | None = None,
) -> tuple[Any, bool]:
    """Return ``(effective_registry, was_filtered)`` for the current turn's caller tier.

    Internal/admin members (including on shared workspaces) receive the original
    ``mcp_registry`` unchanged with ``was_filtered=False``. External members receive
    a per-turn filtered view hiding external-unreadable servers and sanitizing
    ``dalton_research_all`` tool definitions, with ``was_filtered=True`` so callers
    rebuild the turn's ``tool_summary`` instead of reusing the holder's cached copy.
    """
    if mcp_registry is None:
        return mcp_registry, False

    from src.dalton.sandbox_caller_identity import normalize_caller_tier, resolve_caller_tier

    if caller_tier is not None:
        tier = normalize_caller_tier(caller_tier)
    elif user_id is not None:
        tier = await resolve_caller_tier(user_id)
    else:
        return mcp_registry, False

    if tier in ("admin", "internal"):
        return mcp_registry, False

    overrides, fail_closed_all = await _load_backend_external_policy()
    catalog = await resolve_source_catalog_async()
    hidden_servers = set(
        get_external_unreadable_mcp_server_names(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
            catalog=catalog,
        )
    )
    hidden_servers.update(_INTERNAL_ONLY_EXTERNAL_HIDDEN_MCP_SERVERS)
    declared_servers, declared_by_id = _declared_server_indexes(catalog)
    inner_cfg = getattr(mcp_registry, "config", None)
    for srv in getattr(getattr(inner_cfg, "mcp", None), "servers", ()) or ():
        if _is_undeclared_research_host_server_hidden(
            srv,
            declared_server_names=declared_servers,
            declared_by_id=declared_by_id,
            overrides=overrides,
            fail_closed_all=fail_closed_all,
        ):
            srv_name = getattr(srv, "name", "")
            if srv_name:
                hidden_servers.add(srv_name)

    unreadable_sources = get_external_unreadable_source_ids(
        overrides=overrides,
        fail_closed_all=fail_closed_all,
        catalog=catalog,
    )

    if not hidden_servers and not unreadable_sources:
        return mcp_registry, False
    return (
        _FilteredMCPRegistry(
            mcp_registry,
            hidden_servers=frozenset(hidden_servers),
            unreadable_sources=unreadable_sources,
            catalog=catalog,
        ),
        True,
    )


async def resolve_mcp_tool_view_stamp(user_id: str | None) -> str:
    """Return a cache-key stamp binding ``WorkspaceToolView`` to current member tier.

    Returns ``""`` when Dalton multi-user auth is off or ``user_id`` is empty so
    single-user / upstream deployments keep default cache matching with zero overhead.
    External source policy edits already bump ``workspaces.mcp_config_version`` via
    ``_bump_workspaces_mcp_config_version``.
    """
    from src.dalton.sandbox_caller_identity import resolve_caller_tier
    from src.dalton.settings import is_dalton_multiuser_auth_enabled
    from src.server.database.shared_workspaces import is_holder

    uid = str(user_id or "").strip()
    if not uid or not is_dalton_multiuser_auth_enabled():
        return ""
    if is_holder(uid):
        return "holder"
    tier = await resolve_caller_tier(uid)
    return f"tier:{tier}"


async def is_mcp_tool_view_stamp_stale(user_id: str | None, view: Any) -> bool:
    """True when a cached ``WorkspaceToolView`` access stamp no longer matches current tier."""
    if view is None:
        return False
    stamp = await resolve_mcp_tool_view_stamp(user_id)
    if not stamp:
        return False
    return getattr(view, "dalton_access_stamp", "") != stamp
