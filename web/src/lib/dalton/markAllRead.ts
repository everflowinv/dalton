/**
 * "Mark all as read": the server moves every finished thread's cursor in one
 * call, past the feed's cap; then what this page counted as unread clears here
 * and in the app's other windows. Other devices follow at the feed's reconcile.
 */
import { useSyncExternalStore } from 'react';
import { api } from '@/api/client';
import { queryKeys } from '@/lib/queryKeys';
import { announceSeen, getLifecycleQueryClient } from '@/lib/threadLifecycle/seen';
import {
  applySeenCursors,
  getEffectiveObservation,
  getThreadAttention,
  subscribeThreadLifecycle,
} from '@/lib/threadLifecycle/store';

export function useHasUnread(): boolean {
  return useSyncExternalStore(subscribeThreadLifecycle, () => getThreadAttention().unseen.size > 0);
}

export async function markAllThreadsRead(): Promise<void> {
  // Read before the call: a run that finishes while it is out stays unread.
  const read = [...getThreadAttention().unseen].map((id) => ({ id, seq: getEffectiveObservation(id)?.runSeq ?? 0 }));
  await api.post('/api/v1/dalton/threads/seen-all');
  for (const { id, seq } of read) {
    applySeenCursors(id, { last_seen_run_seq: seq });
    announceSeen(id, seq);
  }
  await getLifecycleQueryClient()?.invalidateQueries({ queryKey: queryKeys.threads.all });
}
