import { useCallback, useEffect, useRef, useState } from 'react';
import type { WorkflowStatusResponse } from '@/pages/ChatAgent/utils/api/messages';

export interface ActiveTurnHold {
  /** Thread this status snapshot belongs to. */
  threadId: string;
  /** Run id reported by `/status` when this hold was recorded, if any. */
  runId: string | null;
  /** Whether the viewer may send right now (owner gets `true` on a colleague's paused turn). */
  canSend: boolean;
  /** True when `/status` shows another member's turn paused for confirmation (backend masks status as `running` with `can_reconnect: false`). */
  waiting: boolean;
  sender: { user_id: string; name?: string | null } | null;
}

/**
 * Track the `/status` multi-sender turn hold bound to a thread.
 *
 * Invalidates automatically in two ways without touching stream `lifecycle.ts`:
 * - When `isLoading` transitions from `true` to `false` (covers both normal
 *   completion and reconnected-stream completion), unless the paused run is
 *   still on screen: a send refused before its run started leaves the
 *   colleague's question, and this hold, standing. `/status` names no run for
 *   a paused turn, so a hold with no run id goes by the question alone.
 * - When `threadId` changes (drops the previous thread's hold and resets
 *   streaming memory so A -> B -> A never flashes a stale hold).
 * Also cleared explicitly by `clear()` when the user presses Stop.
 */
export function useActiveTurnHold(
  threadId: string | null | undefined,
  isLoading: boolean,
  pausedRunId?: string | null,
) {
  const [rawHold, setRawHold] = useState<ActiveTurnHold | null>(null);
  const prevThreadRef = useRef(threadId);
  const wasLoadingRef = useRef(isLoading);

  useEffect(() => {
    if (prevThreadRef.current !== threadId) {
      prevThreadRef.current = threadId;
      wasLoadingRef.current = isLoading;
      setRawHold((prev) => (prev && prev.threadId !== threadId ? null : prev));
      return;
    }
    const ended = wasLoadingRef.current && !isLoading;
    wasLoadingRef.current = isLoading;
    if (ended) {
      setRawHold((prev) => (prev?.waiting && pausedRunId && (!prev.runId || prev.runId === pausedRunId) ? prev : null));
    }
  }, [threadId, isLoading, pausedRunId]);

  const recordStatus = useCallback((tid: string, status: WorkflowStatusResponse) => {
    if (status.can_send === false || status.active_turn_sender) {
      setRawHold({
        threadId: tid,
        runId: status.run_id ?? null,
        canSend: status.can_send !== false,
        waiting: Boolean(status.active_turn_sender) && status.can_reconnect === false,
        sender: status.active_turn_sender ?? null,
      });
    } else {
      setRawHold(null);
    }
  }, []);

  const clear = useCallback(() => setRawHold(null), []);

  /** A run this view asked for has started: a question still on screen, and its hold, are over. */
  const endPause = useCallback((pause: { current: () => unknown; clear: () => void }) => {
    if (!pause.current()) return;
    pause.clear();
    setRawHold(null);
  }, []);

  const activeTurnHold: ActiveTurnHold | null =
    rawHold && threadId && threadId !== '__default__' && rawHold.threadId === threadId
      ? rawHold
      : null;

  return { activeTurnHold, recordStatus, clear, endPause };
}
