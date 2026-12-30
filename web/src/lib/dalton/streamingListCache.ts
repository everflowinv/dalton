import React from 'react';
import type { ChatMessage, WakeupArrival } from '@/types/chat';
import type { ForkDividerEvent } from '@/types/api';
import { useStableArray } from '@/hooks/useStableArray';
import { preapprovedCardOf, type ToolCallLike } from '@/pages/ChatAgent/utils/preapprovedCards';
import { planReportBlocks } from '@/pages/ChatAgent/components/messageList/blockKinds';
import {
  projectMessageContent, visibleProjection, type ProjectionScope,
} from '@/pages/ChatAgent/components/messageList/contentProjection';
import { isCallOut, type CallState } from '@/pages/ChatAgent/components/callState';
import { threadVoice } from '@/pages/ChatAgent/components/messageList/conversationMessage';
import {
  isSteeringContinuation, opensTurn,
} from '@/pages/ChatAgent/components/messageList/messagePredicates';
import type { ShownPlan } from '@/pages/ChatAgent/components/messageList/requestPlans';
import {
  projectTurns, type ProjectedMessage,
} from '@/pages/ChatAgent/components/messageList/turnProjection';
import type { MessageRecord } from '@/pages/ChatAgent/components/messageList/types';
import type { ProseTyping } from '@/pages/ChatAgent/components/messageList/proseTyping';
import {
  placeHandoffs, samePlaces, type HandoffPlace,
} from '@/pages/ChatAgent/components/analystHandoff/reportLinks';
import {
  bubbleSender, type BubbleSender, type SharedThreadView,
} from '@/pages/ChatAgent/session/sharedThread';
import {
  SessionLoadingContext,
  useSessionLoadingStore,
  type SessionLoadingStore,
} from './sessionLoadingStore';

export { SessionLoadingContext };

/** Constant props passed to settled chunks so `isLoading` and active-tail props never re-render settled history. */
export const PREFIX_STATIC_PROPS = {
  isLoading: false,
  holding: false,
  holdLine: undefined,
  emptyState: undefined,
  waitingOnReader: false,
  currentSteps: undefined,
  onCountedRows: undefined,
  openWork: null,
} as const;

const EMPTY_TURNS: ReadonlySet<number> = new Set();
const EMPTY_PLACES: ReadonlyMap<string, HandoffPlace> = new Map();
const EMPTY_PLANS: ReadonlyMap<string, ShownPlan> = new Map();
const EMPTY_CHUNKS: readonly CachedChunk[] = [];

function samePlansMap(a: ReadonlyMap<string, ShownPlan>, b: ReadonlyMap<string, ShownPlan>): boolean {
  if (a === b) return true;
  if (a.size !== b.size) return false;
  for (const [id, plan] of a) {
    const other = b.get(id);
    if (!other || other.state !== plan.state || other.steps !== plan.steps) return false;
  }
  return true;
}

function sameTurnSet(a: ReadonlySet<number>, b: ReadonlySet<number>): boolean {
  if (a === b) return true;
  if (a.size !== b.size) return false;
  for (const v of a) if (!b.has(v)) return false;
  return true;
}

function sameBubbleSender(a: BubbleSender | undefined, b: BubbleSender | undefined): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.userId === b.userId && a.mine === b.mine && a.name === b.name && a.avatarUrl === b.avatarUrl;
}

function sameMessageRefsAt(chunk: readonly MessageRecord[], messages: readonly MessageRecord[], start: number, len: number): boolean {
  if (chunk.length !== len || start + len > messages.length) return false;
  for (let i = 0; i < len; i++) {
    if (chunk[i] !== messages[start + i]) return false;
  }
  return true;
}

/** Filters a turn Set to turns in `[minTurn, maxTurn]`. */
export function restrictTurnSet(set: ReadonlySet<number>, maxTurn: number, minTurn = 0): ReadonlySet<number> {
  if (set.size === 0 || maxTurn < minTurn) return EMPTY_TURNS;
  let restricted: Set<number> | null = null;
  for (const turn of set) {
    if (turn >= minTurn && turn <= maxTurn) (restricted ??= new Set()).add(turn);
  }
  return restricted ?? EMPTY_TURNS;
}

function filterPlansForIds(
  plans: ReadonlyMap<string, ShownPlan> | undefined,
  ids: ReadonlySet<string>,
): ReadonlyMap<string, ShownPlan> {
  if (!plans || plans.size === 0 || ids.size === 0) return EMPTY_PLANS;
  let filtered: Map<string, ShownPlan> | null = null;
  for (const [id, plan] of plans) {
    if (ids.has(id)) (filtered ??= new Map()).set(id, plan);
  }
  return filtered ?? EMPTY_PLANS;
}

/**
 * Finds the start index of the newest turn so all strictly earlier settled
 * turns can live in memoized chunks while the newest turn streams.
 * Returns 0 when the transcript has fewer than two turns.
 */
export function findSettledPrefixEnd(messages: readonly MessageRecord[]): number {
  if (messages.length < 2) return 0;
  let tailTurn: number | null = null;
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.unadmitted === true) continue;
    if (typeof m.turnIndex === 'number') {
      tailTurn = m.turnIndex;
      break;
    }
    if (m.role === 'user' || m.role === 'assistant') break;
  }

  let splitAt = 0;
  let seenTurnMessage = false;
  for (let i = messages.length - 1; i > 0; i--) {
    const m = messages[i];
    if (m.unadmitted === true) continue;
    if (m.isStreaming === true) {
      seenTurnMessage = true;
      continue;
    }
    const stamp = typeof m.turnIndex === 'number' ? m.turnIndex : null;
    if (tailTurn !== null && stamp !== null) {
      if (stamp > tailTurn) {
        seenTurnMessage = true;
        continue;
      }
      if (stamp === tailTurn) {
        seenTurnMessage = true;
        if (m.role === 'user' && opensTurn(m)) {
          splitAt = i;
          break;
        }
        continue;
      }
      splitAt = seenTurnMessage ? i + 1 : 0;
      break;
    }
    if (m.role === 'user' && opensTurn(m)) {
      splitAt = i;
      break;
    }
    if (m.role === 'assistant') {
      if (seenTurnMessage && !isSteeringContinuation(m)) {
        splitAt = i + 1;
        break;
      }
      seenTurnMessage = true;
    }
  }

  // Notifications immediately preceding a turn ride that turn's counter in
  // `projectTurns`, so keep them with the tail to guarantee strictly disjoint turns.
  while (splitAt > 0 && messages[splitAt - 1].role === 'notification') {
    splitAt--;
  }
  return splitAt;
}

function isWakeNotification(message: MessageRecord | undefined): boolean {
  if (!message || (message.role as string) !== 'notification') return false;
  return (message.wakeup as WakeupArrival | undefined)?.source === 'wake';
}

/** True if any visible entry in `entries` can add or match a hand-off / analyst report. */
export function sliceTouchesHandoffs(entries: readonly ProjectedMessage[]): boolean {
  for (const { message } of entries) {
    if (message.role === 'user') {
      const prov = message.provenance as { kind?: unknown; threadId?: unknown } | undefined;
      if (prov?.kind === 'analyst_report' && prov.threadId) return true;
    } else if (message.role === 'assistant') {
      const segs = message.contentSegments as readonly { type?: string; proposalId?: string; toolCallId?: string }[] | undefined;
      const procs = message.toolCallProcesses as Record<string, ToolCallLike> | undefined;
      if (segs) {
        for (const seg of segs) {
          if (seg.type === 'delegate_to_analyst' && seg.proposalId) return true;
          if (seg.type === 'tool_call' && seg.toolCallId
            && preapprovedCardOf(procs?.[seg.toolCallId])?.type === 'delegate_to_analyst') {
            return true;
          }
        }
      }
    }
  }
  return false;
}

/** Per-slice overrides consumed by `MessageListCore` when rendering a chunk. */
export interface MessageListSliceConfig {
  projected: ProjectedMessage[];
  expandedTurns: ReadonlySet<number>;
  toggleTurn: (turnIndex: number) => void;
  typing: ProseTyping;
  /** True on a settled chunk whose last visible reply errored once a later chunk has a visible non-notification message. */
  hasTailNonNotification?: boolean;
  /** True on a settled wake-ending chunk once a later chunk has an assistant turn. */
  tailHasAssistant?: boolean;
  /** True when forkDivider already landed inside an earlier chunk (prevents drawing a second ForkDivider). */
  dividerInPrefix?: boolean;
  /** True on a non-final chunk when forkDivider is active (keeps trailing fallback divider on the last chunk only). */
  omitTrailingDivider?: boolean;
  /** Shared-thread sender immediately above chunk index 0. */
  initialAbove?: BubbleSender;
  /** Last visible message of the nearest preceding non-empty chunk, for ReportRow `together` at index 0. */
  prevVisibleMessage?: MessageRecord;
}

interface ChunkMeta {
  projected: ProjectedMessage[];
  visible: ProjectedMessage[];
  messageIds: ReadonlySet<string>;
  nextCounter: number;
  minTurn: number | null;
  maxTurn: number;
  hasOpenWork: boolean;
  places: [string, HandoffPlace][];
  touchesHandoffs: boolean;
  lastVisible: MessageRecord | undefined;
  lastVisibleHasError: boolean;
  hasNonNotification: boolean;
  hasAssistant: boolean;
  endsWithWake: boolean;
  startsWithWake: boolean;
}

function computeChunkMeta(
  chunkMessages: MessageRecord[],
  startRawIndex: number,
  startCounter: number,
  rootDir: string | null | undefined,
): ChunkMeta {
  const counterOut = { next: startCounter };
  const projected = chunkMessages.length === 0
    ? []
    : projectTurns(chunkMessages, startRawIndex, startCounter, counterOut);
  const reportBlocks = planReportBlocks(projected);
  const voice = threadVoice(projected);
  const workOf = (m: MessageRecord) => voice.workProse.has(m);
  const scope: ProjectionScope = { subagent: false, root: rootDir, conversation: false };
  const visible = visibleProjection(
    projected,
    scope,
    (m) => reportBlocks.leftByMessage.get(m),
    workOf,
  );
  const messageIds = new Set<string>();
  let minTurn: number | null = null;
  let maxTurn = -1;
  let hasOpenWork = false;
  let hasAssistant = false;
  for (const { message, turnIndex } of projected) {
    if (typeof message.id === 'string') messageIds.add(message.id);
    if (turnIndex !== null) {
      if (minTurn === null || turnIndex < minTurn) minTurn = turnIndex;
      if (turnIndex > maxTurn) maxTurn = turnIndex;
    }
    if ((message.role as string) === 'assistant') {
      if (turnIndex !== null) hasAssistant = true;
      if (
        !hasOpenWork
        && (
          message.isStreaming
          || Object.values(message.toolCallProcesses ?? {}).some((call) => isCallOut(call as CallState))
        )
      ) {
        hasOpenWork = true;
      }
    }
  }
  const touchesHandoffs = sliceTouchesHandoffs(visible);
  const places = touchesHandoffs ? placeHandoffs(visible) : [];
  const lastVisible = visible.at(-1)?.message;
  const lastVisibleHasError = !!(lastVisible?.role === 'assistant' && (lastVisible.error || lastVisible.stopped === 'not_sent'));
  const hasNonNotification = visible.some(({ message }) => message.role !== 'notification');
  const startsWithWake = chunkMessages.length > 0 && isWakeNotification(chunkMessages[0]);
  let endsWithWake = false;
  for (let i = projected.length - 1; i >= 0; i--) {
    if (projected[i].turnIndex !== maxTurn) break;
    if (isWakeNotification(projected[i].message)) {
      endsWithWake = true;
      break;
    }
  }
  return {
    projected,
    visible,
    messageIds,
    nextCounter: counterOut.next,
    minTurn,
    maxTurn,
    hasOpenWork,
    places,
    touchesHandoffs,
    lastVisible,
    lastVisibleHasError,
    hasNonNotification,
    hasAssistant,
    endsWithWake,
    startsWithWake,
  };
}

interface CachedChunk {
  start: number;
  messages: MessageRecord[];
  rootDir: string | null | undefined;
  startCounter: number;
  settled: boolean;
  meta: ChunkMeta;
  plans: ReadonlyMap<string, ShownPlan>;
  expandedTurns: ReadonlySet<number>;
  slice: MessageListSliceConfig;
}

export interface MessageListChunk {
  start: number;
  messages: MessageRecord[];
  settled: boolean;
  plans: ReadonlyMap<string, ShownPlan>;
  slice: MessageListSliceConfig;
}

export interface MessageListChunksResult {
  chunks: readonly MessageListChunk[];
  loadingStore: SessionLoadingStore;
  places: ReadonlyMap<string, HandoffPlace>;
}

function sameSliceConfig(a: MessageListSliceConfig, b: MessageListSliceConfig): boolean {
  return (
    a.projected === b.projected
    && a.expandedTurns === b.expandedTurns
    && a.toggleTurn === b.toggleTurn
    && a.typing === b.typing
    && a.hasTailNonNotification === b.hasTailNonNotification
    && a.tailHasAssistant === b.tailHasAssistant
    && a.dividerInPrefix === b.dividerInPrefix
    && a.omitTrailingDivider === b.omitTrailingDivider
    && sameBubbleSender(a.initialAbove, b.initialAbove)
    && a.prevVisibleMessage === b.prevVisibleMessage
  );
}

function sameChunkList(a: readonly CachedChunk[], b: readonly CachedChunk[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

/**
 * Splits an ordinary transcript into append-only chunks keyed by each chunk's
 * first message `id` (with `start` serving as the derivation offset).
 *
 * - Settled chunks are frozen in place and never reorganized or remounted when
 *   later turns are appended, so manual fold state and local bubble state
 *   (reasoning, subagents, table horizontal scroll, overflow toggles) survive
 *   across single-turn -> multi-turn transitions and consecutive sends.
 * - The newest turn streams in the final chunk while earlier settled chunks
 *   keep identical `messages`, `plans`, and `slice` references (O(1) bailout).
 * - `isLoading` is published through `SessionLoadingStore` so settled chunks
 *   never re-render on Send click or Turn End.
 */
export function useMessageListChunks({
  messages,
  enabled,
  isLoading,
  rootDir,
  forkDivider,
  sharedView,
  plans,
  typing,
  openWork = null,
}: {
  messages: MessageRecord[];
  enabled: boolean;
  isLoading: boolean;
  rootDir?: string | null;
  forkDivider: ForkDividerEvent | null;
  sharedView: SharedThreadView | null;
  plans?: ReadonlyMap<string, ShownPlan>;
  typing: ProseTyping;
  openWork?: { turn: number } | null;
}): MessageListChunksResult {
  const [expandedTurns, setExpandedTurns] = React.useState<Set<number>>(() => new Set());
  const [openedWork, setOpenedWork] = React.useState(openWork);
  if (openWork !== openedWork) {
    setOpenedWork(openWork);
    if (openWork) setExpandedTurns((prev) => new Set(prev).add(openWork.turn));
  }
  const toggleTurn = React.useCallback((turnIndex: number) => {
    setExpandedTurns((prev) => {
      const next = new Set(prev);
      if (next.has(turnIndex)) next.delete(turnIndex);
      else next.add(turnIndex);
      return next;
    });
  }, []);
  const loadingStore = useSessionLoadingStore(isLoading);
  const [prevChunks, setPrevChunks] = React.useState<readonly CachedChunk[]>(EMPTY_CHUNKS);

  // Build append-only chunk boundaries for enabled ordinary threads.
  let built: readonly CachedChunk[] = EMPTY_CHUNKS;
  if (enabled && (messages.length > 0 || forkDivider !== null)) {
    if (messages.length === 0) {
      // Fork with no own messages yet: one empty tail chunk draws the divider.
      const prev = prevChunks.length === 1 && prevChunks[0].start === 0 && prevChunks[0].messages.length === 0
        ? prevChunks[0]
        : null;
      const chunkMessages = prev ? prev.messages : [];
      const meta = prev && prev.rootDir === rootDir ? prev.meta : computeChunkMeta(chunkMessages, 0, 0, rootDir);
      const nextSlice: MessageListSliceConfig = {
        projected: meta.projected,
        expandedTurns,
        toggleTurn,
        typing,
      };
      const slice = prev && sameSliceConfig(prev.slice, nextSlice) ? prev.slice : nextSlice;
      const chunk: CachedChunk = prev && prev.settled === false && prev.slice === slice && prev.plans === EMPTY_PLANS
        ? prev
        : {
          start: 0,
          messages: chunkMessages,
          rootDir,
          startCounter: 0,
          settled: false,
          meta,
          plans: EMPTY_PLANS,
          expandedTurns,
          slice,
        };
      built = prevChunks.length === 1 && prevChunks[0] === chunk ? prevChunks : [chunk];
    } else {
      const newestTurnStart = findSettledPrefixEnd(messages);
      const lastStreaming = messages[messages.length - 1].isStreaming === true;

      // 1. Locate where the first previous chunk now begins in `messages` (prepending
      //    an older page shifts existing chunks forward by `baseOffset > 0`), then keep
      //    every contiguous chunk whose message references still match verbatim.
      const baseOffset = prevChunks.length > 0 && prevChunks[0].messages.length > 0
        ? messages.indexOf(prevChunks[0].messages[0])
        : -1;
      const keptStarts: number[] = [];
      const keptPrevByStart = new Map<number, CachedChunk>();
      let covered = baseOffset >= 0 ? baseOffset : 0;
      if (baseOffset >= 0) {
        for (let i = 0; i < prevChunks.length; i++) {
          const c = prevChunks[i];
          if (c.start + baseOffset !== covered) break;
          const len = c.messages.length;
          if (len === 0) break;
          if (!sameMessageRefsAt(c.messages, messages, covered, len)) break;
          keptStarts.push(covered);
          keptPrevByStart.set(covered, c);
          covered += len;
        }
      }

      // 2. Decide boundary starts:
      //    - If all messages are covered by valid existing chunks, keep their starts
      //      (prepending `0` when an older page shifted existing chunks forward).
      //    - If new messages were appended past `covered`:
      //      - When the newest turn starts at or after `covered`, append a new chunk
      //        at `covered` (leaving all earlier chunks frozen in place at their keys).
      //      - Otherwise the new messages continue the last kept chunk's turn, so
      //        extend that last kept chunk in place (same start key).
      //    - On initial load (`keptStarts.length === 0`):
      //      - If already live/streaming with >= 2 turns (`newestTurnStart > 0`), start
      //        with `[0, newestTurnStart]` so the live turn is immediately isolated.
      //      - Otherwise start with `[0]` (one settled chunk when idle, or one live chunk).
      let starts: number[];
      if (keptStarts.length === 0) {
        starts = (isLoading || lastStreaming) && newestTurnStart > 0 ? [0, newestTurnStart] : [0];
      } else {
        const leadingStarts = baseOffset > 0 ? [0, ...keptStarts] : keptStarts;
        if (covered === messages.length) {
          starts = leadingStarts;
        } else if (newestTurnStart >= covered) {
          starts = [...leadingStarts, covered];
        } else {
          starts = leadingStarts;
        }
      }

      // 3. Build per-chunk raw data + meta, reusing cached `messages` and `meta`
      //    whenever `(start, length, rootDir, startCounter)` are unchanged.
      interface RawChunk {
        start: number;
        messages: MessageRecord[];
        startCounter: number;
        meta: ChunkMeta;
        prev: CachedChunk | null;
      }
      const raw: RawChunk[] = [];
      let counter = 0;
      for (let i = 0; i < starts.length; i++) {
        const start = starts[i];
        const end = i + 1 < starts.length ? starts[i + 1] : messages.length;
        const len = end - start;
        const prev = keptPrevByStart.get(start) ?? (prevChunks[i]?.start === start ? prevChunks[i] : null);
        const sameSlice = prev !== null && sameMessageRefsAt(prev.messages, messages, start, len);
        const chunkMessages = sameSlice ? prev.messages : messages.slice(start, end);
        const reuseMeta = sameSlice && prev.start === start && prev.rootDir === rootDir && prev.startCounter === counter;
        const meta = reuseMeta ? prev.meta : computeChunkMeta(chunkMessages, start, counter, rootDir);
        raw.push({ start, messages: chunkMessages, startCounter: counter, meta, prev: sameSlice ? prev : null });
        counter = meta.nextCounter;
      }

      // 4. Validate cross-chunk invariants; collapse any boundary where an earlier
      //    chunk still has a streaming bubble or a call still out, shares a wake run, or
      //    does not strictly precede the next chunk's turn index.
      let merged = true;
      while (merged && raw.length > 1) {
        merged = false;
        for (let i = 0; i < raw.length - 1; i++) {
          const a = raw[i];
          const b = raw[i + 1];
          const invalid = (
            a.meta.hasOpenWork
            || (a.meta.endsWithWake && b.meta.startsWithWake)
            || (a.meta.maxTurn >= 0 && b.meta.minTurn !== null && a.meta.maxTurn >= b.meta.minTurn)
          );
          if (invalid) {
            const combinedMessages = messages.slice(a.start, b.start + b.messages.length);
            const combinedMeta = computeChunkMeta(combinedMessages, a.start, a.startCounter, rootDir);
            raw.splice(i, 2, {
              start: a.start,
              messages: combinedMessages,
              startCounter: a.startCounter,
              meta: combinedMeta,
              prev: null,
            });
            // Recompute startCounter for any subsequent chunks after a merge.
            let nextC = combinedMeta.nextCounter;
            for (let j = i + 1; j < raw.length; j++) {
              if (raw[j].startCounter !== nextC) {
                raw[j].startCounter = nextC;
                raw[j].meta = computeChunkMeta(raw[j].messages, raw[j].start, nextC, rootDir);
                raw[j].prev = null;
              }
              nextC = raw[j].meta.nextCounter;
            }
            merged = true;
            break;
          }
        }
      }

      // 5. Compute cross-chunk suffixes & prefixes in O(chunks.length).
      const m = raw.length;
      const laterHasNonNotification = new Array<boolean>(m).fill(false);
      const laterHasAssistant = new Array<boolean>(m).fill(false);
      for (let i = m - 2; i >= 0; i--) {
        laterHasNonNotification[i] = laterHasNonNotification[i + 1] || raw[i + 1].meta.hasNonNotification;
        laterHasAssistant[i] = laterHasAssistant[i + 1] || raw[i + 1].meta.hasAssistant;
      }

      const nextChunks: CachedChunk[] = new Array<CachedChunk>(m);
      let dividerSeen = false;
      let prevLastVisible: MessageRecord | undefined;
      let prevEndsWithWake = false;
      let prevPlans: ReadonlyMap<string, ShownPlan> = EMPTY_PLANS;

      for (let i = 0; i < m; i++) {
        const entry = raw[i];
        const isLast = i === m - 1;
        // Every non-final chunk is strictly settled. The final chunk is also
        // settled when the whole transcript is idle, so the next Send appends a
        // new chunk without flipping the loaded history's `settled` flag or props.
        const settled = !isLast || (!isLoading && !lastStreaming && !entry.meta.hasOpenWork);

        const rawChunkPlans = settled
          ? filterPlansForIds(plans, entry.meta.messageIds)
          : (plans ?? EMPTY_PLANS);
        const chunkPlans = entry.prev && samePlansMap(entry.prev.plans, rawChunkPlans)
          ? entry.prev.plans
          : rawChunkPlans;

        const rawExpanded = settled
          ? restrictTurnSet(expandedTurns, entry.meta.maxTurn, entry.meta.minTurn ?? 0)
          : expandedTurns;
        const chunkExpanded = entry.prev && sameTurnSet(entry.prev.expandedTurns, rawExpanded)
          ? entry.prev.expandedTurns
          : rawExpanded;

        let initialAbove: BubbleSender | undefined;
        if (i > 0 && sharedView && prevLastVisible) {
          if (
            (prevLastVisible.role as string) !== 'notification'
            && !prevEndsWithWake
            && !prevPlans.has(prevLastVisible.id as string)
          ) {
            initialAbove = bubbleSender(sharedView, prevLastVisible as ChatMessage);
          }
        }
        if (entry.prev && sameBubbleSender(entry.prev.slice.initialAbove, initialAbove)) {
          initialAbove = entry.prev.slice.initialAbove;
        }

        const nextSlice: MessageListSliceConfig = {
          projected: entry.meta.projected,
          expandedTurns: chunkExpanded,
          toggleTurn,
          typing,
          hasTailNonNotification: entry.meta.lastVisibleHasError && laterHasNonNotification[i],
          tailHasAssistant: entry.meta.endsWithWake && laterHasAssistant[i],
          dividerInPrefix: dividerSeen,
          omitTrailingDivider: !isLast && forkDivider !== null,
          initialAbove,
          prevVisibleMessage: prevLastVisible,
        };
        const slice = entry.prev && sameSliceConfig(entry.prev.slice, nextSlice)
          ? entry.prev.slice
          : nextSlice;

        const canReuseChunk = (
          entry.prev !== null
          && entry.prev.start === entry.start
          && entry.prev.settled === settled
          && entry.prev.messages === entry.messages
          && entry.prev.meta === entry.meta
          && entry.prev.plans === chunkPlans
          && entry.prev.expandedTurns === chunkExpanded
          && entry.prev.slice === slice
        );
        nextChunks[i] = canReuseChunk
          ? entry.prev!
          : {
            start: entry.start,
            messages: entry.messages,
            rootDir,
            startCounter: entry.startCounter,
            settled,
            meta: entry.meta,
            plans: chunkPlans,
            expandedTurns: chunkExpanded,
            slice,
          };

        if (!dividerSeen && forkDivider) {
          dividerSeen = entry.meta.visible.some(
            ({ turnIndex }) => turnIndex !== null && turnIndex >= forkDivider.turn_base,
          );
        }
        if (entry.meta.lastVisible) {
          prevLastVisible = entry.meta.lastVisible;
          prevEndsWithWake = entry.meta.endsWithWake;
          prevPlans = chunkPlans;
        }
      }

      built = sameChunkList(prevChunks, nextChunks) ? prevChunks : nextChunks;
    }
  }

  if (built !== prevChunks) {
    setPrevChunks(built);
  }

  // Handoff places: O(1) when only chunk 0 has handoffs; full pass across chunks only when a later chunk touches handoffs.
  const rawPlaceEntries = React.useMemo(() => {
    if (built.length === 0) return [];
    let anyLaterTouches = false;
    for (let i = 1; i < built.length; i++) {
      if (built[i].meta.touchesHandoffs) {
        anyLaterTouches = true;
        break;
      }
    }
    if (!anyLaterTouches) return built[0].meta.places;
    const allVisible: ProjectedMessage[] = [];
    for (const chunk of built) allVisible.push(...chunk.meta.visible);
    return placeHandoffs(allVisible);
  }, [built]);
  const stablePlaceEntries = useStableArray(rawPlaceEntries, samePlaces);
  const places = React.useMemo(
    () => (built.length > 0 ? new Map(stablePlaceEntries) : EMPTY_PLACES),
    [built.length, stablePlaceEntries],
  );

  return { chunks: built, loadingStore, places };
}
