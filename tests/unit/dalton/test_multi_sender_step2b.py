"""Step 2b tests: permanent personal-memory removal once a thread has >1 sender.

Covers:
1. Two users alternating then owner returning -> ``own_data=False`` permanently
   (profile, user memory, personal workflows, channel settings, watchlist, subagents).
2. Mixed two-model history (bound Anthropic thinking + non-binding model) on
   transition -> rebuilds ``STATE_BASELINE`` even with bound thinking, clears
   ``STATE_SYSTEM_PIN``, adds pre-switch Anthropic thinking IDs to
   ``_unsent_thinking_ids``; ``SystemPinMiddleware`` does not paste back old pin.
3. Historical durable rows (``baseline_restated``, ``profile_changed``,
   ``memory_changed:user``) stripped in request view (and compaction summary
   input) without mutating stored history; workspace rows & compaction notes kept.
4. Forks & side chats: borrowed ancestor segments checked in
   ``thread_has_other_senders`` SQL; colleague fork/side-chat from owner's solo
   thread rebuilds baseline and clears ``STATE_SYSTEM_PIN`` on first turn.
5. Post-compaction: keeps ``own_data=False`` / ``shared=True`` permanently.
6. Single-sender thread: byte-identical parity (no ``shared`` key in epoch
   state, no stripping, full profile returned).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from harness.agent.context_stack import SubagentContext, build_context_middleware
from harness.agent.filesystem_routes import resolve_identity_gates
from harness.agent.middleware.compaction.summary_request import _summarizable
from harness.agent.middleware.runtime_context.baseline import (
    BaselineContextMiddleware,
    BaselineSources,
    MemoryTierSource,
)
from harness.agent.middleware.runtime_context.durable import (
    DurableUpdate,
    build_update_message,
    update_text,
)
from harness.agent.middleware.runtime_context.epoch import (
    BaselineEpoch,
    FileEntry,
    Identity,
    Observations,
    Workspace,
    advance_epoch,
)
from harness.agent.middleware.runtime_context.frozen_prompt import (
    STATE_SYSTEM_PIN,
    SystemPinMiddleware,
)
from harness.agent.middleware.runtime_context.profile import ProfileSnapshot
from harness.agent.middleware.runtime_context.state import STATE_BASELINE
from harness.agent.middleware.runtime_context.tail import RowCarrierMiddleware
from harness.agent.middleware.runtime_context.turn_context import TurnContext
from harness.agent.middleware.thinking_binding import (
    UNSENT_THINKING_KEY,
    unsent_thinking,
    without_thinking,
)
from src.dalton import sharing_hooks
from src.dalton.sharing import turn_reports_back_own_data
from src.dalton.watchlist.privacy import sanitize_turn_watchlist_context
from src.server.services.shared_workspaces.turn import TurnIdentity

OWNER = "11111111-1111-1111-1111-111111111111"
COLLEAGUE = "22222222-2222-2222-2222-222222222222"
THREAD_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

OWNER_PROFILE = {
    "name": "OwnerAlice",
    "timezone": "Asia/Shanghai",
    "locale": "zh-CN",
    "agent_preference": {"investment_style": "deep value secret"},
}
COLLEAGUE_PROFILE = {
    "name": "ColleagueBob",
    "timezone": "America/New_York",
    "locale": "en-US",
    "agent_preference": {"investment_style": "macro secret"},
}


def _claude_model() -> SimpleNamespace:
    return SimpleNamespace(model="claude-sonnet-4-5-20250929", model_name="claude-sonnet-4-5-20250929")


def _claude_thinking_msg(msg_id: str, text: str = "owner answer") -> AIMessage:
    return AIMessage(
        id=msg_id,
        content=[
            {"type": "thinking", "thinking": "private reasoning", "signature": "sig-1"},
            {"type": "text", "text": text},
        ],
        response_metadata={
            "reasoning_origin": "anthropic",
            "model_provider": "anthropic",
            "model_name": "claude-sonnet-4-5-20250929",
        },
    )


def _owner_personal_epoch() -> dict:
    epoch = BaselineEpoch(
        epoch=1,
        built_at="2026-12-20T00:00:00+00:00",
        reason="first_turn",
        workspace=Workspace(name="NVDA Research"),
        identity=Identity(name="OwnerAlice", timezone="Asia/Shanghai", locale="zh-CN"),
        profile=ProfileSnapshot(
            user_profile=dict(OWNER_PROFILE),
            user_data_counts={"holdings": 5},
        ),
        memory={
            "user": FileEntry(
                path="/root/.agents/user/memory/memory.md",
                text="- Owner likes concentrated tech",
                sha256="u1",
                exists=True,
            ),
            "workspace": FileEntry(
                path="/root/nvda/.agents/memory/memory.md",
                text="- NVDA FY26 notes",
                sha256="w1",
                exists=True,
            ),
        },
        stored=True,
    )
    return epoch.to_state()


def _make_memory_source(path: str, text: str) -> tuple[object, MemoryTierSource]:
    class _Store:
        async def aget(self, _ns, _key):
            return SimpleNamespace(value={"content": text})

    return _Store(), MemoryTierSource(namespace_factory=lambda: ("ns",), display_path=path)


class TestAlternatingSendersAndGates:
    @pytest.mark.asyncio
    async def test_owner_solo_then_colleague_then_owner_returning(self):
        solo = await TurnIdentity.of(OWNER, OWNER, multi_sender=True, has_other_senders=False)
        assert solo.own_data is True
        assert solo.stated(OWNER_PROFILE) == OWNER_PROFILE
        assert turn_reports_back_own_data(solo, OWNER, OWNER) is True

        colleague = await TurnIdentity.of(COLLEAGUE, OWNER, multi_sender=True, has_other_senders=True)
        assert colleague.own_data is False
        assert colleague.stated(COLLEAGUE_PROFILE) == {
            "name": "ColleagueBob",
            "timezone": "America/New_York",
            "locale": "en-US",
        }
        assert turn_reports_back_own_data(colleague, OWNER, COLLEAGUE) is False

        returning_owner = await TurnIdentity.of(OWNER, OWNER, multi_sender=True, has_other_senders=True)
        assert returning_owner.own_data is False
        assert returning_owner.stated(OWNER_PROFILE) == {
            "name": "OwnerAlice",
            "timezone": "Asia/Shanghai",
            "locale": "zh-CN",
        }
        assert "agent_preference" not in returning_owner.stated(OWNER_PROFILE)
        assert turn_reports_back_own_data(returning_owner, OWNER, OWNER) is False

    def test_gates_context_and_subagents_close_personal_surfaces(self):
        store = object()
        solo_gates = resolve_identity_gates(
            store=store,
            user_id=OWNER,
            own_data=True,
            workspace_id="ws-1",
            disable_subagents=False,
            channels=True,
            drive=True,
        )
        assert solo_gates.user_memory is True
        assert solo_gates.user_data is True
        assert solo_gates.channels is True

        multi_gates = resolve_identity_gates(
            store=store,
            user_id=OWNER,
            own_data=False,
            workspace_id="ws-1",
            disable_subagents=False,
            channels=True,
            drive=True,
        )
        assert multi_gates.user_memory is False
        assert multi_gates.user_data is False
        assert multi_gates.workflow_fs is False
        assert multi_gates.channels is False
        assert multi_gates.drive is False
        assert multi_gates.workspace_memory is True

        ctx = build_context_middleware(
            now=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
            guidance="full",
            model_name="claude-sonnet-4-5-20250929",
            turn_context=TurnContext(timezone="Asia/Shanghai"),
            user_profile=OWNER_PROFILE,
            shared=True,
        )
        assert ctx.baseline._shared is True
        assert ctx.baseline._profile_available is False
        assert ctx.tail._shared is True

        sub_ctx = SubagentContext.build(
            turn_context=TurnContext(timezone="Asia/Shanghai"),
            user_profile=OWNER_PROFILE,
            user_data_counts={"holdings": 5},
            sources=None,
            skills=None,
            scratchpad=None,
            model="m",
            shared=True,
        )
        assert sub_ctx.shared is True
        assert sub_ctx.timezone is None
        _, sub_baseline = sub_ctx.baseline(
            user_profile=OWNER_PROFILE,
            memory=False,
            mcp_servers=None,
            files=True,
            writes_files=False,
            guidance="full",
            model=None,
        )
        assert sub_baseline._shared is True
        assert sub_baseline._profile_available is False

    def test_watchlist_stripped_for_returning_owner_on_multi_sender_thread(self):
        req = SimpleNamespace(
            additional_context=[
                {"type": "watchlist_context", "content": "secret watchlist"},
                {"type": "text", "content": "keep normal context"},
            ],
        )
        sanitize_turn_watchlist_context(
            req,
            own_data=False,
            user_id=OWNER,
            workspace_owner_id=OWNER,
        )
        assert req.additional_context == [{"type": "text", "content": "keep normal context"}]


class TestTransitionRebuildAndMixedModels:
    @pytest.mark.asyncio
    async def test_transition_rebuilds_baseline_clears_pin_and_marks_bound_thinking(self):
        store, ws_mem = _make_memory_source("/root/nvda/.agents/memory/memory.md", "- NVDA FY26 notes")
        baseline = BaselineContextMiddleware(
            workspace=Workspace(name="NVDA Research"),
            sources=BaselineSources(store=store, store_cache=None, index_key="memory.md", memory={"workspace": ws_mem}),
            user_profile=None,
            user_data_counts=None,
            guidance="full",
            model_name="claude-sonnet-4-5-20250929",
            shared=True,
        )

        claude_msg = _claude_thinking_msg("ai-claude-1", "Owner turn 1")
        gemini_msg = AIMessage(
            id="ai-gemini-2",
            content="Owner turn 2 (non-binding)",
            response_metadata={"model_provider": "google_genai", "model_name": "gemini-2.5-pro"},
        )
        state = {
            STATE_BASELINE: _owner_personal_epoch(),
            STATE_SYSTEM_PIN: {
                "model": "claude-sonnet-4-5-20250929",
                "content": "OLD OWNER SYSTEM PROMPT WITH <user_profile>SECRET</user_profile>",
                "source_digest": "d1",
                "prompt_version": "v1",
                "configuration": "default",
            },
            "messages": [
                HumanMessage(id="h1", content="owner question 1"),
                claude_msg,
                HumanMessage(id="h2", content="owner question 2"),
                gemini_msg,
                HumanMessage(id="h3", content="colleague question 3"),
            ],
        }

        written = await baseline.abefore_agent(state)
        assert written is not None

        new_epoch = BaselineEpoch.from_state(written[STATE_BASELINE])
        assert new_epoch.reason == "shared"
        assert new_epoch.epoch == 2
        assert new_epoch.shared is True
        assert new_epoch.profile == ProfileSnapshot()
        assert new_epoch.identity == Identity()
        assert "user" not in new_epoch.memory
        assert "workspace" in new_epoch.memory

        # No personal profile_changed row emitted during switch rebuild.
        emitted_kinds = [
            (m.additional_kwargs or {}).get("runtime_update", {}).get("kind")
            for m in written.get("messages", [])
        ]
        assert "profile_changed" not in emitted_kinds

        # System pin cleared and pre-switch Anthropic thinking id invalidated (non-binding left alone).
        assert written[STATE_SYSTEM_PIN] == {}
        assert written[UNSENT_THINKING_KEY] == {"ai-claude-1"}

        # Verify SystemPinMiddleware runs cleanly with cleared pin (never restores old owner prompt),
        # and without_thinking strips only the invalidated Anthropic thinking block.
        updated_state = {**state, **written}
        captured: dict = {}

        async def handler(req: ModelRequest) -> ModelResponse:
            captured["system"] = req.system_message.content
            return ModelResponse(result=[AIMessage(id="ai-3", content="ok")])

        pin_mw = SystemPinMiddleware()
        await pin_mw.awrap_model_call(
            ModelRequest(
                model=_claude_model(),
                system_message=SystemMessage(content="NEW SHARED SYSTEM PROMPT"),
                messages=updated_state["messages"],
                state=updated_state,
            ),
            handler,
        )
        assert captured["system"] == "NEW SHARED SYSTEM PROMPT"

        stripped = without_thinking(updated_state["messages"], unsent_thinking(updated_state))
        claude_after = next(m for m in stripped if m.id == "ai-claude-1")
        assert not any(
            isinstance(b, dict) and b.get("type") == "thinking" for b in claude_after.content
        )
        gemini_after = next(m for m in stripped if m.id == "ai-gemini-2")
        assert gemini_after.content == "Owner turn 2 (non-binding)"

        # Subsequent shared turn (owner returning) does NOT rebuild again.
        again = await baseline.abefore_agent(updated_state)
        assert again is None

    def test_solo_epoch_to_state_omits_shared_key(self):
        solo = BaselineEpoch(
            epoch=1,
            built_at="2026-12-20T00:00:00+00:00",
            reason="first_turn",
            workspace=Workspace(name="Solo"),
            stored=True,
            shared=False,
        )
        assert "shared" not in solo.to_state()


class TestHistoricalDurableRowStripping:
    def _sample_rows(self):
        profile_row = build_update_message(
            DurableUpdate(
                kind="profile_changed",
                schema_version=1,
                text="Preference style: deep value secret (the frozen block says none)",
                provenance={"source": "platform", "tier": "profile"},
            )
        )
        user_mem_row = build_update_message(
            DurableUpdate(
                kind="memory_changed:user",
                schema_version=1,
                text="+ Owner likes concentrated tech",
                provenance={"source": "store", "tier": "user"},
            )
        )
        ws_mem_row = build_update_message(
            DurableUpdate(
                kind="memory_changed:workspace",
                schema_version=1,
                text="+ NVDA thesis updated",
                provenance={"source": "store", "tier": "workspace"},
            )
        )
        mixed_restated = build_update_message(
            DurableUpdate(
                kind="baseline_restated",
                schema_version=1,
                text="\n\n".join(
                    [
                        "<workspace>\nName: NVDA Research\n</workspace>",
                        "<user_profile>\nOWNER SECRET PROFILE\n</user_profile>",
                        "<user_identity>\n- Name: OwnerAlice\n- Timezone: Asia/Shanghai\n</user_identity>",
                        '<memory path="/root/.agents/user/memory/memory.md">\nOWNER SECRET MEMORY\n</memory>',
                        '<memory path="/root/nvda/.agents/memory/memory.md">\nWORKSPACE SHARED MEMORY\n</memory>',
                    ]
                ),
                provenance={"source": "harness", "after": "summary"},
            )
        )
        personal_only_restated = build_update_message(
            DurableUpdate(
                kind="baseline_restated",
                schema_version=1,
                text="\n\n".join(
                    [
                        "<user_profile>\nONLY SECRET PROFILE\n</user_profile>",
                        '<memory path="user">\nONLY SECRET MEMORY\n</memory>',
                    ]
                ),
                provenance={"source": "harness", "after": "source"},
            )
        )
        note_restated = build_update_message(
            DurableUpdate(
                kind="baseline_restated",
                schema_version=1,
                text="<user_profile>\nSECRET WITH NOTE\n</user_profile>",
                provenance={"source": "harness", "after": "summary", "note": "Keep researching NVDA."},
            )
        )
        return profile_row, user_mem_row, ws_mem_row, mixed_restated, personal_only_restated, note_restated

    @pytest.mark.asyncio
    async def test_shared_carrier_strips_personal_rows_without_mutating_state(self):
        rows = self._sample_rows()
        profile_row, user_mem_row, ws_mem_row, mixed_restated, personal_only_restated, note_restated = rows
        originals = [update_text(r) for r in rows]
        messages = [HumanMessage(id="h0", content="hi"), *rows]

        captured: list = []

        async def handler(req: ModelRequest) -> ModelResponse:
            captured.extend(req.messages)
            return ModelResponse(result=[AIMessage(id="a1", content="ok")])

        await RowCarrierMiddleware(shared=True).awrap_model_call(
            ModelRequest(model=SimpleNamespace(model="gpt-4o"), messages=messages, state={}),
            handler,
        )

        joined = "\n".join(
            str(m.content) for m in captured
        )
        assert "deep value secret" not in joined
        assert "Owner likes concentrated tech" not in joined
        assert "OWNER SECRET PROFILE" not in joined
        assert "OwnerAlice" not in joined
        assert "OWNER SECRET MEMORY" not in joined
        assert "ONLY SECRET PROFILE" not in joined
        assert "ONLY SECRET MEMORY" not in joined
        assert "SECRET WITH NOTE" not in joined

        # Non-personal workspace rows and compaction notes survive.
        assert "NVDA thesis updated" in joined
        assert "WORKSPACE SHARED MEMORY" in joined
        assert "NVDA Research" in joined
        assert "Keep researching NVDA." in joined

        # Stored messages were never mutated.
        assert [update_text(r) for r in rows] == originals
        assert len(messages) == 7

    @pytest.mark.asyncio
    async def test_single_sender_carrier_keeps_all_rows_byte_identical(self):
        rows = self._sample_rows()
        messages = [HumanMessage(id="h0", content="hi"), *rows]
        captured: list = []

        async def handler(req: ModelRequest) -> ModelResponse:
            captured.extend(req.messages)
            return ModelResponse(result=[AIMessage(id="a1", content="ok")])

        await RowCarrierMiddleware(shared=False).awrap_model_call(
            ModelRequest(model=SimpleNamespace(model="gpt-4o"), messages=messages, state={}),
            handler,
        )
        joined = "\n".join(str(m.content) for m in captured)
        assert "OWNER SECRET PROFILE" in joined
        assert "OWNER SECRET MEMORY" in joined
        assert "deep value secret" in joined
        assert "Owner likes concentrated tech" in joined

    def test_compaction_summarizable_strips_personal_rows_when_shared(self):
        rows = self._sample_rows()
        shared_out = _summarizable(list(rows), shared=True)
        shared_text = "\n".join(str(m.content) for m in shared_out)
        assert "OWNER SECRET PROFILE" not in shared_text
        assert "OWNER SECRET MEMORY" not in shared_text
        assert "deep value secret" not in shared_text
        assert "NVDA thesis updated" in shared_text
        assert "WORKSPACE SHARED MEMORY" in shared_text

        solo_out = _summarizable(list(rows), shared=False)
        solo_text = "\n".join(str(m.content) for m in solo_out)
        assert "OWNER SECRET PROFILE" in solo_text
        assert "deep value secret" in solo_text


class TestForksAndSideChats:
    @pytest.mark.asyncio
    async def test_thread_has_other_senders_sql_checks_borrowed_ancestors(self, monkeypatch):
        captured: list[tuple[str, tuple]] = []

        class _Cur:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, sql, params):
                captured.append((sql, params))

            async def fetchone(self):
                return {"others_sent": True}

        class _Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def cursor(self, row_factory=None):
                return _Cur()

        from src.server.database import pool

        monkeypatch.setattr(pool, "get_db_connection", create_autospec(pool.get_db_connection, return_value=_Conn()))

        assert await sharing_hooks.thread_has_other_senders(THREAD_ID, workspace_owner_id=OWNER, sender_id=OWNER) is True
        assert len(captured) == 1
        sql, params = captured[0]
        assert "metadata->'fork'->'borrow'->'ancestors'" in sql
        assert "BETWEEN (seg->>'first_turn')::int AND (seg->>'through_turn')::int" in sql
        assert "r.user_id IS DISTINCT FROM w.user_id" in sql
        assert params == (THREAD_ID, THREAD_ID)

    @pytest.mark.asyncio
    async def test_advance_epoch_shared_never_carries_owner_profile(self):
        prev = BaselineEpoch.from_state(_owner_personal_epoch())
        obs = Observations(
            now=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
            workspace=Workspace(name="NVDA Research"),
            identity=Identity(name="User", timezone="UTC", locale="en-US"),
            profile=ProfileSnapshot(),
            reads=(),
            profile_available=False,
            thinking_bound=True,
            shared=True,
        )
        advanced, rows = advance_epoch(prev, obs, lambda _e: {})
        assert advanced is not None
        assert advanced.reason == "shared"
        assert advanced.shared is True
        assert advanced.profile == ProfileSnapshot()
        assert advanced.identity == Identity()
        assert all(r.kind != "profile_changed" for r in rows)


class TestRound2Bypasses:
    @pytest.mark.asyncio
    async def test_item1_claude_code_solo_session_resets_hands_off_and_strips_personal_rows(self):
        from harness.agent.claude_code.cli import RuntimeSpec
        from harness.agent.claude_code.compaction import CompactionRules
        from harness.agent.claude_code.runtime import ClaudeTurn, turn_prompt
        from harness.agent.claude_code.session import ENDED, session_records_reducer
        from harness.agent.middleware.compaction import CacheCold
        from harness.agent.middleware.compaction.brief import BRIEF_KEY
        from harness.config.agent import CompactionConfig
        from src.dalton.multi_sender_memory import claude_session_needs_reset

        # Owner session has no `shared` marker (including legacy pre-2b records).
        solo_records = session_records_reducer(
            None,
            [{"session_id": "s-owner", "entries": [{"uuid": "e1", "type": "assistant"}]}],
        )
        assert "shared" not in solo_records
        assert claude_session_needs_reset(solo_records, shared=False) is False
        assert claude_session_needs_reset(solo_records, shared=True) is True

        # idle_plan refuses to compact an unshared session in multi-sender mode.
        rules_shared = CompactionRules.of(CompactionConfig(), None, shared=True)
        assert rules_shared.idle_plan(
            {**solo_records, "pinned": {"system_prompt": "p", "tools": []}}
        ) == (False, "session_reset")

        spec = RuntimeSpec(
            system_prompt="shared sys",
            model="claude-sonnet-4-5-20250929",
            tools=[],
            billing={},
            effort=None,
            waits=lambda *_: False,
            ends_turn=lambda *_: False,
            ends_round=lambda *_: False,
            shared=True,
        )
        turn = ClaudeTurn(spec, launcher=object(), identity=COLLEAGUE, compaction=rules_shared, thread_key=THREAD_ID)

        owner_claude = _claude_thinking_msg("ai-owner-1", "Owner NVDA thesis body")
        # As Claude Code's own replies are marked, so no other model replied last.
        owner_claude.response_metadata["claude_message_id"] = "msg-owner-1"
        profile_row = build_update_message(
            DurableUpdate(
                kind="profile_changed",
                schema_version=1,
                text="OWNER_SECRET_MARKER",
                provenance={"source": "platform", "tier": "profile"},
            )
        )
        messages = [
            HumanMessage(id="h1", content="Owner question about NVDA"),
            owner_claude,
            HumanMessage(id="h2", content="Colleague follow-up"),
            profile_row,
        ]
        state_pre = {"messages": messages, "claude_session": {**solo_records, "pinned": {"system_prompt": "old", "tools": []}}}

        # compact_between_turns & reply_between_turns refuse the old solo session.
        assert await turn.compact_between_turns(state_pre) is None
        with pytest.raises(CacheCold):
            await turn.reply_between_turns(state_pre, "aside?")

        # hand_off ends the old solo session and writes a brief from conversation messages (no personal marker).
        from unittest.mock import patch

        with patch("harness.agent.claude_code.runtime.get_stream_writer", return_value=lambda _e: None):
            handoff_update = await turn.hand_off(state_pre, {"configurable": {}})
        assert handoff_update["claude_session"] == ENDED
        assert BRIEF_KEY in handoff_update
        brief_text = handoff_update[BRIEF_KEY].get("text", "")
        assert "Owner NVDA thesis body" in brief_text
        assert "OWNER_SECRET_MARKER" not in brief_text

        # After ENDED, session_id is empty -> no resume, prompt carries brief + colleague msg, no personal marker.
        state_post = {
            "messages": messages,
            "claude_session": session_records_reducer(state_pre["claude_session"], [ENDED]),
            BRIEF_KEY: handoff_update[BRIEF_KEY],
        }
        assert not state_post["claude_session"].get("session_id")
        prompt = turn_prompt(state_post, baseline="shared baseline", shared=True)
        prompt_text = str(prompt)
        assert "Owner NVDA thesis body" in prompt_text
        assert "Colleague follow-up" in prompt_text
        assert "OWNER_SECRET_MARKER" not in prompt_text

        # Opening a new multi-sender session marks it `shared: True`.
        _pin, _prompt = turn.opening(state_post)
        assert turn._fresh.get("shared") is True

        # A launch that failed before its first records retries on the saved brief.
        retry = ClaudeTurn(spec, launcher=object(), identity=COLLEAGUE, compaction=rules_shared, thread_key=THREAD_ID)
        assert await retry.hand_off(state_post, {"configurable": {}}) == {}
        assert "Owner NVDA thesis body" in str(turn_prompt(await retry._briefed(state_post), baseline="b", shared=True))

        # The turn after resumes the new session.
        opened = session_records_reducer(
            state_post["claude_session"],
            [{"session_id": "s-shared", "entries": [{"uuid": "e2", "type": "assistant"}], **turn._fresh}],
        )
        assert opened["session_id"] == "s-shared"
        assert claude_session_needs_reset(opened, shared=True) is False

    @pytest.mark.asyncio
    async def test_item2_thread_turn_identity_forwards_carried_and_counts_senders(self, monkeypatch):
        from src.server.services.shared_workspaces.turn import TurnIdentity

        orig_flags = sharing_hooks.turn_identity_flags
        monkeypatch.setattr(
            sharing_hooks,
            "turn_identity_flags",
            create_autospec(orig_flags, return_value=(True, True)),
        )
        ident = await sharing_hooks.thread_turn_identity(
            THREAD_ID,
            {"workspace_id": "ws-1"},
            user_id=OWNER,
            owner_id=OWNER,
            carried="carried-acct",
        )
        assert isinstance(ident, TurnIdentity)
        assert ident.recorded_as == "carried-acct"
        assert ident.own_data is False

        monkeypatch.setattr(
            sharing_hooks,
            "turn_identity_flags",
            create_autospec(orig_flags, return_value=(True, False)),
        )
        solo_ident = await sharing_hooks.thread_turn_identity(
            THREAD_ID,
            {"workspace_id": "ws-1"},
            user_id=OWNER,
            owner_id=OWNER,
            carried="carried-solo",
        )
        assert solo_ident.recorded_as == "carried-solo"
        assert solo_ident.own_data is True

    @pytest.mark.asyncio
    async def test_item3_resumed_subagent_clears_pin_and_marks_bound_thinking(self):
        sub_baseline = BaselineContextMiddleware(
            workspace=Workspace(name=""),
            user_profile=None,
            user_data_counts=None,
            guidance="full",
            model_name="claude-sonnet-4-5-20250929",
            subagent=True,
            shared=True,
        )
        state = {
            STATE_BASELINE: _owner_personal_epoch(),
            STATE_SYSTEM_PIN: {"model": "claude-sonnet-4-5-20250929", "content": "OWNER_SUBAGENT_PIN"},
            "messages": [_claude_thinking_msg("sub-claude-1", "sub owner answer")],
        }
        written = await sub_baseline.abefore_agent(state)
        assert written is not None
        assert written[STATE_SYSTEM_PIN] == {}
        assert written[UNSENT_THINKING_KEY] == {"sub-claude-1"}

    @pytest.mark.asyncio
    async def test_item4_between_turns_skips_user_memory_and_old_system_pin(self):
        baseline = BaselineContextMiddleware(
            workspace=Workspace(name="NVDA Research"),
            user_profile=None,
            user_data_counts=None,
            guidance="full",
            model_name="claude-sonnet-4-5-20250929",
            shared=True,
        )
        owner_epoch = BaselineEpoch.from_state(_owner_personal_epoch())
        sections = baseline._render_sections(owner_epoch)
        rendered = "\n".join(sections.values())
        assert "Owner likes concentrated tech" not in rendered
        assert "OwnerAlice" not in rendered
        assert "NVDA FY26 notes" in rendered

        # Solo baseline renders both verbatim.
        solo_baseline = BaselineContextMiddleware(
            workspace=Workspace(name="NVDA Research"),
            user_profile=OWNER_PROFILE,
            user_data_counts={"holdings": 5},
            guidance="full",
            model_name="claude-sonnet-4-5-20250929",
            shared=False,
        )
        solo_rendered = "\n".join(solo_baseline._render_sections(owner_epoch).values())
        assert "Owner likes concentrated tech" in solo_rendered
        assert "OwnerAlice" in solo_rendered

        # Between-turns SystemPinMiddleware ignores old owner pin and strips bound thinking on switch.
        state = {
            STATE_BASELINE: _owner_personal_epoch(),
            STATE_SYSTEM_PIN: {
                "model": "claude-sonnet-4-5-20250929",
                "content": "OLD_PIN_PERSONAL_MARKER",
                "source_digest": "d1",
                "prompt_version": 1,
                "configuration": "default",
            },
            "messages": [_claude_thinking_msg("ai-pre-switch", "owner answer")],
        }
        captured: dict = {}

        async def handler(req: ModelRequest) -> ModelResponse:
            captured["system"] = req.system_message.content
            captured["messages"] = req.messages
            return ModelResponse(result=[AIMessage(id="ai-bt", content="summary")])

        await SystemPinMiddleware(shared=True).awrap_model_call(
            ModelRequest(
                model=_claude_model(),
                system_message=SystemMessage(content="NEW_SHARED_SYSTEM"),
                messages=state["messages"],
                state=state,
            ),
            handler,
        )
        assert captured["system"] == "NEW_SHARED_SYSTEM"
        assert "OLD_PIN_PERSONAL_MARKER" not in captured["system"]
        assert not any(
            isinstance(b, dict) and b.get("type") == "thinking"
            for b in captured["messages"][0].content
        )

    @pytest.mark.asyncio
    async def test_item5_switch_clears_pin_only_once_and_only_in_view(self):
        mem_text = "- NVDA FY26 notes v1"

        class _Store:
            async def aget(self, _ns, _key):
                return SimpleNamespace(value={"content": mem_text})

        ws_mem = MemoryTierSource(namespace_factory=lambda: ("ns",), display_path="/root/nvda/.agents/memory/memory.md")
        baseline = BaselineContextMiddleware(
            workspace=Workspace(name="NVDA Research"),
            sources=BaselineSources(store=_Store(), store_cache=None, index_key="memory.md", memory={"workspace": ws_mem}),
            user_profile=None,
            user_data_counts=None,
            guidance="full",
            model_name="claude-sonnet-4-5-20250929",
            shared=True,
        )
        summarized_out = _claude_thinking_msg("ai-old-cut", "before summary")
        in_view_msg = _claude_thinking_msg("ai-in-view", "after summary")
        anchor = HumanMessage(id="h-after", content="after summary human")
        state = {
            STATE_BASELINE: _owner_personal_epoch(),
            STATE_SYSTEM_PIN: {"model": "claude-sonnet-4-5-20250929", "content": "OLD_PIN"},
            "_summarization_event": {"cutoff_index": 1, "anchor_message_id": "ai-in-view"},
            "messages": [summarized_out, in_view_msg, anchor],
        }

        first = await baseline.abefore_agent(state)
        assert first is not None
        assert first[STATE_SYSTEM_PIN] == {}
        assert first[UNSENT_THINKING_KEY] == {"ai-in-view"}
        assert BaselineEpoch.from_state(first[STATE_BASELINE]).reason == "shared"

        # Now update workspace memory on the next turn (reason stays "shared" on epoch!).
        mem_text = "- NVDA FY26 notes v2"
        state2 = {
            **state,
            STATE_BASELINE: first[STATE_BASELINE],
            STATE_SYSTEM_PIN: {"model": "claude-sonnet-4-5-20250929", "content": "NEW_SHARED_PIN"},
        }
        second = await baseline.abefore_agent(state2)
        assert second is not None
        assert STATE_SYSTEM_PIN not in second
        assert UNSENT_THINKING_KEY not in second
