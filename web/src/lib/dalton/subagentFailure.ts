/**
 * Dalton bridge for structured subagent failure frames (`error_frame`).
 *
 * All three wire entrances (live SSE `event.error_frame`, replay
 * `payload.error_frame`, and `/status` `res.error_frame`) funnel through the
 * upstream `readStreamFailure` parser and reuse upstream `ErrorBanner`,
 * `planStopCopy`, and `upstreamFailureCopy` so subagent failure surfaces match
 * main-turn error cards in every locale and timezone.
 */

import React from 'react';
import { ErrorBanner } from '@/components/ui/error-banner';
import { usePlanClock } from '@/hooks/useClaudeCodePlan';
import { useModelName } from '@/hooks/useModelName';
import type { PlanClock } from '@/lib/claudeCodePlan';
import { planStopCopy, planStopOf, upstreamFailureCopy } from '@/lib/upstreamFailure';
import { useWorkspaceId } from '@/pages/ChatAgent/contexts/WorkspaceContext';
import { readStreamFailure } from '@/pages/ChatAgent/session/stream/streamFailure';
import type { SSEEvent } from '@/pages/ChatAgent/session/types';
import type { StructuredError } from '@/utils/rateLimitError';

type Translate = (key: string, opts?: Record<string, unknown>) => string;

export interface SubagentFailureContext {
  clock: PlanClock;
  modelName: (model: string) => string;
  workspaceId: string;
}

/** Parse a subagent `error_frame` through the upstream main-turn failure reader. */
export function parseSubagentErrorFrame(
  errorFrame: Record<string, unknown> | undefined,
  t: Translate,
  workspaceId = '',
): StructuredError | undefined {
  if (!errorFrame) return undefined;
  const message =
    typeof errorFrame.error === 'string'
      ? errorFrame.error
      : typeof errorFrame.message === 'string'
        ? errorFrame.message
        : '';
  return readStreamFailure(errorFrame as SSEEvent, message, null, workspaceId, t);
}

/**
 * Reactive clock, model display-name resolver, and workspaceId for inline
 * subagent rows, delegating directly to the upstream hooks.
 */
export function useSubagentFailureContext(): SubagentFailureContext {
  const clock = usePlanClock();
  const modelName = useModelName();
  const workspaceId = useWorkspaceId() ?? '';
  return { clock, modelName, workspaceId };
}

/**
 * Compact one-line summary for an inline subagent row:
 * - plan limit / Claude Code plan stop -> `planStopCopy(t, stop, clock).text`
 * - upstream model error -> `upstreamFailureCopy(err, t, modelName).headline`
 * - internal error -> `t('chatView:chat.errorInternalHeadline')`
 * - non-plan `claude_code_off` refusal -> localized `err.message`
 */
export function subagentRowFailureText(
  errorFrame: Record<string, unknown> | undefined,
  {
    t,
    clock,
    modelName,
    workspaceId = '',
  }: {
    t: Translate;
    clock: PlanClock;
    modelName: (model: string) => string;
    workspaceId?: string;
  },
): string | undefined {
  const structured = parseSubagentErrorFrame(errorFrame, t, workspaceId);
  if (!structured) return undefined;
  const stop = planStopOf(structured);
  if (stop) return planStopCopy(t, stop, clock).text;
  if (structured.kind === 'upstream') return upstreamFailureCopy(structured, t, modelName).headline;
  if (structured.kind === 'internal') return t('chatView:chat.errorInternalHeadline');
  return structured.message || undefined;
}

/** Resolve the one-line stop/failure text for a subagent row, preferring `errorFrame`. */
export function resolveSubagentRowReason(
  telemetry: { errorFrame?: Record<string, unknown>; stopReason?: string } | undefined,
  t: Translate,
  failureCtx?: SubagentFailureContext,
): string | undefined {
  if (telemetry?.errorFrame && failureCtx) {
    const text = subagentRowFailureText(telemetry.errorFrame, { t, ...failureCtx });
    if (text) return text;
  }
  return telemetry?.stopReason;
}

/**
 * Detail status-bar failure banner:
 * - Only renders for terminal failure/stop statuses (`error` | `cancelled`);
 *   completed or active tasks never display a failure banner.
 * - Delegates directly to upstream `<ErrorBanner />`, which renders
 *   `<PlanStopRow />` for plan limits and the structured banner otherwise.
 */
export function renderSubagentErrorBanner(
  errorFrame: Record<string, unknown> | undefined,
  {
    status,
    t,
    workspaceId = '',
  }: {
    status: string | undefined;
    t: Translate;
    workspaceId?: string;
  },
): React.ReactElement | null {
  if (status !== 'error' && status !== 'cancelled') return null;
  const structured = parseSubagentErrorFrame(errorFrame, t, workspaceId);
  if (!structured) return null;
  return React.createElement(ErrorBanner, { error: structured });
}
