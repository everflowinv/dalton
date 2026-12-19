import { useContext, useMemo, useSyncExternalStore } from 'react';
import { QueryClientContext, type QueryClient } from '@tanstack/react-query';
import { getUserApiKeys, type ListedModel } from '@/api/model';
import {
  getOAuthStatus,
  isSubscriptionProvider,
  SUBSCRIPTIONS,
  type ConnectionState,
  type OAuthStatus,
} from '@/api/oauth';
import type { AccessType, ByokProvider } from '@/components/model/types';
import { getIsDaltonAuth } from '@/config/daltonAuth';
import { CLAUDE_CODE, MODEL_ACCESS_URL } from '@/lib/claudeCode';
import {
  apiKeysQueryKey,
  canDisconnectConfiguredProvider,
  isTeamSourcedProvider,
  oauthStatusQueryKey,
  useCredentialScope,
  type CredentialScope,
} from '@/lib/dalton/credentialRoutes';
import { isSubscription, type Payer } from '@/lib/modelPayer';
import { SERVER_KEY } from '@/lib/ownKey';

export type { CredentialScope };

type Translate = (key: string, opts?: Record<string, unknown>) => string;

const SUBSCRIPTION_PREFIX = 'subscription:';

/**
 * Single filtering & projection entry point for `useConfiguredProviders`.
 *
 * - Single-user mode and non-personal views (`undefined` / `'team'`): return
 *   rows untouched (no redundant fields added).
 * - Multi-user personal view (`activeScope === 'personal'`): drop pure team
 *   rows and deployment `SERVER_KEY`, while retaining any OAuth row carrying
 *   `personal_needs_reauth` (projected to personal `needs_reauth` with team
 *   account metadata stripped so the user can reconnect their own account).
 */
export function scopeConfiguredProviders<
  T extends {
    provider: string;
    source?: CredentialScope | null;
    masked_key?: string | null;
    state?: ConnectionState;
    email?: string | null;
    account_id?: string | null;
    plan_type?: string | null;
    personal_needs_reauth?: boolean;
  },
>(
  providers: T[],
  withdrawn: T[],
  activeScope?: CredentialScope,
  multiUser: boolean = getIsDaltonAuth(),
): { providers: T[]; withdrawn: T[] } {
  if (!multiUser || activeScope !== 'personal') {
    return { providers, withdrawn };
  }
  const project = (rows: T[]): T[] =>
    rows.flatMap((row) => {
      if (row.personal_needs_reauth) {
        return [{
          ...row,
          state: 'needs_reauth' as ConnectionState,
          source: 'personal' as CredentialScope,
          email: null,
          account_id: null,
          plan_type: null,
        }];
      }
      if (isTeamSourcedProvider(row) || row.masked_key === SERVER_KEY) {
        return [];
      }
      return [row];
    });
  return { providers: project(providers), withdrawn: project(withdrawn) };
}

/**
 * Resolve post-removal preference pruning in multi-user personal scope so
 * removing a member's personal key or subscription never clears defaults,
 * favorites, fallbacks, or per-model settings that team credentials still run.
 */
export async function resolvePostRemovePruneContext(
  provider: { provider: string; is_custom?: boolean },
  activeScope: CredentialScope | undefined,
  fallbackConnected: ReadonlySet<string>,
  multiUser: boolean = getIsDaltonAuth(),
): Promise<{ skipPrune: boolean; connected: ReadonlySet<string> }> {
  if (!multiUser || activeScope !== 'personal') {
    return { skipPrune: false, connected: fallbackConnected };
  }
  const name = provider.provider;
  const connected = new Set(fallbackConnected);
  connected.delete(name);
  try {
    if (isSubscriptionProvider(name)) {
      const status = await getOAuthStatus(name);
      if (status.connected && status.state === 'connected') {
        connected.add(name);
        return { skipPrune: true, connected };
      }
      return { skipPrune: false, connected };
    }
    const data = await getUserApiKeys();
    const raw = (data as { providers?: unknown } | null)?.providers;
    const rows = Array.isArray(raw) ? (raw as ByokProvider[]) : [];
    let stillServed = false;
    for (const row of rows) {
      if (!row.has_key || row.withdrawn) continue;
      connected.add(row.provider);
      if (!provider.is_custom && row.provider === name) {
        stillServed = true;
      }
    }
    return { skipPrune: stillServed, connected };
  } catch {
    return { skipPrune: true, connected };
  }
}

/**
 * Format a model payer badge using personal/team provenance copy when
 * `credentialScope` is known; otherwise return the upstream `baseLabel` verbatim.
 */
export function formatPersonalOrTeamPayerLabel(
  t: Translate,
  payer: Payer,
  baseLabel: string,
  credentialScope?: CredentialScope | null,
): string {
  if (!credentialScope) return baseLabel;
  if (isSubscription(payer)) {
    return t(
      credentialScope === 'personal'
        ? 'modelAccess.payerScope.personalSub'
        : 'modelAccess.payerScope.teamSub',
    );
  }
  if (payer === 'own_key' || payer === 'server_key') {
    return t(
      credentialScope === 'personal'
        ? 'modelAccess.payerScope.personalKey'
        : 'modelAccess.payerScope.teamKey',
    );
  }
  return baseLabel;
}

function readPayerScopeSnapshot(queryClient: QueryClient | undefined): string {
  if (!queryClient || !getIsDaltonAuth()) return '';
  const parts: string[] = [];
  const apiKeys = queryClient.getQueryData<{ providers?: ByokProvider[] }>(apiKeysQueryKey());
  const rows = Array.isArray(apiKeys?.providers)
    ? apiKeys.providers.filter((p) => p.has_key && !p.withdrawn)
    : [];
  const ownKeyScopes = new Set<CredentialScope>();
  for (const row of rows) {
    if (row.access_type === 'local' || row.masked_key === SERVER_KEY) continue;
    const scope: CredentialScope = row.source === 'team' ? 'team' : 'personal';
    if (row.access_type === 'coding_plan') {
      parts.push(`sub:${row.provider}=${scope}`);
    } else {
      ownKeyScopes.add(scope);
    }
  }
  if (ownKeyScopes.size === 1) {
    parts.push(`own_key=${[...ownKeyScopes][0]}`);
  }
  for (const sub of SUBSCRIPTIONS) {
    const status = queryClient.getQueryData<OAuthStatus>(oauthStatusQueryKey(sub.key));
    if (status?.connected) {
      const scope: CredentialScope = status.source === 'team' ? 'team' : 'personal';
      parts.push(`sub:${sub.provider}=${scope}`);
    }
  }
  return parts.join(';');
}

function parsePayerScopeSnapshot(snapshot: string): Map<string, CredentialScope> {
  const map = new Map<string, CredentialScope>();
  if (!snapshot) return map;
  for (const entry of snapshot.split(';')) {
    const eq = entry.indexOf('=');
    if (eq <= 0) continue;
    const key = entry.slice(0, eq);
    const val = entry.slice(eq + 1);
    if (val === 'personal' || val === 'team') {
      map.set(key, val);
    }
  }
  return map;
}

const NOOP_SUBSCRIBE = () => () => {};

/**
 * Subscribe to the existing React Query credential cache (without issuing extra
 * queries or requiring a QueryClientProvider) to infer a payer's credential
 * scope in multi-user mode.
 */
export function usePayerCredentialScopeResolver(): (payer: Payer) => CredentialScope | undefined {
  const queryClient = useContext(QueryClientContext);
  const subscribe = useMemo(() => {
    if (!queryClient || !getIsDaltonAuth()) return NOOP_SUBSCRIBE;
    const cache = queryClient.getQueryCache();
    return (listener: () => void) => cache.subscribe(listener);
  }, [queryClient]);
  const snapshot = useSyncExternalStore(
    subscribe,
    () => readPayerScopeSnapshot(queryClient),
    () => '',
  );
  const scopeMap = useMemo(() => parsePayerScopeSnapshot(snapshot), [snapshot]);
  return useMemo(
    () => (payer: Payer): CredentialScope | undefined => {
      if (scopeMap.size === 0) return undefined;
      if (isSubscription(payer)) {
        const provider = payer.slice(SUBSCRIPTION_PREFIX.length);
        if (!provider || provider === CLAUDE_CODE) return undefined;
        return scopeMap.get(`sub:${provider}`);
      }
      if (payer === 'own_key') {
        return scopeMap.get('own_key');
      }
      return undefined;
    },
    [scopeMap],
  );
}

/**
 * Whether writing credentials inside a sheet (`KeySheet` / `SubscriptionFlow`)
 * is blocked by team-shared admin ownership. Personal scope always permits the
 * member to write their own credentials.
 */
export function isTeamCredentialWriteBlocked(
  activeScope: CredentialScope | undefined,
  isTeamShared: boolean,
  canManage: boolean,
  multiUser: boolean = getIsDaltonAuth(),
): boolean {
  if (activeScope === 'personal') return false;
  return multiUser && isTeamShared && !canManage;
}

/**
 * Resolve manage/disconnect permissions inside `ManageSheet`.
 * Personal-scope rows belonging to the member are always editable/removable;
 * team-sourced rows outside team scope remain read-only.
 */
export function resolveManageSheetPermissions(
  provider: { source?: CredentialScope | null },
  activeScope: CredentialScope | undefined,
  creds: { canDisconnect: boolean; canManage: boolean },
  multiUser: boolean = getIsDaltonAuth(),
): { teamSourcedReadOnly: boolean; allowDisconnect: boolean; allowManage: boolean } {
  const teamSourcedReadOnly = !canDisconnectConfiguredProvider(provider, activeScope);
  if (activeScope === 'personal') {
    return {
      teamSourcedReadOnly,
      allowDisconnect: !teamSourcedReadOnly,
      allowManage: !teamSourcedReadOnly,
    };
  }
  return {
    teamSourcedReadOnly,
    allowDisconnect: (!multiUser || creds.canDisconnect) && !teamSourcedReadOnly,
    allowManage: (!multiUser || creds.canManage) && !teamSourcedReadOnly,
  };
}

/**
 * Resolve access and copy mode for `CustomProviderConnect`.
 * Reuses `isTeamCredentialWriteBlocked`: entering from personal scope allows
 * every member to add their own personal endpoint; team scope (or unscoped
 * non-admin entry under team sharing) keeps the admin-managed notice.
 */
export function resolveCustomProviderConnectAccess(
  activeScope: CredentialScope | undefined,
  isTeamShared: boolean,
  canManage: boolean,
  multiUser: boolean = getIsDaltonAuth(),
): { blockedByTeamAdmin: boolean; isPersonalEndpoint: boolean } {
  return {
    blockedByTeamAdmin: isTeamCredentialWriteBlocked(activeScope, isTeamShared, canManage, multiUser),
    isPersonalEndpoint: multiUser && activeScope === 'personal',
  };
}

/** Route state passed when navigating from Settings → Model access to `/setup/connect` for a custom endpoint. */
export function customEndpointConnectState(
  isPersonalMode: boolean,
): { method: 'api_key'; isCustom: true; credentialScope?: CredentialScope } {
  return isPersonalMode
    ? { method: 'api_key', isCustom: true, credentialScope: 'personal' }
    : { method: 'api_key', isCustom: true };
}

// The anchor is SETTINGS.modelAccess.anchor; the settings registry is not imported here to keep it off the first screen.
export const PERSONAL_MODEL_ACCESS_PATH = `${MODEL_ACCESS_URL}#model-access`;

/**
 * Resolve Back navigation target from `CustomProviderConnect`.
 * - Entered directly from Settings personal model access (`isPersonalEndpoint && !state.list`):
 *   return to Settings personal model access instead of dropping into the wizard's provider list.
 * - Entered from inside the wizard (`state.list` present, or non-personal):
 *   return to `/setup/provider` while carrying `credentialScope` so re-entry keeps the same scope.
 */
export function resolveCustomProviderBackNavigation(
  state: { list?: unknown; answering?: boolean; credentialScope?: CredentialScope },
  activeScope: CredentialScope | undefined,
  isPersonalEndpoint: boolean,
): { to: string; state?: { list?: unknown; answering?: boolean; credentialScope?: CredentialScope } } {
  if (isPersonalEndpoint && !state.list) {
    return { to: PERSONAL_MODEL_ACCESS_PATH };
  }
  const scope = activeScope ?? state.credentialScope;
  return {
    to: '/setup/provider',
    state: withCredentialScopeState({ list: state.list, answering: state.answering }, scope),
  };
}

/** Preserve `credentialScope` across wizard route hops so re-entering keeps the same scope. */
export function withCredentialScopeState<T extends Record<string, unknown>>(
  base: T,
  scope?: CredentialScope,
): T & { credentialScope?: CredentialScope } {
  return scope ? { ...base, credentialScope: scope } : base;
}

type PricingLike = { input?: number | null; output?: number | null } | null | undefined;

/** True when any pricing source carries both input and output token rates. */
export function hasModelPricing(
  listed?: { pricing?: PricingLike } | null,
  ...metas: Array<{ pricing?: PricingLike } | null | undefined>
): boolean {
  if (listed?.pricing?.input != null && listed?.pricing?.output != null) return true;
  for (const meta of metas) {
    if (meta?.pricing?.input != null && meta?.pricing?.output != null) return true;
  }
  return false;
}

/**
 * Pure check for whether a provider in `ModelPicker` is confirmed to run on a
 * member's personal API key for a built-in catalog provider in multi-user mode.
 *
 * Conservative: returns `false` in single-user mode, under team scope, for
 * custom endpoints (where members can alias priced models under arbitrary
 * names), for subscriptions / coding plans / local servers / deployment
 * `SERVER_KEY`, for team-sourced rows, or whenever the API-keys cache is absent
 * or lacks an active matching row.
 */
export function isPersonalApiKeyProviderFromCache(
  queryClient: QueryClient | undefined,
  provider: string,
  entry?: { access_type?: AccessType | string | null } | null,
  isLocal = false,
  activeScope?: CredentialScope,
  multiUser: boolean = getIsDaltonAuth(),
): boolean {
  if (!multiUser || activeScope === 'team') return false;
  if (!entry || isLocal || isSubscriptionProvider(provider)) return false;
  if (entry.access_type === 'oauth' || entry.access_type === 'coding_plan' || entry.access_type === 'local') {
    return false;
  }
  const apiKeys = queryClient?.getQueryData<{ providers?: ByokProvider[] }>(apiKeysQueryKey());
  const rows = Array.isArray(apiKeys?.providers) ? apiKeys.providers : null;
  if (!rows) return false;
  const match = rows.find((p) => p.provider === provider && p.has_key && !p.withdrawn);
  if (!match) return false;
  if (
    match.is_custom
    || match.access_type === 'oauth'
    || match.access_type === 'coding_plan'
    || match.access_type === 'local'
    || match.masked_key === SERVER_KEY
    || isTeamSourcedProvider(match)
  ) {
    return false;
  }
  return true;
}

/** Subscribe to the existing API-keys cache to check whether `ModelPicker` runs on a personal API key. */
export function useIsPersonalApiKeyPicker(
  provider: string,
  entry?: { access_type?: AccessType | string | null } | null,
  isLocal = false,
): boolean {
  const queryClient = useContext(QueryClientContext);
  const activeScope = useCredentialScope();
  const subscribe = useMemo(() => {
    if (!queryClient || !getIsDaltonAuth()) return NOOP_SUBSCRIBE;
    const cache = queryClient.getQueryCache();
    return (listener: () => void) => cache.subscribe(listener);
  }, [queryClient]);
  return useSyncExternalStore(
    subscribe,
    () => isPersonalApiKeyProviderFromCache(queryClient, provider, entry, isLocal, activeScope),
    () => false,
  );
}

interface PickerPricingContext {
  metadata: Record<string, { pricing?: PricingLike } | undefined>;
  manifestMeta: Record<string, { pricing?: PricingLike } | undefined>;
  others: ReadonlyArray<ListedModel>;
  nameOf: (m: ListedModel) => string;
}

/** True only when a `ListedRow` runs on a personal API key and has no known price. */
export function shouldShowUnpricedNoCapForListed(
  picker: PickerPricingContext,
  model: ListedModel,
  isPersonalApiKey: boolean,
): boolean {
  if (!isPersonalApiKey) return false;
  const name = picker.nameOf(model);
  return !hasModelPricing(
    model,
    picker.metadata[name],
    picker.manifestMeta[model.manifest_key ?? name],
  );
}

/** True only when a named model row (`yours` / `ready`) runs on a personal API key and has no known price. */
export function shouldShowUnpricedNoCapForModel(
  picker: PickerPricingContext,
  name: string,
  isPersonalApiKey: boolean,
): boolean {
  if (!isPersonalApiKey) return false;
  const listedMatch = picker.others.find((o) => picker.nameOf(o) === name);
  return !hasModelPricing(
    listedMatch,
    picker.metadata[name],
    picker.manifestMeta[name],
  );
}
