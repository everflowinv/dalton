import { useEffect, useState } from 'react'; // DALTON-HOOK(share-redaction)
import { useQuery } from '@tanstack/react-query';
import { apiErrorObject, apiErrorStatus, retryUnlessClientError } from '@/api/errors';
import { useAuth } from '@/contexts/AuthContext';
import { GRANT_RENEW_MARGIN_MS, MIN_RENEW_INTERVAL_MS, msUntilRenewal } from '@/lib/expiry';
import { queryKeys } from '@/lib/queryKeys';
// DALTON-HOOK(share-redaction): revocation unmount and initial-revalidation gate
import {
  advanceShareRevalidationGate,
  createShareRevalidationGate,
  getStaleThreadFilesGate,
  isShareRevalidated,
  shouldUnmountShareView,
} from '@/lib/dalton/shareFileGuard';
import { getSharedMetadata, type ShareMetadata } from './api';

/** An app's signed URL lasts an hour; swapping it reloads the running app, so only near the end. */
const APP_URL_MARGIN_MS = 5 * 60_000;

// DALTON-HOOK(colleague-access): legacy shared link paused pending owner confirmation
const isPaused = (err: unknown): boolean =>
  apiErrorStatus(err) === 503 && apiErrorObject(err)?.code === 'auto_publish_paused';

/** How long until the page's credential is due for renewal, or null for a link that has none. */
function renewalDelay({ data, dataUpdatedAt }: { data?: ShareMetadata; dataUpdatedAt: number }): number | null {
  if (data?.kind === 'app') return msUntilRenewal(data.expires_in, dataUpdatedAt, APP_URL_MARGIN_MS);
  if (data?.kind === 'file') return msUntilRenewal(data.expires_in, dataUpdatedAt, GRANT_RENEW_MARGIN_MS);
  // A member's grant on a thread link; a link open to anyone carries none.
  if (data?.kind === 'thread' && data.grant && data.expires_in != null) {
    return msUntilRenewal(data.expires_in, dataUpdatedAt, GRANT_RENEW_MARGIN_MS);
  }
  return null;
}

/**
 * A visitor's link is read again whenever its tab comes back, once the last
 * read is a minute old: an Update since moves the view to the new version,
 * and a link stopped since takes the page away. Neither reloads the version
 * on screen otherwise, since the view keeps its frame across a new grant.
 */
function followsLink(data?: ShareMetadata): boolean {
  return data?.kind === 'file' && data.access === 'public';
}

// DALTON-HOOK(share-redaction): public thread links carry no member grant and revalidate on focus/reconnect/visibility
function isPublicThreadShare(data?: ShareMetadata): boolean {
  return data?.kind === 'thread' && !data.grant;
}

/**
 * What a share code opens, kept current: read again before its grant lapses
 * and as `followsLink` says. The read waits for the session, because the
 * owner of a private link is only told apart from a visitor by the bearer.
 *
 * `refused` is why it shows nothing: a link that does not open (`gone`), or
 * only to members, asked for signed out. A failed refetch otherwise keeps the
 * last answer, and what it drew keeps working until that answer's own
 * credential lapses; a visitor's link answering 404 is a stop, not a failure,
 * since its files already refuse the grant on screen.
 */
export function useShareMetadata(code: string, { asVisitor = false, path = null }: { asVisitor?: boolean; path?: string | null } = {}) {
  const { isInitialized, userId } = useAuth();
  const query = useQuery({
    // The answer depends on who asks. A sign-in that reaches this tab from the
    // OAuth popup or another tab keeps the page mounted, so without the viewer
    // in the key a signed-out 404 would stay on screen with its Sign in gone.
    queryKey: queryKeys.share.metadata(code, userId, asVisitor, path),
    queryFn: () => getSharedMetadata(code, { asVisitor, path }),
    enabled: !!code && isInitialized,
    // DALTON-HOOK(share-redaction): always revalidate share metadata on mount; public thread links revalidate on focus/reconnect while org grant links keep renewal-only schedule
    staleTime: 0,
    refetchOnMount: 'always',
    refetchInterval: (q) => {
      const delay = renewalDelay(q.state);
      return delay === null ? false : Math.max(delay, MIN_RENEW_INTERVAL_MS);
    },
    // The interval sleeps with a hidden tab, so one that comes back past its
    // renewal asks at once rather than on the next tick. Any earlier read
    // would mint a new grant and reload the page the owner is reading.
    refetchOnWindowFocus: (q) => isPublicThreadShare(q.state.data) || followsLink(q.state.data) || renewalDelay(q.state) === 0,
    refetchOnReconnect: (q) => isPublicThreadShare(q.state.data) || followsLink(q.state.data) || renewalDelay(q.state) === 0,
    // DALTON-HOOK(colleague-access): skip auto-retry on 503 auto_publish_paused so visitor sees readable pause copy immediately
    retry: (failureCount, err) => !isPaused(err) && retryUnlessClientError(failureCount, err),
  });

  // DALTON-HOOK(share-redaction): revalidate public thread shares on visibilitychange
  const isPublicThread = isPublicThreadShare(query.data);
  const { refetch: reread, isFetching, isSuccess, isError, dataUpdatedAt } = query;
  useEffect(() => {
    if (!isPublicThread) return;
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') void reread({ cancelRefetch: false });
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, [isPublicThread, reread]);

  // DALTON-HOOK(share-redaction): require a fresh successful revalidation on this mount before painting cached allow_files=true
  const mountKey = `${code}:${userId ?? ''}:${asVisitor}:${path ?? ''}`;
  const snapshot = { isFetching, isSuccess, isError, dataUpdatedAt };
  const [mountGate, setMountGate] = useState(() => createShareRevalidationGate(mountKey, snapshot));
  const hasRevalidated = isShareRevalidated(mountGate, mountKey, snapshot);
  useEffect(() => {
    setMountGate((prev) => advanceShareRevalidationGate(prev, mountKey, { isFetching, isSuccess, isError, dataUpdatedAt }));
  }, [mountKey, isFetching, isSuccess, isError, dataUpdatedAt]);

  const status = query.isError ? apiErrorStatus(query.error) : null;
  const stopped = status === 404 ? 'gone' as const
    : status === 401 && apiErrorObject(query.error)?.type === 'members_only' ? 'membersOnly' as const
    : null;
  // DALTON-HOOK(share-redaction): unmount shared thread and public file views on 404 or 401 members_only
  const refused = stopped && (!query.data || shouldUnmountShareView(query.data, true)) ? stopped : null;
  // DALTON-HOOK(share-redaction): gate stale cached allow_files=true until initial mount revalidation succeeds
  const staleGate = query.data && !refused ? getStaleThreadFilesGate(query.data, snapshot, hasRevalidated) : 'allow';
  const data = refused || staleGate !== 'allow' ? undefined : query.data;
  // DALTON-HOOK(colleague-access): legacy shared link paused pending owner confirmation (HTTP 503)
  const paused = !query.data && query.isError && isPaused(query.error);
  return {
    data,
    dataUpdatedAt,
    isFetching, // DALTON-HOOK(monitors): let SharePage wait for fresh metadata before redirecting
    paused,
    refused,
    /** The read failed otherwise, with nothing kept to show. */
    failed: query.isError && !refused && !paused && (!query.data || staleGate === 'failed' || 'redirect_to' in query.data), // DALTON-HOOK(monitors): never follow a kept redirect after a failed read
    refetch: () => void query.refetch({ cancelRefetch: false }),
  };
}
