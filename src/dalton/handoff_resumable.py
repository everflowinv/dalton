"""Dalton helpers for ``handoff-keep-on-resumable`` orphan resolution."""

from __future__ import annotations

from typing import Any

from src.server.contracts.handoff_keys import decode
from src.server.services.report_back.handoff import pointer

# Lua fragment injected into ``phantoms.ORPHAN_RESOLVE_LUA`` so awaiting_resume
# is checked atomically against Redis TIME (24h = 86400s) inside orphan resolve.
ORPHAN_AWAITING_RESUME_LUA = """local ar = origin['awaiting_resume']
if type(ar) == 'table' and type(ar['marked_at']) == 'number' then
  local mgen = ar['dispatch_gen']
  if type(mgen) ~= 'string'
     or mgen == origin['dispatch_gen']
     or mgen == origin['prev_gen']
     or mgen == origin['owner_gen']
     or (ARGV[6] ~= '' and mgen == ARGV[6]) then
    local now = tonumber(redis.call('time')[1])
    if (now - ar['marked_at']) < 86400 then
      return {0, 'awaiting_resume', ar['analyst_run_id'] or ''}
    end
  end
end
"""


def inject_orphan_awaiting_resume(script: str) -> str:
    """Insert ``ORPHAN_AWAITING_RESUME_LUA`` right after the ``pending_runs`` check."""
    anchor = "if type(origin['pending_runs']) == 'table'\n   and next(origin['pending_runs']) ~= nil then\n  return {0, 'admitted'}\nend\n"
    if anchor not in script:
        raise ValueError("ORPHAN_RESOLVE_LUA anchor missing for awaiting_resume injection")
    return script.replace(anchor, anchor + ORPHAN_AWAITING_RESUME_LUA, 1)


async def eval_orphan_resolve(
    cache: Any,
    resolve_args: tuple[Any, ...],
    analyst_thread_id: str,
    fencer_gen: str,
) -> Any:
    """Run ``ORPHAN_RESOLVE_LUA``; if blocked by ``awaiting_resume``, recheck Postgres."""
    res = await cache.client.eval(*resolve_args)
    if (
        isinstance(res, (list, tuple))
        and len(res) > 1
        and not int(res[0])
        and decode(res[1]) == "awaiting_resume"
    ):
        analyst_run_id = decode(res[2]) if len(res) > 2 and res[2] else None
        if await pointer.still_resumable_or_revoke(
            cache,
            analyst_thread_id,
            analyst_run_id,
            expected_gen=fencer_gen,
        ):
            return [0, "awaiting_resume"]
        res = await cache.client.eval(*resolve_args)
    return res
