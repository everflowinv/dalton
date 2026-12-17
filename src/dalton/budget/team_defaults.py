"""Team-level budget defaults saved by an administrator on the budget page.

Defaults are layered (later wins):

1. ``dalton.yaml`` (``budget.default_daily_cap_usd``,
   ``budget.default_external_notional_daily_cap_usd``; internal notional default
   is unlimited when unsaved);
2. the team values saved in ``deployment_settings`` under
   ``DALTON_BUDGET_NEW_MEMBER_DAILY_CAP_USD``,
   ``DALTON_BUDGET_INTERNAL_NOTIONAL_DAILY_CAP_USD``, and
   ``DALTON_BUDGET_EXTERNAL_NOTIONAL_DAILY_CAP_USD`` (same store, revision
   counter and audit trail as the team mandate in ``src.dalton.mandate``).

Clearing a notional daily cap default saves an explicit empty value so it
becomes unlimited instead of falling back to ``dalton.yaml``.
A saved row that cannot be decrypted or parsed fails closed ($0) until the next
save replaces it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from psycopg.errors import ExternalRoutineInvocationException

from src.config.encryption import encryption_configured, get_encryption_key
from src.dalton.budget_constants import normalize_daily_cap_usd
from src.server.database.encrypted_columns import PGP_SYM_OPTIONS
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

NEW_MEMBER_DAILY_CAP_SETTING_KEY = "DALTON_BUDGET_NEW_MEMBER_DAILY_CAP_USD"
INTERNAL_NOTIONAL_DAILY_CAP_SETTING_KEY = "DALTON_BUDGET_INTERNAL_NOTIONAL_DAILY_CAP_USD"
EXTERNAL_NOTIONAL_DAILY_CAP_SETTING_KEY = "DALTON_BUDGET_EXTERNAL_NOTIONAL_DAILY_CAP_USD"

NOTIONAL_CAP_UNSET = object()

_NOTIONAL_SETTING_META: dict[str, tuple[str, str]] = {
    "internal": (
        INTERNAL_NOTIONAL_DAILY_CAP_SETTING_KEY,
        "内部成员默认订阅每日上限",
    ),
    "external": (
        EXTERNAL_NOTIONAL_DAILY_CAP_SETTING_KEY,
        "外部成员默认订阅每日上限",
    ),
}


def _first_col(row: Any) -> Any:
    if isinstance(row, Mapping):
        return next(iter(row.values()), None)
    return row[0]


def _decode_storage_text(raw: Any) -> str:
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    return str(raw).strip()


async def _read_team_cap_setting(
    conn: Any,
    name: str,
    *,
    allow_empty_unlimited: bool = False,
) -> Any:
    """Read a team budget default from ``deployment_settings`` (fail-closed $0 on error).

    Storage decoding only distinguishes missing row vs explicit empty value
    (unlimited when ``allow_empty_unlimited=True``), then delegates numeric
    validation to ``normalize_daily_cap_usd``.
    """
    try:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1 FROM deployment_settings WHERE name = %s", (name,))
                if await cur.fetchone() is None:
                    return NOTIONAL_CAP_UNSET if allow_empty_unlimited else None
                if not encryption_configured():
                    raise ValueError("encryption key unavailable")
                await cur.execute(
                    "SELECT pgp_sym_decrypt(value, %s) FROM deployment_settings WHERE name = %s",
                    (get_encryption_key(), name),
                )
                row = await cur.fetchone()
        if row is None:
            return NOTIONAL_CAP_UNSET if allow_empty_unlimited else None
        text = _decode_storage_text(_first_col(row))
        if allow_empty_unlimited and text == "":
            return None
        return normalize_daily_cap_usd(text, field_name=name)
    except (ExternalRoutineInvocationException, InvalidOperation, ValueError) as exc:
        logger.error(
            "Saved %s is unreadable (%s); members without their own budget get $0 until an admin saves it again",
            name,
            type(exc).__name__,
        )
        return Decimal("0")


async def _write_team_cap_setting_on_conn(
    conn: Any,
    name: str,
    value: Decimal | None,
    *,
    actor_user_id: str,
    store_none_as_empty: bool,
) -> None:
    """Write one team budget default and its audit entry inside the caller's transaction."""
    from src.dalton.deployment_credentials.store import _ADVISORY_LOCK_KEY

    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (_ADVISORY_LOCK_KEY,)
        )
        await cur.execute(
            "INSERT INTO dalton_deployment_settings_meta (singleton, revision) "
            "VALUES (TRUE, 0) ON CONFLICT DO NOTHING"
        )
        await cur.execute(
            "SELECT 1 FROM deployment_settings WHERE name = %s", (name,)
        )
        had_row = await cur.fetchone() is not None
        if value is None and not store_none_as_empty:
            if not had_row:
                return
            await cur.execute("DELETE FROM deployment_settings WHERE name = %s", (name,))
            action = "clear"
        else:
            encoded = "" if value is None else str(value)
            await cur.execute(
                f"""
                INSERT INTO deployment_settings (name, value, updated_at)
                VALUES (%s, pgp_sym_encrypt(%s, %s, '{PGP_SYM_OPTIONS}'), NOW())
                ON CONFLICT (name) DO UPDATE
                SET value = EXCLUDED.value, updated_at = NOW()
                """,
                (name, encoded, get_encryption_key()),
            )
            if value is None:
                action = "clear"
            else:
                action = "rotate" if had_row else "set"
        await cur.execute(
            """
            UPDATE dalton_deployment_settings_meta
            SET revision = revision + 1, updated_at = NOW(), updated_by = %s
            WHERE singleton = TRUE
            RETURNING revision
            """,
            (actor_user_id,),
        )
        revision = _first_col(await cur.fetchone())
        await cur.execute(
            """
            INSERT INTO dalton_deployment_settings_audit (
                revision, actor_user_id, setting_name, action,
                previous_source, value_fingerprint, client_ip
            )
            VALUES (%s, %s, %s, %s, %s, %s, NULL)
            """,
            (
                revision,
                actor_user_id,
                name,
                action,
                "saved" if had_row else "unset",
                None if value is None else str(value),
            ),
        )


async def _write_team_cap_setting(
    name: str,
    cap_usd: float | Decimal | None,
    *,
    actor_user_id: str,
    error_label: str,
    store_none_as_empty: bool = False,
    conn: Any = None,
) -> None:
    """Save a team budget default in ``deployment_settings`` with audit trail.

    When ``conn`` is provided, writes join the caller's open transaction so
    multi-field saves commit or roll back atomically.
    """
    from src.dalton.deployment_credentials.store import (
        DeploymentSettingEncryptionUnavailableError,
    )

    value: Decimal | None = normalize_daily_cap_usd(cap_usd, field_name=name)
    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError(
            f"服务器未配置加密密钥，无法保存「{error_label}」"
        )
    if conn is not None:
        await _write_team_cap_setting_on_conn(
            conn,
            name,
            value,
            actor_user_id=actor_user_id,
            store_none_as_empty=store_none_as_empty,
        )
        return
    async with get_db_connection() as db_conn:
        async with db_conn.transaction():
            await _write_team_cap_setting_on_conn(
                db_conn,
                name,
                value,
                actor_user_id=actor_user_id,
                store_none_as_empty=store_none_as_empty,
            )


async def read_team_new_member_daily_cap(conn: Any) -> Decimal | None:
    """The saved team value; ``None`` when nothing is saved.

    A saved row that cannot be read (no encryption key, decryption or parse failure)
    returns ``Decimal("0")``: members without their own row are refused until an
    admin saves the value again. Raising would not refuse, because the budget port
    lets a run through when its check raises.
    """
    return await _read_team_cap_setting(
        conn, NEW_MEMBER_DAILY_CAP_SETTING_KEY, allow_empty_unlimited=False
    )


async def write_team_new_member_daily_cap(
    cap_usd: float | Decimal | None,
    *,
    actor_user_id: str,
    conn: Any = None,
) -> None:
    """Save the team value (admin only); ``None`` removes it so ``dalton.yaml`` applies."""
    await _write_team_cap_setting(
        NEW_MEMBER_DAILY_CAP_SETTING_KEY,
        cap_usd,
        actor_user_id=actor_user_id,
        error_label="新成员默认日预算",
        store_none_as_empty=False,
        conn=conn,
    )


async def read_team_notional_daily_cap(
    conn: Any,
    tier: Literal["internal", "external"],
) -> Any:
    """Read the saved team subscription notional daily cap for ``tier``.

    Returns:
    - ``NOTIONAL_CAP_UNSET`` when nothing is saved (caller falls back to ``dalton.yaml``);
    - ``None`` when explicitly cleared to unlimited;
    - ``Decimal`` when set (or ``Decimal("0")`` fail-closed on decrypt/parse error).
    """
    meta = _NOTIONAL_SETTING_META.get(tier)
    if meta is None:
        raise ValueError(f"unsupported notional cap tier: {tier!r}")
    return await _read_team_cap_setting(conn, meta[0], allow_empty_unlimited=True)


async def write_team_notional_daily_cap(
    tier: Literal["internal", "external"],
    cap_usd: float | Decimal | None,
    *,
    actor_user_id: str,
    conn: Any = None,
) -> None:
    """Save the team subscription notional daily cap for ``tier`` (``None`` = explicit unlimited)."""
    meta = _NOTIONAL_SETTING_META.get(tier)
    if meta is None:
        raise ValueError(f"unsupported notional cap tier: {tier!r}")
    await _write_team_cap_setting(
        meta[0],
        cap_usd,
        actor_user_id=actor_user_id,
        error_label=meta[1],
        store_none_as_empty=True,
        conn=conn,
    )
