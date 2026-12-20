/**
 * Turn-to-run mapping recorded strictly from history replay.
 *
 * Only replayed `user_message` events supply an exact `conversation_response_id`
 * (`run_id`) for the turn's currently displayed attempt. A running turn's stub
 * omits `run_id`, so passing `undefined` clears any stale entry for that turn.
 */
const runsByThread = new Map<string, Map<number, string>>();

export function noteTurnRun(
  threadId: string | null | undefined,
  turnIndex: number,
  runId: string | undefined,
): void {
  if (!threadId) return;
  let threadRuns = runsByThread.get(threadId);
  if (runId) {
    if (!threadRuns) {
      threadRuns = new Map<number, string>();
      runsByThread.set(threadId, threadRuns);
    }
    threadRuns.set(turnIndex, runId);
    return;
  }
  if (threadRuns) {
    threadRuns.delete(turnIndex);
    if (threadRuns.size === 0) {
      runsByThread.delete(threadId);
    }
  }
}

export function runForTurn(
  threadId: string | null | undefined,
  turnIndex: number | null | undefined,
): string | null {
  if (!threadId || turnIndex === null || turnIndex === undefined) return null;
  return runsByThread.get(threadId)?.get(turnIndex) ?? null;
}
