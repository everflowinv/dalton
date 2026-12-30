"""Unit tests for sync22 Step 6a: channel DM bot switching, 6h retention,
cross-DM watch handover, /stop run ownership, deleted-bot interrupt fallback,
and /main cleanup.

Reuses ``InMemoryChannelStore`` and ``_make_fake_db_from_handler`` from
``test_channel_gateway.py`` (no duplicated test doubles); all mocks use
``unittest.mock.create_autospec``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.dalton.app import channels_router as ch_router_mod
from src.dalton.database import channel_gateway as cg_db
from src.dalton.database.channel_gateway import CHIEF_OF_STAFF_DISPLAY_NAME
from src.server.database import pool as db_pool
from src.server.database.home_workspace import get_home_workspace_id
from src.server.services import account as account_service
from src.server.services.bots import service as bots_service
from tests.unit.dalton.test_channel_gateway import (
    InMemoryChannelStore,
    SERVICE_TOKEN,
    _make_fake_db_from_handler,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


class BotChannelStore(InMemoryChannelStore):
    """Thin extension of ``InMemoryChannelStore`` adding ``bots`` + d085 constraints."""

    def __init__(self) -> None:
        super().__init__()
        self.current_time = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
        self.gateway_lease = {
            "singleton_id": 1,
            "instance_id": "gw-bot-test",
            "epoch": 1,
            "expires_at": self.current_time + timedelta(hours=24),
            "updated_at": self.current_time,
        }
        self.bots: dict[str, dict[str, Any]] = {}
        self.context_menu_drafts: dict[str, dict[str, Any]] = {}

    def add_identity(self, *, user_id: str, platform: str, platform_user_id: str) -> None:
        self.identities[(platform, platform_user_id)] = {
            "user_id": user_id,
            "platform": platform,
            "platform_user_id": platform_user_id,
            "platform_username": platform_user_id,
        }
        home_ws_id = get_home_workspace_id(user_id)
        self.workspaces.setdefault(
            home_ws_id,
            {
                "workspace_id": UUID(home_ws_id),
                "user_id": user_id,
                "name": "Home",
                "status": "ready",
            },
        )

    def add_workspace(self, *, user_id: str, name: str, workspace_id: str | None = None) -> str:
        wid = workspace_id or str(uuid4())
        self.workspaces[wid] = {
            "workspace_id": UUID(wid),
            "user_id": user_id,
            "name": name,
            "status": "ready",
        }
        return wid

    def add_bot(
        self,
        *,
        user_id: str,
        name: str,
        handle: str,
        reach: str = "all",
        reply_style: str = "one_answer",
        workspace_id: str | None = None,
        archived: bool = False,
    ) -> tuple[str, str]:
        bot_id = str(uuid4())
        thread_id = str(uuid4())
        thread_ws_id = (
            workspace_id
            if reach == "workspace" and workspace_id
            else get_home_workspace_id(user_id)
        )
        self.bots[bot_id] = {
            "bot_id": UUID(bot_id),
            "user_id": user_id,
            "name": name,
            "handle": handle,
            "reach": reach,
            "workspace_id": UUID(workspace_id) if workspace_id else None,
            "settings": {"reply_style": reply_style, "work_style": "auto"},
            "keeps_description": False,
            "created_at": self.current_time,
        }
        self.conversation_threads[thread_id] = {
            "conversation_thread_id": UUID(thread_id),
            "workspace_id": UUID(thread_ws_id),
            "external_id": None,
            "platform": None,
            "bot_id": UUID(bot_id),
            "bot_role": "conversation",
            "archived_at": self.current_time if archived else None,
        }
        return bot_id, thread_id

    def delete_bot_with_fk(self, bot_id: str) -> None:
        """Simulate ``bots_db.delete_bot`` + FK ``ON DELETE SET NULL`` on ``override_bot_id``."""
        self.bots.pop(bot_id, None)
        for th in self.conversation_threads.values():
            if th.get("bot_id") and str(th["bot_id"]) == bot_id:
                th["bot_id"] = None
                th["bot_role"] = None
                th["archived_at"] = self.current_time
        for row in self.session_generations.values():
            if row.get("override_bot_id") and str(row["override_bot_id"]) == bot_id:
                row["override_bot_id"] = None

    async def handle_sql(self, sql: str, params: Any) -> Any:
        norm = " ".join(sql.split())
        now = self.current_time

        # Unified personal reach='all' Home Bot query
        if "FROM bots b JOIN conversation_threads t" in norm:
            uid, home_ws = str(params[0]), str(params[1])
            p_idx = 2
            filter_bid = None
            filter_handle = None
            filter_tid = None
            if "AND b.bot_id = %s" in norm:
                filter_bid = str(params[p_idx])
                p_idx += 1
            if "AND lower(b.handle) = %s" in norm:
                filter_handle = str(params[p_idx]).lower()
                p_idx += 1
            if "AND t.conversation_thread_id = %s" in norm:
                filter_tid = str(params[p_idx])
            out = []
            for bid, bot in self.bots.items():
                if bot["user_id"] != uid or bot["reach"] != "all":
                    continue
                if filter_bid is not None and bid != filter_bid:
                    continue
                if filter_handle is not None and str(bot["handle"]).lower() != filter_handle:
                    continue
                for tid, th in self.conversation_threads.items():
                    if (
                        th.get("bot_id")
                        and str(th["bot_id"]) == bid
                        and th.get("bot_role") == "conversation"
                        and str(th["workspace_id"]) == home_ws
                        and th.get("archived_at") is None
                        and (filter_tid is None or tid == filter_tid)
                    ):
                        out.append(
                            {
                                **bot,
                                "thread_id": th["conversation_thread_id"],
                                "thread_workspace_id": th["workspace_id"],
                                "archived_at": th["archived_at"],
                            }
                        )
            return out

        if "FROM conversation_threads WHERE conversation_thread_id = %s" in norm:
            # Enforce real `conversation_threads` column names (not `external_thread_id`)
            select_clause = norm.split("FROM conversation_threads", 1)[0]
            assert select_clause.upper().startswith("SELECT ")
            requested_cols = [
                c.strip().split()[-1] for c in select_clause[7:].split(",")
            ]
            th = self.conversation_threads.get(str(params[0]))
            if not th:
                return []
            # Thread rows carry the real column names, so a misspelt column fails here.
            unknown_cols = [c for c in requested_cols if c not in th]
            if unknown_cols:
                raise AssertionError(
                    f"Unknown conversation_threads column(s): {unknown_cols}"
                )
            return [{c: th.get(c) for c in requested_cols}]

        # Track override_bot_id + enforce d085 mutual-exclusivity CHECK constraint
        if "UPDATE dalton_channel_session_generations SET generation = %s" in norm:
            res = await super().handle_sql(sql, params)
            key = (str(params[-3]), str(params[-2]), str(params[-1]))
            row = self.session_generations.get(key)
            if row is not None:
                if "override_bot_id = NULL" in norm:
                    row["override_bot_id"] = None
                elif "override_bot_id = %s" in norm:
                    bot_idx = 5 if "pending_interrupt = NULL" in norm else 6
                    row["override_bot_id"] = params[bot_idx]
                if (
                    row.get("override_workspace_id") is not None
                    and row.get("override_bot_id") is not None
                ):
                    raise AssertionError(
                        "ck_dalton_channel_session_target_exclusive violated"
                    )
            return res

        # I-1 bot direct thread routing
        if (
            "UPDATE dalton_channel_inbound_events SET dalton_user_id = %s, workspace_id = %s, thread_id = %s, external_thread_id = NULL"
            in norm
        ):
            key = (str(params[-2]), str(params[-1]))
            row = self.inbound_events.get(key)
            if not row:
                return []
            row["dalton_user_id"] = str(params[0])
            row["workspace_id"] = UUID(str(params[1]))
            row["thread_id"] = UUID(str(params[2]))
            row["external_thread_id"] = None
            row["session_generation"] = int(params[3])
            p_snap = params[4].obj if hasattr(params[4], "obj") else params[4]
            row["pending_interrupt_snapshot"] = p_snap
            raw_p = params[5].obj if hasattr(params[5], "obj") else params[5]
            row["raw_payload"] = dict(raw_p)
            row["thread_scope_key"] = str(params[6])
            row["updated_at"] = now
            return [dict(row)]

        # I-1 cross-DM bot watch handover (preserves last_seen_turn_index and pending_interrupt)
        if (
            "INSERT INTO dalton_channel_thread_watches" in norm
            and "WHERE dalton_channel_thread_watches.dalton_user_id = EXCLUDED.dalton_user_id"
            in norm
        ):
            tid, uid, plat, addr, scope, gen = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                str(params[3]),
                str(params[4]),
                int(params[5]),
            )
            prev = self.thread_watches.get(tid)
            if prev is not None and str(prev.get("dalton_user_id") or "") != uid:
                return []
            self.thread_watches[tid] = {
                "thread_id": UUID(tid),
                "dalton_user_id": uid,
                "platform": plat,
                "target_address": addr,
                "scope_key": scope,
                "generation": gen,
                "last_seen_turn_index": int((prev or {}).get("last_seen_turn_index") or 0),
                "watch_active": True,
                "pending_interrupt": (prev or {}).get("pending_interrupt"),
                "created_at": (prev or {}).get("created_at") or now,
                "updated_at": now,
            }
            return []

        if (
            "SELECT 1 FROM dalton_channel_inbound_events WHERE platform = %s AND dalton_user_id = %s AND thread_id = %s AND external_thread_id IS NULL"
            in norm
        ):
            plat, uid, tid = str(params[0]), str(params[1]), str(params[2])
            for r in self.inbound_events.values():
                if (
                    r.get("platform") == plat
                    and r.get("dalton_user_id") == uid
                    and str(r.get("thread_id") or "") == tid
                    and r.get("external_thread_id") is None
                ):
                    return [{"?column?": 1}]
            return []

        if (
            "SELECT 1 FROM dalton_channel_inbound_events WHERE platform = %s AND dalton_user_id = %s AND thread_scope_key = %s AND thread_id = %s AND external_thread_id IS NULL"
            in norm
        ):
            plat, uid, scope, tid = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                str(params[3]),
            )
            for r in self.inbound_events.values():
                if (
                    r.get("platform") == plat
                    and r.get("dalton_user_id") == uid
                    and r.get("thread_scope_key") == scope
                    and str(r.get("thread_id") or "") == tid
                    and r.get("external_thread_id") is None
                ):
                    return [{"?column?": 1}]
            return []

        # Discord context-menu drafts + identity FOR SHARE + ctx: bot inbound insert
        if (
            "FROM dalton_channel_identities WHERE platform = 'discord' AND platform_user_id = %s"
            in norm
        ):
            ident = self.identities.get(("discord", str(params[0])))
            return [dict(ident)] if ident else []

        if "FROM dalton_channel_context_menu_drafts WHERE draft_nonce_hash = %s" in norm:
            d = self.context_menu_drafts.get(str(params[0]))
            return [dict(d)] if d else []

        if "UPDATE dalton_channel_context_menu_drafts SET consumed_at = clock_timestamp()" in norm:
            d = self.context_menu_drafts.get(str(params[0]))
            if d and d.get("consumed_at") is None and d["expires_at"] > now:
                d["consumed_at"] = now
                return [{"consumed_at": now}]
            return []

        if (
            "INSERT INTO dalton_channel_inbound_events" in norm
            and "thread_id, external_thread_id" in norm
            and "'discord'" in norm
        ):
            (
                msg_id,
                rk,
                uid,
                chat_type,
                chat_addr,
                scope,
                ws_id,
                tid,
                gen,
                raw_p,
            ) = params
            key = ("discord", str(msg_id))
            if key in self.inbound_events:
                return []
            raw_val = raw_p.obj if hasattr(raw_p, "obj") else raw_p
            row = {
                "platform": "discord",
                "message_id": str(msg_id),
                "request_key": UUID(str(rk)),
                "dalton_user_id": str(uid),
                "chat_type": str(chat_type),
                "chat_address": str(chat_addr),
                "thread_scope_key": str(scope),
                "workspace_id": UUID(str(ws_id)),
                "thread_id": UUID(str(tid)),
                "external_thread_id": None,
                "session_generation": int(gen),
                "run_id": None,
                "status": "pending",
                "fallback_pending": False,
                "raw_payload": dict(raw_val),
                "event_kind": "message",
                "created_at": now,
                "updated_at": now,
            }
            self.inbound_events[key] = row
            return [dict(row)]

        return await super().handle_sql(sql, params)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    store = BotChannelStore()
    fake_get_db, _ = _make_fake_db_from_handler(store.handle_sql)
    monkeypatch.setattr(cg_db, "get_db_connection", fake_get_db)
    monkeypatch.setattr(db_pool, "get_db_connection", fake_get_db)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_PROFILE", "everflow")

    bots_enabled_state = {"enabled": True}

    async def _bots_enabled(user_id: str) -> bool:
        return bots_enabled_state["enabled"]

    monkeypatch.setattr(
        bots_service,
        "enabled",
        create_autospec(bots_service.enabled, side_effect=_bots_enabled),
    )

    async def _get_tier(user_id: str, **kwargs: Any) -> str:
        return "internal"

    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, side_effect=_get_tier),
    )

    writable_ws_calls: list[str] = []

    async def _writable_ws(user_id: str) -> dict[str, str]:
        writable_ws_calls.append(user_id)
        home_id = get_home_workspace_id(user_id)
        return {
            wid: str(w["name"])
            for wid, w in store.workspaces.items()
            if w["user_id"] == user_id and wid != home_id
        }

    monkeypatch.setattr(
        cg_db,
        "_get_writable_workspace_names",
        create_autospec(cg_db._get_writable_workspace_names, side_effect=_writable_ws),
    )

    async def _lookup_ext(platform: str, ext_id: str, user_id: str) -> str | None:
        for tid, th in store.conversation_threads.items():
            if th.get("external_id") == ext_id:
                return tid
        return None

    monkeypatch.setattr(
        cg_db,
        "lookup_thread_by_external_id",
        create_autospec(cg_db.lookup_thread_by_external_id, side_effect=_lookup_ext),
    )

    handles_by_tid: dict[str, str] = {}

    async def _auth_handle(user_id: str | None, thread_id: str | None) -> str | None:
        return handles_by_tid.get(str(thread_id or ""))

    monkeypatch.setattr(
        cg_db,
        "authorized_thread_handle",
        create_autospec(cg_db.authorized_thread_handle, side_effect=_auth_handle),
    )

    from src.dalton.services import member_removal_state

    async def _not_revoked(user_id: str, conn: Any = None) -> None:
        return None

    monkeypatch.setattr(
        member_removal_state,
        "require_member_access_not_revoked",
        create_autospec(
            member_removal_state.require_member_access_not_revoked,
            side_effect=_not_revoked,
        ),
    )

    standing_ok = account_service.Standing(
        account=None, sent=None, suspended_hint=False
    )

    async def _read_standing(
        user_id: str, *, unknown_on_cache_error: bool = False
    ) -> account_service.Standing:
        return standing_ok

    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(account_service.read_standing, side_effect=_read_standing),
    )

    monkeypatch.setattr(
        cg_db,
        "require_channel_platform_capability",
        create_autospec(cg_db.require_channel_platform_capability, return_value=None),
    )
    monkeypatch.setattr(
        ch_router_mod,
        "require_channel_platform_capability",
        create_autospec(
            ch_router_mod.require_channel_platform_capability, return_value=None
        ),
    )

    app = FastAPI()
    app.include_router(ch_router_mod.channels_router, prefix="/api/v1/dalton")
    client = TestClient(app)
    headers = {
        "X-Service-Token": SERVICE_TOKEN,
        "X-Gateway-Epoch": "1",
    }
    return {
        "store": store,
        "client": client,
        "headers": headers,
        "bots_enabled_state": bots_enabled_state,
        "handles_by_tid": handles_by_tid,
        "writable_ws_calls": writable_ws_calls,
    }


def test_d085_migration_schema_and_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    mig_path = (
        REPO_ROOT / "src/dalton/migrations/versions/d085_channel_session_bot.py"
    )
    spec = importlib.util.spec_from_file_location("d085_channel_session_bot", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "d085"
    assert mod.down_revision == "d084"

    executed: list[str] = []
    mock_execute = create_autospec(
        mod.op.execute,
        side_effect=lambda sql, *a, **kw: executed.append(" ".join(str(sql).split())),
    )
    monkeypatch.setattr(mod.op, "execute", mock_execute)

    mod.upgrade()
    joined_up = "\n".join(executed)
    assert "SET LOCAL lock_timeout = '5s'" in joined_up
    assert (
        "ADD COLUMN IF NOT EXISTS override_bot_id UUID NULL REFERENCES bots(bot_id) ON DELETE SET NULL"
        in joined_up
    )
    assert "ck_dalton_channel_session_target_exclusive" in joined_up
    assert (
        "CHECK (NOT (override_workspace_id IS NOT NULL AND override_bot_id IS NOT NULL))"
        in joined_up
    )
    assert "idx_dalton_channel_session_gen_bot" in joined_up
    assert "WHERE override_bot_id IS NOT NULL" in joined_up

    executed.clear()
    mod.downgrade()
    joined_down = "\n".join(executed)
    assert "DROP INDEX IF EXISTS idx_dalton_channel_session_gen_bot" in joined_down
    assert "DROP CONSTRAINT IF EXISTS ck_dalton_channel_session_target_exclusive" in joined_down
    assert "DROP COLUMN IF EXISTS override_bot_id" in joined_down


def test_bot_switch_persists_past_6_hour_inactivity(env: dict[str, Any]) -> None:
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]
    handles: dict[str, str] = env["handles_by_tid"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    ws_id = store.add_workspace(user_id="u-alice", name="Semis")
    bot_id, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Portfolio Desk",
        handle="desk",
        reach="all",
        reply_style="messages",
    )
    handles[bot_tid] = "desk-1024"

    # Realistic Feishu DM payload includes chat_id="oc_feishu_dm_1"
    r_sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_feishu_dm_1",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "bot_handle": "@desk",
            "message_id": "om_sw_desk",
        },
    )
    assert r_sw.status_code == 200
    sw = r_sw.json()
    assert sw["ok"] is True
    assert sw["switched"] is True
    assert sw["override_bot_id"] == bot_id
    assert sw["override_workspace_id"] is None
    assert sw["thread_id"] == bot_tid
    assert "thread_handle" not in sw
    assert sw["bot_reply_style"] == "messages"
    gen_after_switch = sw["generation"]

    # Read-only workspace_list without message_id does NOT add bot fields,
    # and bot_list while on a bot does NOT enumerate all writable workspaces.
    ro_wl = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "feishu",
            "dalton_user_id": "u-alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "is_internal_query": True,
        },
    ).json()
    assert ro_wl["ok"] is True
    assert "override_bot_id" not in ro_wl
    assert "current_bot" not in ro_wl
    assert "bot_reply_style" not in ro_wl

    env["writable_ws_calls"].clear()
    r_bl_active = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_list",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_feishu_dm_1",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_bl_on_bot",
        },
    ).json()
    assert r_bl_active["ok"] is True
    assert r_bl_active["current_target_type"] == "bot"
    assert env["writable_ws_calls"] == []

    # Advance clock by 8 hours (> 6h SESSION_INACTIVITY_TIMEOUT) -> bot selection stays active
    store.current_time = store.current_time + timedelta(hours=8)
    r_in = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_after_8h",
        },
    )
    assert r_in.status_code == 200
    inb = r_in.json()
    assert inb["allowed"] is True
    assert inb["thread_id"] == bot_tid
    assert inb["external_thread_id"] is None
    assert inb["thread_handle"] == "desk-1024"
    assert inb["bot_id"] == bot_id
    assert inb["bot_handle"] == "desk"
    assert inb["bot_reply_style"] == "messages"
    assert inb["generation"] == gen_after_switch
    assert inb["bot_fallback_notice"] is None

    # Workspace override STILL expires after > 6h
    r_ws = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_feishu_dm_1",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "workspace_id": ws_id,
            "message_id": "om_sw_ws",
        },
    ).json()
    assert r_ws["ok"] is True
    assert r_ws["override_bot_id"] is None
    assert r_ws["override_workspace_id"] == ws_id

    store.current_time = store.current_time + timedelta(hours=7)
    r_in_ws_exp = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_ws_after_7h",
        },
    ).json()
    assert r_in_ws_exp["workspace_id"] == get_home_workspace_id("u-alice")
    assert r_in_ws_exp["generation"] == r_ws["generation"] + 1


def test_real_dm_payloads_accepted_and_missing_chat_type_rejected(
    env: dict[str, Any],
) -> None:
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    store.add_identity(user_id="u-alice", platform="discord", platform_user_id="dc_alice")
    store.add_identity(user_id="u-bob", platform="feishu", platform_user_id="ou_bob")
    ws_alice = store.add_workspace(user_id="u-alice", name="Alpha")

    alice_bot_id, alice_bot_tid = store.add_bot(
        user_id="u-alice",
        name="Home Helper",
        handle="home-bot",
        reach="all",
        reply_style="one_answer",
    )
    store.add_bot(
        user_id="u-alice",
        name="Workspace Helper",
        handle="ws-bot",
        reach="workspace",
        workspace_id=ws_alice,
    )
    store.add_bot(user_id="u-bob", name="Bob Bot", handle="bob-bot", reach="all")
    store.add_bot(
        user_id="u-alice",
        name="Archived Bot",
        handle="old-bot",
        reach="all",
        archived=True,
    )

    # 1. Feishu real DM carries chat_id="oc_dm_real_123"
    r_fs_list = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_list",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_real_123",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_real_fs_list",
        },
    ).json()
    assert r_fs_list["ok"] is True
    assert r_fs_list["default_target_name"] == CHIEF_OF_STAFF_DISPLAY_NAME
    assert [b["handle"] for b in r_fs_list["bots"]] == ["home-bot"]

    # 2. Discord real DM carries numeric channel snowflake chat_id
    r_dc_sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "dm",
            "chat_id": "123456789012345678",
            "chat_address": "discord:@me",
            "scope_key": "dm:dc_alice",
            "bot_handle": "@home-bot",
            "message_id": "dc_real_sw",
        },
    ).json()
    assert r_dc_sw["ok"] is True
    assert r_dc_sw["override_bot_id"] == alice_bot_id
    assert r_dc_sw["thread_id"] == alice_bot_tid

    # 3. Discord native DM command carries chat_id="@me" and keeps bot on /workspace list & /new
    r_dc_native_list = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "dm",
            "chat_id": "@me",
            "chat_address": "discord:@me",
            "scope_key": "dm:dc_alice",
            "message_id": "dc_native_list",
            "native_interaction": True,
        },
    ).json()
    assert r_dc_native_list["ok"] is True
    assert r_dc_native_list["override_bot_id"] == alice_bot_id
    assert r_dc_native_list["current_target_type"] == "bot"

    r_dc_ws_list = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "dm",
            "chat_id": "@me",
            "chat_address": "discord:@me",
            "scope_key": "dm:dc_alice",
            "message_id": "dc_native_ws_list",
            "native_interaction": True,
        },
    ).json()
    assert r_dc_ws_list["ok"] is True
    assert r_dc_ws_list["override_bot_id"] == alice_bot_id

    # 4. Missing or empty chat_type is NOT treated as DM (nor missing chat_address)
    for idx, bad in enumerate(
        (
            {"chat_address": "feishu:@me", "scope_key": "dm:ou_alice"},  # omitted chat_type
            {"chat_type": "", "chat_address": "feishu:@me", "scope_key": "dm:ou_alice"},
            {"chat_type": "dm", "scope_key": "dm:ou_alice"},  # omitted chat_address
            {"chat_type": "group", "chat_address": "feishu:oc_grp", "scope_key": "chat:oc_grp"},
            {"chat_type": "dm", "chat_address": "feishu:oc_grp", "scope_key": "dm:ou_alice"},
            {"chat_type": "dm", "chat_address": "feishu:@me", "scope_key": "chat:oc_grp"},
            {"chat_type": "dm", "chat_address": "feishu:@me", "scope_key": "dm:ou_bob"},
        )
    ):
        r_bad = client.post(
            "/api/v1/dalton/channels/internal/session/command",
            headers=headers,
            json={
                "cmd": "bot_switch",
                "platform": "feishu",
                "platform_user_id": "ou_alice",
                "bot_handle": "home-bot",
                "message_id": f"om_bad_dm_{idx}",
                **bad,
            },
        ).json()
        assert r_bad["ok"] is False
        assert r_bad["deny_reason"] == "bot_dm_only"

    # 5. Workspace-reach bot and another user's bot are refused
    for mid, handle in (("om_ws_bot", "@ws-bot"), ("om_bob_bot", "bob-bot")):
        r_ref = client.post(
            "/api/v1/dalton/channels/internal/session/command",
            headers=headers,
            json={
                "cmd": "bot_switch",
                "platform": "feishu",
                "platform_user_id": "ou_alice",
                "chat_type": "dm",
                "chat_id": "oc_dm_real_123",
                "chat_address": "feishu:@me",
                "scope_key": "dm:ou_alice",
                "bot_handle": handle,
                "message_id": mid,
            },
        ).json()
        assert r_ref["ok"] is False
        assert r_ref["deny_reason"] == "bot_not_found"


def test_cross_dm_handover_only_on_new_inbound_preserves_interrupt_and_blocks_late_reclaim(
    env: dict[str, Any],
) -> None:
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    store.add_identity(user_id="u-alice", platform="discord", platform_user_id="dc_alice")
    bot_id, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Macro Desk",
        handle="macro",
        reach="all",
        reply_style="one_answer",
    )

    # Feishu DM (gen=7) speaks first -> I-1 registers watch on Feishu
    store.session_generations[("feishu", "dm:ou_alice", "u-alice")] = {
        "platform": "feishu",
        "scope_key": "dm:ou_alice",
        "dalton_user_id": "u-alice",
        "generation": 7,
        "override_workspace_id": None,
        "override_bot_id": bot_id,
        "pending_interrupt": None,
        "selection_initialized_at": store.current_time,
        "last_conversation_activity_at": store.current_time,
        "updated_at": store.current_time,
    }
    r_fs_in = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_fs_1",
        },
    ).json()
    assert r_fs_in["thread_id"] == bot_tid

    saved_interrupt = {
        "interrupt_id": "int_preserve_me",
        "thread_id": bot_tid,
        "run_id": "run_fs_1",
        "generation": 7,
    }
    r_fs_prog = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_fs_1",
            "status": "streaming",
            "thread_id": bot_tid,
            "run_id": "run_fs_1",
            "turn_index": 1,
            "thread_watch": {
                "thread_id": bot_tid,
                "dalton_user_id": "u-alice",
                "platform": "feishu",
                "target_address": "feishu:@me",
                "scope_key": "dm:ou_alice",
                "generation": 7,
                "last_seen_turn_index": 1,
                "watch_active": True,
                "pending_interrupt": saved_interrupt,
            },
        },
    )
    assert r_fs_prog.status_code == 200
    assert store.thread_watches[bot_tid]["platform"] == "feishu"
    assert store.thread_watches[bot_tid]["pending_interrupt"] == saved_interrupt

    # Discord DM (SMALLER gen=2) sends a new message -> I-1 hands over watch atomically
    # AND preserves existing pending_interrupt + last_seen_turn_index
    store.session_generations[("discord", "dm:dc_alice", "u-alice")] = {
        "platform": "discord",
        "scope_key": "dm:dc_alice",
        "dalton_user_id": "u-alice",
        "generation": 2,
        "override_workspace_id": None,
        "override_bot_id": bot_id,
        "pending_interrupt": None,
        "selection_initialized_at": store.current_time,
        "last_conversation_activity_at": store.current_time,
        "updated_at": store.current_time,
    }
    r_dc_in = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "dm",
            "chat_address": "discord:@me",
            "thread_scope_key": "dm:dc_alice",
            "message_id": "dc_msg_1",
        },
    ).json()
    assert r_dc_in["thread_id"] == bot_tid
    w = store.thread_watches[bot_tid]
    assert w["platform"] == "discord"
    assert w["target_address"] == "discord:@me"
    assert w["scope_key"] == "dm:dc_alice"
    assert w["generation"] == 2
    assert w["last_seen_turn_index"] == 1
    assert w["pending_interrupt"] == saved_interrupt

    # Discord turn progress without pending_interrupt key preserves pending_interrupt too
    r_dc_prog = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "discord",
            "message_id": "dc_msg_1",
            "status": "streaming",
            "thread_id": bot_tid,
            "run_id": "run_dc_1",
            "turn_index": 2,
            "thread_watch": {
                "thread_id": bot_tid,
                "dalton_user_id": "u-alice",
                "platform": "discord",
                "target_address": "discord:@me",
                "scope_key": "dm:dc_alice",
                "generation": 2,
                "last_seen_turn_index": 2,
                "watch_active": True,
            },
        },
    )
    assert r_dc_prog.status_code == 200
    assert store.thread_watches[bot_tid]["pending_interrupt"] == saved_interrupt

    # Feishu old turn finishes late and posts completion with thread_watch -> MUST NOT reclaim!
    r_fs_late = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_fs_1",
            "status": "completed",
            "fallback_pending": False,
            "thread_watch": {
                "thread_id": bot_tid,
                "dalton_user_id": "u-alice",
                "platform": "feishu",
                "target_address": "feishu:@me",
                "scope_key": "dm:ou_alice",
                "generation": 7,
                "last_seen_turn_index": 1,
                "watch_active": True,
            },
        },
    )
    assert r_fs_late.status_code == 200
    assert store.inbound_events[("feishu", "om_fs_1")]["status"] == "completed"
    w_after_late = store.thread_watches[bot_tid]
    assert w_after_late["platform"] == "discord"
    assert w_after_late["target_address"] == "discord:@me"
    assert w_after_late["scope_key"] == "dm:dc_alice"
    assert w_after_late["generation"] == 2
    assert w_after_late["last_seen_turn_index"] == 2

    # Even AFTER the Bot is deleted, Feishu's late completion with thread_watch MUST succeed
    # (no 409) and MUST leave Discord's watch untouched.
    store.delete_bot_with_fk(bot_id)
    r_fs_late_after_del = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_fs_1",
            "status": "completed",
            "thread_id": bot_tid,
            "fallback_pending": False,
            "thread_watch": {
                "thread_id": bot_tid,
                "dalton_user_id": "u-alice",
                "platform": "feishu",
                "target_address": "feishu:@me",
                "scope_key": "dm:ou_alice",
                "generation": 7,
                "last_seen_turn_index": 3,
                "watch_active": True,
            },
        },
    )
    assert r_fs_late_after_del.status_code == 200
    w_after_del = store.thread_watches[bot_tid]
    assert w_after_del["platform"] == "discord"
    assert w_after_del["target_address"] == "discord:@me"
    assert w_after_del["scope_key"] == "dm:dc_alice"
    assert w_after_del["generation"] == 2
    assert w_after_del["last_seen_turn_index"] == 2

    # Non-bot thread STILL rejects cross-platform watch write with 409 platform_mismatch
    plain_tid = str(uuid4())
    store.conversation_threads[plain_tid] = {
        "conversation_thread_id": UUID(plain_tid),
        "workspace_id": UUID(get_home_workspace_id("u-alice")),
        "external_id": "feishu:dm:ou_alice:gen:1",
        "platform": "feishu",
        "bot_id": None,
        "bot_role": None,
        "archived_at": None,
    }
    store.thread_watches[plain_tid] = {
        "thread_id": UUID(plain_tid),
        "dalton_user_id": "u-alice",
        "platform": "feishu",
        "target_address": "feishu:@me",
        "scope_key": "dm:ou_alice",
        "generation": 1,
        "last_seen_turn_index": 1,
        "watch_active": True,
        "pending_interrupt": None,
    }
    r_mismatch = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "thread_watch": {
                "thread_id": plain_tid,
                "dalton_user_id": "u-alice",
                "platform": "discord",
                "target_address": "discord:@me",
                "scope_key": "dm:dc_alice",
                "generation": 1,
                "last_seen_turn_index": 2,
                "watch_active": True,
            },
        },
    )
    assert r_mismatch.status_code == 409
    assert store.thread_watches[plain_tid]["platform"] == "feishu"


def test_stop_ignores_web_steer_automation_and_other_channel_runs(
    env: dict[str, Any],
) -> None:
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    store.add_identity(user_id="u-alice", platform="discord", platform_user_id="dc_alice")
    _, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Ops Bot",
        handle="ops",
        reach="all",
    )

    for plat, puid, cid, mid in (
        ("feishu", "ou_alice", "oc_dm_ops", "om_sw_fs"),
        ("discord", "dc_alice", "999888777666555444", "dc_sw_dc"),
    ):
        r = client.post(
            "/api/v1/dalton/channels/internal/session/command",
            headers=headers,
            json={
                "cmd": "bot_switch",
                "platform": plat,
                "platform_user_id": puid,
                "chat_type": "dm",
                "chat_id": cid,
                "chat_address": f"{plat}:@me",
                "scope_key": f"dm:{puid}",
                "bot_handle": "ops",
                "message_id": mid,
            },
        ).json()
        assert r["ok"] is True

    # 1. Web UI run in progress + Feishu DM steers into it (steered_into_run_id) -> /stop MUST NOT cancel!
    web_run_id = str(uuid4())
    store.conversation_responses[web_run_id] = {
        "conversation_thread_id": bot_tid,
        "status": "in_progress",
        "metadata": {"run_origin": "turn"},
    }
    client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_steer_web",
        },
    )
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_steer_web",
            "status": "steered",
            "thread_id": bot_tid,
            "steered_into_run_id": web_run_id,
        },
    )
    r_stop_steered = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_ops",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_stop_after_steer",
        },
    ).json()
    assert r_stop_steered["ok"] is True
    assert r_stop_steered["thread_id"] == bot_tid
    assert r_stop_steered["run_id"] is None
    assert r_stop_steered["command_effect_status"] == "done"

    # 2. Automation run in progress -> /stop MUST NOT cancel
    store.conversation_responses.clear()
    auto_run_id = str(uuid4())
    store.conversation_responses[auto_run_id] = {
        "conversation_thread_id": bot_tid,
        "status": "in_progress",
        "metadata": {"automation_id": "auto-1", "run_origin": "automation"},
    }
    r_stop_auto = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_ops",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_stop_auto",
        },
    ).json()
    assert r_stop_auto["ok"] is True
    assert r_stop_auto["run_id"] is None
    assert r_stop_auto["command_effect_status"] == "done"

    # 3. Feishu DM-initiated run -> Discord /stop MUST NOT cancel, Feishu /stop DOES
    store.conversation_responses.clear()
    fs_run_id = str(uuid4())
    client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_turn_fs",
        },
    )
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_turn_fs",
            "status": "streaming",
            "thread_id": bot_tid,
            "run_id": fs_run_id,
            "turn_index": 1,
        },
    )
    store.conversation_responses[fs_run_id] = {
        "conversation_thread_id": bot_tid,
        "status": "in_progress",
        "metadata": {"run_origin": "turn"},
    }

    r_stop_dc = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "dm",
            "chat_id": "999888777666555444",
            "chat_address": "discord:@me",
            "scope_key": "dm:dc_alice",
            "message_id": "dc_stop_other",
        },
    ).json()
    assert r_stop_dc["ok"] is True
    assert r_stop_dc["run_id"] is None
    assert r_stop_dc["command_effect_status"] == "done"

    r_stop_fs = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_ops",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_stop_own",
        },
    ).json()
    assert r_stop_fs["ok"] is True
    assert r_stop_fs["thread_id"] == bot_tid
    assert r_stop_fs["run_id"] == fs_run_id
    assert r_stop_fs["command_effect_status"] == "pending_cancel"


def test_deleted_bot_or_mismatched_interrupt_advances_generation_and_clears_interrupt(
    env: dict[str, Any],
) -> None:
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    bot_id, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Deal Desk",
        handle="deal",
        reach="all",
    )

    r_sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_deal",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "bot_handle": "@deal",
            "message_id": "om_sw_deal",
        },
    ).json()
    gen_on_bot = r_sw["generation"]

    # 1. Valid bot with pending_interrupt pointing to another thread -> bumps generation & clears interrupt
    other_tid = str(uuid4())
    store.session_generations[("feishu", "dm:ou_alice", "u-alice")][
        "pending_interrupt"
    ] = {
        "interrupt_id": "int_other_thread",
        "thread_id": other_tid,
        "generation": gen_on_bot,
    }
    r_mismatch_int = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_bot_mismatched_int",
        },
    ).json()
    assert r_mismatch_int["allowed"] is True
    assert r_mismatch_int["thread_id"] == bot_tid
    assert r_mismatch_int["pending_interrupt"] is None
    assert r_mismatch_int["generation"] == gen_on_bot + 1
    gen_after_int = r_mismatch_int["generation"]

    # 2. Delete bot while pending_interrupt is active -> FK clears override_bot_id,
    # next DM message bumps generation, clears interrupt, emits notice, routes to Home.
    store.session_generations[("feishu", "dm:ou_alice", "u-alice")][
        "pending_interrupt"
    ] = {
        "interrupt_id": "int_pending_deal",
        "thread_id": bot_tid,
        "run_id": "run_deal_1",
        "generation": gen_after_int,
    }
    store.delete_bot_with_fk(bot_id)
    assert (
        store.session_generations[("feishu", "dm:ou_alice", "u-alice")][
            "override_bot_id"
        ]
        is None
    )

    r_first = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_first_after_delete",
        },
    ).json()
    assert r_first["allowed"] is True
    assert r_first["pending_interrupt"] is None
    assert r_first["generation"] == gen_after_int + 1
    assert r_first["workspace_id"] == get_home_workspace_id("u-alice")
    assert r_first["thread_id"] is None
    assert r_first["external_thread_id"] == f"feishu:dm:ou_alice:gen:{gen_after_int + 1}"
    assert r_first["bot_reply_style"] is None
    assert CHIEF_OF_STAFF_DISPLAY_NAME in (r_first["bot_fallback_notice"] or "")


def test_main_new_and_bots_disabled_fallback(env: dict[str, Any]) -> None:
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]
    bots_enabled_state: dict[str, bool] = env["bots_enabled_state"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    bot_id, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Earnings Bot",
        handle="earnings",
        reach="all",
        reply_style="messages",
    )

    r_sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_earn",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "command_arg": "earnings",
            "message_id": "om_sw_earn",
        },
    ).json()
    assert r_sw["ok"] is True
    gen_bot = r_sw["generation"]
    store.session_generations[("feishu", "dm:ou_alice", "u-alice")][
        "pending_interrupt"
    ] = {
        "interrupt_id": "int_earn",
        "thread_id": bot_tid,
        "generation": gen_bot,
    }

    # /new with real Feishu DM chat_id does NOT archive or clear override_bot_id
    r_new = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_earn",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_new_on_bot",
        },
    ).json()
    assert r_new["ok"] is False
    assert r_new["deny_reason"] == "bot_continuous_conversation"
    assert "@earnings" in (r_new.get("message") or "")
    assert CHIEF_OF_STAFF_DISPLAY_NAME in (r_new.get("message") or "")
    assert (
        store.session_generations[("feishu", "dm:ou_alice", "u-alice")]["override_bot_id"]
        == bot_id
    )

    # /main clears override_bot_id + pending_interrupt and bumps generation
    r_main = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_earn",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "target_kind": "home",
            "message_id": "om_main_clear",
        },
    ).json()
    assert r_main["ok"] is True
    assert r_main["switched"] is True
    assert r_main["is_home"] is True
    assert r_main["override_bot_id"] is None
    assert r_main["workspace_name"] == CHIEF_OF_STAFF_DISPLAY_NAME
    assert r_main["generation"] == gen_bot + 1

    # Switch back, then disable bots -> next DM falls back to Home and clears interrupt
    r_sw2 = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_earn",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "bot_handle": "@earnings",
            "message_id": "om_sw_earn_2",
        },
    ).json()
    gen_bot2 = r_sw2["generation"]
    store.session_generations[("feishu", "dm:ou_alice", "u-alice")][
        "pending_interrupt"
    ] = {
        "interrupt_id": "int_earn_2",
        "thread_id": bot_tid,
        "generation": gen_bot2,
    }
    bots_enabled_state["enabled"] = False
    r_disabled = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_after_disable",
        },
    ).json()
    assert r_disabled["allowed"] is True
    assert r_disabled["pending_interrupt"] is None
    assert r_disabled["generation"] == gen_bot2 + 1
    assert r_disabled["workspace_id"] == get_home_workspace_id("u-alice")
    assert CHIEF_OF_STAFF_DISPLAY_NAME in (r_disabled["bot_fallback_notice"] or "")
    row = store.session_generations[("feishu", "dm:ou_alice", "u-alice")]
    assert row["override_bot_id"] is None
    assert row["pending_interrupt"] is None


def test_bot_list_and_stop_preserve_valid_bot_pending_interrupt(
    env: dict[str, Any],
) -> None:
    """R3 #1: Valid pending_interrupt on the active Bot survives `/bot` and `/stop` without bumping generation."""
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    bot_id, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Alpha Desk",
        handle="alpha",
        reach="all",
    )

    sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_alpha",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "bot_handle": "@alpha",
            "message_id": "om_sw_alpha",
        },
    ).json()
    assert sw["ok"] is True
    gen_bot = sw["generation"]

    valid_interrupt = {
        "interrupt_id": "int_bot_valid",
        "thread_id": bot_tid,
        "run_id": "run_bot_valid",
        "generation": gen_bot,
    }
    sess_key = ("feishu", "dm:ou_alice", "u-alice")
    store.session_generations[sess_key]["pending_interrupt"] = dict(valid_interrupt)

    r_list = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_list",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_alpha",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_bot_list_keep_int",
        },
    ).json()
    assert r_list["ok"] is True
    assert r_list["override_bot_id"] == bot_id
    assert r_list["generation"] == gen_bot
    assert store.session_generations[sess_key]["pending_interrupt"] == valid_interrupt

    r_stop = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_id": "oc_dm_alpha",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "message_id": "om_stop_keep_int",
        },
    ).json()
    assert r_stop["ok"] is True
    assert r_stop["override_bot_id"] == bot_id
    assert r_stop["generation"] == gen_bot
    assert store.session_generations[sess_key]["pending_interrupt"] == valid_interrupt


def test_bot_commands_require_message_id(env: dict[str, Any]) -> None:
    """R3 #2: `bot_list` and `bot_switch` missing `message_id` return 400 and never mutate session state."""
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_alice")
    store.add_bot(user_id="u-alice", name="Alpha Desk", handle="alpha", reach="all")

    for payload in (
        {
            "cmd": "bot_list",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
        },
        {
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_alice",
            "bot_handle": "@alpha",
            "message_id": "   ",
        },
    ):
        resp = client.post(
            "/api/v1/dalton/channels/internal/session/command",
            headers=headers,
            json=payload,
        )
        assert resp.status_code == 400
    assert store.session_generations == {}
    assert store.inbound_events == {}


def test_stop_background_run_checks_scope_key(env: dict[str, Any]) -> None:
    """R3 #3: Background-run `/stop` matches `scope_key` alongside `platform` and `target_address`."""
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_old")
    _, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Ops Bot",
        handle="ops",
        reach="all",
    )
    sw_old = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_old",
            "chat_type": "dm",
            "chat_id": "oc_dm_old",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_old",
            "bot_handle": "@ops",
            "message_id": "om_sw_old",
        },
    ).json()
    assert sw_old["ok"] is True

    # Background run registered under dm:ou_old
    bg_run_id = str(uuid4())
    store.thread_watches[bot_tid] = {
        "thread_id": UUID(bot_tid),
        "dalton_user_id": "u-alice",
        "platform": "feishu",
        "target_address": "feishu:@me",
        "scope_key": "dm:ou_old",
        "generation": sw_old["generation"],
        "last_seen_turn_index": 1,
        "watch_active": True,
        "pending_interrupt": None,
    }
    store.background_runs[bg_run_id] = {
        "run_id": bg_run_id,
        "thread_id": UUID(bot_tid),
        "dalton_user_id": "u-alice",
        "platform": "feishu",
        "target_address": "feishu:@me",
        "turn_index": 2,
        "status": "streaming",
        "fallback_pending": True,
    }
    store.conversation_responses[bg_run_id] = {
        "conversation_thread_id": bot_tid,
        "status": "in_progress",
        "metadata": {"run_origin": "wakeup"},
    }

    # Same-platform rebound DM (dm:ou_new) shares feishu:@me, MUST NOT stop dm:ou_old's run
    store.add_identity(user_id="u-alice", platform="feishu", platform_user_id="ou_new")
    sw_new = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "feishu",
            "platform_user_id": "ou_new",
            "chat_type": "dm",
            "chat_id": "oc_dm_new",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_new",
            "bot_handle": "@ops",
            "message_id": "om_sw_new",
        },
    ).json()
    assert sw_new["ok"] is True

    r_stop_new = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_new",
            "chat_type": "dm",
            "chat_id": "oc_dm_new",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_new",
            "message_id": "om_stop_from_new",
        },
    ).json()
    assert r_stop_new["ok"] is True
    assert r_stop_new["run_id"] is None
    assert r_stop_new["command_effect_status"] == "done"

    # Original DM (dm:ou_old) CAN stop its own background run
    r_stop_old = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_old",
            "chat_type": "dm",
            "chat_id": "oc_dm_old",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_old",
            "message_id": "om_stop_from_old",
        },
    ).json()
    assert r_stop_old["ok"] is True
    assert r_stop_old["run_id"] == bg_run_id
    assert r_stop_old["command_effect_status"] == "pending_cancel"


def test_discord_context_menu_follows_bot_session_target(
    env: dict[str, Any],
) -> None:
    """R3 #4: Discord DM right-click consume routes into the active Bot thread and preserves override_bot_id."""
    import hashlib

    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    headers = env["headers"]

    store.add_identity(user_id="u-alice", platform="discord", platform_user_id="dc_alice")
    bot_id, bot_tid = store.add_bot(
        user_id="u-alice",
        name="Research Bot",
        handle="research",
        reach="all",
        reply_style="messages",
    )

    sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "bot_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "dm",
            "chat_id": "123456789012345678",
            "chat_address": "discord:@me",
            "scope_key": "dm:dc_alice",
            "bot_handle": "@research",
            "message_id": "dc_sw_ctx",
        },
    ).json()
    assert sw["ok"] is True

    nonce = "ctx_bot_nonce_001"
    nonce_hash = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
    store.context_menu_drafts[nonce_hash] = {
        "draft_nonce_hash": nonce_hash,
        "dalton_user_id": "u-alice",
        "clicker_platform_user_id": "dc_alice",
        "source_chat_type": "dm",
        "source_chat_address": "discord:@me",
        "source_guild_id": None,
        "source_channel_id": "123456789012345678",
        "source_channel_type": 1,
        "source_parent_channel_id": None,
        "target_message_id": "msg_target_1",
        "allow_public_thread": False,
        "expires_at": store.current_time + timedelta(minutes=10),
        "consumed_at": None,
    }

    r_consume = client.post(
        "/api/v1/dalton/channels/internal/context-menu/consume",
        headers={**headers, "X-Gateway-Epoch": "1"},
        json={
            "draft_nonce": nonce,
            "clicker_platform_user_id": "dc_alice",
            "delivery_mode": "dm",
            "question": "Summarize this memo",
        },
    )
    assert r_consume.status_code == 200
    body = r_consume.json()
    assert body["ok"] is True
    assert body["thread_id"] == bot_tid
    assert body["external_thread_id"] is None
    assert body["bot_id"] == bot_id
    assert body["bot_handle"] == "research"
    assert body["bot_reply_style"] == "messages"
    # Session row still points to the Bot
    sess_row = store.session_generations[("discord", "dm:dc_alice", "u-alice")]
    assert sess_row["override_bot_id"] == bot_id
    assert sess_row["override_workspace_id"] is None
    # Inbound row points directly to the Bot thread, and watch was handed to Discord DM
    inb_row = store.inbound_events[("discord", body["inbound_message_id"])]
    assert str(inb_row["thread_id"]) == bot_tid
    assert inb_row["external_thread_id"] is None
    assert store.thread_watches[bot_tid]["platform"] == "discord"
    assert store.thread_watches[bot_tid]["scope_key"] == "dm:dc_alice"


@pytest.mark.parametrize("platform", ["feishu", "discord"])
def test_dm_starts_in_and_returns_to_the_default_workspace(
    env: dict[str, Any], platform: str
) -> None:
    """The DM's own ``chats`` entry, else ``default``, is where a DM starts and where six
    quiet hours return it; what the user picks holds until then, and a lost workspace is Home."""
    store: BotChannelStore = env["store"]
    client: TestClient = env["client"]
    store.add_identity(user_id="u-alice", platform=platform, platform_user_id="p_alice")
    home = get_home_workspace_id("u-alice")
    review = store.add_workspace(user_id="u-alice", name="Review")
    other = store.add_workspace(user_id="u-alice", name="Other")
    _, bot_tid = store.add_bot(user_id="u-alice", name="Orange", handle="orange")
    address = f"{platform}:@me"
    n = 0

    def settings(default: str | None, **chats: str | None) -> None:
        store.user_settings["u-alice"] = {
            "user_id": "u-alice",
            "version": "v1",
            "apps": {
                "default": {"workspace_id": default},
                platform: {"chats": {address: {"workspace_id": ws} for ws in chats.values()}},
            },
        }

    def post(path: str, scope: str, **body: Any) -> dict[str, Any]:
        nonlocal n
        n += 1
        return client.post(
            f"/api/v1/dalton/channels/internal/{path}",
            headers=env["headers"],
            json={
                "platform": platform,
                "platform_user_id": "p_alice",
                "chat_type": "dm",
                "chat_address": address,
                "message_id": f"m{n}",
                scope: "dm:p_alice",
                "raw_payload": {"chat_id": "dm_channel_alice"},
                **({"chat_id": "dm_channel_alice"} if scope == "scope_key" else {}),
                **body,
            },
        ).json()

    def say() -> dict[str, Any]:
        return post("inbound/register-and-resolve", "thread_scope_key")

    def command(cmd: str, **body: Any) -> dict[str, Any]:
        return post("session/command", "scope_key", cmd=cmd, **body)

    def quiet() -> None:
        store.current_time += timedelta(hours=6, minutes=1)
        store.gateway_lease["expires_at"] = store.current_time + timedelta(hours=1)

    settings(None, dm=review)
    first = say()
    assert first["workspace_id"] == review
    quiet()
    assert say()["external_thread_id"] == first["external_thread_id"]

    assert command("workspace_switch", target_kind="home")["is_home"] is True
    assert say()["workspace_id"] == home
    assert command("new")["workspace_id"] == home
    quiet()
    assert command("workspace_list", message_id=None, is_internal_query=True)[
        "current_workspace_id"
    ] == review
    assert command("new")["workspace_id"] == review

    assert command("bot_switch", bot_handle="orange")["ok"] is True
    quiet()
    assert say()["thread_id"] == bot_tid
    assert command("workspace_switch", workspace_id=other)["workspace_id"] == other
    quiet()
    settings(other, dm=None)
    assert say()["workspace_id"] == home

    settings(other)
    assert say()["workspace_id"] == home
    quiet()
    assert say()["workspace_id"] == other

    del store.workspaces[other]
    quiet()
    assert say()["workspace_id"] == home
