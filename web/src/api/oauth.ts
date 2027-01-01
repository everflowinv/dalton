/**
 * Subscription sign-ins: the device flow ChatGPT and Grok share.
 *
 * Every refusal from these routes carries `{code, message, retryable}` in its
 * `error`, beside a plain `detail`; `readOAuthError` reads it, and the connect flows word each code
 * themselves rather than showing the server's sentence.
 */
import { api } from '@/api/client';
import type { PlanReading } from '@/api/model';
import { CLAUDE_CODE } from '@/lib/claudeCode';
import { oauthProviderPath, type CredentialScope } from '@/lib/dalton/credentialRoutes'; // DALTON-HOOK(personal-credentials)

/**
 * Every subscription, in the order they are offered: the provider it is saved
 * under, the short name its query key and copy (`modelAccess.<key>`) go by,
 * the name a connection row carries, its routes, and whether it says how much
 * of its plan is used.
 */
// DALTON-HOOK(native-oauth-ui): Dalton's own OAuth lines (Google Antigravity,
// Meta Muse, xAI's SuperGrok CLI proxy) join the registry so listing,
// connecting and reconnecting treat them like any subscription. Upstream's
// `grok-oauth` (api.x.ai) is not offered here: Dalton's Grok models are pinned
// to the xai-oauth line, and that sign-in would connect a line nothing uses.
export const SUBSCRIPTIONS = [
  { provider: 'codex-oauth', key: 'codex', name: 'ChatGPT', path: '/api/v1/oauth/codex', usage: true },
  { provider: 'claude-oauth', key: 'claude', name: 'Claude', path: '/api/v1/oauth/claude', usage: true }, // DALTON-HOOK(plan-usage)
  { provider: 'antigravity-oauth', key: 'antigravity', name: 'Google Antigravity', path: '/api/v1/oauth/antigravity', usage: true }, // DALTON-HOOK(plan-usage)
  { provider: 'muse-oauth', key: 'muse', name: 'Muse Code', path: '/api/v1/oauth/muse', usage: false },
  { provider: 'xai-oauth', key: 'xai', name: 'Grok', path: '/api/v1/oauth/xai', usage: true }, // DALTON-HOOK(plan-usage)
] as const;

/** Every plan a user signs in to, in the order they are offered: the
 *  subscriptions, with Claude Code after the Claude sign-in. */
// DALTON-HOOK(claude-oauth): the Claude sign-in stays here
export const SIGN_IN_PLANS = SUBSCRIPTIONS.flatMap((s) => (s.provider === 'claude-oauth' ? [s.provider, CLAUDE_CODE] as const : [s.provider]));

export type Subscription = (typeof SUBSCRIPTIONS)[number];
export type SubscriptionProvider = Subscription['provider'];
export type SubscriptionKey = Subscription['key'];

function subscription(provider: SubscriptionProvider): Subscription {
  return SUBSCRIPTIONS.find((s) => s.provider === provider)!;
}

export function isSubscriptionProvider(provider: string): provider is SubscriptionProvider {
  return SUBSCRIPTIONS.some((s) => s.provider === provider);
}

export function subscriptionKey(provider: SubscriptionProvider): SubscriptionKey {
  return subscription(provider).key;
}

/** The subscriptions that sign in with a short code approved on the provider's page. */
// DALTON-HOOK(native-oauth-ui): muse and xai sign in over Dalton's own device routes.
export type DeviceProvider = 'codex-oauth' | 'muse-oauth' | 'xai-oauth';

/** What the sign-in runs on, as its maker sells it: "ChatGPT Plus", or the
 *  account's name alone while the plan has none. */
export const planTitle = (provider: SubscriptionProvider, planName: string | null | undefined): string => {
  const name = subscription(provider).name;
  // DALTON-HOOK(plan-usage): avoid "Grok SuperGrok Plus" when the real tier already includes the product name
  const plan = planName?.trim();
  if (!plan) return name;
  return plan.toLowerCase().includes(name.toLowerCase()) ? plan : `${name} ${plan}`;
};

export type ConnectionState = 'connected' | 'needs_reauth' | 'disconnected';

export interface OAuthStatus {
  /** A connection is stored, whether or not it still works. */
  connected: boolean;
  /** Whether it still works: `needs_reauth` once its refresh was refused. */
  state: ConnectionState;
  account_id: string | null;
  email: string | null;
  plan_type: string | null;
  /** The plan's name after the account's ("Plus" of ChatGPT Plus); null for a
   *  code the server has no name for. */
  plan_name: string | null;
  expires_at: string | null;
  needs_reauth_at: string | null;
  last_error_code: string | null;
  source?: CredentialScope | null; // DALTON-HOOK(personal-credentials)
  personal_needs_reauth?: boolean; // DALTON-HOOK(personal-credentials)
}

export interface DeviceCode {
  user_code: string;
  verification_url: string;
  /** The page arrives with the code already filled in, so the user only
   *  compares it rather than pasting it. */
  verification_url_has_code: boolean;
  /** Seconds between polls, as the provider asks. */
  interval: number;
  /** When the code stops working; null from a server that predates it. */
  expires_at: string | null;
}

export type DevicePollStatus = 'pending' | 'success' | 'denied' | 'expired';

export interface DevicePollResult {
  status: DevicePollStatus;
  /** Why a `denied` or `expired` ended, e.g. `no_pending_flow`. */
  code?: string;
  email?: string | null;
  plan_type?: string | null;
  account_id?: string | null;
}

export interface OAuthErrorDetail {
  code: string;
  message: string;
  /** Asking again (the same poll, the same pasted code) can succeed. */
  retryable: boolean;
  upstream_code?: string;
}

/** A status from an older server that sends only `connected`. */
function normalizeStatus(data: Partial<OAuthStatus> | null | undefined): OAuthStatus {
  const connected = data?.connected === true;
  return {
    connected,
    state: data?.state ?? (connected ? 'connected' : 'disconnected'),
    account_id: data?.account_id ?? null,
    email: data?.email ?? null,
    plan_type: data?.plan_type ?? null,
    plan_name: data?.plan_name ?? null,
    expires_at: data?.expires_at ?? null,
    needs_reauth_at: data?.needs_reauth_at ?? null,
    last_error_code: data?.last_error_code ?? null,
    ...(data?.source ? { source: data.source } : {}), // DALTON-HOOK(personal-credentials)
    ...(data?.personal_needs_reauth ? { personal_needs_reauth: true } : {}), // DALTON-HOOK(personal-credentials)
  };
}

export async function getOAuthStatus(provider: SubscriptionProvider, scope?: CredentialScope): Promise<OAuthStatus> { // DALTON-HOOK(personal-credentials)
  const { data } = await api.get(`${oauthProviderPath(subscription(provider).key, scope)}/status`); // DALTON-HOOK(personal-credentials)
  return normalizeStatus(data as Partial<OAuthStatus>);
}

/** A plan's use, and the account it was read for. */
export interface SubscriptionUsage extends PlanReading {
  account_id: string | null; // DALTON-HOOK(personal-credentials): null on a team account
}

/** How much of the sign-in's plan is used, asked of the provider at no cost
 *  to the plan; null for one that does not say. */
export async function getSubscriptionUsage(provider: SubscriptionProvider, scope?: CredentialScope): Promise<SubscriptionUsage | null> { // DALTON-HOOK(personal-credentials)
  const { data } = await api.get(`${oauthProviderPath(subscription(provider).key, scope)}/usage`); // DALTON-HOOK(personal-credentials)
  return (data as SubscriptionUsage | null) ?? null;
}

export async function disconnectOAuth(provider: SubscriptionProvider, scope?: CredentialScope): Promise<void> { // DALTON-HOOK(personal-credentials)
  await api.delete(oauthProviderPath(subscription(provider).key, scope)); // DALTON-HOOK(personal-credentials)
}

export async function initiateDevice(provider: DeviceProvider, scope?: CredentialScope): Promise<DeviceCode> { // DALTON-HOOK(personal-credentials)
  const { data } = await api.post(`${oauthProviderPath(subscription(provider).key, scope)}/device/initiate`); // DALTON-HOOK(personal-credentials)
  const d = data as Partial<DeviceCode>;
  return {
    user_code: String(d.user_code ?? ''),
    verification_url: String(d.verification_url ?? ''),
    verification_url_has_code: d.verification_url_has_code === true,
    interval: typeof d.interval === 'number' && d.interval > 0 ? d.interval : 5,
    expires_at: typeof d.expires_at === 'string' ? d.expires_at : null,
  };
}

export async function pollDevice(provider: DeviceProvider, scope?: CredentialScope): Promise<DevicePollResult> { // DALTON-HOOK(personal-credentials)
  const { data } = await api.post(`${oauthProviderPath(subscription(provider).key, scope)}/device/poll`); // DALTON-HOOK(personal-credentials)
  const d = (data ?? {}) as Record<string, unknown>;
  // `status` is the contract; `success`/`pending` are what older servers sent.
  const status: DevicePollStatus =
    d.status === 'pending' || d.status === 'success' || d.status === 'denied' || d.status === 'expired'
      ? d.status
      : d.success === true
        ? 'success'
        : 'pending';
  return {
    status,
    ...(typeof d.code === 'string' ? { code: d.code } : {}),
    email: (d.email as string | null | undefined) ?? null,
    plan_type: (d.plan_type as string | null | undefined) ?? null,
    account_id: (d.account_id as string | null | undefined) ?? null,
  };
}

// DALTON-HOOK(native-oauth-ui): Google Antigravity signs in with a browser
// authorize URL and a loopback redirect (a manual paste of the callback URL is
// the fallback where the loopback cannot be reached), not a device code.
export async function initiateAntigravityOAuth(scope?: CredentialScope): Promise<{ authorize_url: string; port: number | null }> { // DALTON-HOOK(personal-credentials)
  const { data } = await api.post(`${oauthProviderPath('antigravity', scope)}/initiate`); // DALTON-HOOK(personal-credentials)
  const body = data as { authorize_url?: unknown; port?: unknown };
  return {
    authorize_url: String(body.authorize_url ?? ''),
    port: typeof body.port === 'number' ? body.port : null,
  };
}

export async function pollAntigravityOAuth(scope?: CredentialScope): Promise<{ success: boolean; email?: string | null; plan_type?: string | null }> { // DALTON-HOOK(personal-credentials)
  const { data } = await api.post(`${oauthProviderPath('antigravity', scope)}/poll`); // DALTON-HOOK(personal-credentials)
  const body = (data ?? {}) as Record<string, unknown>;
  return {
    success: body.success === true,
    email: (body.email as string | null | undefined) ?? null,
    plan_type: (body.plan_type as string | null | undefined) ?? null,
  };
}

export async function submitAntigravityCallback(callbackInput: string, scope?: CredentialScope): Promise<{ success: boolean; connected?: boolean }> { // DALTON-HOOK(personal-credentials)
  const { data } = await api.post(`${oauthProviderPath('antigravity', scope)}/callback`, { // DALTON-HOOK(personal-credentials)
    callback_input: callbackInput,
  });
  const body = (data ?? {}) as Record<string, unknown>;
  return { success: body.success === true || body.connected === true };
}

/** The coded detail of a refusal from these routes, or null for anything else
 *  (a dropped connection, a proxy's HTML page). */
export function readOAuthError(err: unknown): OAuthErrorDetail | null {
  const d = (err as { response?: { data?: { error?: Record<string, unknown> | null } } })?.response
    ?.data?.error;
  if (typeof d?.code !== 'string') return null;
  return {
    code: d.code,
    message: typeof d.message === 'string' ? d.message : '',
    retryable: d.retryable === true,
    ...(typeof d.upstream_code === 'string' ? { upstream_code: d.upstream_code } : {}),
  };
}
