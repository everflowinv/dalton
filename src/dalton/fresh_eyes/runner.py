"""Single-turn runner for independent answers ("fresh eyes")."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import contextlib
import json
import logging
import os
import shutil
from typing import Any

from fastapi import HTTPException
from langchain.agents import create_agent
from langchain.agents.middleware.types import AgentMiddleware
from langgraph.checkpoint.memory import InMemorySaver

from harness.agent.middleware.credit_gate import (
    CreditGateMiddleware,
    CreditStopError,
    current_credit_gate,
)
from harness.agent.middleware.file_operations.multimodal_strip import (
    MultimodalStripMiddleware,
)
from harness.agent.middleware.tool.error_handling import ToolErrorHandlingMiddleware
from src.dalton.autonomy.sector import resolve_user_timezone_name
from src.dalton.budget.gate import (
    admission_context_for_config,
    admit_resolved_config,
    maybe_build_local_run_gate,
)
from src.dalton.fresh_eyes import store, stream
from src.dalton.fresh_eyes.attachments import build_user_message_with_attachments
from src.dalton.fresh_eyes.prompt import build_fresh_eyes_system_prompt
from src.dalton.fresh_eyes.tools import build_fresh_eyes_tools
from src.dalton.user_locale import resolve_user_locale
from src.llms.claude_code import is_claude_code_model, rows_available
from src.server import runtime as server_runtime
from src.server.services.claude_code.hosted import cloud_runs_in
from src.server.services.llm.clients import is_own_key_turn
from src.server.services.llm.config import apply_fetch_override, resolve_llm_config
from src.server.services.persistence.between_turns import tracked_calls
from src.server.services.persistence.usage import UsagePersistenceService
from src.server.services.runs import restart_drain
from src.server.services.runs.coordinator import protected_finalize
from src.server.services.runs.sse_producer import RunSSEProducer, TurnTimeLimitError
from src.utils.cache.pubsub_pool import get_shared_pubsub_client

logger = logging.getLogger(__name__)

WORKFLOW_TIMEOUT_SECONDS = 1800
_CANCEL_POLL_SECONDS = 5.0
_UNBOUNDED_RECURSION_LIMIT = 200


class _FreshEyesCreditCallMiddleware(AgentMiddleware):
    """Run ``gate.lease.enforce_before_model_call`` before every model invocation."""

    async def awrap_model_call(self, request, handler):
        gate = current_credit_gate.get()
        if gate is not None and hasattr(gate.lease, "enforce_before_model_call"):
            await gate.lease.enforce_before_model_call(gate, request.model)
        return await handler(request)


def is_fresh_eyes_claude_code_available() -> bool:
    """True only when Claude Code can execute locally in the worker (never user's own computer)."""
    return bool(rows_available() and cloud_runs_in() == "worker")


async def resolve_fresh_eyes_claude_code_launcher(
    config: Any,
    *,
    user_id: str,
    model_name: str,
) -> Any | None:
    """Reuse ``config.claude_code_admitted`` and require a worker-local ``LocalLauncher``."""
    if not is_claude_code_model(model_name):
        return None
    if not is_fresh_eyes_claude_code_available():
        raise HTTPException(
            status_code=400,
            detail="当前部署不支持在独立回答中使用 Claude Code 模型",
        )
    admitted = getattr(config, "claude_code_admitted", None)
    if admitted is None:
        raise HTTPException(
            status_code=400,
            detail="当前部署不支持在独立回答中使用 Claude Code 模型",
        )
    from harness.agent.claude_code.launcher import LocalLauncher
    from src.server.services.claude_code.launchers import off_computer_launcher

    launcher = off_computer_launcher(admitted, user_id=user_id, workspace_id=None)
    if not isinstance(launcher, LocalLauncher):
        raise HTTPException(
            status_code=400,
            detail="独立回答仅允许在服务端本机运行 Claude Code 模型，不支持用户自有电脑",
        )
    return launcher


async def resolve_fresh_eyes_config(
    *,
    user_id: str,
    model_name: str,
    reasoning_effort: str | None,
) -> Any:
    """Resolve and validate a model config for the clicking user."""
    cleaned_model = str(model_name or "").strip()
    if not cleaned_model:
        raise HTTPException(status_code=400, detail="model_name is required")
    if is_claude_code_model(cleaned_model) and not is_fresh_eyes_claude_code_available():
        raise HTTPException(
            status_code=400,
            detail="当前部署不支持在独立回答中使用 Claude Code 模型",
        )

    base_config = server_runtime.agent_config
    if base_config is None:
        raise HTTPException(status_code=503, detail="Agent configuration not initialized")

    config = await resolve_llm_config(
        base_config=base_config,
        user_id=user_id,
        request_model=cleaned_model,
        reasoning_effort=reasoning_effort,
        enabled_subagents=[],
        user_facing=True,
        preserve_antigravity_variant=True,
    )
    effective_model = getattr(getattr(config, "llm", None), "name", None) or cleaned_model
    if is_claude_code_model(effective_model) and not is_fresh_eyes_claude_code_available():
        raise HTTPException(
            status_code=400,
            detail="当前部署不支持在独立回答中使用 Claude Code 模型",
        )
    if getattr(config, "llm_client", None) is None and server_runtime.llm_service is not None:
        config.llm_client = await server_runtime.llm_service._build_system_client(
            effective_model, reasoning_effort=reasoning_effort
        )
    if getattr(config, "llm_client", None) is None:
        raise HTTPException(status_code=400, detail="Selected model is unavailable")
    return config


async def admit_fresh_eyes(user_id: str, config: Any) -> None:
    """Run the standard per-user credit/budget admission check before execution."""
    await admit_resolved_config(user_id, config)


def build_fresh_eyes_graph(
    *,
    llm_client: Any,
    system_prompt: str,
    tools: list[Any],
    user_id: str | None = None,
    claude_code_launcher: Any | None = None,
    agent_config: Any,
) -> Any:
    """Build a minimal single-turn graph with a throwaway per-attempt ``InMemorySaver``."""
    checkpointer = InMemorySaver()
    if claude_code_launcher is None:
        middleware = [
            CreditGateMiddleware(),
            _FreshEyesCreditCallMiddleware(),
            MultimodalStripMiddleware.for_config(agent_config),
            ToolErrorHandlingMiddleware(),
        ]
        return create_agent(
            llm_client,
            system_prompt=system_prompt,
            tools=tools,
            middleware=middleware,
            checkpointer=checkpointer,
            store=None,
        ).with_config({"recursion_limit": _UNBOUNDED_RECURSION_LIMIT})

    # Claude Code runs on the user's own subscription token: skip platform CreditGateMiddleware.
    middleware = [ToolErrorHandlingMiddleware()]
    base = create_agent(
        llm_client,
        system_prompt=system_prompt,
        tools=tools,
        middleware=middleware,
        checkpointer=checkpointer,
        store=None,
    ).with_config({"recursion_limit": _UNBOUNDED_RECURSION_LIMIT})

    from harness.agent.claude_code.agent import claude_code_graph
    from harness.agent.claude_code.compaction import CompactionRules

    return claude_code_graph(
        base,
        system_prompt=system_prompt,
        target=llm_client,
        user_id=user_id,
        checkpointer=checkpointer,
        launcher=lambda _q: claude_code_launcher,
        middleware=middleware,
        compaction=CompactionRules(floor_tokens=0, threshold=0, enabled=False),
    )


async def _watch_stop(
    *,
    fresh_eyes_id: str,
    attempt_id: str,
    cancel_event: asyncio.Event,
    stop_watcher: asyncio.Event,
    drain_flag: list[bool],
    run_store: Any = None,
) -> None:
    """Listen for cross-worker stop pub/sub nudges, plus a 5s DB poll and drain check."""
    active_store = run_store if run_store is not None else store
    pubsub = None
    try:
        client = await get_shared_pubsub_client()
        if client is not None:
            pubsub = client.pubsub()
            await pubsub.subscribe(stream.CANCEL_CHANNEL)
    except Exception as exc:
        logger.debug("[fresh_eyes] cancel pubsub subscribe skipped: %s", exc)
        if pubsub is not None:
            with contextlib.suppress(Exception):
                await pubsub.aclose()
            pubsub = None

    try:
        loop = asyncio.get_running_loop()
        next_poll = loop.time()
        while not stop_watcher.is_set() and not cancel_event.is_set():
            if restart_drain.draining():
                drain_flag[0] = True
                cancel_event.set()
                return
            if loop.time() >= next_poll:
                try:
                    if await active_store.is_cancel_requested(fresh_eyes_id, attempt_id):
                        cancel_event.set()
                        return
                except Exception as exc:
                    logger.debug("[fresh_eyes] cancel DB poll failed: %s", exc)
                next_poll = loop.time() + _CANCEL_POLL_SECONDS

            if pubsub is not None:
                try:
                    msg = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=1.0
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(1.0)
                    continue
                if msg and msg.get("type") == "message":
                    raw = msg.get("data")
                    try:
                        payload = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
                    except Exception:
                        continue
                    if (
                        isinstance(payload, dict)
                        and str(payload.get("fresh_eyes_id") or "") == str(fresh_eyes_id)
                        and str(payload.get("attempt_id") or "") == str(attempt_id)
                    ):
                        cancel_event.set()
                        return
            else:
                try:
                    await asyncio.wait_for(stop_watcher.wait(), timeout=1.0)
                except TimeoutError:
                    continue
    finally:
        if pubsub is not None:
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe(stream.CANCEL_CHANNEL)
            with contextlib.suppress(Exception):
                await pubsub.aclose()


async def _persist_attempt_usage(
    *,
    attempt_id: str,
    parent_thread_id: str,
    workspace_id: str,
    user_id: str,
    records: list[dict[str, Any]],
    status: str,
) -> dict[str, Any] | None:
    if not records:
        return None
    usage = UsagePersistenceService(
        thread_id=parent_thread_id,
        workspace_id=workspace_id,
        user_id=user_id,
    )
    await usage.track_llm_usage(records)
    usage._token_usage = {**(usage._token_usage or {}), "between_turns": "fresh_eyes"}
    is_byok = not any(r.get("billing_type", "platform") == "platform" for r in records)
    ok = await usage.persist_usage(
        response_id=attempt_id,
        status=status,
        charged=True,
        is_byok=is_byok,
    )
    if not ok:
        raise RuntimeError(f"usage persist failed for fresh_eyes attempt={attempt_id}")
    from src.server.services.infrastructure_costs import format_infrastructure_usage

    total_credits = usage._token_credits + usage._infrastructure_credits
    return {
        "token_usage": usage._token_usage or {},
        "infrastructure_usage": (
            format_infrastructure_usage(usage._tool_usage)
            if usage._tool_usage
            else {}
        ),
        "credits": {
            "token_credits": float(usage._token_credits),
            "infrastructure_credits": float(usage._infrastructure_credits),
            "total_credits": float(total_credits),
            "conversion_rate": usage.credit_conversion_rate,
        },
    }


async def run_fresh_eyes_attempt(
    *,
    lock_conn: Any,
    fresh_eyes_id: str,
    attempt_id: str,
    parent_thread_id: str,
    workspace_id: str,
    user_id: str,
    question: str,
    model_name: str,
    reasoning_effort: str | None,
    config: Any,
    attachment_refs: Sequence[Mapping[str, Any]] = (),
    claude_code_launcher: Any | None = None,
    cancel_event: asyncio.Event | None = None,
    drain_flag: list[bool] | None = None,
    run_store: Any = None,
    build_user_message: Any = None,
    system_prompt_extra: str | None = None,
) -> dict[str, Any] | None:
    """Execute one attempt on an already-locked session connection, closing it on exit."""
    active_store = run_store if run_store is not None else store
    active_build_user_message = (
        build_user_message
        if build_user_message is not None
        else build_user_message_with_attachments
    )
    acc = stream.AccumulatedOutput()
    quota = stream.new_stream_quota()
    stream_disabled = False
    status = "error"
    error_payload: dict[str, Any] | None = None
    captured_records: list[dict[str, Any]] = []
    usage_summary: dict[str, Any] | None = None
    finalized: dict[str, Any] | None = None
    cc_turns: list[Any] = []

    eff_cancel_event = cancel_event if cancel_event is not None else asyncio.Event()
    eff_drain_flag = drain_flag if drain_flag is not None else [False]
    stop_watcher = asyncio.Event()
    watcher_task = asyncio.create_task(
        _watch_stop(
            fresh_eyes_id=fresh_eyes_id,
            attempt_id=attempt_id,
            cancel_event=eff_cancel_event,
            stop_watcher=stop_watcher,
            drain_flag=eff_drain_flag,
            run_store=active_store,
        ),
        name=f"fresh-eyes-stop-{attempt_id[:8]}",
    )

    gate = None
    gate_token = None
    drive_task: asyncio.Task[None] | None = None

    async def _capture_usage(records: list[dict[str, Any]], _tracked_status: str) -> None:
        captured_records.extend(records)

    async def _finalize_all() -> None:
        nonlocal finalized, usage_summary
        try:
            # 1. Wait for any started Claude Code CLI close task to finish before usage/cwd/lock.
            for turn in cc_turns:
                try:
                    await turn.close()
                except Exception:
                    logger.exception("[fresh_eyes] Claude Code turn.close failed attempt=%s", attempt_id)

            # 2. Compute one final status shared by usage persistence and the card row.
            effective_status = status
            effective_error = error_payload
            if effective_status != "cancelled":
                try:
                    if await active_store.is_cancel_requested(fresh_eyes_id, attempt_id):
                        effective_status = "cancelled"
                        effective_error = None
                except Exception:
                    logger.debug("[fresh_eyes] cancel recheck before finalize failed attempt=%s", attempt_id, exc_info=True)

            # 3. Persist usage before releasing the credit lease.
            if captured_records:
                try:
                    usage_summary = await _persist_attempt_usage(
                        attempt_id=attempt_id,
                        parent_thread_id=parent_thread_id,
                        workspace_id=workspace_id,
                        user_id=user_id,
                        records=captured_records,
                        status=effective_status,
                    )
                except Exception:
                    logger.exception(
                        "[fresh_eyes] usage persist failed for attempt=%s user=%s",
                        attempt_id,
                        user_id,
                    )

            # 4. Release credit lease after usage has been persisted.
            if gate is not None:
                try:
                    await gate.aclose()
                except Exception:
                    logger.exception("[fresh_eyes] gate.aclose failed attempt=%s", attempt_id)

            # 5. Persist terminal state (DB forces 'cancelled' with error=NULL if stop raced).
            try:
                finalized = await active_store.finalize_attempt(
                    fresh_eyes_id,
                    attempt_id,
                    status=effective_status,
                    reply_text=acc.reply_text,
                    process_items=acc.process_items,
                    sources=acc.sources,
                    error=effective_error,
                    usage=usage_summary,
                )
            except Exception:
                logger.exception("[fresh_eyes] finalize_attempt failed attempt=%s", attempt_id)

            # 6. Emit run_end only when the durable row is terminal and belongs to this attempt.
            run_end_row = finalized
            if run_end_row is None:
                try:
                    refreshed = await active_store.get_run(fresh_eyes_id)
                    if (
                        refreshed is not None
                        and str(refreshed.get("current_attempt_id")) == str(attempt_id)
                        and refreshed.get("status") != "in_progress"
                    ):
                        run_end_row = refreshed
                except Exception:
                    logger.exception("[fresh_eyes] get_run after missed finalize failed attempt=%s", attempt_id)

            if run_end_row is not None:
                try:
                    await stream.append_run_end_event(
                        attempt_id,
                        {
                            "fresh_eyes_id": fresh_eyes_id,
                            "attempt_id": attempt_id,
                            "status": run_end_row.get("status") or effective_status,
                            "error": run_end_row.get("error"),
                        },
                    )
                except Exception:
                    logger.exception("[fresh_eyes] append_run_end_event failed attempt=%s", attempt_id)

            # 7. Remove Claude Code temporary working directory returned by launcher.prepare.
            for turn in cc_turns:
                run_obj = getattr(turn, "_run", None)
                prepared = getattr(run_obj, "prepared", None) if run_obj is not None else None
                cwd_path = getattr(prepared, "cwd", None) if prepared is not None else None
                if cwd_path and os.path.isdir(cwd_path):
                    try:
                        await asyncio.to_thread(shutil.rmtree, cwd_path, True)
                    except Exception:
                        logger.debug("[fresh_eyes] temp dir cleanup failed attempt=%s", attempt_id, exc_info=True)
        finally:
            # Closing the dedicated session connection releases the advisory lock in Postgres.
            with contextlib.suppress(Exception):
                await lock_conn.close()

    try:
        apply_fetch_override(config)
        with admission_context_for_config(config):
            async with tracked_calls(parent_thread_id, _capture_usage) as tracker:
                try:
                    producer = RunSSEProducer(
                        thread_id=parent_thread_id,
                        run_id=attempt_id,
                        token_callback=tracker,
                        agent_config=config,
                        workflow_timeout=WORKFLOW_TIMEOUT_SECONDS,
                    )
                    # Claude Code uses the user's own subscription token; skip platform cash gate.
                    if claude_code_launcher is None:
                        gate = maybe_build_local_run_gate(
                            user_id,
                            attempt_id,
                            tracker,
                            model_name=model_name,
                            is_byok=is_own_key_turn(config),
                            sender=user_id,
                            kind="task",
                        )
                    if gate is not None:
                        gate_token = current_credit_gate.set(gate)
                        await gate.start()

                    async def _drive() -> None:
                        nonlocal stream_disabled
                        locale = await resolve_user_locale(user_id)
                        tz_name, _tz_src = await resolve_user_timezone_name(user_id)
                        system_prompt = build_fresh_eyes_system_prompt(
                            locale=locale,
                            timezone_name=tz_name,
                        )
                        if system_prompt_extra:
                            system_prompt = f"{system_prompt}\n\n{system_prompt_extra}"
                        resolved_tools = await build_fresh_eyes_tools(
                            user_id, agent_config=config
                        )
                        user_msg = await active_build_user_message(
                            question,
                            attachment_refs,
                            user_id=user_id,
                            effective_model=model_name,
                            config=config,
                        )
                        graph = build_fresh_eyes_graph(
                            llm_client=config.llm_client,
                            system_prompt=system_prompt,
                            tools=resolved_tools,
                            user_id=user_id,
                            claude_code_launcher=claude_code_launcher,
                            agent_config=config,
                        )
                        if claude_code_launcher is not None:
                            orig_turn = graph._turn

                            def _tracked_turn(**run_kw: Any) -> Any:
                                turn_obj = orig_turn(**run_kw)
                                cc_turns.append(turn_obj)
                                return turn_obj

                            graph._turn = _tracked_turn
                        input_state = {"messages": [user_msg]}
                        run_config = {"configurable": {"thread_id": attempt_id}}
                        wf_stream = producer.stream_workflow(graph, input_state, run_config)
                        async with contextlib.aclosing(wf_stream):
                            async for frame in wf_stream:
                                if eff_cancel_event.is_set():
                                    raise asyncio.CancelledError()
                                acc.apply_sse(frame)
                                if stream_disabled:
                                    continue
                                try:
                                    await stream.append_frame(attempt_id, frame, quota=quota)
                                except Exception as exc:
                                    stream_disabled = True
                                    logger.warning(
                                        "[fresh_eyes] disabling Redis stream writes attempt=%s: %s",
                                        attempt_id,
                                        exc,
                                    )

                    drive_task = asyncio.create_task(
                        _drive(), name=f"fresh-eyes-drive-{attempt_id[:8]}"
                    )
                    cancel_waiter = asyncio.create_task(eff_cancel_event.wait())
                    try:
                        done, _pending = await asyncio.wait(
                            {drive_task, cancel_waiter},
                            timeout=WORKFLOW_TIMEOUT_SECONDS,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if drive_task in done:
                            drive_task.result()
                            status = "completed"
                        elif cancel_waiter in done:
                            drive_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await drive_task
                            if eff_drain_flag[0] or restart_drain.draining():
                                status = "interrupted"
                                error_payload = {"type": "interrupted", "message": "服务重启，运行已中断"}
                            else:
                                status = "cancelled"
                        else:
                            drive_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await drive_task
                            status = "error"
                            error_payload = {"type": "timeout", "message": "生成超时"}
                    finally:
                        cancel_waiter.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await cancel_waiter
                        if drive_task is not None and not drive_task.done():
                            drive_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError, Exception):
                                await drive_task
                except TurnTimeLimitError:
                    status = "error"
                    error_payload = {"type": "timeout", "message": "生成超时"}
                except CreditStopError as exc:
                    status = "error"
                    error_payload = {
                        "type": "credit_stop",
                        "message": str(exc).strip() or "额度不足，已停止生成",
                    }
                except asyncio.CancelledError:
                    if eff_drain_flag[0] or restart_drain.draining():
                        status = "interrupted"
                        error_payload = {"type": "interrupted", "message": "服务重启，运行已中断"}
                    else:
                        status = "cancelled"
                except Exception:
                    logger.exception(
                        "[fresh_eyes] attempt failed fresh_eyes_id=%s attempt_id=%s",
                        fresh_eyes_id,
                        attempt_id,
                    )
                    status = "error"
                    error_payload = {
                        "type": "error",
                        "message": "生成独立回答时出错，请稍后重试。",
                    }
    finally:
        stop_watcher.set()
        watcher_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watcher_task
        if gate_token is not None:
            with contextlib.suppress(ValueError):
                current_credit_gate.reset(gate_token)
        await protected_finalize(_finalize_all(), f"fresh-eyes-finalize-{attempt_id}")

    return finalized


async def recover_if_orphaned(
    row: dict[str, Any],
    *,
    run_store: Any = None,
    lock_namespace: str = store.FRESH_EYES_LOCK_NAMESPACE,
    read_buffer: bool = True,
) -> dict[str, Any]:
    """Read-only ``pg_locks`` probe; recover buffered output as ``interrupted`` only when free."""
    if row.get("status") != "in_progress":
        return row
    active_store = run_store if run_store is not None else store
    fresh_eyes_id = str(row["fresh_eyes_id"])
    attempt_id = str(row["current_attempt_id"])
    held = await active_store.is_advisory_lock_held(
        fresh_eyes_id, namespace=lock_namespace
    )
    if held is not False:
        return row

    if read_buffer:
        acc = await stream.read_buffered_state(attempt_id)
        reply_text = acc.reply_text
        process_items = acc.process_items
        sources = acc.sources
    else:
        reply_text = ""
        process_items = []
        sources = []
    updated = await active_store.mark_interrupted(
        fresh_eyes_id,
        attempt_id,
        reply_text=reply_text,
        process_items=process_items,
        sources=sources,
    )
    if updated is not None:
        return updated
    refreshed = await active_store.get_run(fresh_eyes_id)
    return refreshed if refreshed is not None else row
