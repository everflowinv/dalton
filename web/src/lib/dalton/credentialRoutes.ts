import { createContext, createElement, useContext, type ReactNode } from 'react';
import { getIsDaltonAuth } from '@/config/daltonAuth';
import { queryKeys } from '@/lib/queryKeys';

export type CredentialScope = 'personal' | 'team';

const CredentialScopeContext = createContext<CredentialScope | undefined>(undefined);

export function CredentialScopeProvider({
  scope,
  children,
}: {
  scope: CredentialScope;
  children?: ReactNode;
}) {
  return createElement(CredentialScopeContext.Provider, { value: scope }, children);
}

export function useCredentialScope(): CredentialScope | undefined {
  return useContext(CredentialScopeContext);
}

export function oauthProviderPath(
  key: string,
  scope: CredentialScope = 'personal',
): string {
  return scope === 'team' && getIsDaltonAuth()
    ? `/api/v1/dalton/team-credentials/oauth/${key}`
    : `/api/v1/oauth/${key}`;
}

export function apiKeysBasePath(
  scope: CredentialScope = 'personal',
): string {
  return scope === 'team' && getIsDaltonAuth()
    ? '/api/v1/dalton/team-credentials/api-keys'
    : '/api/v1/users/me/api-keys';
}

export function keyTestPath(
  scope: CredentialScope = 'personal',
): string {
  return scope === 'team' && getIsDaltonAuth()
    ? '/api/v1/dalton/team-credentials/keys/test'
    : '/api/v1/keys/test';
}

/** Distinct cache key per scope so team-settings reads never share cache with general reads,
 *  while prefix invalidation on `queryKeys.user.apiKeys()` still refreshes both. */
export function apiKeysQueryKey(scope?: CredentialScope) {
  return scope === 'team'
    ? ([...queryKeys.user.apiKeys(), 'team'] as const)
    : queryKeys.user.apiKeys();
}

/** Distinct cache key per scope so team OAuth status never shares cache with general status reads,
 *  while prefix invalidation on `queryKeys.oauth.status(key)` still refreshes both. */
export function oauthStatusQueryKey(key: string, scope?: CredentialScope) {
  return scope === 'team'
    ? ([...queryKeys.oauth.status(key), 'team'] as const)
    : queryKeys.oauth.status(key);
}

/** True when a provider entry in a merged general read comes from team-shared credentials. */
export function isTeamSourcedProvider(
  provider: { source?: CredentialScope | null } | null | undefined,
): boolean {
  return provider?.source === 'team';
}

/** Team-sourced entries shown on non-team surfaces (e.g. Setup wizard) are read-only:
 *  they must never trigger personal disconnect / delete or prune model references. */
export function canDisconnectConfiguredProvider(
  provider: { source?: CredentialScope | null } | null | undefined,
  scope?: CredentialScope,
): boolean {
  return !(isTeamSourcedProvider(provider) && scope !== 'team');
}
