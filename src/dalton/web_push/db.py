"""Storage helpers for ``dalton_web_push_subscriptions``."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg.rows import dict_row

from src.server.database.pool import get_db_connection
from src.server.database.push_devices import MAX_DEVICES_PER_USER
from src.server.database.sql_fences import advisory_key

_COLUMNS = "id, user_id, endpoint, p256dh, auth, created_at, updated_at"


async def upsert_subscription(
    *,
    user_id: str,
    endpoint: str,
    p256dh: str,
    auth: str,
) -> dict[str, Any]:
    """Save or refresh a browser push subscription.

    Re-submitting an existing endpoint moves it to ``user_id`` and updates its
    keys (e.g., another account signing in on the same phone). Follows the same
    endpoint-then-sorted-account advisory locking and ``clock_timestamp()``
    ordering as ``src.server.database.push_devices.upsert_push_device``.
    """
    async with get_db_connection() as conn, conn.transaction():
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (advisory_key("DALTON_WEB_PUSH_ENDPOINT", endpoint),),
            )
            await cur.execute(
                "SELECT user_id FROM dalton_web_push_subscriptions WHERE endpoint = %s",
                (endpoint,),
            )
            prior = await cur.fetchone()
            accounts = {user_id} | ({str(prior["user_id"])} if prior else set())
            for account in sorted(accounts):
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (advisory_key("DALTON_WEB_PUSH_USER", account),),
                )
            await cur.execute(
                f"""
                INSERT INTO dalton_web_push_subscriptions (
                    user_id, endpoint, p256dh, auth, updated_at
                )
                VALUES (%(user_id)s, %(endpoint)s, %(p256dh)s, %(auth)s, clock_timestamp())
                ON CONFLICT (endpoint) DO UPDATE SET
                    user_id = EXCLUDED.user_id,
                    p256dh = EXCLUDED.p256dh,
                    auth = EXCLUDED.auth,
                    updated_at = EXCLUDED.updated_at
                RETURNING {_COLUMNS}
                """,
                {
                    "user_id": user_id,
                    "endpoint": endpoint,
                    "p256dh": p256dh,
                    "auth": auth,
                },
            )
            row = await cur.fetchone()
            await cur.execute(
                """
                DELETE FROM dalton_web_push_subscriptions
                WHERE user_id = %(user_id)s
                  AND id NOT IN (
                      SELECT id FROM dalton_web_push_subscriptions
                      WHERE user_id = %(user_id)s
                      ORDER BY updated_at DESC, id DESC
                      LIMIT %(keep)s
                  )
                """,
                {"user_id": user_id, "keep": MAX_DEVICES_PER_USER},
            )
            return dict(row)


async def list_subscriptions(user_id: str) -> list[dict[str, Any]]:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"SELECT {_COLUMNS} FROM dalton_web_push_subscriptions "
                "WHERE user_id = %s ORDER BY created_at, id",
                (user_id,),
            )
            return [dict(r) for r in await cur.fetchall()]


async def get_subscription_owner(endpoint: str) -> str | None:
    """Return the current ``user_id`` owning ``endpoint``, or None if deleted."""
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT user_id FROM dalton_web_push_subscriptions WHERE endpoint = %s",
                (endpoint,),
            )
            row = await cur.fetchone()
            return str(row["user_id"]) if row else None


async def delete_subscription(user_id: str, endpoint: str) -> bool:
    """Delete ``endpoint`` only when it belongs to ``user_id``."""
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_web_push_subscriptions "
                "WHERE user_id = %s AND endpoint = %s",
                (user_id, endpoint),
            )
            return cur.rowcount > 0


async def delete_subscription_if_unchanged(endpoint: str, updated_at: datetime) -> bool:
    """Prune an endpoint that answered 404/410 only if it was not re-submitted since."""
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_web_push_subscriptions "
                "WHERE endpoint = %s AND updated_at = %s",
                (endpoint, updated_at),
            )
            return cur.rowcount > 0
