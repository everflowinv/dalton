import { useCallback, useEffect, useRef, useState } from 'react';
import type { WorkflowStatusResponse } from '@/pages/ChatAgent/utils/api/messages';

export interface ActiveTurnHold {
  /** Thread this status snapshot belongs to. */
  threadId: string;
  /** Run id reported by `/status` when this hold was recorded, if any. */
  runId: string | null;
  /** Whether the viewer may send right now (owner gets `true` on a colleague's paused turn). */
  canSend: boolean;
  /** True when `/status` reports the turn is waiting on a confirmation/question (`interrupted`). */
  waiting: boolean;
  sender: { user_id: string; name?: string | null } | null;
}

/**
 * Track the `/status` multi-sender turn hold bound to a thread.
 *
 * Invalidates automatically in two ways without touching stream `lifecycle.ts`:
 * - When `isLoading` transitions from `true` to `false` (covers both normal
 *   completion and reconnected-stream completion).
 * - Immediately during render when `threadId` changes (or becomes `__default__`).
 * Also cleared explicitly by `clear()` when the user presses Stop.
 */
export function useActiveTurnHold(
  threadId: string | null | undefined,
  isLoading: boolean,
) {
  const [rawHold, setRawHold] = useState<ActiveTurnHold | null>(null);
  const wasLoadingRef = useRef(isLoading);

  useEffect(() => {
    const ended = wasLoadingRef.current && !isLoading;
    wasLoadingRef.current = isLoading;
    if (ended) {
      setRawHold(null);
    }
  }, [isLoading]);

  const recordStatus = useCallback((tid: string, status: WorkflowStatusResponse) => {
    if (status.can_send === false || status.active_turn_sender) {
      setRawHold({
        threadId: tid,
        runId: status.run_id ?? null,
        canSend: status.can_send !== false,
        waiting: status.status === 'interrupted',
        sender: status.active_turn_sender ?? null,
      });
    } else {
      setRawHold(null);
    }
  }, []);

  const clear = useCallback(() => setRawHold(null), []);

  const activeTurnHold: ActiveTurnHold | null =
    rawHold && threadId && threadId !== '__default__' && rawHold.threadId === threadId
      ? rawHold
      : null;

  return { activeTurnHold, recordStatus, clear };
}
