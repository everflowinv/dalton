/**
 * Pure (Node-safe, zero browser/React imports) wire helpers for subagent
 * structured failure frames (`error_frame`).
 */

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
  // The failure fields are replaced as one group so a field missing from this
  // event never keeps a value from an earlier failure.
  return {
    error: errMsg || undefined,
    errorType: errorType || undefined,
    errorFrame,
  };
}

/**
 * Whether a shared task card's stamped failure fields belong to `run`.
 * Unstamped legacy cards or runs without a runId stay eligible.
 */
export function cardMatchesTaskRun(
  card: { errorRunId?: string } | undefined,
  run: { runId?: string } | undefined,
): boolean {
  return !card?.errorRunId || !run?.runId || card.errorRunId === run.runId;
}

const strippedCardCache = new WeakMap<object, Map<string, object>>();

/**
 * Return `card` unchanged when its stamped failure info belongs to
 * `latestRunId`, or a cached shallow copy without `error`, `errorType`,
 * `errorFrame`, and `errorRunId` so WeakMap projector caches stay stable.
 */
export function withCurrentRunError<
  T extends { error?: unknown; errorType?: unknown; errorFrame?: unknown; errorRunId?: string },
>(card: T | undefined, latestRunId: string | undefined): T | undefined {
  if (!card || cardMatchesTaskRun(card, { runId: latestRunId })) return card;
  const key = latestRunId as string;
  let byRun = strippedCardCache.get(card);
  const cached = byRun?.get(key);
  if (cached) return cached as T;
  const stripped = { ...card } as Record<string, unknown>;
  delete stripped.error;
  delete stripped.errorType;
  delete stripped.errorFrame;
  delete stripped.errorRunId;
  if (!byRun) {
    byRun = new Map();
    strippedCardCache.set(card, byRun);
  }
  byRun.set(key, stripped);
  return stripped as T;
}

/**
 * Pick one failure-reason source once (card when it matches the run and has
 * `error` or `errorFrame`, otherwise history) so `stopReason`, `stopReasonType`,
 * and `errorFrame` never mix across sources or leak across runs.
 */
export function resolveSubagentFailureReason(
  subagentData: { error?: string; errorType?: string; errorFrame?: Record<string, unknown>; errorRunId?: string } | undefined,
  history: { error?: string; errorType?: string; errorFrame?: Record<string, unknown> } | undefined,
  run: { runId?: string; errorFrame?: Record<string, unknown> } | undefined,
  owned: { to: number },
): { stopReason?: string; stopReasonType?: string; errorFrame?: Record<string, unknown> } {
  // An earlier run with its own ledger frame reads only that frame: the card
  // and history describe the task's latest run, not this one.
  if (owned.to !== Infinity && run?.errorFrame) return { errorFrame: run.errorFrame };
  const scopedCard = cardMatchesTaskRun(subagentData, run) ? subagentData : undefined;
  const source = scopedCard?.error || scopedCard?.errorFrame ? scopedCard : history;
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
 * File a live subagent `error` SSE event's `error_frame` on its owning run and
 * return the card patch only when it belongs to the task's latest run (or has
 * no run id). A late frame from an earlier run never overwrites a newer card,
 * and `errorRunId` lets readers drop it if a newer run opens right after.
 */
export function recordSubagentErrorEvent(
  event: { _runId?: unknown; task_run_id?: unknown; run_id?: unknown; error_type?: unknown; error_frame?: unknown },
  taskId: string,
  errMsg: string | undefined,
  currentLatestRunId: string | undefined,
  putRun: (runId: string, patch: { taskId: string; errorFrame?: Record<string, unknown> }) => void,
): Record<string, unknown> | undefined {
  const cardPatch = buildSubagentErrorCardPatch(errMsg, event.error_type, event.error_frame);
  const eventRunId = [event._runId, event.task_run_id, event.run_id].find(
    (v): v is string => typeof v === 'string' && v.length > 0,
  );
  if (!eventRunId) return cardPatch ? { ...cardPatch, errorRunId: undefined } : undefined;
  const errorFrame = readSubagentErrorFrame(event.error_frame);
  if (errorFrame) putRun(eventRunId, { taskId, errorFrame });
  if (currentLatestRunId && currentLatestRunId !== eventRunId) return undefined;
  return cardPatch ? { ...cardPatch, errorRunId: eventRunId } : undefined;
}

/**
 * Card `errorFrame` patch for a `/status` hydration response.
 * When the task is already on a different (newer) run, omit `errorFrame` so a
 * late `/status` response from an earlier round cannot overwrite it.
 */
export function subagentStatusErrorFramePatch(
  res: { run_id?: string | null; started_ms?: number | null; error_frame?: unknown },
  currentRun: { runId?: string; startedAtMs?: number } | undefined,
): { errorFrame?: Record<string, unknown>; errorRunId?: string } {
  const incomingRunId = typeof res.run_id === 'string' && res.run_id ? res.run_id : undefined;
  const currentRunId = currentRun?.runId;
  if (currentRunId) {
    const isSameRun = incomingRunId === currentRunId;
    const isNewerRun =
      typeof res.started_ms === 'number'
      && typeof currentRun?.startedAtMs === 'number'
      && res.started_ms > currentRun.startedAtMs;
    if (!isSameRun && !isNewerRun) return {};
  }
  return {
    errorFrame: readSubagentErrorFrame(res.error_frame),
    ...(incomingRunId ? { errorRunId: incomingRunId } : {}),
  };
}
