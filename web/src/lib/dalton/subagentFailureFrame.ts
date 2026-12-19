/**
 * Pure (Node-safe, zero browser/React imports) wire helpers for subagent
 * structured failure frames (`error_frame`).
 */

const taskRunIds = new WeakMap<object, string>();

/** Record a `TaskRun` object's run id out-of-band without mutating its shape. */
export function noteTaskRunId(run: object, runId: string): void {
  if (runId) taskRunIds.set(run, runId);
}

/** Validate a wire `error_frame` record. */
export function readSubagentErrorFrame(value: unknown): Record<string, unknown> | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  return value as Record<string, unknown>;
}

/** Card update patch for a live subagent `error` SSE event. */
export function buildSubagentErrorCardPatch(
  errMsg: string | undefined,
  errorType: unknown,
  rawErrorFrame: unknown,
): Record<string, unknown> | undefined {
  const errorFrame = readSubagentErrorFrame(rawErrorFrame);
  if (!errMsg && !errorFrame) return undefined;
  return {
    ...(errMsg ? { error: errMsg } : {}),
    ...(errorType ? { errorType } : {}),
    ...(errorFrame ? { errorFrame } : {}),
  };
}

/**
 * Pick one failure-reason source once (card when it has `error` or `errorFrame`,
 * otherwise history) so `stopReason`, `stopReasonType`, and `errorFrame` never
 * mix across sources.
 */
export function resolveSubagentFailureReason(
  subagentData: { error?: string; errorType?: string; errorFrame?: Record<string, unknown> } | undefined,
  history: { error?: string; errorType?: string; errorFrame?: Record<string, unknown> } | undefined,
  run: { errorFrame?: Record<string, unknown> } | undefined,
  owned: { to: number },
): { stopReason?: string; stopReasonType?: string; errorFrame?: Record<string, unknown> } {
  // An earlier run with its own ledger frame reads only that frame: the card
  // and history describe the task's latest run, not this one.
  if (owned.to !== Infinity && run?.errorFrame) return { errorFrame: run.errorFrame };
  const source = subagentData?.error || subagentData?.errorFrame ? subagentData : history;
  const error = source?.error;
  const errorFrame = owned.to === Infinity ? (run?.errorFrame ?? source?.errorFrame) : undefined;
  if (!error && !errorFrame) return {};
  const errorType = source?.errorType;
  return {
    ...(error ? { stopReason: error } : {}),
    ...(errorType ? { stopReasonType: errorType } : {}),
    ...(errorFrame ? { errorFrame } : {}),
  };
}

/**
 * Card `errorFrame` patch for a `/status` hydration response.
 * When the task is already on a different (newer) run, omit `errorFrame` so a
 * late `/status` response from an earlier round cannot overwrite it.
 */
export function subagentStatusErrorFramePatch(
  res: { run_id?: string | null; started_ms?: number | null; error_frame?: unknown },
  currentRun: { startedAtMs?: number } | undefined,
): { errorFrame?: Record<string, unknown> } {
  const currentRunId = currentRun ? taskRunIds.get(currentRun) : undefined;
  if (currentRunId) {
    const incomingRunId = typeof res.run_id === 'string' && res.run_id ? res.run_id : undefined;
    const isSameRun = incomingRunId === currentRunId;
    const isNewerRun =
      typeof res.started_ms === 'number'
      && typeof currentRun?.startedAtMs === 'number'
      && res.started_ms > currentRun.startedAtMs;
    if (!isSameRun && !isNewerRun) return {};
  }
  return { errorFrame: readSubagentErrorFrame(res.error_frame) };
}
