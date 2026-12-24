import type React from 'react';
import { Navigate } from 'react-router';
import { inAppPath } from '@/lib/inAppPath';

export type ShareRedirectTarget = 'monitor' | 'share';

export type ShareRedirectOutcome =
  | { state: 'none' }
  | { state: 'wait' }
  | { state: 'redirect'; to: string }
  | { state: 'invalid' };

const MONITOR_PREFIXES = ['/monitors/', '/m/'] as const;
const SHARE_PREFIXES = ['/a/'] as const;

function hasAllowedPrefix(path: string, target: ShareRedirectTarget): boolean {
  const prefixes = target === 'monitor' ? MONITOR_PREFIXES : SHARE_PREFIXES;
  return prefixes.some((prefix) => path.startsWith(prefix) && path.length > prefix.length);
}

/**
 * Resolve a server-supplied `redirect_to` for SharePage (`/a/` -> `/monitors/` | `/m/`)
 * or MonitorViewer (`/monitors/` | `/m/` -> `/a/`).
 *
 * Waits while the current visit's request is still fetching so stale cached
 * redirects never bounce between `/a/` and `/monitors/`.
 */
export function resolveShareRedirect({
  data,
  isFetching,
  target,
  hasFullPayload,
}: {
  data: unknown;
  isFetching: boolean;
  target: ShareRedirectTarget;
  /** False when the payload carries only `redirect_to` (nothing renderable beside it). */
  hasFullPayload?: boolean;
}): ShareRedirectOutcome {
  if (!data || typeof data !== 'object' || !('redirect_to' in data)) {
    return { state: 'none' };
  }
  const raw = (data as { redirect_to?: unknown }).redirect_to;
  if (typeof raw !== 'string') {
    return { state: 'none' };
  }
  if (isFetching) {
    return { state: 'wait' };
  }
  const safe = inAppPath(raw);
  if (safe && hasAllowedPrefix(safe, target)) {
    return { state: 'redirect', to: safe };
  }
  const isRedirectOnly =
    hasFullPayload === false || (hasFullPayload === undefined && !('frame_base' in data));
  return isRedirectOnly ? { state: 'invalid' } : { state: 'none' };
}

/** Single-call element helper for upstream `SharePage.tsx`. */
export function renderShareRedirect({
  data,
  isFetching,
  target,
  loading,
  unavailable,
}: {
  data: unknown;
  isFetching: boolean;
  target: ShareRedirectTarget;
  loading: React.ReactElement;
  unavailable: React.ReactElement;
}): React.ReactElement | null {
  const outcome = resolveShareRedirect({ data, isFetching, target });
  if (outcome.state === 'wait') return loading;
  if (outcome.state === 'redirect') return <Navigate to={outcome.to} replace />;
  if (outcome.state === 'invalid') return unavailable;
  return null;
}
