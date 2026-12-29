"""Tests for colleague cross-user IdentityGates narrowing (task 839).

Covers:
- ``is_cross_user_turn`` and ``narrow_gates_for_colleague`` contract
- Prompts (main agent, subagent, turn row, user profile)
- Filesystem routes & baseline memory tiers (workspace memory stays readable RO)
- ``RunWorkflow`` skips owner's saved workflows when ``workflow_fs`` is off
  (without changing upstream tool wording)
- ``LivefsTree`` and the HTTP ``/api/v1/livefs/list`` & ``/read`` endpoints hide
  owner personal memory/data on both explicit cross-user context and
  missing-context active-cross-user-run fallback; root and ``user`` listings
  return ``structural=False`` while colleague sharing auth is enabled
- Owner turns and upstream shared workspaces (``own_data=False``) stay unchanged
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from langgraph.store.memory import InMemoryStore

from harness.agent.backends import (
    StoreBackend,
    WorkflowsBackend,
    user_memory_namespace,
    workflow_namespace,
    workspace_memory_namespace,
)
from harness.agent.backends.langgraph_store import ReadOnlyStoreError
from harness.agent.backends.sandbox import SandboxBackend
from harness.agent.bot_memory import bot_memory_namespace, folder_name
from harness.agent.filesystem_routes import (
    build_filesystem_backend,
    resolve_identity_gates,
)
from harness.agent.middleware.background_subagent.workflow.driver import WorkflowDriver
from harness.agent.middleware.background_subagent.workflow.prebuilt import (
    PrebuiltWorkflowRegistry,
)
from harness.agent.middleware.background_subagent.registry import BackgroundTaskRegistry
from harness.agent.middleware.background_subagent.workflow import (
    tool as workflow_tool_mod,
)
from harness.agent.middleware.background_subagent.workflow.tool import (
    create_run_workflow_tool,
)
from harness.agent.middleware.runtime_context.profile import render_user_profile
from harness.agent.middleware.runtime_context.templates import render_template
from harness.agent.middleware.runtime_context.turn import TurnContextMiddleware
from harness.core.paths import SandboxLayout
from harness.core.sandbox.livefs_mount import CallContext
from src.dalton import colleague_outbound_guard as guard_mod
from src.dalton import settings as dalton_settings_mod
from src.dalton.colleague_gates import is_cross_user_turn, narrow_gates_for_colleague
from src.server.agent_files.automations import AutomationsBackend
from src.server.agent_files.channels import ChannelsBackend
from src.server.agent_files.subagents import SubagentsBackend
from src.server.agent_files.user_data import UserDataBackend
from src.server.database import bots as bots_db
from src.server.services.livefs.routes import LivefsError
from src.server.services.livefs.tokens import LivefsIdentity
from src.server.services.livefs.tree import LivefsTree
from harness.core.sandbox.sandbox import Sandbox

ROOT = "/home/workspace"
OWNER = "user-b"
CALLER = "user-a"
WS_ID = "ws-shared-1"
COMP_ID = "cccccccc-1111-4222-8333-444444444444"
BOT_ID = "4994ebdb-e6d5-4746-b2be-65340a76da7a"


def _sandbox_backend() -> SandboxBackend:
    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.working_dir = ROOT
    sandbox.layout = SandboxLayout(root=ROOT)
    sandbox.computer_root = ROOT
    sandbox.normalize_path.side_effect = lambda p: p
    sandbox.config = SimpleNamespace(
        filesystem=SimpleNamespace(working_directory=ROOT)
    )
    return SandboxBackend(sandbox)


def _pin_workflows(monkeypatch: pytest.MonkeyPatch, enabled: bool = True) -> None:
    import src.config.settings as settings

    monkeypatch.setattr(
        settings,
        "get_workflow_orchestration_config",
        lambda: SimpleNamespace(
            enabled=enabled, max_script_bytes=100_000, max_runs_per_thread=4
        ),
    )


def _seed_store(store: InMemoryStore) -> None:
    store.put(
        user_memory_namespace(OWNER),
        "memory.md",
        {"content": "OWNER PERSONAL SECRET INDEX"},
    )
    store.put(
        workspace_memory_namespace(OWNER, WS_ID),
        "memory.md",
        {"content": "SHARED WORKSPACE MEMORY"},
    )
    store.put(
        workflow_namespace(OWNER),
        "alpha.js",
        {"content": "export const meta = { name: 'alpha', description: 'owner saved' }; return 'saved';"},
    )
    store.put(
        workflow_namespace(OWNER),
        "owner-only.js",
        {"content": "export const meta = { name: 'owner-only', description: 'private' }; return 'private';"},
    )


def test_is_cross_user_turn_and_narrow_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_workflows(monkeypatch, True)
    assert is_cross_user_turn(CALLER, OWNER) is True
    assert is_cross_user_turn(OWNER, OWNER) is False
    assert is_cross_user_turn(None, OWNER) is False
    assert is_cross_user_turn(CALLER, None) is False

    owner_gates = resolve_identity_gates(
        store=object(),
        user_id=OWNER,
        own_data=True,
        workspace_id=WS_ID,
        disable_subagents=False,
        channels=True,
        drive=True,
    )
    assert narrow_gates_for_colleague(owner_gates, is_cross_user=False) is owner_gates

    colleague_gates = narrow_gates_for_colleague(owner_gates, is_cross_user=True)
    assert colleague_gates.user_memory is False
    assert colleague_gates.user_data is False
    assert colleague_gates.workflow_fs is False
    assert colleague_gates.channels is False
    assert colleague_gates.drive is False
    assert colleague_gates.workspace_memory is True
    assert colleague_gates.workflow is True
    assert colleague_gates.workflow_tool is True
    assert colleague_gates.prompt_vars() == {
        "user_memory_enabled": False,
        "user_data_enabled": False,
    }

    # Upstream shared workspace (own_data=False) is completely unaffected, keeping workspace_drive
    shared_gates = resolve_identity_gates(
        store=object(),
        user_id="org-holder-1",
        own_data=False,
        workspace_id=WS_ID,
        disable_subagents=False,
        channels=True,
        drive=True,
    )
    assert shared_gates.workspace_drive is True
    narrowed_shared = narrow_gates_for_colleague(shared_gates, is_cross_user=True)
    assert narrowed_shared == shared_gates


def test_prompts_omit_owner_personal_memory_on_colleague_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_workflows(monkeypatch, True)
    gates = narrow_gates_for_colleague(
        resolve_identity_gates(
            store=object(),
            user_id=OWNER,
            own_data=True,
            workspace_id=WS_ID,
            disable_subagents=False,
            channels=True,
            drive=True,
        ),
        is_cross_user=True,
    )
    pvars = gates.prompt_vars()

    mem_prompt = render_template("components/memory.md.j2", **pvars)
    assert ".agents/user/memory/" not in mem_prompt
    assert ".agents/memory/" in mem_prompt
    assert "no member's personal memory is here" in mem_prompt

    sub_mem_prompt = render_template("subagents/memory.md.j2", **pvars)
    assert "No member's personal memory is here" in sub_mem_prompt
    assert "feedback, project or reference" in sub_mem_prompt
    assert "user, feedback, project or reference" not in sub_mem_prompt

    paths_prompt = render_template(
        "components/workspace_paths.md.j2",
        working_directory=ROOT,
        workspace_paths={
            "agent_md": "agent.md",
            "data": "data",
            "tools_docs": ".agents/tools",
            "skills": ".agents/skills",
            "memory": ".agents/memory",
            "scratchpad": ".agents/scratchpad",
            "user": ".agents/user",
        },
        legacy_layout=False,
        **pvars,
    )
    assert ".agents/user" not in paths_prompt

    sec_prompt = render_template(
        "components/security_policy.md.j2",
        code_enabled=True,
        bash_enabled=True,
        **pvars,
    )
    assert "User Vault Secrets" not in sec_prompt

    turn_mw = TurnContextMiddleware(now=datetime.now(UTC), is_cross_user=True)
    turn_text = turn_mw._render(
        datetime.now(UTC),
        surface=SimpleNamespace(name="web", symbol=None),
        surface_rules="",
        zone="UTC",
        market="US",
        last_market=None,
    )
    assert "personal memory and `.agents/user/` data are not available" in turn_text
    assert "workspace memory is read-only" in turn_text

    prof_text = render_user_profile(
        {"name": "Alice", "timezone": "UTC", "locale": "zh-CN"},
        main_agent_steering=True,
        is_cross_user=True,
    )
    assert "personal memory and `.agents/user/` data are not available" in prof_text
    assert "workspace memory is read-only" in prof_text
    assert ".agents/user/automations/" not in prof_text
    assert ".agents/user/agents/" not in prof_text


@pytest.mark.asyncio
async def test_file_tools_hide_owner_personal_data_and_keep_workspace_memory_ro(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_workflows(monkeypatch, True)
    store = InMemoryStore()
    _seed_store(store)
    sb_backend = _sandbox_backend()

    owner_gates = resolve_identity_gates(
        store=store,
        user_id=OWNER,
        own_data=True,
        workspace_id=WS_ID,
        disable_subagents=False,
        channels=True,
        drive=True,
    )
    colleague_gates = narrow_gates_for_colleague(owner_gates, is_cross_user=True)

    colleague_fs, colleague_baseline = build_filesystem_backend(
        backend=sb_backend,
        gates=colleague_gates,
        store=store,
        user_id=CALLER,
        workspace_id=WS_ID,
        workspace_owner_id=OWNER,
        call=CallContext(workspace_id=WS_ID, thread_id="t-1", caller_user_id=CALLER),
    )
    for blocked_path, cls in (
        (f"{ROOT}/.agents/user/memory/memory.md", StoreBackend),
        (f"{ROOT}/.agents/user/profile/user.json", UserDataBackend),
        (f"{ROOT}/.agents/user/automations/a.json", AutomationsBackend),
        (f"{ROOT}/.agents/user/agents/sub.md", SubagentsBackend),
        (f"{ROOT}/.agents/user/channels/channels.json", ChannelsBackend),
    ):
        assert not isinstance(colleague_fs.route_for(blocked_path), cls)

    wf_route = colleague_fs.route_for(f"{ROOT}/.agents/workflows/alpha.js")
    assert isinstance(wf_route, StoreBackend) and not isinstance(wf_route, WorkflowsBackend)
    assert wf_route._read_only is True

    ws_mem = colleague_fs.route_for(f"{ROOT}/.agents/memory/memory.md")
    assert isinstance(ws_mem, StoreBackend) and ws_mem._read_only is True
    assert await ws_mem.aread_text(f"{ROOT}/.agents/memory/memory.md") == "SHARED WORKSPACE MEMORY"
    with pytest.raises(ReadOnlyStoreError):
        await ws_mem.awrite_text(f"{ROOT}/.agents/memory/new.md", "nope")

    assert colleague_baseline is not None
    assert list(colleague_baseline.memory) == ["workspace"]

    # Owner's own turn keeps all surfaces intact and writable
    owner_fs, owner_baseline = build_filesystem_backend(
        backend=sb_backend,
        gates=owner_gates,
        store=store,
        user_id=OWNER,
        workspace_id=WS_ID,
        workspace_owner_id=OWNER,
        call=CallContext(workspace_id=WS_ID, thread_id="t-1", caller_user_id=OWNER),
    )
    user_mem = owner_fs.route_for(f"{ROOT}/.agents/user/memory/memory.md")
    assert isinstance(user_mem, StoreBackend) and user_mem._read_only is False
    assert isinstance(owner_fs.route_for(f"{ROOT}/.agents/user/profile/user.json"), UserDataBackend)
    assert isinstance(owner_fs.route_for(f"{ROOT}/.agents/workflows/alpha.js"), WorkflowsBackend)
    assert owner_baseline is not None
    assert sorted(owner_baseline.memory) == ["user", "workspace"]


@pytest.mark.asyncio
async def test_run_workflow_uses_prebuilt_only_when_workflow_fs_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_workflows(monkeypatch, True)
    store = InMemoryStore()
    _seed_store(store)
    driver_cls = create_autospec(WorkflowDriver)
    driver_cls.return_value.run.return_value = "ok"
    prebuilt = create_autospec(PrebuiltWorkflowRegistry, instance=True)
    prebuilt.get.side_effect = {
        "alpha": "export const meta = { name: 'alpha', description: 'builtin' }; return 'builtin';"
    }.get
    prebuilt.names.return_value = ["alpha"]

    from harness.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.registry = BackgroundTaskRegistry()
    mw.namespace_owner = None
    mw.checkpointer = None
    mw.admit_task_run.return_value = ""
    dispatcher = SimpleNamespace(middleware=mw, registry=mw.registry)
    monkeypatch.setattr(workflow_tool_mod, "WorkflowDriver", driver_cls)
    monkeypatch.setattr(
        workflow_tool_mod,
        "spawn_task_writer",
        create_autospec(workflow_tool_mod.spawn_task_writer, return_value=None),
    )
    monkeypatch.setattr(
        workflow_tool_mod,
        "get_config",
        lambda: {"metadata": {"run_id": "r-1"}, "configurable": {"workspace_id": WS_ID}},
    )

    backend = _sandbox_backend()
    colleague_wf = create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=backend,
        thread_id="th-1",
        short_thread_id="th1",
        store=store,
        user_id=None,  # gates.workflow_fs is False on colleague turns
        prebuilt_workflows=prebuilt,
    )

    res = await colleague_wf.coroutine(workflow="alpha")
    assert "Workflow: alpha" in res
    spec = driver_cls.call_args.args[0]
    assert spec.source == "builtin"
    assert "owner saved" not in spec.script

    missing_owner_only = await colleague_wf.coroutine(workflow="owner-only")
    assert "Unknown workflow 'owner-only'" in missing_owner_only


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["explicit_context", "missing_context_active_run"])
async def test_livefs_tree_hides_owner_personal_data_on_both_cross_user_branches(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _pin_workflows(monkeypatch, True)
    orig_sharing_auth = dalton_settings_mod.is_dalton_sharing_auth_enabled
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(orig_sharing_auth, return_value=True),
    )
    monkeypatch.setattr(
        guard_mod,
        "computer_has_active_cross_user_run",
        create_autospec(guard_mod.computer_has_active_cross_user_run, return_value=True),
    )
    store = InMemoryStore()
    _seed_store(store)
    store.put(bot_memory_namespace(BOT_ID), "memory/memory.md", {"content": "OWNER'S BOT"})
    monkeypatch.setattr(bots_db, "bot_ids", create_autospec(bots_db.bot_ids, return_value=[BOT_ID]))
    bot_memory_file = f"bots/{folder_name(BOT_ID)}/memory/memory.md"
    identity = LivefsIdentity(computer_id=COMP_ID, user_id=OWNER, root_dir=ROOT)
    ctx = (
        CallContext(workspace_id=WS_ID, thread_id="th-1", caller_user_id=CALLER)
        if mode == "explicit_context"
        else None
    )
    tree = LivefsTree(identity, store, context=ctx)

    for hidden in (
        "user/memory/memory.md",
        "user/profile/user.json",
        "user/automations/a.json",
        "user/agents/sub.md",
        "workflows/owner-only.js",
        bot_memory_file,
    ):
        with pytest.raises(LivefsError) as exc:
            await tree.read(hidden)
        assert exc.value.code == "not_found", hidden
    assert "bots" not in {entry["name"] for entry in (await tree.list("")).entries}

    # Workspace memory stays readable & read-only via the tree builder
    scope_backend = tree._build(tree._computer())
    assert scope_backend is not None
    # Note: scope for _computer() has workspace_id=None on missing context; check WS_ID scope explicitly
    from src.server.services.livefs.tree import _Scope

    ws_scope = _Scope(WS_ID, SandboxLayout.for_root(ROOT).for_workspace("ws_dir"))
    ws_backend = tree._build(ws_scope)
    assert ws_backend is not None
    ws_mem_path = f"{ROOT}/ws_dir/.agents/memory/memory.md"
    ws_mem_route = ws_backend.route_for(ws_mem_path)
    assert isinstance(ws_mem_route, StoreBackend) and ws_mem_route._read_only is True
    assert await ws_mem_route.aread_text(ws_mem_path) == "SHARED WORKSPACE MEMORY"

    # Owner turn keeps personal memory readable and writable
    owner_tree = LivefsTree(
        identity,
        store,
        context=CallContext(workspace_id=WS_ID, thread_id="th-own", caller_user_id=OWNER),
    )
    content, _, _ = await owner_tree.read("user/memory/memory.md")
    assert content == "OWNER PERSONAL SECRET INDEX"
    assert (await owner_tree.read(bot_memory_file))[0] == "OWNER'S BOT"
    assert "bots" in {entry["name"] for entry in (await owner_tree.list("")).entries}
    saved = await owner_tree.write(
        "user/memory/owner_note.md",
        b"still writable",
        if_match=None,
        if_none_match="*",
    )
    assert saved.path.endswith("owner_note.md")


@pytest.mark.asyncio
async def test_livefs_http_list_and_read_enforce_cross_user_and_structural_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx import ASGITransport, AsyncClient
    from src.server import runtime
    from src.server.app import livefs as livefs_app
    from src.server.services.livefs import outcomes
    from tests.conftest import create_test_app

    store = InMemoryStore()
    _seed_store(store)
    identity = LivefsIdentity(computer_id=COMP_ID, user_id=OWNER, root_dir=ROOT)
    monkeypatch.setattr(runtime, "store", store)
    orig_sharing_auth = dalton_settings_mod.is_dalton_sharing_auth_enabled
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(orig_sharing_auth, return_value=True),
    )
    monkeypatch.setattr(
        guard_mod,
        "computer_has_active_cross_user_run",
        create_autospec(guard_mod.computer_has_active_cross_user_run, return_value=True),
    )

    contexts: dict[str, CallContext] = {
        "callcolleague1": CallContext(
            workspace_id=WS_ID, thread_id="th-a", caller_user_id=CALLER
        ),
        "callowner00001": CallContext(
            workspace_id=WS_ID, thread_id="th-b", caller_user_id=OWNER
        ),
    }

    async def _fake_call_context(_computer_id: str, call_id: str | None) -> CallContext | None:
        return contexts.get(call_id or "")

    monkeypatch.setattr(
        outcomes,
        "call_context",
        create_autospec(outcomes.call_context, side_effect=_fake_call_context),
    )

    app = create_test_app(livefs_app.router)
    app.dependency_overrides[livefs_app._caller] = lambda: identity

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1) Colleague with explicit CallContext
        r_root = await client.get(
            "/api/v1/livefs/list", params={"path": ""}, headers={"X-Livefs-Call": "callcolleague1"}
        )
        assert r_root.status_code == 200
        root_names = [e["name"] for e in r_root.json()["entries"]]
        assert "user" not in root_names
        assert r_root.json()["structural"] is False

        r_user = await client.get(
            "/api/v1/livefs/list", params={"path": "user"}, headers={"X-Livefs-Call": "callcolleague1"}
        )
        assert r_user.status_code == 200
        assert r_user.json()["entries"] == []
        assert r_user.json()["structural"] is False
        r_read = await client.get(
            "/api/v1/livefs/read",
            params={"path": "user/memory/memory.md"},
            headers={"X-Livefs-Call": "callcolleague1"},
        )
        assert r_read.status_code == 404

        # 2) Missing CallContext with active cross-user run in Postgres (no manual guard call)
        r_miss_root = await client.get("/api/v1/livefs/list", params={"path": ""})
        assert r_miss_root.status_code == 200
        assert "user" not in [e["name"] for e in r_miss_root.json()["entries"]]
        assert r_miss_root.json()["structural"] is False

        r_miss_read = await client.get(
            "/api/v1/livefs/read", params={"path": "user/memory/memory.md"}
        )
        assert r_miss_read.status_code == 404

        # 3) Owner with explicit CallContext still reads personal memory and gets structural=False
        r_own_root = await client.get(
            "/api/v1/livefs/list", params={"path": ""}, headers={"X-Livefs-Call": "callowner00001"}
        )
        assert r_own_root.status_code == 200
        assert "user" in [e["name"] for e in r_own_root.json()["entries"]]
        assert r_own_root.json()["structural"] is False

        r_own_user = await client.get(
            "/api/v1/livefs/list", params={"path": "user"}, headers={"X-Livefs-Call": "callowner00001"}
        )
        assert r_own_user.status_code == 200
        assert "memory" in [e["name"] for e in r_own_user.json()["entries"]]
        assert r_own_user.json()["structural"] is False

        r_own_read = await client.get(
            "/api/v1/livefs/read",
            params={"path": "user/memory/memory.md"},
            headers={"X-Livefs-Call": "callowner00001"},
        )
        assert r_own_read.status_code == 200
        assert r_own_read.content == b"OWNER PERSONAL SECRET INDEX"

        # 4) Sharing auth OFF keeps upstream structural=True caching
        monkeypatch.setattr(
            dalton_settings_mod,
            "is_dalton_sharing_auth_enabled",
            create_autospec(orig_sharing_auth, return_value=False),
        )
        r_off_root = await client.get(
            "/api/v1/livefs/list", params={"path": ""}, headers={"X-Livefs-Call": "callowner00001"}
        )
        assert r_off_root.status_code == 200
        assert r_off_root.json()["structural"] is True
