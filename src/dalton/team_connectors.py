"""Dalton team connectors: strict manifest storage, 10s no-stale cache, and shared credentials.

Multi-user Dalton deployments store third-party remote MCP connector definitions
in ``deployment_settings`` (zero new tables or migrations):

- ``DALTON_TEAM_CONNECTORS``: JSON array of 7-field connector records.
- ``DALTON_TEAM_CONNECTOR_HEADERS:<id>``: encrypted JSON dict for ``shared`` auth.
- ``DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE``: reused per-source external-readability map.

This module serves both Everflow production and standalone core installs with
zero profile-specific branches.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from psycopg.errors import ExternalRoutineInvocationException

from src.config.encryption import encryption_configured, get_encryption_key
from src.config.env import LOCAL_DEV_USER_ID
from src.dalton.company_identity import is_company_system_user
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    _ADVISORY_LOCK_KEY,
    _col,
    _secret_fingerprint,
)
from src.dalton.org_identity import is_dalton_org_identity_active
from src.dalton.research_host.external_access import (
    EXTERNAL_ACCESS_STATEMENT_TIMEOUT_SQL,
    RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
    parse_overrides_json,
    resolve_source_external_readable,
    serialize_overrides_json,
)
from src.server.database.encrypted_columns import PGP_SYM_OPTIONS
from src.server.database.pool import get_db_connection
from src.server.models.mcp_names import DESCRIPTION_MAX, NAME_RE, sandbox_name_error
from src.server.services.account_contract import (
    MAX_CONNECTORS,
    ConnectorAuth,
    OrgConnector,
    _CONNECTOR_AUTHS,
    _is_https,
)

logger = logging.getLogger(__name__)

TEAM_CONNECTORS_KEY: str = "DALTON_TEAM_CONNECTORS"
TEAM_CONNECTOR_HEADERS_PREFIX: str = "DALTON_TEAM_CONNECTOR_HEADERS:"
TEAM_CONNECTOR_ID_RE = re.compile(r"^tc-[0-9a-f]{24}$")
TEAM_CONNECTOR_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "name",
        "url",
        "auth",
        "enabled",
        "description",
        "connector_revision",
    }
)
DEFAULT_TEAM_CONNECTORS_CACHE_TTL_S: float = 10.0

_MemberTier = Literal["admin", "internal", "external", "inactive"]


def is_team_connectors_active() -> bool:
    """True in non-platform Dalton multi-user mode (``supabase`` or ``local``)."""
    from src.server.services import platform_client

    return (
        not platform_client.platform_gating_active()
        and is_dalton_org_identity_active()
    )


def is_team_connector_id(value: object) -> bool:
    return isinstance(value, str) and TEAM_CONNECTOR_ID_RE.fullmatch(value) is not None


def generate_team_connector_id() -> str:
    return f"tc-{secrets.token_hex(12)}"


def header_setting_key(connector_id: str) -> str:
    if not is_team_connector_id(connector_id):
        raise ValueError(f"Invalid team connector id: {connector_id!r}")
    return f"{TEAM_CONNECTOR_HEADERS_PREFIX}{connector_id}"


def filter_readable_deployment_setting_names(names: Sequence[str]) -> list[str]:
    """Keep only catalog keys and upstream setup keys before decrypting rows."""
    from src.dalton.deployment_credentials.catalog import allowed_db_setting_names
    from src.server.services.setup_settings import catalog as setup_catalog

    allowed = (
        allowed_db_setting_names()
        | setup_catalog.key_names()
        | frozenset(
            {
                setup_catalog.PROVIDER_SETTING,
                setup_catalog.INSTALL_GROUPS_SETTING,
                setup_catalog.COMPLETED_SETTING,
                *setup_catalog.SANDBOX_NAMESPACES.values(),
            }
        )
    )
    return [name for name in names if name in allowed]


@dataclass(frozen=True)
class TeamConnectorRecord:
    """Exact 7-field manifest entry persisted in ``DALTON_TEAM_CONNECTORS``."""

    id: str
    name: str
    url: str
    auth: ConnectorAuth
    enabled: bool
    description: str
    connector_revision: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "url": self.url,
            "auth": self.auth,
            "enabled": self.enabled,
            "description": self.description,
            "connector_revision": self.connector_revision,
        }

    def to_org_connector(self) -> OrgConnector:
        return OrgConnector(
            id=self.id,
            name=self.name,
            url=self.url,
            auth=self.auth,
            revision=str(self.connector_revision),
            description=self.description,
        )

    def audit_fingerprint(self) -> str:
        return (
            f"id={self.id},auth={self.auth},"
            f"enabled={'true' if self.enabled else 'false'},"
            f"rev={self.connector_revision}"
        )


def _validate_record_fields(raw: object) -> TeamConnectorRecord:
    if not isinstance(raw, dict):
        raise ValueError("team connector record must be a JSON object")
    if set(raw.keys()) != TEAM_CONNECTOR_FIELDS:
        raise ValueError("team connector record must contain exactly the 7 manifest fields")
    cid = raw["id"]
    name = raw["name"]
    url = raw["url"]
    auth = raw["auth"]
    enabled = raw["enabled"]
    description = raw["description"]
    connector_revision = raw["connector_revision"]

    if not is_team_connector_id(cid):
        raise ValueError("team connector id must match tc-<24 hex>")
    if not (
        isinstance(name, str)
        and NAME_RE.match(name) is not None
        and sandbox_name_error(name) is None
    ):
        raise ValueError("team connector name is invalid")
    if not (isinstance(url, str) and _is_https(url)):
        raise ValueError("team connector url must be HTTPS")
    if auth not in _CONNECTOR_AUTHS:
        raise ValueError("team connector auth must be 'shared' or 'member'")
    if not isinstance(enabled, bool):
        raise ValueError("team connector enabled must be a boolean")
    if not (isinstance(description, str) and len(description) <= DESCRIPTION_MAX):
        raise ValueError("team connector description is invalid")
    if not (
        isinstance(connector_revision, int)
        and not isinstance(connector_revision, bool)
        and connector_revision >= 1
    ):
        raise ValueError("team connector connector_revision must be a positive integer")

    return TeamConnectorRecord(
        id=cid,
        name=name,
        url=url,
        auth=auth,
        enabled=enabled,
        description=description,
        connector_revision=connector_revision,
    )


def _validate_manifest_records(
    records: Sequence[TeamConnectorRecord],
) -> tuple[TeamConnectorRecord, ...]:
    if len(records) > MAX_CONNECTORS:
        raise ValueError(f"team connector count exceeds limit ({MAX_CONNECTORS})")
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    validated: list[TeamConnectorRecord] = []
    for rec in records:
        checked = _validate_record_fields(rec.to_dict())
        if checked.id in seen_ids:
            raise ValueError("duplicate team connector id")
        if checked.name in seen_names:
            raise ValueError("duplicate team connector name")
        seen_ids.add(checked.id)
        seen_names.add(checked.name)
        validated.append(checked)
    return tuple(validated)


def parse_team_connectors_json(raw: str | None) -> tuple[TeamConnectorRecord, ...]:
    """Strictly parse ``DALTON_TEAM_CONNECTORS``; ``None`` means no row saved yet."""
    if raw is None:
        return ()
    if not isinstance(raw, str):
        raise ValueError("team connectors payload must be a string")
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("team connectors payload must be a JSON array")
    records = [_validate_record_fields(item) for item in parsed]
    return _validate_manifest_records(records)


def serialize_team_connectors_json(records: Sequence[TeamConnectorRecord]) -> str:
    validated = _validate_manifest_records(records)
    return json.dumps(
        [rec.to_dict() for rec in validated],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _validate_and_filter_headers(raw_headers: object, *, reject_reserved: bool) -> dict[str, str]:
    from src.server.services.org_connectors import _framable
    from src.utils.egress_guard import RESERVED_HEADERS

    if not isinstance(raw_headers, Mapping):
        raise ValueError("connector headers must be a JSON object")
    cleaned: dict[str, str] = {}
    for key, value in raw_headers.items():
        if not _framable(key, value):
            raise ValueError("connector header name or value is not framable")
        lower = key.lower()
        if lower in RESERVED_HEADERS:
            if reject_reserved:
                raise ValueError(f"reserved header is not allowed: {lower}")
            continue
        cleaned[lower] = value
    return cleaned


def _parse_headers_json(raw: str | None) -> dict[str, str]:
    if not isinstance(raw, str):
        raise ValueError("connector headers row is missing or unreadable")
    parsed = json.loads(raw)
    return _validate_and_filter_headers(parsed, reject_reserved=False)


@dataclass(frozen=True)
class TeamConnectorsSnapshot:
    connectors: tuple[TeamConnectorRecord, ...]
    external_overrides: Mapping[str, bool]


class _TeamConnectorsCache:
    """10-second monotonic-fenced cache with zero stale fallback on errors."""

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_TEAM_CONNECTORS_CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = max(0.0, float(ttl_s))
        self._clock = clock
        self._value: TeamConnectorsSnapshot | None = None
        self._loaded_at: float | None = None
        self._invalidated_at: float | None = None
        self._generation: int = 0
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._value = None
        self._loaded_at = None
        self._invalidated_at = self._clock()
        self._generation += 1

    def _is_fresh(self, now: float) -> bool:
        return (
            self._value is not None
            and self._loaded_at is not None
            and (now - self._loaded_at) < self._ttl_s
        )

    async def get_or_none(
        self,
        loader: Callable[[], Awaitable[TeamConnectorsSnapshot]],
        *,
        bypass_cache: bool = False,
    ) -> TeamConnectorsSnapshot | None:
        now = self._clock()
        if not bypass_cache and self._is_fresh(now):
            return self._value

        async with self._lock:
            now = self._clock()
            if not bypass_cache and self._is_fresh(now):
                return self._value
            read_gen = self._generation
            read_started_at = self._clock()
            try:
                loaded = await loader()
            except Exception as exc:
                if self._generation == read_gen:
                    self._value = None
                    self._loaded_at = None
                logger.warning(
                    "[team_connectors] policy load failed (%s); refusing without stale fallback",
                    type(exc).__name__,
                )
                return None
            if (
                self._generation == read_gen
                and (
                    self._invalidated_at is None
                    or read_started_at >= self._invalidated_at
                )
            ):
                self._value = loaded
                self._loaded_at = read_started_at
            return loaded


_TEAM_CONNECTORS_CACHE = _TeamConnectorsCache()


def invalidate_team_connectors_cache() -> None:
    """Clear this process's team connectors cache immediately."""
    _TEAM_CONNECTORS_CACHE.invalidate()


async def _load_manifest_and_overrides_from_db() -> TeamConnectorsSnapshot:
    has_key = encryption_configured()
    enc_key = get_encryption_key() if has_key else ""
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(EXTERNAL_ACCESS_STATEMENT_TIMEOUT_SQL)
                if not has_key:
                    await cur.execute(
                        "SELECT 1 FROM deployment_settings WHERE name = %s",
                        (TEAM_CONNECTORS_KEY,),
                    )
                    if await cur.fetchone() is None:
                        return TeamConnectorsSnapshot(
                            connectors=(),
                            external_overrides=MappingProxyType({}),
                        )
                    raise RuntimeError("BYOK_ENCRYPTION_KEY is not configured")
                await cur.execute(
                    """
                    SELECT name, pgp_sym_decrypt(value, %s) AS plaintext
                    FROM deployment_settings
                    WHERE name IN (%s, %s)
                    """,
                    (
                        enc_key,
                        TEAM_CONNECTORS_KEY,
                        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                    ),
                )
                rows = await cur.fetchall()
    by_name: dict[str, str] = {}
    for row in rows or ():
        name = _col(row, 0, "name")
        plaintext = _col(row, 1, "plaintext")
        if not isinstance(plaintext, str):
            raise ValueError(f"Decrypted value for {name} is not a string")
        by_name[str(name)] = plaintext
    connectors = parse_team_connectors_json(by_name.get(TEAM_CONNECTORS_KEY))
    overrides = parse_overrides_json(
        by_name.get(RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
        strict=True,
    )
    return TeamConnectorsSnapshot(
        connectors=connectors,
        external_overrides=MappingProxyType(overrides),
    )


async def _resolve_member_tier(user_id: str) -> _MemberTier | None:
    if not is_team_connectors_active():
        return "inactive"
    uid = str(user_id or "").strip()
    if is_company_system_user(uid) or uid == LOCAL_DEV_USER_ID:
        return "inactive"
    if not uid:
        return None

    try:
        from src.dalton.services.member_removal_state import (
            get_user_active_removal_state,
        )

        phase, _previous_tier = await get_user_active_removal_state(uid)
    except Exception as exc:
        logger.warning(
            "[team_connectors] removal ledger read failed for user_id=%s: %s",
            uid,
            type(exc).__name__,
        )
        return None

    if phase is not None:
        return "inactive"

    try:
        from src.dalton.access_tiers import classify_owner_tier

        tier = await classify_owner_tier(uid)
    except Exception as exc:
        logger.warning(
            "[team_connectors] role lookup failed for user_id=%s: %s",
            uid,
            type(exc).__name__,
        )
        return None

    if tier in ("admin", "internal", "external"):
        return tier
    return None


async def team_connectors_for_user(user_id: str) -> tuple[OrgConnector, ...] | None:
    """Return the team connectors ``user_id`` may use, or ``None`` when unknown."""
    tier = await _resolve_member_tier(user_id)
    if tier == "inactive":
        return ()
    if tier is None:
        return None

    snapshot = await _TEAM_CONNECTORS_CACHE.get_or_none(
        _load_manifest_and_overrides_from_db
    )
    if snapshot is None:
        return None

    from src.server.services import connector_families

    kept: list[OrgConnector] = []
    for record in snapshot.connectors:
        if not record.enabled:
            continue
        if tier == "external" and not resolve_source_external_readable(
            record.id,
            default=False,
            overrides=snapshot.external_overrides,
        ):
            continue
        if connector_families.recognised(record.url):
            logger.warning(
                "[team_connectors] connector id=%s for user_id=%s is at a host a "
                "pack governs and is left out",
                record.id,
                user_id,
            )
            continue
        kept.append(record.to_org_connector())
    return tuple(kept)


async def read_shared_connector_headers(
    user_id: str,
    connector: OrgConnector,
) -> dict[str, str]:
    """Verify membership and connector policy in one snapshot before decrypting headers."""
    from src.server.services import connector_families
    from src.server.services.mcp_config import same_consented_url
    from src.server.services.org_connectors import (
        CredentialRefused,
        CredentialUnavailable,
    )

    if not is_team_connector_id(connector.id):
        raise CredentialRefused("invalid connector id")

    tier = await _resolve_member_tier(user_id)
    if tier == "inactive":
        raise CredentialRefused("member is not eligible")
    if tier is None:
        raise CredentialUnavailable("member tier unavailable")

    if not encryption_configured():
        raise CredentialUnavailable("BYOK_ENCRYPTION_KEY is not configured")
    enc_key = get_encryption_key()
    hkey = header_setting_key(connector.id)

    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                    )
                    await cur.execute(EXTERNAL_ACCESS_STATEMENT_TIMEOUT_SQL)
                    if tier == "external":
                        await cur.execute(
                            """
                            SELECT name, pgp_sym_decrypt(value, %s) AS plaintext
                            FROM deployment_settings
                            WHERE name IN (%s, %s)
                            """,
                            (
                                enc_key,
                                TEAM_CONNECTORS_KEY,
                                RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                            ),
                        )
                    else:
                        await cur.execute(
                            """
                            SELECT name, pgp_sym_decrypt(value, %s) AS plaintext
                            FROM deployment_settings
                            WHERE name = %s
                            """,
                            (enc_key, TEAM_CONNECTORS_KEY),
                        )
                    policy_rows = await cur.fetchall()
                    by_name: dict[str, str] = {}
                    for row in policy_rows or ():
                        name = _col(row, 0, "name")
                        plaintext = _col(row, 1, "plaintext")
                        if not isinstance(plaintext, str):
                            raise ValueError(f"Decrypted value for {name} is not a string")
                        by_name[str(name)] = plaintext

                    connectors = parse_team_connectors_json(by_name.get(TEAM_CONNECTORS_KEY))
                    overrides = (
                        parse_overrides_json(
                            by_name.get(RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
                            strict=True,
                        )
                        if tier == "external"
                        else {}
                    )

                    stored = next((c for c in connectors if c.id == connector.id), None)
                    if (
                        stored is None
                        or not stored.enabled
                        or stored.auth != "shared"
                        or connector.auth != "shared"
                        or not same_consented_url(stored.url, connector.url)
                        or connector_families.recognised(stored.url)
                    ):
                        raise CredentialRefused("connector policy refused credential")
                    if tier == "external" and not resolve_source_external_readable(
                        stored.id,
                        default=False,
                        overrides=overrides,
                    ):
                        raise CredentialRefused("external access disabled")

                    # Decrypt the credential row only after every policy check passed.
                    await cur.execute(
                        """
                        SELECT pgp_sym_decrypt(value, %s) AS plaintext
                        FROM deployment_settings
                        WHERE name = %s
                        """,
                        (enc_key, hkey),
                    )
                    header_row = await cur.fetchone()
    except CredentialRefused:
        logger.info(
            "[team_connectors] shared credential refused for connector id=%s user_id=%s",
            connector.id,
            user_id,
        )
        raise
    except CredentialUnavailable:
        raise
    except Exception as exc:
        logger.warning(
            "[team_connectors] shared credential read failed for connector id=%s "
            "user_id=%s: %s",
            connector.id,
            user_id,
            type(exc).__name__,
        )
        raise CredentialUnavailable(type(exc).__name__) from None

    if header_row is None:
        logger.warning(
            "[team_connectors] missing credential row for connector id=%s user_id=%s",
            connector.id,
            user_id,
        )
        raise CredentialUnavailable("missing credential")

    raw_headers = _col(header_row, 0, "plaintext")
    try:
        return _parse_headers_json(raw_headers)
    except Exception as exc:
        logger.warning(
            "[team_connectors] unreadable credential payload for connector id=%s "
            "user_id=%s: %s",
            connector.id,
            user_id,
            type(exc).__name__,
        )
        raise CredentialUnavailable("unreadable credential") from None


@dataclass(frozen=True)
class TeamConnectorMutation:
    """Changes produced by a caller's merge callback inside ``mutate_team_connectors``."""

    connectors: tuple[TeamConnectorRecord, ...]
    header_changes: Mapping[str, Mapping[str, str] | None] = field(default_factory=dict)
    clear_external_ids: tuple[str, ...] = ()
    external_updates: Mapping[str, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class TeamConnectorWriteResult:
    revision: int
    connectors: tuple[TeamConnectorRecord, ...]
    external_overrides: dict[str, bool]
    changed: bool
    audit_entries: tuple[tuple[str, str, str, str | None], ...] = ()


def _prepare_mutation_changes(
    old_by_id: Mapping[str, TeamConnectorRecord],
    new_by_id: Mapping[str, TeamConnectorRecord],
    mutation: TeamConnectorMutation,
) -> tuple[dict[str, str | None], tuple[str, ...]]:
    """Enforce manifest/credential consistency and derive automatic cleanups before writes."""
    from src.server.services.mcp_config import same_consented_url

    header_payloads: dict[str, str | None] = {}
    for cid, raw_headers in mutation.header_changes.items():
        if not is_team_connector_id(cid):
            raise ValueError("Invalid team connector id")
        if raw_headers is None:
            header_payloads[cid] = None
            continue
        new_rec = new_by_id.get(cid)
        if new_rec is None or new_rec.auth != "shared":
            raise ValueError("header update requires a shared connector in the manifest")
        cleaned = _validate_and_filter_headers(raw_headers, reject_reserved=True)
        header_payloads[cid] = json.dumps(
            cleaned,
            sort_keys=True,
            separators=(",", ":"),
        )

    for cid, new_rec in new_by_id.items():
        if new_rec.auth != "shared":
            continue
        old_rec = old_by_id.get(cid)
        needs_headers = (
            old_rec is None
            or old_rec.auth != "shared"
            or not same_consented_url(old_rec.url, new_rec.url)
        )
        if needs_headers and header_payloads.get(cid) is None:
            raise ValueError(
                "shared connector requires credentials on create, auth switch, or url change"
            )

    for cid, old_rec in old_by_id.items():
        if old_rec.auth != "shared":
            continue
        new_rec = new_by_id.get(cid)
        if new_rec is None or new_rec.auth != "shared":
            header_payloads[cid] = None

    clear_external_ids = tuple(
        sorted(set(mutation.clear_external_ids) | (old_by_id.keys() - new_by_id.keys()))
    )
    for cid in clear_external_ids:
        if not is_team_connector_id(cid):
            raise ValueError("Invalid team connector id")
    for cid, val in mutation.external_updates.items():
        if not is_team_connector_id(cid):
            raise ValueError("Invalid team connector id")
        if not isinstance(val, bool):
            raise ValueError("external override value must be a boolean")

    return header_payloads, clear_external_ids


async def mutate_team_connectors(
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
    merge_fn: Callable[
        [tuple[TeamConnectorRecord, ...], dict[str, bool]],
        TeamConnectorMutation | None,
    ],
) -> TeamConnectorWriteResult:
    """Atomically update manifest, header rows, and external flags in one transaction.

    Reuses ``_ADVISORY_LOCK_KEY``, ``dalton_deployment_settings_meta`` optimistic
    concurrency, ``dalton_deployment_settings_audit``, and ``_secret_fingerprint``.
    """
    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError()
    enc_key = get_encryption_key()

    async def _run(db_conn: Any) -> TeamConnectorWriteResult:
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

                if expected_revision is None or expected_revision != current_revision:
                    raise DeploymentSettingConflictError(
                        "revision_conflict",
                        setting_name=TEAM_CONNECTORS_KEY,
                        current_revision=current_revision,
                    )

                existing_plain: dict[str, str] = {}
                for setting_key in (TEAM_CONNECTORS_KEY, RESEARCH_SOURCE_EXTERNAL_READABLE_KEY):
                    try:
                        async with db_conn.transaction():
                            await cur.execute(
                                "SELECT pgp_sym_decrypt(value, %s) AS plaintext "
                                "FROM deployment_settings WHERE name = %s",
                                (enc_key, setting_key),
                            )
                            row = await cur.fetchone()
                    except ExternalRoutineInvocationException as exc:
                        logger.error(
                            "Failed to decrypt existing %s row during save (%s); aborting write",
                            setting_key,
                            type(exc).__name__,
                        )
                        raise DeploymentSettingConflictError(
                            "decrypt_failed",
                            setting_name=setting_key,
                            current_revision=current_revision,
                        ) from exc
                    if row is not None:
                        raw_plain = _col(row, 0, "plaintext")
                        if isinstance(raw_plain, str):
                            existing_plain[setting_key] = raw_plain

                try:
                    existing_connectors = parse_team_connectors_json(
                        existing_plain.get(TEAM_CONNECTORS_KEY)
                    )
                except ValueError as exc:
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=TEAM_CONNECTORS_KEY,
                        current_revision=current_revision,
                    ) from exc
                try:
                    existing_overrides = parse_overrides_json(
                        existing_plain.get(RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
                        strict=True,
                    )
                except ValueError as exc:
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        current_revision=current_revision,
                    ) from exc

                mutation = merge_fn(existing_connectors, dict(existing_overrides))
                if mutation is None:
                    return TeamConnectorWriteResult(
                        revision=current_revision,
                        connectors=existing_connectors,
                        external_overrides=existing_overrides,
                        changed=False,
                    )

                new_connectors = _validate_manifest_records(mutation.connectors)
                old_by_id = {rec.id: rec for rec in existing_connectors}
                new_by_id = {rec.id: rec for rec in new_connectors}
                header_payloads, clear_external_ids = _prepare_mutation_changes(
                    old_by_id,
                    new_by_id,
                    mutation,
                )
                audit_entries: list[tuple[str, str, str, str | None]] = []

                # 1. Manifest row (skip write when only record ordering changed)
                if old_by_id != new_by_id:
                    had_manifest = TEAM_CONNECTORS_KEY in existing_plain
                    if new_connectors:
                        manifest_json = serialize_team_connectors_json(new_connectors)
                        await cur.execute(
                            f"""
                            INSERT INTO deployment_settings (name, value, updated_at)
                            VALUES (%s, pgp_sym_encrypt(%s, %s, '{PGP_SYM_OPTIONS}'), NOW())
                            ON CONFLICT (name) DO UPDATE
                            SET value = EXCLUDED.value, updated_at = NOW()
                            """,
                            (TEAM_CONNECTORS_KEY, manifest_json, enc_key),
                        )
                    elif had_manifest:
                        await cur.execute(
                            "DELETE FROM deployment_settings WHERE name = %s",
                            (TEAM_CONNECTORS_KEY,),
                        )

                    for cid in sorted(old_by_id.keys() | new_by_id.keys()):
                        old_rec = old_by_id.get(cid)
                        new_rec = new_by_id.get(cid)
                        if old_rec == new_rec:
                            continue
                        audit_key = f"{TEAM_CONNECTORS_KEY}:{cid}"
                        if new_rec is None:
                            audit_entries.append((audit_key, "clear", "saved", None))
                        else:
                            action = "rotate" if old_rec is not None else "set"
                            prev_source = "saved" if old_rec is not None else "unset"
                            audit_entries.append(
                                (audit_key, action, prev_source, new_rec.audit_fingerprint())
                            )

                # 2. Shared credential header rows
                if header_payloads:
                    header_keys = sorted(
                        header_setting_key(cid) for cid in header_payloads
                    )
                    await cur.execute(
                        "SELECT name FROM deployment_settings WHERE name = ANY(%s)",
                        (header_keys,),
                    )
                    existing_hkeys = {
                        str(_col(r, 0, "name")) for r in (await cur.fetchall() or ())
                    }
                    for cid in sorted(header_payloads):
                        hkey = header_setting_key(cid)
                        headers_json = header_payloads[cid]
                        had_row = hkey in existing_hkeys
                        if headers_json is None:
                            if not had_row:
                                continue
                            await cur.execute(
                                "DELETE FROM deployment_settings WHERE name = %s",
                                (hkey,),
                            )
                            audit_entries.append((hkey, "clear", "saved", None))
                            continue
                        await cur.execute(
                            f"""
                            INSERT INTO deployment_settings (name, value, updated_at)
                            VALUES (%s, pgp_sym_encrypt(%s, %s, '{PGP_SYM_OPTIONS}'), NOW())
                            ON CONFLICT (name) DO UPDATE
                            SET value = EXCLUDED.value, updated_at = NOW()
                            """,
                            (hkey, headers_json, enc_key),
                        )
                        action = "rotate" if had_row else "set"
                        prev_source = "saved" if had_row else "unset"
                        audit_entries.append(
                            (
                                hkey,
                                action,
                                prev_source,
                                _secret_fingerprint(enc_key, headers_json),
                            )
                        )

                # 3. External readability overrides (reusing existing key)
                merged_overrides = dict(existing_overrides)
                changed_external_ids: list[str] = []
                for cid in clear_external_ids:
                    if cid in merged_overrides:
                        merged_overrides.pop(cid, None)
                        changed_external_ids.append(cid)
                        audit_entries.append(
                            (
                                f"{RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}:{cid}",
                                "clear",
                                "saved",
                                None,
                            )
                        )
                for cid, val in sorted(mutation.external_updates.items()):
                    had_override = cid in merged_overrides
                    if had_override and merged_overrides[cid] is val:
                        continue
                    merged_overrides[cid] = val
                    changed_external_ids.append(cid)
                    audit_entries.append(
                        (
                            f"{RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}:{cid}",
                            "rotate" if had_override else "set",
                            "saved" if had_override else "unset",
                            f"{cid}={'true' if val else 'false'}",
                        )
                    )
                if changed_external_ids:
                    had_overrides_row = (
                        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY in existing_plain
                    )
                    if merged_overrides:
                        overrides_json = serialize_overrides_json(merged_overrides)
                        await cur.execute(
                            f"""
                            INSERT INTO deployment_settings (name, value, updated_at)
                            VALUES (%s, pgp_sym_encrypt(%s, %s, '{PGP_SYM_OPTIONS}'), NOW())
                            ON CONFLICT (name) DO UPDATE
                            SET value = EXCLUDED.value, updated_at = NOW()
                            """,
                            (
                                RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                                overrides_json,
                                enc_key,
                            ),
                        )
                    elif had_overrides_row:
                        await cur.execute(
                            "DELETE FROM deployment_settings WHERE name = %s",
                            (RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,),
                        )

                if not audit_entries:
                    return TeamConnectorWriteResult(
                        revision=current_revision,
                        connectors=new_connectors,
                        external_overrides=merged_overrides,
                        changed=False,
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
                return TeamConnectorWriteResult(
                    revision=new_revision,
                    connectors=new_connectors,
                    external_overrides=merged_overrides,
                    changed=True,
                    audit_entries=tuple(audit_entries),
                )

    if conn is not None:
        return await _run(conn)

    async with get_db_connection() as owned:
        result = await _run(owned)
    if result.changed:
        invalidate_team_connectors_cache()
        from src.server.services.setup_settings import follow as setup_follow

        try:
            await setup_follow.publish_changed()
        except Exception as exc:
            logger.warning(
                "[team_connectors] cross-worker cache invalidation failed (%s)",
                type(exc).__name__,
            )
    return result


# ---------------------------------------------------------------------------
# Admin API service operations & orphan cleanup (Step 2)
# ---------------------------------------------------------------------------


class TeamConnectorNotFoundError(LookupError):
    """Raised when the requested team connector id does not exist."""


async def _validate_connector_url(url: str) -> str:
    """Validate URL syntax, credential query params, pack-governed hosts, and public DNS outside tx."""
    from urllib.parse import parse_qsl, urlsplit

    from src.dalton.deployment_credentials.store import DeploymentSettingValidationError
    from src.server.models.mcp_server import validate_remote_url
    from src.server.services import connector_families
    from src.utils.egress_guard import EgressBlockedError, pin_public_url
    from src.utils.error_text import is_credential_param

    try:
        validated = validate_remote_url(url)
    except ValueError as exc:
        raise DeploymentSettingValidationError(
            [{"setting_name": "url", "reason": "invalid_url"}]
        ) from exc

    if any(
        is_credential_param(param)
        for param, _value in parse_qsl(urlsplit(validated).query, keep_blank_values=True)
    ):
        raise DeploymentSettingValidationError(
            [{"setting_name": "url", "reason": "invalid_url"}]
        )

    if connector_families.recognised(validated):
        raise DeploymentSettingValidationError(
            [{"setting_name": "url", "reason": "reserved_connector_host"}]
        )

    try:
        await pin_public_url(validated, require_https=True)
    except EgressBlockedError as exc:
        raise DeploymentSettingValidationError(
            [{"setting_name": "url", "reason": "blocked_url"}]
        ) from exc

    return validated


def _validate_name(name: str) -> str:
    from src.dalton.deployment_credentials.store import DeploymentSettingValidationError
    from src.server.services.mcp_config import reserved_catalog_names

    if not isinstance(name, str) or NAME_RE.match(name) is None or sandbox_name_error(name) is not None:
        raise DeploymentSettingValidationError(
            [{"setting_name": "name", "reason": "invalid_name"}]
        )
    if name in reserved_catalog_names():
        raise DeploymentSettingValidationError(
            [{"setting_name": "name", "reason": "reserved_name"}]
        )
    return name


def _validate_description(description: str) -> str:
    from src.dalton.deployment_credentials.store import DeploymentSettingValidationError

    if not isinstance(description, str) or len(description) > DESCRIPTION_MAX:
        raise DeploymentSettingValidationError(
            [{"setting_name": "description", "reason": "value_too_long"}]
        )
    return description


def _validate_headers_input(headers: Any) -> dict[str, str]:
    from src.dalton.deployment_credentials.store import DeploymentSettingValidationError

    if not isinstance(headers, Mapping) or not headers:
        raise DeploymentSettingValidationError(
            [{"setting_name": "headers", "reason": "missing_credentials"}]
        )
    try:
        return _validate_and_filter_headers(headers, reject_reserved=True)
    except ValueError as exc:
        raise DeploymentSettingValidationError(
            [{"setting_name": "headers", "reason": "invalid_headers"}]
        ) from exc


def _serialize_admin_item(
    rec: TeamConnectorRecord,
    *,
    external_overrides: Mapping[str, bool],
    existing_header_keys: set[str],
) -> dict[str, Any]:
    return {
        "id": rec.id,
        "name": rec.name,
        "url": rec.url,
        "auth": rec.auth,
        "enabled": rec.enabled,
        "external_readable": resolve_source_external_readable(
            rec.id,
            default=False,
            overrides=external_overrides,
        ),
        "description": rec.description,
        "has_credential": (
            rec.auth == "shared" and header_setting_key(rec.id) in existing_header_keys
        ),
        "connector_revision": rec.connector_revision,
    }


async def _read_admin_state() -> tuple[int, tuple[TeamConnectorRecord, ...], dict[str, bool], set[str]]:
    """Read revision, manifest, external overrides, and credential existence (never decrypts headers)."""
    has_key = encryption_configured()
    enc_key = get_encryption_key() if has_key else ""
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                await cur.execute(EXTERNAL_ACCESS_STATEMENT_TIMEOUT_SQL)
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta "
                    "WHERE singleton = TRUE"
                )
                meta_row = await cur.fetchone()
                revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if not has_key:
                    await cur.execute(
                        "SELECT 1 FROM deployment_settings WHERE name = %s",
                        (TEAM_CONNECTORS_KEY,),
                    )
                    if await cur.fetchone() is None:
                        return revision, (), {}, set()
                    raise DeploymentSettingEncryptionUnavailableError()

                try:
                    await cur.execute(
                        """
                        SELECT name, pgp_sym_decrypt(value, %s) AS plaintext
                        FROM deployment_settings
                        WHERE name IN (%s, %s)
                        """,
                        (
                            enc_key,
                            TEAM_CONNECTORS_KEY,
                            RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        ),
                    )
                    rows = await cur.fetchall()
                except ExternalRoutineInvocationException as exc:
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=TEAM_CONNECTORS_KEY,
                        current_revision=revision,
                    ) from exc
                by_name: dict[str, str] = {}
                for row in rows or ():
                    name = _col(row, 0, "name")
                    plaintext = _col(row, 1, "plaintext")
                    if isinstance(plaintext, str):
                        by_name[str(name)] = plaintext

                try:
                    connectors = parse_team_connectors_json(by_name.get(TEAM_CONNECTORS_KEY))
                except ValueError as exc:
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=TEAM_CONNECTORS_KEY,
                        current_revision=revision,
                    ) from exc
                try:
                    overrides = parse_overrides_json(
                        by_name.get(RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
                        strict=True,
                    )
                except ValueError as exc:
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        current_revision=revision,
                    ) from exc

                shared_hkeys = sorted(
                    header_setting_key(c.id) for c in connectors if c.auth == "shared"
                )
                existing_hkeys: set[str] = set()
                if shared_hkeys:
                    await cur.execute(
                        "SELECT name FROM deployment_settings WHERE name = ANY(%s)",
                        (shared_hkeys,),
                    )
                    existing_hkeys = {
                        str(_col(r, 0, "name")) for r in (await cur.fetchall() or ())
                    }
                return revision, connectors, overrides, existing_hkeys


async def list_team_connectors() -> dict[str, Any]:
    """Return admin view of team connectors (no credential header values)."""
    from src.server.services.mcp_config import reserved_catalog_names

    reserved = sorted(reserved_catalog_names())
    revision, connectors, overrides, existing_hkeys = await _read_admin_state()
    return {
        "revision": revision,
        "reserved_names": reserved,
        "connectors": [
            _serialize_admin_item(
                rec,
                external_overrides=overrides,
                existing_header_keys=existing_hkeys,
            )
            for rec in connectors
        ],
    }


async def _after_team_connector_commit() -> None:
    from src.dalton.research_source_access import _bump_workspaces_mcp_config_version

    await _bump_workspaces_mcp_config_version()
    try:
        # Compare with the current manifest: another admin may have saved since this commit.
        _rev, connectors, _overrides, _hkeys = await _read_admin_state()
        await cleanup_orphaned_team_connector_state(connectors)
    except Exception as exc:
        logger.warning(
            "[team_connectors] post-write orphan cleanup failed (%s)",
            type(exc).__name__,
        )


async def create_team_connector(
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    name: str,
    url: str,
    auth: ConnectorAuth,
    enabled: bool = True,
    description: str = "",
    headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Create one team connector (``external_readable`` always starts False)."""
    from src.dalton.deployment_credentials.store import DeploymentSettingValidationError

    checked_name = _validate_name(name)
    checked_desc = _validate_description(description)
    if auth not in _CONNECTOR_AUTHS:
        raise DeploymentSettingValidationError(
            [{"setting_name": "auth", "reason": "non_printable"}]
        )
    cleaned_headers: dict[str, str] | None = None
    if auth == "shared":
        cleaned_headers = _validate_headers_input(headers)
    elif headers is not None:
        raise DeploymentSettingValidationError(
            [{"setting_name": "headers", "reason": "not_allowed"}]
        )

    checked_url = await _validate_connector_url(url)
    new_id = generate_team_connector_id()
    new_record = TeamConnectorRecord(
        id=new_id,
        name=checked_name,
        url=checked_url,
        auth=auth,
        enabled=bool(enabled),
        description=checked_desc,
        connector_revision=1,
    )

    def _merge(
        existing: tuple[TeamConnectorRecord, ...],
        _overrides: dict[str, bool],
    ) -> TeamConnectorMutation:
        if len(existing) >= MAX_CONNECTORS:
            raise DeploymentSettingValidationError(
                [{"setting_name": "_body", "reason": "limit_exceeded"}]
            )
        if any(rec.name == checked_name for rec in existing):
            raise DeploymentSettingValidationError(
                [{"setting_name": "name", "reason": "duplicate_name"}]
            )
        header_changes: dict[str, Mapping[str, str] | None] = {}
        if auth == "shared" and cleaned_headers is not None:
            header_changes[new_id] = cleaned_headers
        return TeamConnectorMutation(
            connectors=(*existing, new_record),
            header_changes=header_changes,
            clear_external_ids=(new_id,),
        )

    result = await mutate_team_connectors(
        expected_revision=expected_revision,
        actor_user_id=actor_user_id,
        client_ip=client_ip,
        merge_fn=_merge,
    )
    if result.changed:
        await _after_team_connector_commit()

    existing_hkeys = {header_setting_key(new_id)} if auth == "shared" else set()
    return result.revision, _serialize_admin_item(
        new_record,
        external_overrides=result.external_overrides,
        existing_header_keys=existing_hkeys,
    )


async def update_team_connector(
    connector_id: str,
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    name: str | None = None,
    url: str | None = None,
    auth: ConnectorAuth | None = None,
    enabled: bool | None = None,
    description: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Update an existing team connector, enforcing URL SSRF checks and revision rules."""
    from src.dalton.deployment_credentials.store import DeploymentSettingValidationError
    from src.server.services.mcp_config import same_consented_url

    if not is_team_connector_id(connector_id):
        raise TeamConnectorNotFoundError(connector_id)

    checked_name = _validate_name(name) if name is not None else None
    checked_desc = _validate_description(description) if description is not None else None
    if auth is not None and auth not in _CONNECTOR_AUTHS:
        raise DeploymentSettingValidationError(
            [{"setting_name": "auth", "reason": "non_printable"}]
        )
    cleaned_headers: dict[str, str] | None = None
    if headers is not None:
        cleaned_headers = _validate_headers_input(headers)

    # Read current URL outside transaction to run SSRF/DNS check only when URL changes.
    _rev, current_records, _cur_overrides, current_hkeys = await _read_admin_state()
    current_rec = next((r for r in current_records if r.id == connector_id), None)
    if current_rec is None:
        raise TeamConnectorNotFoundError(connector_id)

    checked_url: str | None = None
    if url is not None and url != current_rec.url:
        checked_url = await _validate_connector_url(url)

    state: dict[str, Any] = {
        "updated": current_rec,
        "has_credential": header_setting_key(connector_id) in current_hkeys,
    }

    def _merge(
        existing: tuple[TeamConnectorRecord, ...],
        _overrides: dict[str, bool],
    ) -> TeamConnectorMutation:
        old_rec = next((r for r in existing if r.id == connector_id), None)
        if old_rec is None:
            raise TeamConnectorNotFoundError(connector_id)

        next_name = checked_name if checked_name is not None else old_rec.name
        if next_name != old_rec.name and any(
            r.id != connector_id and r.name == next_name for r in existing
        ):
            raise DeploymentSettingValidationError(
                [{"setting_name": "name", "reason": "duplicate_name"}]
            )

        next_url = checked_url if checked_url is not None else old_rec.url
        next_auth = auth if auth is not None else old_rec.auth
        next_enabled = bool(enabled) if enabled is not None else old_rec.enabled
        next_desc = checked_desc if checked_desc is not None else old_rec.description

        url_changed = not same_consented_url(old_rec.url, next_url)
        auth_changed = next_auth != old_rec.auth

        if next_auth == "member" and cleaned_headers is not None:
            raise DeploymentSettingValidationError(
                [{"setting_name": "headers", "reason": "not_allowed"}]
            )
        if next_auth == "shared" and (url_changed or auth_changed) and cleaned_headers is None:
            raise DeploymentSettingValidationError(
                [{"setting_name": "headers", "reason": "missing_credentials"}]
            )

        bump_rev = url_changed or auth_changed or (
            next_auth == "shared" and cleaned_headers is not None
        )
        updated_rec = TeamConnectorRecord(
            id=old_rec.id,
            name=next_name,
            url=next_url,
            auth=next_auth,
            enabled=next_enabled,
            description=next_desc,
            connector_revision=old_rec.connector_revision + 1 if bump_rev else old_rec.connector_revision,
        )
        header_changes: dict[str, Mapping[str, str] | None] = {}
        if next_auth == "shared" and cleaned_headers is not None:
            header_changes[connector_id] = cleaned_headers

        state["updated"] = updated_rec
        state["has_credential"] = next_auth == "shared" and (
            cleaned_headers is not None or state["has_credential"]
        )

        new_records = tuple(
            updated_rec if r.id == connector_id else r for r in existing
        )
        return TeamConnectorMutation(
            connectors=new_records,
            header_changes=header_changes,
        )

    result = await mutate_team_connectors(
        expected_revision=expected_revision,
        actor_user_id=actor_user_id,
        client_ip=client_ip,
        merge_fn=_merge,
    )
    if result.changed:
        await _after_team_connector_commit()

    updated: TeamConnectorRecord = state["updated"]
    hkeys = {header_setting_key(connector_id)} if state["has_credential"] else set()
    return result.revision, _serialize_admin_item(
        updated,
        external_overrides=result.external_overrides,
        existing_header_keys=hkeys,
    )


async def delete_team_connector(
    connector_id: str,
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
) -> int:
    """Delete one team connector (headers and external flag cleared in the same tx)."""
    if not is_team_connector_id(connector_id):
        raise TeamConnectorNotFoundError(connector_id)

    def _merge(
        existing: tuple[TeamConnectorRecord, ...],
        _overrides: dict[str, bool],
    ) -> TeamConnectorMutation:
        if not any(r.id == connector_id for r in existing):
            raise TeamConnectorNotFoundError(connector_id)
        return TeamConnectorMutation(
            connectors=tuple(r for r in existing if r.id != connector_id),
        )

    result = await mutate_team_connectors(
        expected_revision=expected_revision,
        actor_user_id=actor_user_id,
        client_ip=client_ip,
        merge_fn=_merge,
    )
    if result.changed:
        await _after_team_connector_commit()
    return result.revision


async def cleanup_orphaned_team_connector_state(
    connectors: tuple[TeamConnectorRecord, ...],
) -> dict[str, int]:
    """Disconnect orphaned ``org:tc-*`` OAuth connections and revoke orphaned shared grants.

    Takes the full manifest (including disabled items, ignoring external
    switches). Never physically deletes upstream rows.
    """
    from src.server.database.egress_grants import GRANT_KIND_ORG_MCP
    from src.server.database.mcp_oauth import ConnectionStatus, get_connection
    from src.server.database.org_keys import org_connector_id
    from src.server.services.mcp_config import same_consented_url
    from src.server.services.mcp_oauth.lifecycle import disconnect_server

    by_id = {rec.id: rec for rec in connectors}
    disconnected = 0
    revoked_grants = 0

    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT user_id, server_name, server_url
                FROM user_mcp_oauth_connections
                WHERE server_name LIKE 'org:tc-%%'
                  AND status <> %s
                """,
                (ConnectionStatus.REVOKED,),
            )
            conn_rows = await cur.fetchall()

            await cur.execute(
                """
                SELECT grant_id, resolver_config, destination_url
                FROM sandbox_egress_grants
                WHERE kind = %s
                  AND connection_id IS NULL
                  AND status = 'active'
                  AND resolver_config->>'connector_id' LIKE 'tc-%%'
                """,
                (GRANT_KIND_ORG_MCP,),
            )
            grant_rows = await cur.fetchall()

    for row in conn_rows or ():
        user_id = str(_col(row, 0, "user_id"))
        server_name = str(_col(row, 1, "server_name"))
        server_url = _col(row, 2, "server_url")
        cid = org_connector_id(server_name)
        if not is_team_connector_id(cid):
            continue
        rec = by_id.get(cid)
        if rec is not None and rec.auth == "member" and same_consented_url(server_url, rec.url):
            continue
        try:
            latest = await get_connection(user_id, server_name)
            if latest is None or latest.status == ConnectionStatus.REVOKED:
                continue
            if (
                rec is not None
                and rec.auth == "member"
                and same_consented_url(latest.server_url, rec.url)
            ):
                continue
            await disconnect_server(user_id, server_name)
            disconnected += 1
        except Exception as exc:
            logger.warning(
                "[team_connectors] disconnect failed for connector id=%s (%s)",
                cid,
                type(exc).__name__,
            )

    grants_to_revoke: list[tuple[str, str]] = []
    for row in grant_rows or ():
        grant_id = str(_col(row, 0, "grant_id"))
        resolver_cfg = _col(row, 1, "resolver_config")
        destination_url = _col(row, 2, "destination_url")
        cid = resolver_cfg.get("connector_id") if isinstance(resolver_cfg, Mapping) else None
        if not is_team_connector_id(cid):
            continue
        rec = by_id.get(cid)
        if rec is not None and rec.auth == "shared" and same_consented_url(destination_url, rec.url):
            continue
        grants_to_revoke.append((grant_id, str(destination_url)))

    if grants_to_revoke:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    for grant_id, destination_url in grants_to_revoke:
                        await cur.execute(
                            """
                            UPDATE sandbox_egress_grants
                            SET status = 'revoked', updated_at = NOW()
                            WHERE grant_id = %s::uuid
                              AND kind = %s
                              AND connection_id IS NULL
                              AND status = 'active'
                              AND destination_url = %s
                            """,
                            (grant_id, GRANT_KIND_ORG_MCP, destination_url),
                        )
                        revoked_grants += cur.rowcount or 0

    return {"disconnected": disconnected, "revoked_grants": revoked_grants}
