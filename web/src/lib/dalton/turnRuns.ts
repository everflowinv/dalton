/**
 * Reply `runId` helpers shared by live streams, history replay, and action gates.
 *
 * Every assistant bubble (live, replayed, steering continuation, or reconnect
 * continuation) carries its own `runId` directly on the message row, so there is
 * no process-local thread map and no message-id prefix check.
 */

export interface ReplyActionInput {
  threadId: string | null | undefined;
  turnIndex: number | null | undefined;
  /** The `runId` (`conversation_response_id`) stamped directly onto the bubble row. */
  messageRunId?: string | null;
  isAssistant?: boolean;
  isTurnTail?: boolean;
  turnLive?: boolean;
  readOnly?: boolean;
  isSubagentView?: boolean;
  borrowedFrom?: string | null;
  hasError?: boolean;
  hasBody?: boolean;
  unloaded?: boolean;
  isSteering?: boolean;
  isStopped?: boolean;
}

/** Return the `runId` carried directly by the assistant bubble being continued. */
export function continuedRunId(
  messages: ReadonlyArray<{ id?: unknown; role?: unknown; runId?: unknown }>,
  fromId: string | null | undefined,
): string | undefined {
  if (!fromId) return undefined;
  const source = messages.find((m) => m.id === fromId && m.role === 'assistant');
  return typeof source?.runId === 'string' && source.runId ? source.runId : undefined;
}

/** Copy `runId` from `fromId` onto a newly created continuation bubble when present. */
export function withContinuedRunId<T extends object>(
  messages: ReadonlyArray<{ id?: unknown; role?: unknown; runId?: unknown }>,
  fromId: string | null | undefined,
  bubble: T,
): T & { runId?: string } {
  const runId = continuedRunId(messages, fromId);
  return runId ? { ...bubble, runId } : bubble;
}

/**
 * Single shared resolver for reply-scoped actions (Forward Reply and Fresh Eyes).
 * Reads strictly from the bubble's own `messageRunId` so regenerate, edit, and
 * truncation never inherit a stale ID from another attempt.
 */
export function replyRunIdForAction({
  threadId,
  turnIndex,
  messageRunId,
  isAssistant = true,
  isTurnTail = true,
  turnLive = false,
  readOnly = false,
  isSubagentView = false,
  borrowedFrom = null,
  hasError = false,
  hasBody = true,
  unloaded = false,
  isSteering = false,
  isStopped = false,
}: ReplyActionInput): string | null {
  if (
    !threadId ||
    turnIndex === null ||
    turnIndex === undefined ||
    !messageRunId ||
    !isAssistant ||
    !isTurnTail ||
    turnLive ||
    readOnly ||
    isSubagentView ||
    borrowedFrom ||
    unloaded ||
    isSteering ||
    (hasError && !hasBody) ||
    (isStopped && !hasBody)
  ) {
    return null;
  }
  return messageRunId;
}
