import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, Copy, FileSearch, RefreshCw, RotateCcw, Square } from 'lucide-react';
import BreathingDot from '@/components/ui/breathing-dot';
import { Button } from '@/components/ui/button';
import { InPlaceSwap } from '@/components/ui/inPlaceSwap';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import { toast } from '@/components/ui/use-toast';
import { DaltonInlineNotice } from '@/components/dalton/primitives/DaltonStatusBadge';
import { ForwardReplyAction } from '@/components/dalton/ForwardReplyAction';
import Markdown from '@/pages/ChatAgent/components/Markdown';
import SourcesPanel from '@/pages/ChatAgent/components/SourcesPanel';
import { FoldPanel } from '@/pages/ChatAgent/components/messageList/FoldPanel';
import { projectTurns } from '@/pages/ChatAgent/components/messageList/turnProjection';
import { ReasoningRow } from '@/pages/ChatAgent/components/messageList/ReasoningRow';
import { ToolCallRow } from '@/pages/ChatAgent/components/messageList/ToolCallRow';
import { RunModelLabel } from '@/pages/ChatAgent/components/messageList/RunModelLabel';
import { ElapsedClock } from '@/pages/ChatAgent/components/messageList/runCard';
import { StopChip } from '@/pages/ChatAgent/components/messageList/StopChip';
import type { ReasoningActivityItem, ToolActivityItem } from '@/pages/ChatAgent/components/messageList/activityTypes';
import { provenanceEventToRecord, provenanceRecordKey } from '@/pages/ChatAgent/session/stream/provenance';
import { countDedupedSources, type ProvenanceRecord } from '@/types/chat';
import type { ProvenanceEvent } from '@/types/sse';
import { isForbiddenError, isNotFoundError } from '@/api/errors';
import { copyText } from '@/lib/clipboard';
import { cn } from '@/lib/utils';
import {
  applyFreshEyesFrame,
  canRetryFreshEyes,
  createFreshEyes,
  getFreshEyes,
  openFreshEyesStream,
  retryFreshEyes,
  stopFreshEyes,
  type FreshEyesLiveState,
  type FreshEyesRecord,
  type FreshEyesRunEndPayload,
  type FreshEyesSource,
} from '@/lib/dalton/freshEyesApi';
import { buildFreshEyesCompareMessage, fullTurnReplyText } from '@/lib/dalton/freshEyesCompare';
import { FRESH_EYES_CONTAINER_ATTR } from '@/lib/dalton/freshEyesQuote';
import { useFreshEyesThreadState, writeFreshEyesRecord } from '@/lib/dalton/freshEyesStore';

const COPIED_MS = 1500;
const CARD_ACTION_BUTTON = 'tap-target press p-1 min-h-7 min-w-7 inline-flex items-center justify-center rounded hover:bg-(--color-bg-hover) disabled:opacity-50 disabled:pointer-events-none';
const CARD_ICON = 'h-3.5 w-3.5';
const QUIET_INK: React.CSSProperties = { color: 'var(--color-text-tertiary)' };
const KNOWN_ERROR_TYPES = new Set(['credit_stop', 'timeout', 'interrupted', 'error']);
const EMPTY_LIVE_STATE: FreshEyesLiveState = { replyText: '', processItems: [], sources: [] };

export interface FreshEyesCardProps {
  record: FreshEyesRecord;
  /** 1-based ordinal under this parent response (#1, #2, ...). */
  index: number;
  threadId: string;
  turnIndex: number;
  mainTurnLive?: boolean;
  readOnly?: boolean;
  onCompare?: (text: string) => void;
}

function pickLongerArray<T>(a: readonly T[] | undefined, b: readonly T[] | undefined): T[] {
  const first = a ?? [];
  const second = b ?? [];
  return first.length >= second.length ? [...first] : [...second];
}

function pickLongerText(a: string | undefined, b: string | undefined): string {
  const first = a ?? '';
  const second = b ?? '';
  return first.length >= second.length ? first : second;
}

/** Single rule for selecting card output across running, cancelled, and settled states. */
function resolveCardOutput(record: FreshEyesRecord, live: FreshEyesLiveState): FreshEyesLiveState {
  if (record.status === 'in_progress') {
    return {
      replyText: live.replyText || record.reply_text || '',
      processItems: live.processItems.length > 0 ? live.processItems : (record.process_items ?? []),
      sources: live.sources.length > 0 ? live.sources : (record.sources ?? []),
    };
  }
  if (record.status === 'cancelled') {
    return {
      replyText: pickLongerText(record.reply_text, live.replyText),
      processItems: pickLongerArray(record.process_items, live.processItems),
      sources: pickLongerArray(record.sources, live.sources),
    };
  }
  return {
    replyText: record.reply_text || live.replyText,
    processItems: record.process_items?.length ? record.process_items : live.processItems,
    sources: record.sources?.length ? record.sources : live.sources,
  };
}

/** The settled record to cache: the server's row, filled from the stream by the rule above. */
function settledRecord(record: FreshEyesRecord, live: FreshEyesLiveState): FreshEyesRecord {
  const output = resolveCardOutput(record, live);
  return {
    ...record,
    reply_text: output.replyText,
    process_items: output.processItems,
    sources: output.sources,
  };
}

function errorCopyKey(type: string | undefined): string {
  switch (type) {
    case 'credit_stop':
      return 'dalton:freshEyes.errors.credit_stop';
    case 'timeout':
      return 'dalton:freshEyes.errors.timeout';
    case 'interrupted':
      return 'dalton:freshEyes.errors.interrupted';
    default:
      return 'dalton:freshEyes.errors.error';
  }
}

function toProvenanceRecords(sources: readonly FreshEyesSource[]): Record<string, ProvenanceRecord> {
  const out: Record<string, ProvenanceRecord> = {};
  sources.forEach((src, idx) => {
    const hasSourceType = typeof src.source_type === 'string' && src.source_type.trim().length > 0;
    let rec: ProvenanceRecord;
    if (hasSourceType && typeof src.identifier === 'string') {
      rec = provenanceEventToRecord(src as unknown as ProvenanceEvent);
    } else {
      const url = typeof src.url === 'string' ? src.url.trim() : '';
      const title =
        (typeof src.title === 'string' && src.title.trim()) ||
        (typeof src.name === 'string' && src.name.trim()) ||
        (typeof src.source === 'string' && src.source.trim()) ||
        url ||
        undefined;
      const date = typeof src.date === 'string' && src.date.trim() ? src.date.trim() : undefined;
      rec = {
        record_id: `fe-src-${idx}`,
        source_type: url ? 'web_fetch' : 'mcp_tool',
        identifier: url || title || `source-${idx}`,
        title,
        detail: date,
        timestamp: date ?? '',
      } as ProvenanceRecord;
    }
    const key = provenanceRecordKey(rec) || `fe-src-${idx}`;
    out[key] = rec;
  });
  return out;
}

function attachmentIndexesOf(record: FreshEyesRecord): number[] {
  const out: number[] = [];
  for (const ref of record.attachment_refs ?? []) {
    if (typeof ref?.index === 'number' && Number.isInteger(ref.index) && ref.index >= 0) {
      out.push(ref.index);
    }
  }
  return out;
}

export function FreshEyesCard({
  record,
  index,
  threadId,
  turnIndex,
  mainTurnLive = false,
  readOnly = false,
  onCompare,
}: FreshEyesCardProps): React.ReactElement {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { isThreadActive, messages } = useFreshEyesThreadState();

  const [wasThreadActive, setWasThreadActive] = useState(isThreadActive);
  const [questionOpen, setQuestionOpen] = useState(false);
  const [processOpen, setProcessOpen] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
  const [streamDisconnected, setStreamDisconnected] = useState(false);
  if (wasThreadActive !== isThreadActive) {
    setWasThreadActive(isThreadActive);
    if (isThreadActive && streamDisconnected) {
      setStreamDisconnected(false);
    }
  }
  const [unavailable, setUnavailable] = useState(false);
  const [reconnectTick, setReconnectTick] = useState(0);
  const [stopping, setStopping] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [regenerating, setRegenerating] = useState(false);
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [initialAttempt] = useState(() => ({
    attemptId: record.current_attempt_id,
    startedAt: (() => {
      const parsed = Date.parse(record.created_at);
      return Number.isFinite(parsed) ? parsed : undefined;
    })(),
  }));

  const [liveState, setLiveState] = useState<{ attemptId: string; state: FreshEyesLiveState }>({
    attemptId: record.current_attempt_id,
    state: EMPTY_LIVE_STATE,
  });
  const live = liveState.attemptId === record.current_attempt_id
    ? liveState.state
    : EMPTY_LIVE_STATE;
  const liveRef = useRef<FreshEyesLiveState>({ replyText: '', processItems: [], sources: [] });
  const lastEventIdRef = useRef<{ attemptId: string; eventId: string | null }>({
    attemptId: record.current_attempt_id,
    eventId: null,
  });
  const rafRef = useRef<number | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const cancelScheduledFlush = useCallback(() => {
    if (rafRef.current !== null) {
      window.cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  useEffect(() => () => {
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    cancelScheduledFlush();
  }, [cancelScheduledFlush]);

  const isRunning = record.status === 'in_progress';

  const triggerReconnect = useCallback(() => {
    setStreamDisconnected(false);
    setReconnectTick((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!isRunning || !streamDisconnected || unavailable || !isThreadActive) return;
    const onVisibility = () => {
      if (document.visibilityState === 'visible') {
        triggerReconnect();
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, [isRunning, streamDisconnected, unavailable, isThreadActive, triggerReconnect]);

  useEffect(() => {
    if (!isRunning || !isThreadActive || unavailable) return;
    const controller = new AbortController();
    const attemptId = record.current_attempt_id;
    const resumingSameAttempt = lastEventIdRef.current.attemptId === attemptId && lastEventIdRef.current.eventId !== null;
    if (!resumingSameAttempt) {
      liveRef.current = { replyText: '', processItems: [], sources: [] };
      lastEventIdRef.current = { attemptId, eventId: null };
    }

    const flush = () => {
      cancelScheduledFlush();
      setLiveState({ attemptId, state: liveRef.current });
    };

    const scheduleFlush = () => {
      if (rafRef.current !== null || timerRef.current !== null) return;
      if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
        rafRef.current = window.requestAnimationFrame(() => {
          rafRef.current = null;
          setLiveState({ attemptId, state: liveRef.current });
        });
      } else {
        timerRef.current = setTimeout(() => {
          timerRef.current = null;
          setLiveState({ attemptId, state: liveRef.current });
        }, 0);
      }
    };

    const checkLatestStatus = async () => {
      if (controller.signal.aborted) return;
      try {
        const latest = await getFreshEyes(record.fresh_eyes_id);
        if (controller.signal.aborted) return;
        if (latest.status !== 'in_progress') {
          setReconnecting(false);
          setStreamDisconnected(false);
          await writeFreshEyesRecord(queryClient, latest);
          return;
        }
      } catch (err) {
        if (controller.signal.aborted) return;
        if (isForbiddenError(err) || isNotFoundError(err)) {
          setReconnecting(false);
          setStreamDisconnected(false);
          setUnavailable(true);
          return;
        }
      }
      if (!controller.signal.aborted) {
        setReconnecting(false);
        setStreamDisconnected(true);
      }
    };

    // The closing frame carries the text only; the row also has the process and the sources.
    const settleFromServer = async (payload: FreshEyesRunEndPayload) => {
      let ended: FreshEyesRecord = {
        ...record,
        current_attempt_id: payload.attempt_id || record.current_attempt_id,
        status: payload.status,
        reply_text: payload.reply_text || record.reply_text,
        error: payload.error ?? null,
        completed_at: new Date().toISOString(),
      };
      try {
        const latest = await getFreshEyes(record.fresh_eyes_id);
        if (latest.current_attempt_id !== ended.current_attempt_id) {
          // Retried meanwhile from another tab: this stream's text belongs to the older run.
          if (!controller.signal.aborted) await writeFreshEyesRecord(queryClient, latest);
          return;
        }
        if (latest.status !== 'in_progress') ended = latest;
      } catch {
        // The frame and what was streamed are enough to settle the card.
      }
      if (controller.signal.aborted) return;
      await writeFreshEyesRecord(queryClient, settledRecord(ended, liveRef.current));
    };

    void openFreshEyesStream(record.fresh_eyes_id, {
      lastEventId: lastEventIdRef.current.attemptId === attemptId ? lastEventIdRef.current.eventId : null,
      signal: controller.signal,
      onEventId: (eventId) => {
        if (controller.signal.aborted) return;
        lastEventIdRef.current = { attemptId, eventId };
      },
      onReconnecting: (value) => {
        if (controller.signal.aborted) return;
        setReconnecting(value);
        if (!value) setStreamDisconnected(false);
      },
      onFrame: (frame) => {
        if (controller.signal.aborted) return;
        setStreamDisconnected(false);
        liveRef.current = applyFreshEyesFrame(liveRef.current, frame);
        scheduleFlush();
      },
      onRunEnd: (payload) => {
        if (controller.signal.aborted) return;
        flush();
        setReconnecting(false);
        setStreamDisconnected(false);
        void settleFromServer(payload);
      },
    })
      .then((res) => {
        if (controller.signal.aborted) return;
        flush();
        if (res.forbiddenOrGone) {
          setReconnecting(false);
          setStreamDisconnected(false);
          setUnavailable(true);
          return;
        }
        if (!res.ended && !res.aborted) {
          void checkLatestStatus();
        }
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        flush();
        void checkLatestStatus();
      });

    return () => {
      cancelScheduledFlush();
      controller.abort();
    };
    // Reconnect when run status, attempt, thread activity, or manual retry changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [record.fresh_eyes_id, record.current_attempt_id, isRunning, isThreadActive, unavailable, reconnectTick, queryClient, cancelScheduledFlush]);

  const output = useMemo(() => resolveCardOutput(record, live), [record, live]);
  const displayText = output.replyText;
  const processItems = output.processItems;
  const sources = output.sources;
  const provenanceRecords = useMemo(() => toProvenanceRecords(sources), [sources]);
  const dedupedSourceCount = useMemo(
    () => countDedupedSources(provenanceRecords),
    [provenanceRecords],
  );

  const handleStop = async () => {
    if (stopping || !isRunning) return;
    setStopping(true);
    try {
      const updated = await stopFreshEyes(record.fresh_eyes_id);
      setStreamDisconnected(false);
      setReconnecting(false);
      await writeFreshEyesRecord(queryClient, settledRecord(updated, liveRef.current));
    } catch {
      toast({ variant: 'destructive', title: t('dalton:freshEyes.errors.stopFailed') });
    } finally {
      setStopping(false);
    }
  };

  const handleRetry = async () => {
    if (retrying || !canRetryFreshEyes(record.status)) return;
    setRetrying(true);
    try {
      const updated = await retryFreshEyes(record.fresh_eyes_id);
      setStreamDisconnected(false);
      setReconnecting(false);
      setUnavailable(false);
      lastEventIdRef.current = { attemptId: updated.current_attempt_id, eventId: null };
      await writeFreshEyesRecord(queryClient, updated);
    } catch {
      toast({ variant: 'destructive', title: t('dalton:freshEyes.errors.retryFailed') });
    } finally {
      setRetrying(false);
    }
  };

  const handleRegenerate = async () => {
    if (regenerating) return;
    setRegenerating(true);
    try {
      const created = await createFreshEyes({
        parent_thread_id: record.parent_thread_id,
        parent_response_id: record.parent_response_id,
        question: record.question,
        model_name: record.model_name,
        reasoning_effort: record.reasoning_effort,
        attachment_indexes: attachmentIndexesOf(record),
      });
      await writeFreshEyesRecord(queryClient, created);
    } catch {
      toast({ variant: 'destructive', title: t('dalton:freshEyes.dialog.submitError') });
    } finally {
      setRegenerating(false);
    }
  };

  const handleCopy = () => {
    copyText(displayText).then(() => {
      setCopied(true);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => setCopied(false), COPIED_MS);
    }).catch(() => {});
  };

  const handleCompare = () => {
    if (!onCompare || mainTurnLive || !messages) return;
    const wholeTurn = fullTurnReplyText(projectTurns(messages.get()), turnIndex);
    onCompare(
      buildFreshEyesCompareMessage({
        mainText: wholeTurn,
        independentText: displayText,
        t,
      }),
    );
  };

  const errorType = record.error?.type ?? record.status;
  const isKnownError = KNOWN_ERROR_TYPES.has(errorType);
  const errorText = isKnownError
    ? t(errorCopyKey(errorType))
    : (record.error?.message?.trim() || t(errorCopyKey(errorType)));

  const cardAttrs = { [FRESH_EYES_CONTAINER_ATTR]: record.fresh_eyes_id };

  if (unavailable) {
    return (
      <section
        {...cardAttrs}
        data-testid={`fresh-eyes-card-${record.fresh_eyes_id}`}
        className="rounded-xl border px-3.5 py-2.5 text-sm"
        style={{
          backgroundColor: 'var(--color-bg-subtle)',
          borderColor: 'var(--color-border-muted)',
        }}
      >
        <DaltonInlineNotice tone="warning" role="status">
          {t('dalton:freshEyes.errors.unavailableOrDeleted')}
        </DaltonInlineNotice>
      </section>
    );
  }

  return (
    <section
      {...cardAttrs}
      data-testid={`fresh-eyes-card-${record.fresh_eyes_id}`}
      className="flex flex-col gap-2.5 rounded-xl border px-3.5 py-3 text-sm"
      style={{
        backgroundColor: 'var(--color-bg-subtle)',
        borderColor: 'var(--color-border-muted)',
      }}
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="text-xs font-semibold text-(--color-text-primary)">
            {t('dalton:freshEyes.card.title', { index })}
          </span>
          <span className="text-xs text-(--color-text-tertiary)">
            {t('dalton:freshEyes.card.subtitle')}
          </span>
          <span className="inline-flex min-w-0 items-center text-xs text-(--color-text-secondary)">
            <RunModelLabel
              model={{ id: record.model_name, effort: record.reasoning_effort ?? undefined }}
              compact={false}
            />
          </span>
          {record.question_modified && (
            <TagBadge soft>
              {t('dalton:freshEyes.card.modified')}
            </TagBadge>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2">
          {isRunning && (
            <>
              <span aria-label={t('dalton:freshEyes.card.elapsedAria')}>
                <ElapsedClock
                  key={record.current_attempt_id}
                  startedAt={record.current_attempt_id === initialAttempt.attemptId ? initialAttempt.startedAt : undefined}
                />
              </span>
              {!readOnly && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="tap-target h-7 gap-1 px-2 text-xs max-md:h-9"
                  disabled={stopping}
                  aria-busy={stopping || undefined}
                  onClick={() => void handleStop()}
                >
                  <Square className="h-3 w-3" aria-hidden />
                  {stopping ? t('dalton:freshEyes.actions.stopping') : t('dalton:freshEyes.actions.stop')}
                </Button>
              )}
            </>
          )}
          <button
            type="button"
            aria-expanded={questionOpen}
            onClick={() => setQuestionOpen((open) => !open)}
            className="tap-target inline-flex items-center gap-1 rounded px-1.5 max-md:-ml-1.5 py-0.5 text-xs text-(--color-text-tertiary) transition-colors hover:bg-(--color-bg-hover) hover:text-(--color-text-secondary) max-md:min-h-8"
          >
            <span>
              {questionOpen
                ? t('dalton:freshEyes.card.questionHide')
                : t('dalton:freshEyes.card.questionShow')}
            </span>
            <ChevronDown
              className={cn('h-3 w-3 transition-transform', questionOpen && 'rotate-180')}
              aria-hidden
            />
          </button>
        </div>
      </div>

      <FoldPanel open={questionOpen}>
        <div
          className="rounded-lg border px-2.5 py-2 text-xs leading-relaxed whitespace-pre-wrap break-words text-(--color-text-secondary)"
          style={{
            borderColor: 'var(--color-border-muted)',
            backgroundColor: 'var(--color-bg-elevated)',
          }}
        >
          <span className="mr-1.5 font-medium text-(--color-text-tertiary)">
            {t('dalton:freshEyes.card.questionLabel')}:
          </span>
          {record.question}
        </div>
      </FoldPanel>

      {isRunning && streamDisconnected && (
        <DaltonInlineNotice
          tone="warning"
          role="status"
          className="items-center"
          action={
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="tap-target h-7 gap-1 px-2.5 text-xs max-md:h-9"
              onClick={triggerReconnect}
            >
              <RotateCcw className="h-3 w-3" aria-hidden />
              {t('dalton:freshEyes.actions.reconnect')}
            </Button>
          }
        >
          {t('dalton:freshEyes.errors.streamDisconnected')}
        </DaltonInlineNotice>
      )}

      {isRunning && !streamDisconnected && reconnecting && (
        <DaltonInlineNotice tone="warning" role="status">
          {t('dalton:freshEyes.errors.streamLost')}
        </DaltonInlineNotice>
      )}

      {/* Collapsed reasoning & tool steps */}
      {processItems.length > 0 && (
        <div className="flex flex-col gap-1">
          <button
            type="button"
            aria-expanded={processOpen}
            aria-label={t('dalton:freshEyes.card.processToggle', { count: processItems.length })}
            onClick={() => setProcessOpen((open) => !open)}
            className="tap-target -ml-1.5 inline-flex w-fit items-center gap-1.5 rounded px-1.5 py-0.5 text-xs text-(--color-text-tertiary) transition-colors hover:bg-(--color-bg-hover) hover:text-(--color-text-secondary) max-md:min-h-8"
          >
            <span>{t('dalton:freshEyes.card.processCount', { count: processItems.length })}</span>
            <ChevronDown
              className={cn('h-3 w-3 transition-transform', processOpen && 'rotate-180')}
              aria-hidden
            />
          </button>
          <FoldPanel open={processOpen}>
            <div className="flex flex-col gap-1 pl-1">
              {processItems.map((item, idx) => {
                if (item.type === 'reasoning') {
                  const reasoningItem: ReasoningActivityItem = {
                    id: `${record.fresh_eyes_id}-r-${idx}`,
                    type: 'reasoning',
                    content: item.content ?? '',
                    _liveState: isRunning && idx === processItems.length - 1 ? 'active' : 'completed',
                  };
                  return (
                    <ReasoningRow
                      key={reasoningItem.id}
                      item={reasoningItem}
                      defaultExpanded={false}
                      isStreaming={isRunning && idx === processItems.length - 1}
                    />
                  );
                }
                const toolItem: ToolActivityItem = {
                  id: `${record.fresh_eyes_id}-t-${item.id || idx}`,
                  type: 'tool_call',
                  toolCallId: item.id || `${record.fresh_eyes_id}-t-${idx}`,
                  toolName: item.name || 'tool',
                  toolCall: { args: item.args },
                  toolCallResult:
                    item.result_preview !== undefined ? { content: item.result_preview } : undefined,
                  isComplete: item.status !== 'running',
                  isFailed: item.status === 'error',
                  _liveState:
                    item.status === 'error'
                      ? 'failed'
                      : item.status === 'running'
                        ? 'active'
                        : 'completed',
                };
                return (
                  <ToolCallRow
                    key={toolItem.id}
                    item={toolItem}
                    running={isRunning && item.status === 'running'}
                  />
                );
              })}
            </div>
          </FoldPanel>
        </div>
      )}

      {/* Body */}
      {displayText ? (
        <div className={cn(!isRunning && 'message-quotable', 'min-w-0 text-(--color-text-primary)')}>
          <Markdown
            variant="chat"
            content={displayText}
            className="text-base"
            streaming={isRunning}
          />
        </div>
      ) : isRunning ? (
        <div className="text-xs text-(--color-text-tertiary)">
          {t('dalton:freshEyes.card.running')}
        </div>
      ) : null}

      {isRunning && !streamDisconnected && (
        <div className="flex items-center pt-1" aria-hidden>
          <BreathingDot className="ml-[2px]" />
        </div>
      )}

      {/* Stopped / Interrupted / Error states */}
      {record.status === 'cancelled' && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <StopChip stop />
          {!readOnly && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="tap-target h-7 gap-1 px-2.5 text-xs max-md:h-9"
              disabled={retrying}
              onClick={() => void handleRetry()}
            >
              <RotateCcw className="h-3 w-3" aria-hidden />
              {t('dalton:freshEyes.actions.retry')}
            </Button>
          )}
        </div>
      )}

      {(record.status === 'error' || record.status === 'interrupted') && (
        <DaltonInlineNotice
          tone={record.status === 'interrupted' ? 'warning' : 'error'}
          className="items-center"
          action={
            !readOnly ? (
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="tap-target h-7 gap-1 px-2.5 text-xs max-md:h-9"
                disabled={retrying}
                onClick={() => void handleRetry()}
              >
                <RotateCcw className="h-3 w-3" aria-hidden />
                {t('dalton:freshEyes.actions.retry')}
              </Button>
            ) : undefined
          }
        >
          {errorText}
        </DaltonInlineNotice>
      )}

      {/* Completed footer actions */}
      {record.status === 'completed' && (
        <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
          <div className="flex flex-wrap items-center gap-1">
            {dedupedSourceCount > 0 && (
              <Popover>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    className="tap-target press inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium max-md:min-h-8"
                    style={{
                      backgroundColor: 'var(--color-bg-elevated)',
                      color: 'var(--color-text-secondary)',
                    }}
                    title={t('dalton:freshEyes.card.sourcesTitle')}
                  >
                    <FileSearch className="h-3.5 w-3.5" aria-hidden />
                    {t('chatView:chat.sources.pill', { count: dedupedSourceCount })}
                  </button>
                </PopoverTrigger>
                <PopoverContent align="start" className="w-[22rem] max-w-[calc(100vw-2rem)] p-0 overflow-hidden">
                  <div className="max-h-80 overflow-y-auto">
                    <SourcesPanel provenanceRecords={provenanceRecords} />
                  </div>
                </PopoverContent>
              </Popover>
            )}

            <button
              type="button"
              className={CARD_ACTION_BUTTON}
              title={copied ? t('dalton:freshEyes.actions.copied') : t('dalton:freshEyes.actions.copy')}
              aria-label={copied ? t('dalton:freshEyes.actions.copied') : t('dalton:freshEyes.actions.copy')}
              onClick={handleCopy}
            >
              <InPlaceSwap
                swapped={copied}
                scale
                from={<Copy className={CARD_ICON} style={QUIET_INK} />}
                to={<Check className={CARD_ICON} style={{ color: 'var(--color-text-primary)' }} />}
              />
            </button>

            {!readOnly && displayText.trim().length > 0 && (
              <ForwardReplyAction
                threadId={threadId}
                freshEyesId={record.fresh_eyes_id}
                responseId={record.parent_response_id}
                buttonClassName={CARD_ACTION_BUTTON}
                iconClassName={CARD_ICON}
                iconStyle={QUIET_INK}
                doneIcon={<Check className={CARD_ICON} style={{ color: 'var(--color-text-primary)' }} />}
              />
            )}

            {!readOnly && (
              <button
                type="button"
                className={CARD_ACTION_BUTTON}
                title={t('dalton:freshEyes.actions.regenerate')}
                aria-label={t('dalton:freshEyes.actions.regenerate')}
                disabled={regenerating}
                aria-busy={regenerating || undefined}
                onClick={() => void handleRegenerate()}
              >
                <RefreshCw className={CARD_ICON} style={QUIET_INK} />
              </button>
            )}
          </div>

          {!readOnly && onCompare && (
            <Button
              type="button"
              size="sm"
              className="tap-target h-7 px-2.5 text-xs max-md:h-9"
              disabled={mainTurnLive}
              onClick={handleCompare}
            >
              {t('dalton:freshEyes.actions.compare')}
            </Button>
          )}
        </div>
      )}
    </section>
  );
}

export default FreshEyesCard;
