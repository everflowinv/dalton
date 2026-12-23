import React, { createContext, useCallback, useContext, useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { queryOptions, replaceEqualDeep, useQuery, type QueryClient } from '@tanstack/react-query';
import { isForbiddenError, isNotFoundError } from '@/api/errors';
import type { ChatMessage } from '@/types/chat';
import { listFreshEyes, type FreshEyesRecord } from './freshEyesListApi';

export const freshEyesQueryKey = (threadId: string) =>
  ['dalton', 'fresh-eyes', threadId] as const;

const STALE_MS = 30_000;
const EMPTY_RECORDS: FreshEyesRecord[] = [];

const freshEyesListQuery = (threadId: string) =>
  queryOptions({
    queryKey: freshEyesQueryKey(threadId),
    queryFn: () => listFreshEyes(threadId),
    staleTime: STALE_MS,
    retry: false,
  });

function groupByResponse(items: readonly FreshEyesRecord[] | undefined): Map<string, FreshEyesRecord[]> {
  const map = new Map<string, FreshEyesRecord[]>();
  if (!items || items.length === 0) return map;
  for (const item of items) {
    const existing = map.get(item.parent_response_id);
    if (existing) existing.push(item);
    else map.set(item.parent_response_id, [item]);
  }
  return map;
}

/**
 * Defer the initial fresh-eyes list fetch until after the first screen paints,
 * so threads without independent answers never contend with history load.
 */
function useAfterFirstPaint(enabled: boolean): boolean {
  const [ready, setReady] = useState(false);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    const mark = () => {
      if (!cancelled) setReady(true);
    };
    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      let cleanupTimer = () => {};
      const raf = window.requestAnimationFrame(() => {
        const timer = setTimeout(mark, 0);
        cleanupTimer = () => clearTimeout(timer);
      });
      return () => {
        cancelled = true;
        window.cancelAnimationFrame(raf);
        cleanupTimer();
      };
    }
    const timer = setTimeout(mark, 0);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [enabled]);
  return enabled && ready;
}

interface FreshEyesStore {
  subscribe: (responseId: string, listener: () => void) => () => void;
  getForResponse: (responseId: string | null) => FreshEyesRecord[];
  publish: (items: readonly FreshEyesRecord[] | undefined) => void;
}

function createFreshEyesStore(): FreshEyesStore {
  let slices = new Map<string, FreshEyesRecord[]>();
  const listenersByResponse = new Map<string, Set<() => void>>();

  return {
    subscribe(responseId, listener) {
      let set = listenersByResponse.get(responseId);
      if (!set) {
        set = new Set();
        listenersByResponse.set(responseId, set);
      }
      set.add(listener);
      return () => {
        const current = listenersByResponse.get(responseId);
        if (!current) return;
        current.delete(listener);
        if (current.size === 0) listenersByResponse.delete(responseId);
      };
    },
    getForResponse(responseId) {
      if (!responseId) return EMPTY_RECORDS;
      return slices.get(responseId) ?? EMPTY_RECORDS;
    },
    publish(items) {
      const grouped = groupByResponse(items);
      const next = new Map<string, FreshEyesRecord[]>();
      const changed = new Set<string>();
      for (const id of slices.keys()) {
        if (!grouped.has(id)) changed.add(id);
      }
      for (const [id, nextList] of grouped) {
        const prevList = slices.get(id);
        // Keeps the old reference when the content is the same, wherever the list moved it.
        const shared = replaceEqualDeep(prevList, nextList);
        next.set(id, shared);
        if (shared !== prevList) changed.add(id);
      }
      slices = next;
      for (const id of changed) {
        const set = listenersByResponse.get(id);
        if (set) {
          for (const listener of set) listener();
        }
      }
    },
  };
}

export interface TranscriptSource {
  get: () => ChatMessage[];
}

interface FreshEyesContextValue {
  store: FreshEyesStore;
  messages?: TranscriptSource;
  isThreadActive: boolean;
  accessDenied: boolean;
}

const FreshEyesContext = createContext<FreshEyesContextValue | null>(null);

/**
 * Single per-thread loader and subscriber for independent answers.
 * Bubbles subscribe only to their own `responseId` slice so unaffected bubbles
 * never re-render when another turn's cards change.
 */
export function FreshEyesProvider({
  threadId,
  active = true,
  messages,
  children,
}: {
  threadId: string | undefined;
  active?: boolean;
  messages?: TranscriptSource;
  children: React.ReactNode;
}): React.ReactElement {
  const validThreadId = threadId && threadId !== '__default__' ? threadId : undefined;
  const ready = useAfterFirstPaint(Boolean(validThreadId) && active);
  const query = useQuery({
    ...freshEyesListQuery(validThreadId ?? ''),
    enabled: Boolean(validThreadId) && ready,
  });

  const [store] = useState(createFreshEyesStore);

  useEffect(() => {
    store.publish(query.data);
  }, [store, query.data]);

  const accessDenied = query.isError && (isForbiddenError(query.error) || isNotFoundError(query.error));

  const value = useMemo<FreshEyesContextValue>(
    () => ({ store, messages, isThreadActive: active, accessDenied }),
    [store, messages, active, accessDenied],
  );

  return React.createElement(FreshEyesContext, { value }, children);
}

const NOOP_UNSUBSCRIBE = () => {};

/** Subscribe to only the independent answers belonging to `responseId`. */
export function useFreshEyesForResponse(responseId: string | null | undefined): FreshEyesRecord[] {
  const ctx = useContext(FreshEyesContext);
  const id = responseId ?? '';
  const subscribe = useCallback(
    (listener: () => void) => (ctx && id ? ctx.store.subscribe(id, listener) : NOOP_UNSUBSCRIBE),
    [ctx, id],
  );
  const getSnapshot = useCallback(
    () => (ctx && id ? ctx.store.getForResponse(id) : EMPTY_RECORDS),
    [ctx, id],
  );
  return useSyncExternalStore(subscribe, getSnapshot, () => EMPTY_RECORDS);
}

export function useFreshEyesThreadState(): {
  isThreadActive: boolean;
  accessDenied: boolean;
  messages?: TranscriptSource;
} {
  const ctx = useContext(FreshEyesContext);
  return ctx
    ? { isThreadActive: ctx.isThreadActive, accessDenied: ctx.accessDenied, messages: ctx.messages }
    : { isThreadActive: true, accessDenied: false };
}

/**
 * Safely merge a fresh-eyes record into the thread's query cache.
 *
 * When the initial full list has not arrived yet, wait for it via `fetchQuery`
 * (deduped onto any in-flight list request) before merging, so rapid writes
 * never replace the cache with a partial list.
 */
export async function writeFreshEyesRecord(
  queryClient: QueryClient,
  record: FreshEyesRecord,
): Promise<void> {
  const threadId = record.parent_thread_id;
  const key = freshEyesQueryKey(threadId);
  // A list request under way holds rows from before this write, so it is replaced by one after it.
  let refetch = queryClient.getQueryState(key)?.fetchStatus === 'fetching';

  if (queryClient.getQueryData(key) === undefined) {
    try {
      await queryClient.fetchQuery(freshEyesListQuery(threadId));
      refetch = false;
    } catch {
      refetch = true;
    }
  } else {
    await queryClient.cancelQueries({ queryKey: key });
  }

  queryClient.setQueryData<FreshEyesRecord[]>(key, (prev) => {
    const list = prev ?? [];
    const idx = list.findIndex((item) => item.fresh_eyes_id === record.fresh_eyes_id);
    if (idx >= 0) {
      const next = [...list];
      next[idx] = record;
      return next;
    }
    return [...list, record];
  });
  if (refetch) void queryClient.invalidateQueries({ queryKey: key });
}
