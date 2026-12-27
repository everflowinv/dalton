"""Discord team channel validation, active reference scanning, and single-entry mutations."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import logging
import re
from typing import Any

from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.channel_targets import parse_channel_target
from src.dalton.company_identity import reject_company_system_auth
from src.dalton.database import channel_gateway as cg_db
from src.dalton.ops_notify_targets import (
    OpsNotifyTargetsReadError,
    read_ops_notify_targets,
)
from src.dalton.services.company_task_read import is_shared_company_agent
from src.server.services.channel_settings import _field
from src.server.services.turn_runtime import turn_route
from src.server.utils.pg_sanitize import normalize_uuid

logger = logging.getLogger(__name__)

DISCORD_SNOWFLAKE_RE = re.compile(r"^[0-9]{5,32}$")
DISCORD_CHANNEL_SNOWFLAKE_RE = re.compile(r"^[0-9]{17,20}$")
DISCORD_MAX_SNOWFLAKE_INT = (1 << 64) - 1


def is_valid_discord_channel_snowflake(raw: str | None) -> bool:
    """True when ``raw`` is a 17-20 digit Discord snowflake strictly below 2^64."""
    cleaned = str(raw or "").strip()
    if not DISCORD_CHANNEL_SNOWFLAKE_RE.fullmatch(cleaned):
        return False
    return int(cleaned) <= DISCORD_MAX_SNOWFLAKE_INT


def discord_channel_is_guild_text(channel: Mapping[str, Any] | None) -> bool:
    """True only for a guild text channel (type 0) or announcement channel (type 5).

    DM (type 1), group DM (type 3), threads, and a missing ``guild_id`` are rejected.
    """
    if not isinstance(channel, Mapping):
        return False
    raw_type = channel.get("type")
    if isinstance(raw_type, bool) or not isinstance(raw_type, int):
        return False
    guild_id = str(channel.get("guild_id") or "").strip()
    return raw_type in (0, 5) and bool(guild_id)


def _fetch_discord_channel_sync(channel_id: str, token: str) -> dict[str, Any]:
    import urllib.request

    url = f"https://discord.com/api/v10/channels/{channel_id}"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bot {token}",
            "User-Agent": "DaltonDataTasks",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("discord channel payload is not an object")
    return payload


async def lookup_discord_guild_text_channel(
    channel_id: str,
) -> tuple[bool, str | None, str | None]:
    """Check a ``discord:channel:`` id and return ``(ok, err, channel_name)`` in one lookup.

    The gateway holds ``DALTON_DISCORD_BOT_TOKEN`` and checks the same rule in
    ``checkTargetLive`` before every send. When the backend has no token, this
    returns ``(True, None, None)`` so authorization is not failed closed ahead of that check.
    """
    from src.dalton.deployment_credentials import get_credential_group

    discord_group = get_credential_group("discord_bot")
    token = discord_group.values.get("DALTON_DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return True, None, None
    cleaned_id = str(channel_id or "").strip()
    if not DISCORD_SNOWFLAKE_RE.match(cleaned_id):
        return False, "Discord channel id is not a snowflake.", None
    try:
        payload = await asyncio.to_thread(_fetch_discord_channel_sync, cleaned_id, token)
    except Exception as exc:
        logger.warning("Discord channel lookup failed for %s: %s", cleaned_id, exc)
        return False, "Discord channel lookup failed.", None
    if discord_channel_is_guild_text(payload):
        raw_name = str(payload.get("name") or "").strip()
        return True, None, raw_name or None
    return False, "Discord channel target must be a guild text channel.", None


async def verify_discord_channel_is_guild_text(channel_id: str) -> tuple[bool, str | None]:
    """Check a ``discord:channel:`` id when this process has the bot token."""
    ok, err, _name = await lookup_discord_guild_text_channel(channel_id)
    return ok, err


def _matches_discord_channel(raw: object, channel_id: str) -> bool:
    parsed = parse_channel_target(raw)
    return (
        parsed is not None
        and parsed.platform == "discord"
        and parsed.kind == "group"
        and parsed.ident == channel_id
    )


def _list_matches_discord_channel(items: Any, channel_id: str) -> bool:
    if not isinstance(items, (list, tuple)):
        return False
    return any(_matches_discord_channel(item, channel_id) for item in items)


def _channel_in_use_http_error(refs: list[dict[str, Any]]) -> HTTPException:
    has_unverified = any(r.get("kind") == "ops_notify_unverified" for r in refs)
    has_other = any(r.get("kind") != "ops_notify_unverified" for r in refs)
    if has_unverified and has_other:
        message = "这个 Discord 频道仍被当前通知配置使用，且暂时无法核对运维通知设置，无法移除。"
    elif has_unverified:
        message = "暂时无法核对运维通知设置，无法确认这个 Discord 频道是否仍在使用。"
    else:
        message = "这个 Discord 频道仍被当前通知配置使用，请先取消绑定后再移除。"
    return HTTPException(
        status_code=409,
        detail={
            "code": "channel_in_use",
            "message": message,
            "references": refs,
        },
    )


async def find_discord_team_channel_references(
    cur: Any,
    *,
    channel_id: str,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Scan all 4 active reference classes for Discord team channel ``channel_id`` using unlocked SELECTs."""
    cleaned_id = str(channel_id or "").strip()
    chat_addr = f"discord:{cleaned_id}"

    # 1. Read active automations, data task defs, user preferences, and Discord user settings.
    await cur.execute(
        """
        SELECT automation_id::text AS automation_id,
               user_id,
               scope,
               workspace_id::text AS workspace_id,
               name,
               notify_storage_mode,
               notify_routes,
               metadata,
               delivery_config
        FROM automations
        WHERE deleted_at IS NULL
        ORDER BY name ASC, automation_id ASC
        """
    )
    auto_rows = [dict(r) for r in await cur.fetchall()]

    await cur.execute(
        """
        SELECT job_key, title, notify_storage_mode, notify_routes
        FROM dalton_data_task_defs
        WHERE deleted_at IS NULL
        ORDER BY title ASC, job_key ASC
        """
    )
    data_task_rows = [dict(r) for r in await cur.fetchall()]

    await cur.execute(
        """
        SELECT user_id, model_preference
        FROM user_preferences
        WHERE model_preference ? 'dalton_notify_routes'
        ORDER BY user_id ASC
        """
    )
    pref_rows = [dict(r) for r in await cur.fetchall()]

    await cur.execute(
        """
        SELECT user_id, apps
        FROM dalton_channel_user_settings
        WHERE apps ? 'discord'
        ORDER BY user_id ASC
        """
    )
    settings_rows = [dict(r) for r in await cur.fetchall()]

    apps_by_user: dict[str, dict[str, Any]] = {}
    for s_row in settings_rows:
        uid = str(s_row.get("user_id") or "").strip()
        apps = s_row.get("apps")
        if uid and isinstance(apps, Mapping):
            apps_by_user[uid] = dict(apps)

    # Batch-fetch workspace rows needed for turn_route (delivery_config) & workspace_output labels.
    ws_ids_needed: set[str] = set()
    for auto_row in auto_rows:
        raw_dc = auto_row.get("delivery_config")
        methods = raw_dc.get("methods") if isinstance(raw_dc, Mapping) else None
        if isinstance(methods, list) and methods:
            norm_ws = normalize_uuid(auto_row.get("workspace_id"))
            if norm_ws:
                ws_ids_needed.add(norm_ws)
    for apps in apps_by_user.values():
        discord_cfg = apps.get("discord")
        auto_out = (
            discord_cfg.get("automation_output")
            if isinstance(discord_cfg, Mapping)
            else None
        )
        if isinstance(auto_out, Mapping):
            for ws_key, target_val in auto_out.items():
                if _matches_discord_channel(target_val, cleaned_id):
                    norm_ws = normalize_uuid(ws_key)
                    if norm_ws:
                        ws_ids_needed.add(norm_ws)

    workspaces_by_id: dict[str, dict[str, Any]] = {}
    if ws_ids_needed:
        await cur.execute(
            """
            SELECT workspace_id::text AS workspace_id, user_id, name, status
            FROM workspaces
            WHERE workspace_id = ANY(%s::uuid[])
            """,
            (sorted(ws_ids_needed),),
        )
        for ws_row in await cur.fetchall():
            wid = normalize_uuid(ws_row.get("workspace_id")) or str(
                ws_row.get("workspace_id") or ""
            ).strip()
            if wid:
                workspaces_by_id[wid] = dict(ws_row)

    # Collect raw hits first so we can batch-resolve user display labels once.
    raw_refs: list[dict[str, Any]] = []
    owner_uids_needed: set[str] = set()
    active_automations_by_id: dict[str, tuple[str, str]] = {}

    # Category 1: Active automations (report_profile, task_row notify_routes, delivery_config.methods).
    for auto_row in auto_rows:
        auto_id = str(auto_row.get("automation_id") or "").strip()
        auto_name = str(auto_row.get("name") or auto_id).strip() or auto_id
        owner_uid = str(auto_row.get("user_id") or "").strip()
        storage_mode = str(auto_row.get("notify_storage_mode") or "legacy").strip() or "legacy"
        if auto_id:
            active_automations_by_id[auto_id] = (auto_name, storage_mode)

        is_company = is_shared_company_agent(auto_row)
        matched = False

        # (1) metadata.report_profile: company tasks ignore report_targets at runtime.
        meta = auto_row.get("metadata")
        rp = meta.get("report_profile") if isinstance(meta, Mapping) else None
        if isinstance(rp, Mapping):
            rp_fields = (
                ("text_targets", "failure_targets")
                if is_company
                else ("report_targets", "text_targets", "failure_targets")
            )
            for rp_field in rp_fields:
                if _list_matches_discord_channel(rp.get(rp_field), cleaned_id):
                    matched = True
                    break

        # (2) task_row notify_routes
        if not matched and storage_mode == "task_row":
            if _list_matches_discord_channel(auto_row.get("notify_routes"), cleaned_id):
                matched = True

        # (3) delivery_config.methods via shared turn_route + I-8 resolver
        if not matched:
            raw_dc = auto_row.get("delivery_config")
            methods = raw_dc.get("methods") if isinstance(raw_dc, Mapping) else None
            if isinstance(methods, list) and methods:
                norm_ws = normalize_uuid(auto_row.get("workspace_id"))
                ws_row = workspaces_by_id.get(norm_ws) if norm_ws else None
                route = turn_route(owner_uid, ws_row)
                eff_ws_id = (
                    (normalize_uuid(route.workspace_id) or str(route.workspace_id).strip())
                    if route.role == "analyst" and route.workspace_id
                    else None
                )
                owner_apps = apps_by_user.get(owner_uid)
                for raw_entry in methods:
                    entry_str = str(raw_entry or "").strip()
                    if not entry_str:
                        continue
                    plat, resolved_addr = cg_db.resolve_automation_delivery_entry(
                        entry_str,
                        apps_cfg=owner_apps,
                        delivery_workspace_id=eff_ws_id,
                    )
                    if plat == "discord" and _matches_discord_channel(resolved_addr, cleaned_id):
                        matched = True
                        break

        if matched:
            if is_company:
                raw_refs.append(
                    {
                        "kind": "company_automation",
                        "name": auto_name,
                        "automation_id": auto_id,
                    }
                )
            else:
                if owner_uid:
                    owner_uids_needed.add(owner_uid)
                raw_refs.append(
                    {
                        "kind": "personal_automation",
                        "name": auto_name,
                        "_owner_uid": owner_uid,
                        "automation_id": auto_id,
                    }
                )

    # Category 2: Scheduled data tasks (task_row -> table column; legacy -> primary admin pref).
    prefs_by_user: dict[str, Mapping[str, Any]] = {}
    for p_row in pref_rows:
        uid = str(p_row.get("user_id") or "").strip()
        mp = p_row.get("model_preference")
        if uid and isinstance(mp, Mapping):
            prefs_by_user[uid] = mp

    has_legacy_data_task = any(
        (str(dt.get("notify_storage_mode") or "legacy").strip() or "legacy") != "task_row"
        for dt in data_task_rows
    )
    pm_data_routes: dict[str, list[str]] = {}
    if has_legacy_data_task:
        from src.dalton.access_tiers import get_primary_admin_user_id
        from src.dalton.autonomy.system_jobs import _extract_data_routes_from_model_pref

        pm_uid = await get_primary_admin_user_id(conn=conn)
        if pm_uid:
            pm_data_routes = _extract_data_routes_from_model_pref(
                prefs_by_user.get(str(pm_uid).strip())
            )

    for dt_row in data_task_rows:
        job_key = str(dt_row.get("job_key") or "").strip()
        if not job_key:
            continue
        task_title = str(dt_row.get("title") or job_key).strip() or job_key
        storage_mode = str(dt_row.get("notify_storage_mode") or "legacy").strip() or "legacy"
        if storage_mode == "task_row":
            targets = dt_row.get("notify_routes")
        else:
            targets = pm_data_routes.get(job_key.lower(), [])
        if _list_matches_discord_channel(targets, cleaned_id):
            raw_refs.append(
                {
                    "kind": "data_task",
                    "name": task_title,
                    "job_key": job_key,
                }
            )

    # Category 3: Personal notification routes (user_preferences & dalton_channel_user_settings).
    for p_row in pref_rows:
        uid = str(p_row.get("user_id") or "").strip()
        mp = p_row.get("model_preference")
        raw_routes = mp.get("dalton_notify_routes") if isinstance(mp, Mapping) else None
        if not uid or not isinstance(raw_routes, Mapping):
            continue
        for route_key in sorted(raw_routes.keys(), key=lambda k: str(k)):
            targets = raw_routes.get(route_key)
            if not _list_matches_discord_channel(targets, cleaned_id):
                continue
            cleaned_key = str(route_key or "").strip()
            if not cleaned_key or cleaned_key.lower().startswith("data:"):
                continue
            if cleaned_key.lower().startswith("automation:"):
                aid = cleaned_key.split(":", 1)[1].strip()
                active_info = active_automations_by_id.get(aid)
                if active_info is None or active_info[1] == "task_row":
                    continue
                route_label = active_info[0]
            else:
                route_label = cleaned_key
            owner_uids_needed.add(uid)
            raw_refs.append(
                {
                    "kind": "personal_notify_route",
                    "_owner_uid": uid,
                    "route": route_label,
                }
            )

    for s_row in settings_rows:
        uid = str(s_row.get("user_id") or "").strip()
        apps = s_row.get("apps")
        discord_cfg = apps.get("discord") if isinstance(apps, Mapping) else None
        if not uid or not isinstance(discord_cfg, Mapping):
            continue
        if _matches_discord_channel(discord_cfg.get("preferred"), cleaned_id):
            owner_uids_needed.add(uid)
            raw_refs.append({"kind": "personal_preferred", "_owner_uid": uid})

        auto_out = discord_cfg.get("automation_output")
        if isinstance(auto_out, Mapping):
            for ws_key in sorted(auto_out.keys(), key=lambda k: str(k)):
                if _matches_discord_channel(auto_out.get(ws_key), cleaned_id):
                    norm_ws = normalize_uuid(ws_key) or str(ws_key).strip()
                    ws_info = workspaces_by_id.get(norm_ws)
                    ws_label = (
                        str(ws_info.get("name") or "").strip()
                        if isinstance(ws_info, Mapping)
                        else ""
                    ) or norm_ws
                    owner_uids_needed.add(uid)
                    raw_refs.append(
                        {
                            "kind": "workspace_output",
                            "_owner_uid": uid,
                            "workspace": ws_label,
                        }
                    )

        allowed_ok, _ = cg_db.is_proactive_target_allowed_in_settings(
            apps, "discord", chat_addr
        )
        if allowed_ok:
            owner_uids_needed.add(uid)
            raw_refs.append({"kind": "agent_messages_allowed", "_owner_uid": uid})

    # Category 4: Global ops notify targets (deployment_settings).
    try:
        ops_snapshot = await read_ops_notify_targets(
            conn=conn,
            raise_on_decrypt_error=True,
        )
        if _list_matches_discord_channel(list(ops_snapshot.targets), cleaned_id):
            raw_refs.append({"kind": "ops_notify_target"})
    except OpsNotifyTargetsReadError:
        raw_refs.append({"kind": "ops_notify_unverified"})

    # Batch-resolve owner display names for referenced users.
    owner_label_by_uid: dict[str, str] = {}
    if owner_uids_needed:
        await cur.execute(
            """
            SELECT user_id, name, email
            FROM users
            WHERE user_id = ANY(%s)
            """,
            (sorted(owner_uids_needed),),
        )
        for u_row in await cur.fetchall():
            uid = str(u_row.get("user_id") or "").strip()
            if uid:
                label = (
                    str(u_row.get("name") or "").strip()
                    or str(u_row.get("email") or "").strip()
                    or uid
                )
                owner_label_by_uid[uid] = label

    refs: list[dict[str, Any]] = []
    for item in raw_refs:
        if "_owner_uid" in item:
            uid = str(item.pop("_owner_uid") or "")
            item["owner"] = owner_label_by_uid.get(uid, uid)
        refs.append(item)
    return refs


async def _load_operator_apps_for_add(
    cur: Any,
    *,
    user_id: str,
) -> tuple[bool, str, dict[str, Any]]:
    await cur.execute(
        """
        SELECT version, apps FROM dalton_channel_user_settings
        WHERE user_id = %s
        """,
        (user_id,),
    )
    row = await cur.fetchone()
    if row:
        return True, str(row["version"]), json.loads(json.dumps(row.get("apps") or {}))

    await cur.execute(
        """
        SELECT platform FROM dalton_channel_identities
        WHERE user_id = %s AND platform <> 'weixin'
        """,
        (user_id,),
    )
    linked = [str(r["platform"]) for r in await cur.fetchall()]
    if has_capability(CapabilityId.CHANNEL_WEIXIN):
        await cur.execute(
            """
            SELECT 1 FROM dalton_channel_weixin_accounts
            WHERE user_id = %s AND status = 'active' AND ilink_user_id IS NOT NULL
            """,
            (user_id,),
        )
        if await cur.fetchone():
            linked.append("weixin")
    return False, "v1", {p: cg_db.default_app_settings(p) for p in sorted(linked)}


async def _mutate_discord_team_channel_add_once(
    *,
    user_id: str,
    channel_id: str,
    version: str,
    cleaned_name: str,
    conn: Any = None,
) -> dict[str, Any]:
    chat_addr = f"discord:{channel_id}"
    async with cg_db.get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cg_db._lock_user_settings_rows_in_tx(cur, [user_id])
                has_row, current_version, current_apps = await _load_operator_apps_for_add(
                    cur, user_id=user_id
                )
                if str(version) != current_version:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "version_conflict",
                            "message": f"Channel settings version conflict: expected {current_version}, got {version}.",
                        },
                    )

                for lock_plat, lock_addr in cg_db.sort_group_chat_lock_keys(
                    [("discord", chat_addr)]
                ):
                    await cg_db._acquire_group_chat_lock(cur, lock_plat, lock_addr)

                await cur.execute(
                    """
                    SELECT workspace_id, chat_name
                    FROM dalton_channel_chat_bindings
                    WHERE platform = 'discord' AND chat_address = %s
                    FOR UPDATE
                    """,
                    (chat_addr,),
                )
                existing_binding = await cur.fetchone()
                prev_ws_id = (
                    normalize_uuid(existing_binding["workspace_id"])
                    if existing_binding and existing_binding.get("workspace_id")
                    else None
                )
                prev_chat_name = (
                    str(existing_binding.get("chat_name") or "").strip() or None
                    if existing_binding
                    else None
                )

                candidate_apps = json.loads(json.dumps(current_apps))
                discord_cfg = candidate_apps.get("discord")
                if not isinstance(discord_cfg, dict):
                    discord_cfg = cg_db.default_app_settings("discord")
                    candidate_apps["discord"] = discord_cfg
                chats_map = discord_cfg.get("chats")
                if not isinstance(chats_map, dict):
                    chats_map = {}
                    discord_cfg["chats"] = chats_map

                if chat_addr in chats_map:
                    if existing_binding is not None:
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "code": "invalid",
                                "message": "This Discord channel is already registered.",
                                "problems": [
                                    {
                                        "field": _field("discord", "chats", chat_addr),
                                        "message": "This Discord channel is already registered.",
                                    }
                                ],
                            },
                        )
                    existing_entry = chats_map.get(chat_addr)
                    restored_entry = (
                        dict(existing_entry)
                        if isinstance(existing_entry, dict)
                        else {}
                    )
                    raw_existing_ws = restored_entry.get("workspace_id")
                    existing_ws = (
                        (
                            normalize_uuid(raw_existing_ws)
                            or str(raw_existing_ws).strip()
                        )
                        if raw_existing_ws is not None
                        and str(raw_existing_ws).strip()
                        else None
                    )
                    if existing_ws is not None:
                        ws_ok, ws_err, ws_row = await cg_db._verify_workspace_write_permission(
                            cur,
                            existing_ws,
                            user_id,
                            conn=owned_conn,
                        )
                        if ws_row is None:
                            existing_ws = None
                        elif not ws_ok:
                            raise HTTPException(
                                status_code=403,
                                detail={
                                    "code": ws_err or "workspace_write_denied",
                                    "message": "This channel is bound to a workspace you cannot write to.",
                                },
                            )
                    restored_entry["workspace_id"] = existing_ws
                    if cleaned_name:
                        restored_entry["name"] = cleaned_name
                    chats_map[chat_addr] = restored_entry
                    effective_ws_id = existing_ws
                    chat_name_val = (
                        str(restored_entry.get("name") or "").strip() or None
                    )
                else:
                    new_entry: dict[str, Any] = {"workspace_id": prev_ws_id}
                    effective_name = cleaned_name or prev_chat_name or ""
                    if effective_name:
                        new_entry["name"] = effective_name
                    chats_map[chat_addr] = new_entry
                    effective_ws_id = prev_ws_id
                    chat_name_val = cleaned_name or None

                await cg_db.upsert_group_chat_binding_in_tx(
                    cur,
                    platform="discord",
                    chat_address=chat_addr,
                    chat_name=chat_name_val,
                    workspace_id=effective_ws_id,
                    bound_by_user_id=user_id,
                    existing_binding=existing_binding,
                )

                new_version = cg_db.bump_version_str(current_version)
                if has_row:
                    await cur.execute(
                        """
                        UPDATE dalton_channel_user_settings
                        SET version = %s, apps = %s, updated_at = NOW()
                        WHERE user_id = %s
                        """,
                        (new_version, Jsonb(candidate_apps), user_id),
                    )
                else:
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_user_settings (
                            user_id, version, apps, updated_at
                        )
                        VALUES (%s, %s, %s, NOW())
                        """,
                        (user_id, new_version, Jsonb(candidate_apps)),
                    )
                return {
                    "version": new_version,
                    "settings": candidate_apps,
                    "changes": [f"discord.chats.{chat_addr}"],
                }


async def _mutate_discord_team_channel_rename_once(
    *,
    user_id: str,
    channel_id: str,
    version: str,
    cleaned_name: str,
    conn: Any = None,
) -> dict[str, Any]:
    chat_addr = f"discord:{channel_id}"
    if not cleaned_name:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid",
                "message": "Channel name is required.",
                "problems": [
                    {
                        "field": _field("discord", "chats", chat_addr, "name"),
                        "message": "Channel name is required.",
                    }
                ],
            },
        )

    async with cg_db.get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                # Level 1: lock ONLY the operator's settings row (never all users).
                await cg_db._lock_user_settings_rows_in_tx(cur, [user_id])
                await cur.execute(
                    """
                    SELECT version, apps FROM dalton_channel_user_settings
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )
                op_row = await cur.fetchone()
                current_version = str(op_row["version"]) if op_row else "v1"
                current_apps = (
                    json.loads(json.dumps(op_row.get("apps") or {})) if op_row else {}
                )
                if str(version) != current_version:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "version_conflict",
                            "message": f"Channel settings version conflict: expected {current_version}, got {version}.",
                        },
                    )

                # Level 2 -> Level 6
                for lock_plat, lock_addr in cg_db.sort_group_chat_lock_keys(
                    [("discord", chat_addr)]
                ):
                    await cg_db._acquire_group_chat_lock(cur, lock_plat, lock_addr)

                await cur.execute(
                    """
                    SELECT workspace_id, chat_name
                    FROM dalton_channel_chat_bindings
                    WHERE platform = 'discord' AND chat_address = %s
                    FOR UPDATE
                    """,
                    (chat_addr,),
                )
                existing_binding = await cur.fetchone()

                discord_cfg = current_apps.get("discord")
                chats_map = (
                    discord_cfg.get("chats")
                    if isinstance(discord_cfg, dict)
                    else None
                )
                has_personal = isinstance(chats_map, dict) and chat_addr in chats_map
                has_shared = existing_binding is not None
                if not has_shared and not has_personal:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "not_found",
                            "message": "Discord channel is not registered.",
                        },
                    )

                if has_shared:
                    await cur.execute(
                        """
                        UPDATE dalton_channel_chat_bindings
                        SET chat_name = %s, updated_at = NOW()
                        WHERE platform = 'discord' AND chat_address = %s
                        """,
                        (cleaned_name, chat_addr),
                    )

                if has_personal:
                    assert isinstance(chats_map, dict)
                    existing_entry = chats_map.get(chat_addr)
                    updated_entry = (
                        dict(existing_entry)
                        if isinstance(existing_entry, dict)
                        else {}
                    )
                    if "workspace_id" not in updated_entry:
                        updated_entry["workspace_id"] = None
                    updated_entry["name"] = cleaned_name
                    chats_map[chat_addr] = updated_entry
                    new_version = cg_db.bump_version_str(current_version)
                    await cur.execute(
                        """
                        UPDATE dalton_channel_user_settings
                        SET version = %s, apps = %s, updated_at = NOW()
                        WHERE user_id = %s
                        """,
                        (new_version, Jsonb(current_apps), user_id),
                    )
                    return {
                        "version": new_version,
                        "settings": current_apps,
                        "changes": [f"discord.chats.{chat_addr}.name"],
                    }

                return {
                    "version": current_version,
                    "settings": current_apps,
                    "changes": [f"discord.chats.{chat_addr}.name"],
                }


async def _mutate_discord_team_channel_remove_once(
    *,
    user_id: str,
    channel_id: str,
    version: str,
    conn: Any = None,
) -> dict[str, Any]:
    """Fixed 6-step clean transaction for Discord team channel removal (§2.3 #2)."""
    chat_addr = f"discord:{channel_id}"

    # Step 1: Unlocked read-only reference pre-check before taking any locks.
    async with cg_db.get_db_connection(conn) as pre_conn:
        async with pre_conn.transaction():
            async with pre_conn.cursor(row_factory=dict_row) as pre_cur:
                pre_refs = await find_discord_team_channel_references(
                    pre_cur,
                    channel_id=channel_id,
                    conn=pre_conn,
                )
    if pre_refs:
        raise _channel_in_use_http_error(pre_refs)

    # Steps 2-6: Open a clean new transaction with strictly ascending locks (Level 1 -> Level 2 -> Level 6).
    async with cg_db.get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                # Step 2: Query current holders and lock Level 1 settings rows in ascending user_id order.
                await cur.execute(
                    """
                    SELECT user_id
                    FROM dalton_channel_user_settings
                    WHERE jsonb_typeof(apps -> 'discord' -> 'chats') = 'object'
                      AND jsonb_exists(apps -> 'discord' -> 'chats', %s)
                    ORDER BY user_id ASC
                    """,
                    (chat_addr,),
                )
                initial_holders = {
                    str(r["user_id"]).strip()
                    for r in await cur.fetchall()
                    if str(r.get("user_id") or "").strip()
                }
                locked_uids = await cg_db._lock_user_settings_rows_in_tx(
                    cur, initial_holders | {user_id}
                )

                await cur.execute(
                    """
                    SELECT user_id, version, apps
                    FROM dalton_channel_user_settings
                    WHERE user_id = ANY(%s)
                    ORDER BY user_id ASC
                    """,
                    (sorted(locked_uids),),
                )
                locked_rows: dict[str, dict[str, Any]] = {
                    str(r["user_id"]).strip(): {
                        "version": str(r["version"]),
                        "apps": json.loads(json.dumps(r.get("apps") or {})),
                    }
                    for r in await cur.fetchall()
                    if str(r.get("user_id") or "").strip()
                }

                op_row = locked_rows.get(user_id)
                current_version = op_row["version"] if op_row is not None else "v1"
                if str(version) != current_version:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "version_conflict",
                            "message": f"Channel settings version conflict: expected {current_version}, got {version}.",
                        },
                    )

                # Step 3: Acquire Level 2 group lock & Level 6 shared row lock via unified lock sorter.
                for lock_plat, lock_addr in cg_db.sort_group_chat_lock_keys(
                    [("discord", chat_addr)]
                ):
                    await cg_db._acquire_group_chat_lock(cur, lock_plat, lock_addr)

                await cur.execute(
                    """
                    SELECT workspace_id, chat_name
                    FROM dalton_channel_chat_bindings
                    WHERE platform = 'discord' AND chat_address = %s
                    FOR UPDATE
                    """,
                    (chat_addr,),
                )
                existing_binding = await cur.fetchone()

                holders_to_update: list[str] = []
                for uid in sorted(locked_uids):
                    u_row = locked_rows.get(uid)
                    if u_row is None:
                        continue
                    d_cfg = u_row["apps"].get("discord")
                    chats_obj = d_cfg.get("chats") if isinstance(d_cfg, dict) else None
                    if isinstance(chats_obj, dict) and chat_addr in chats_obj:
                        holders_to_update.append(uid)

                if existing_binding is None and not holders_to_update:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "not_found",
                            "message": "Discord channel is not registered.",
                        },
                    )

                # Step 4: Re-read holders under lock; abort with 409 if any new unlocked holder appeared.
                await cur.execute(
                    """
                    SELECT user_id
                    FROM dalton_channel_user_settings
                    WHERE jsonb_typeof(apps -> 'discord' -> 'chats') = 'object'
                      AND jsonb_exists(apps -> 'discord' -> 'chats', %s)
                    ORDER BY user_id ASC
                    """,
                    (chat_addr,),
                )
                re_read_holders = {
                    str(r["user_id"]).strip()
                    for r in await cur.fetchall()
                    if str(r.get("user_id") or "").strip()
                }
                if not re_read_holders.issubset(locked_uids):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "channel_concurrent_update",
                            "message": "频道刚被更新，请重试。",
                        },
                    )

                # Step 5: Re-check active references under lock using plain unlocked SELECTs.
                post_refs = await find_discord_team_channel_references(
                    cur,
                    channel_id=channel_id,
                    conn=owned_conn,
                )
                if post_refs:
                    raise _channel_in_use_http_error(post_refs)

                # Step 6: Delete personal copies for all locked holders + shared binding row.
                final_op_version = current_version
                final_op_apps = op_row["apps"] if op_row is not None else {}
                for uid in holders_to_update:
                    u_row = locked_rows[uid]
                    u_apps = u_row["apps"]
                    u_apps["discord"]["chats"].pop(chat_addr, None)
                    bumped_ver = cg_db.bump_version_str(u_row["version"])
                    await cur.execute(
                        """
                        UPDATE dalton_channel_user_settings
                        SET version = %s, apps = %s, updated_at = NOW()
                        WHERE user_id = %s
                        """,
                        (bumped_ver, Jsonb(u_apps), uid),
                    )
                    if uid == user_id:
                        final_op_version = bumped_ver
                        final_op_apps = u_apps

                await cur.execute(
                    """
                    DELETE FROM dalton_channel_chat_bindings
                    WHERE platform = 'discord' AND chat_address = %s
                    """,
                    (chat_addr,),
                )

                return {
                    "version": final_op_version,
                    "settings": final_op_apps,
                    "changes": [f"discord.chats.{chat_addr}"],
                }


async def mutate_discord_team_channel(
    *,
    user_id: str,
    action: str,
    channel_id: str,
    version: str,
    name: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Single-entry admin mutation (``add`` / ``rename`` / ``remove``) for Discord team channels."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        raise HTTPException(status_code=400, detail="user_id is required")
    reject_company_system_auth(cleaned_uid)

    cleaned_action = str(action or "").strip().lower()
    if cleaned_action not in ("add", "rename", "remove"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid",
                "message": f"Unsupported Discord channel action: {cleaned_action!r}",
            },
        )
    if not isinstance(version, str) or not version.strip():
        raise HTTPException(status_code=422, detail="version is required.")

    cleaned_channel_id = str(channel_id or "").strip()
    if not is_valid_discord_channel_snowflake(cleaned_channel_id):
        raise HTTPException(
            status_code=422,
            detail="Discord channel ID must be a 17-20 digit snowflake below 2^64.",
        )

    cleaned_name = str(name).strip() if isinstance(name, str) else ""
    if len(cleaned_name) > 255:
        raise HTTPException(
            status_code=422,
            detail="Channel display name must be 255 characters or fewer.",
        )

    if cleaned_action == "add":
        return await cg_db._run_tx_with_retry(
            "mutate_discord_team_channel.add",
            conn,
            lambda attempt_conn: _mutate_discord_team_channel_add_once(
                user_id=cleaned_uid,
                channel_id=cleaned_channel_id,
                version=version,
                cleaned_name=cleaned_name,
                conn=attempt_conn,
            ),
        )
    if cleaned_action == "rename":
        return await cg_db._run_tx_with_retry(
            "mutate_discord_team_channel.rename",
            conn,
            lambda attempt_conn: _mutate_discord_team_channel_rename_once(
                user_id=cleaned_uid,
                channel_id=cleaned_channel_id,
                version=version,
                cleaned_name=cleaned_name,
                conn=attempt_conn,
            ),
        )
    return await cg_db._run_tx_with_retry(
        "mutate_discord_team_channel.remove",
        conn,
        lambda attempt_conn: _mutate_discord_team_channel_remove_once(
            user_id=cleaned_uid,
            channel_id=cleaned_channel_id,
            version=version,
            conn=attempt_conn,
        ),
    )
