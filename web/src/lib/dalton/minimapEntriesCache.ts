import { useEffect, useMemo, useRef, useState } from 'react';
import { useStableArray } from '@/hooks/useStableArray';
import type { ChatMessage } from '@/types/chat';
import type { LiveMessages } from '@/pages/ChatAgent/session/stream/liveMessages';
import { buildEntries, entriesEqual, failedSend, type TurnEntry } from '@/pages/ChatAgent/components/minimapEntries';
import { conversationVoice } from '@/pages/ChatAgent/components/messageList/conversationMessage';
import { isReportRow } from '@/pages/ChatAgent/components/messageList/messagePredicates';
import { projectTurns } from '@/pages/ChatAgent/components/messageList/turnProjection';
import type { MessageRecord } from '@/pages/ChatAgent/components/messageList/types';

const EMPTY_MESSAGES: readonly MessageRecord[] = [];
const EMPTY_ENTRIES: TurnEntry[] = [];

/**
 * True when `prev` and `next` have the same minimap turn structure (message
 * count, roles, ids, report/failed status, and user message references).
 * Assistant text chunks during streaming only replace an assistant record with
 * the same id/role, so the minimap ticks and ids cannot change.
 */
export function sameMinimapStructure(
  prev: readonly MessageRecord[],
  next: readonly MessageRecord[],
): boolean {
  if (prev === next) return true;
  if (prev.length !== next.length) return false;
  for (let i = 0; i < prev.length; i++) {
    const a = prev[i];
    const b = next[i];
    if (a === b) continue;
    if (a.role !== 'assistant' || b.role !== 'assistant' || a.id !== b.id || isReportRow(a) !== isReportRow(b)) {
      return false;
    }
  }
  return true;
}

/**
 * Finds the start index of the last user-initiated turn batch so settled
 * preceding turns can be cached independently of the active streaming tail.
 */
export function findMinimapSplitIndex(messages: readonly MessageRecord[]): number {
  let lastUser = -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (isReportRow(m)) continue;
    if (m.role === 'user' && !failedSend(m)) {
      lastUser = i;
      break;
    }
  }
  if (lastUser <= 0) return 0;
  let splitAt = lastUser;
  for (let i = lastUser - 1; i >= 0; i--) {
    const m = messages[i];
    if (isReportRow(m)) continue;
    if (m.role === 'assistant') break;
    if (m.role === 'user' && !failedSend(m)) {
      splitAt = i;
    }
  }
  return splitAt;
}

export interface MinimapPrefixCache {
  prefix: readonly MessageRecord[];
  entries: TurnEntry[];
}

export const EMPTY_MINIMAP_CACHE: MinimapPrefixCache = {
  prefix: EMPTY_MESSAGES,
  entries: EMPTY_ENTRIES,
};

function samePrefixRefs(prefix: readonly MessageRecord[], messages: readonly MessageRecord[], len: number): boolean {
  if (prefix.length !== len) return false;
  for (let i = 0; i < len; i++) {
    if (prefix[i] !== messages[i]) return false;
  }
  return true;
}

/**
 * Computes minimap entries while reusing the cached settled-prefix entries
 * whenever prefix message references are unchanged. Only the active tail turn
 * is passed to `buildEntries`.
 */
export function buildEntriesIncremental(
  messages: readonly MessageRecord[],
  turnInFlight: boolean,
  conversation: boolean,
  prev: MinimapPrefixCache,
): { entries: TurnEntry[]; cache: MinimapPrefixCache } {
  if (messages.length === 0) {
    return { entries: EMPTY_ENTRIES, cache: EMPTY_MINIMAP_CACHE };
  }
  if (conversation) {
    const all = messages as MessageRecord[];
    return {
      entries: buildEntries(all, turnInFlight, conversationVoice(projectTurns(all)).said),
      cache: EMPTY_MINIMAP_CACHE,
    };
  }
  const splitAt = findMinimapSplitIndex(messages);
  if (splitAt === 0) {
    return {
      entries: buildEntries(messages as MessageRecord[], turnInFlight),
      cache: EMPTY_MINIMAP_CACHE,
    };
  }
  let cache = prev;
  if (!samePrefixRefs(prev.prefix, messages, splitAt)) {
    const prefix = messages.slice(0, splitAt);
    cache = { prefix, entries: buildEntries(prefix, false) };
  }
  const tailEntries = buildEntries(messages.slice(splitAt), turnInFlight);
  return {
    entries: cache.entries.length > 0 ? [...cache.entries, ...tailEntries] : tailEntries,
    cache,
  };
}

/**
 * Subscribes `ChatMinimap` to the live transcript store without rebuilding all
 * entries on every streamed text chunk:
 * - While no preview card is open (`!cardOpen`), assistant text-only updates
 *   with unchanged turn structure are ignored (0 renders, 0 `buildEntries`).
 * - When the preview card opens or turn structure / `turnInFlight` changes,
 *   settled prefix entries are reused via `buildEntriesIncremental`.
 */
export function useMinimapEntries(
  store: LiveMessages<ChatMessage[]>,
  turnInFlight: boolean,
  conversation: boolean,
  cardOpen: boolean,
): TurnEntry[] {
  const [messages, setMessages] = useState<MessageRecord[]>(() => (store.get() ?? []) as MessageRecord[]);
  const lastSeenRef = useRef<MessageRecord[]>(messages);
  const cardOpenRef = useRef(cardOpen);
  const wasInFlightRef = useRef(turnInFlight);

  useEffect(() => {
    const justSettled = wasInFlightRef.current && !turnInFlight;
    wasInFlightRef.current = turnInFlight;
    cardOpenRef.current = cardOpen;
    const sync = (force: boolean) => {
      const next = (store.get() ?? []) as MessageRecord[];
      if (next === lastSeenRef.current) return;
      if (!force && !cardOpenRef.current && sameMinimapStructure(lastSeenRef.current, next)) {
        return;
      }
      lastSeenRef.current = next;
      setMessages(next);
    };
    sync(justSettled);
    return store.subscribe(() => sync(false));
  }, [store, cardOpen, turnInFlight, conversation]);

  const [prefixCache, setPrefixCache] = useState<MinimapPrefixCache>(EMPTY_MINIMAP_CACHE);
  const computed = useMemo(
    () => buildEntriesIncremental(messages, turnInFlight, conversation, prefixCache),
    [messages, turnInFlight, conversation, prefixCache],
  );
  if (computed.cache !== prefixCache) {
    setPrefixCache(computed.cache);
  }

  return useStableArray(computed.entries, entriesEqual);
}
